# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Utilities for CI/CD setup and management."""

import json
import logging
import os
import re
import shlex
import subprocess
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import backoff
import click

from google.agents.cli._defaults import DEFAULT_REGION
from google.agents.cli._gcp_project import get_gcp_project_number
from google.agents.cli._runner import popen_resolved, run_resolved


@dataclass(frozen=True)
class RetryConfig:
    """Configuration for command backoff retries."""

    factor: float = 2.0
    max_time: float | None = 60.0
    max_tries: int | None = None


DEFAULT_RETRY = RetryConfig()

_GLOBAL_SECRET_VERSION_RE = re.compile(
    r"^projects/[^/]+/secrets/([^/]+)(?:/versions/[^/]+)?$"
)
_REGIONAL_SECRET_VERSION_RE = re.compile(
    r"^(projects/[^/]+/locations/[^/]+/secrets/[^/]+)(?:/versions/[^/]+)?$"
)


def parse_oauth_token_secret(secret_version: str) -> str | None:
    """Parse an ``oauthTokenSecretVersion`` path into a secret reference.

    Returns the bare secret ID for global secrets
    (``projects/{p}/secrets/{id}/versions/{v}``) and the full regional secret
    name (``projects/{p}/locations/{region}/secrets/{id}``) for regional
    secrets, or ``None`` if unrecognized.
    """
    regional = _REGIONAL_SECRET_VERSION_RE.match(secret_version)
    if regional:
        return regional.group(1)
    global_match = _GLOBAL_SECRET_VERSION_RE.match(secret_version)
    if global_match:
        return global_match.group(1)
    return None


def describe_github_connection(
    project_id: str, region: str, connection_name: str
) -> tuple[str, str] | None:
    """Read-only lookup of an existing COMPLETE Cloud Build GitHub connection.

    Returns ``(secret_id, app_installation_id)`` when the connection exists and
    is ``COMPLETE``, else ``None``.
    """
    result = run_command(
        [
            "gcloud",
            "builds",
            "connections",
            "describe",
            connection_name,
            f"--region={region}",
            f"--project={project_id}",
            "--format=json",
        ],
        capture_output=True,
        check=False,
        retry=None,
    )
    if result.returncode != 0 or not result.stdout.strip():
        return None
    try:
        connection_data = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    if connection_data.get("installationState", {}).get("stage") != "COMPLETE":
        return None
    github_config = connection_data.get("githubConfig", {})
    oauth_token_secret_version = github_config.get("authorizerCredential", {}).get(
        "oauthTokenSecretVersion"
    )
    app_installation_id = github_config.get("appInstallationId")
    if not oauth_token_secret_version or not app_installation_id:
        return None
    secret_id = parse_oauth_token_secret(oauth_token_secret_version)
    if not secret_id:
        return None
    return secret_id, str(app_installation_id)


def create_github_connection(
    project_id: str, region: str, connection_name: str
) -> tuple[str, str]:
    """Create and verify GitHub connection using gcloud command.

    Args:
        project_id: GCP project ID
        region: GCP region
        connection_name: Name for the GitHub connection

    Returns:
        tuple[str, str]: The OAuth token secret ID and the app installation ID
    """
    click.echo("\n🔗 Creating GitHub connection...")

    # First, ensure required APIs are enabled
    require_apis_enabled(
        project_id, ["cloudbuild.googleapis.com", "secretmanager.googleapis.com"]
    )

    def try_create_connection() -> subprocess.CompletedProcess[str]:
        gcloud_cmd = "gcloud"
        cmd = [
            gcloud_cmd,
            "builds",
            "connections",
            "create",
            "github",
            connection_name,
            f"--region={region}",
            f"--project={project_id}",
        ]

        # Use popen_resolved directly because we need to send 'y\n' to stdin
        # and Click's runner doesn't support that easily without wrapping.
        process = popen_resolved(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

        # Send 'y' followed by enter key to handle both the API enablement prompt and any other prompts
        stdout, stderr = process.communicate(input="y\n")

        # Create a CompletedProcess-like object for compatibility
        return subprocess.CompletedProcess(
            args=cmd, returncode=process.returncode, stdout=stdout, stderr=stderr
        )

    # Try initial connection creation
    result = try_create_connection()

    if result.returncode == 0:
        click.echo("✅ GitHub connection created successfully")
    else:
        stderr = str(result.stderr)
        click.echo(stderr)

        if "ALREADY_EXISTS" in stderr:
            click.echo("✅ Using existing GitHub connection")
        else:
            raise click.ClickException(f"Failed to create GitHub connection: {stderr}")

    click.secho("\n⚠️ Important:", bold=True, fg="yellow")
    click.echo(
        "1. Please visit the URL below to authorize Cloud Build (if not already authorized)"
    )
    click.echo("2. After authorization, the setup will continue automatically")
    click.echo("\nChecking connection status...")

    # Poll for connection readiness
    max_retries = 30  # 5 minutes total with 10s sleep
    for attempt in range(max_retries):
        try:
            result = run_command(
                [
                    "gcloud",
                    "builds",
                    "connections",
                    "describe",
                    connection_name,
                    f"--region={region}",
                    f"--project={project_id}",
                    "--format=json",
                ],
                capture_output=True,
            )

            status = json.loads(result.stdout).get("installationState", {}).get("stage")

            if status == "COMPLETE":
                click.echo("✅ GitHub connection is authorized and ready")

                # Get the secret version and app installation ID
                connection_data = json.loads(result.stdout)
                github_config = connection_data.get("githubConfig", {})

                oauth_token_secret_version = github_config.get(
                    "authorizerCredential", {}
                ).get("oauthTokenSecretVersion")
                app_installation_id = github_config.get("appInstallationId")

                if not oauth_token_secret_version or not app_installation_id:
                    raise ValueError(
                        "Could not find OAuth token secret version or app installation ID in connection details"
                    )

                secret_id = parse_oauth_token_secret(oauth_token_secret_version)
                if not secret_id:
                    raise ValueError(
                        f"Unrecognized OAuth token secret version format: {oauth_token_secret_version}"
                    )

                click.echo(f"✅ Retrieved OAuth token secret ID: {secret_id}")
                click.echo(f"✅ Retrieved app installation ID: {app_installation_id}")

                return secret_id, str(app_installation_id)
            elif status == "PENDING_USER_OAUTH" or status == "PENDING_INSTALL_APP":
                if attempt < max_retries - 1:  # Don't print waiting on last attempt
                    click.echo("⏳ Waiting for authorization...")
                    click.echo(
                        f"Console: https://console.cloud.google.com/cloud-build/repositories?project={project_id}"
                    )
                    # Extract and print the action URI for user authentication
                    try:
                        action_uri = (
                            json.loads(result.stdout)
                            .get("installationState", {})
                            .get("actionUri")
                        )
                        if action_uri:
                            click.secho(
                                "\n🔑 Authentication Required:", bold=True, fg="yellow"
                            )
                            click.echo(
                                "Please visit this page to authenticate Cloud Build with GitHub:"
                            )
                            click.echo(f"\n{action_uri}\n")
                            click.echo(
                                "(Copy and paste the link into your browser if clicking doesn't work)"
                            )
                            click.echo(
                                "After completing authentication, return here to continue the setup.\n"
                            )
                    except (json.JSONDecodeError, KeyError) as e:
                        logging.warning("Could not extract authentication link: %s", e)
                    time.sleep(10)
                continue
            else:
                raise Exception(f"Unexpected connection status: {status}")

        except Exception as e:
            raise click.ClickException(f"Failed to check connection status: {e}") from e

    raise TimeoutError("GitHub connection authorization timed out after 5 minutes")


@dataclass
class ProjectConfig:
    staging_project_id: str
    prod_project_id: str
    cicd_project_id: str
    agent: str
    deployment_target: str
    repository_name: str
    repository_owner: str
    region: str = DEFAULT_REGION
    dev_project_id: str | None = None
    project_name: str | None = None
    create_repository: bool | None = None
    host_connection_name: str | None = None
    github_pat: str | None = None
    github_app_installation_id: str | None = None
    git_provider: str = "github"


def require_apis_enabled(project_id: str, apis: list[str]) -> None:
    """Check required APIs and fail if not enabled.

    Args:
        project_id: GCP project ID where APIs should be checked
        apis: List of API service names to check
    """
    click.echo("\n🔍 Checking required APIs...")
    missing_apis = []
    for api in apis:
        try:
            # Check if API is enabled
            result = run_command(
                [
                    "gcloud",
                    "services",
                    "list",
                    f"--project={project_id}",
                    f"--filter=config.name:{api}",
                    "--format=json",
                ],
                capture_output=True,
            )

            services = json.loads(result.stdout)
            if not services:  # API not enabled
                missing_apis.append(api)
            else:
                click.echo(f"✅ {api} already enabled")
        except Exception as e:
            raise click.ClickException(f"Failed to check {api}: {e!s}") from e

    if missing_apis:
        missing = "\n".join(f"  • {api}" for api in missing_apis)
        commands = "\n".join(
            f"  gcloud services enable {api} --project={project_id}"
            for api in missing_apis
        )
        raise click.ClickException(
            "Required APIs are not enabled:\n"
            f"{missing}\n"
            f"Please enable them by running:\n{commands}"
        )


def run_command(
    cmd: list[str],
    *,
    check: bool = True,
    cwd: Path | None = None,
    capture_output: bool = False,
    input: str | None = None,
    env_vars: dict[str, str] | None = None,
    retry: RetryConfig | None = DEFAULT_RETRY,
) -> subprocess.CompletedProcess:
    """Run a command with optional backoff retries for CI/CD operations."""
    # Format command for display exactly like the old version
    cmd_str = shlex.join(cmd)
    click.echo(f"\n🔄 Running command: {cmd_str}")
    if cwd:
        click.echo(f"📂 In directory: {cwd}")

    # Prepare environment variables
    env = None
    if env_vars:
        env = os.environ.copy()
        env.update(env_vars)

    def _execute() -> subprocess.CompletedProcess[str]:
        return run_resolved(
            cmd,
            check=check,
            cwd=cwd,
            capture_output=capture_output,
            text=True,
            input=input,
            env=env,
            encoding="utf-8",
            errors="replace",
        )

    if retry is not None:
        retry_decorator = backoff.on_exception(
            backoff.expo,
            subprocess.CalledProcessError,
            factor=retry.factor,
            max_time=retry.max_time,
            max_tries=retry.max_tries,
            jitter=backoff.full_jitter,
            on_backoff=lambda details: click.echo(
                f"⚠️ Command failed, retrying in {details['wait']:.1f}s (attempt {details['tries']})"
            ),
        )
        result = retry_decorator(_execute)()
    else:
        result = _execute()

    # Display output if captured
    if capture_output and result.stdout:
        click.echo(f"📤 Output:\n{result.stdout.strip()}")
    if capture_output and result.stderr:
        click.echo(f"⚠️ Error output:\n{result.stderr}")

    return result


def run_terraform(
    *,
    tf_dir: Path | str,
    apply: bool,
    local_state: bool = False,
    lock: bool = True,
    var_file: str | None = None,
    extra_vars: dict[str, str] | None = None,
    env_vars: dict[str, str] | None = None,
    after_init: Callable[[], None] | None = None,
) -> None:
    """Run terraform init followed by plan or apply in a directory.

    ``after_init`` runs between ``init`` and ``plan``/``apply``, once the backend
    is configured, so it can read Terraform state (e.g. ``terraform state list``).
    """
    tf_dir = Path(tf_dir)
    terraform_path = "terraform"

    # -input=false on every step: a value Terraform wants but nobody passed is
    # reported as an error naming the variable, instead of blocking on a prompt.
    init_args: list[str] = [terraform_path, "init", "-input=false"]
    if local_state:
        init_args.append("-backend=false")
    _run_terraform_step(init_args, tf_dir=tf_dir)

    if after_init is not None:
        after_init()

    if apply:
        # -auto-approve is safe here: the user already reviewed changes via
        # the default plan step before explicitly opting in with --apply.
        action_args: list[str] = [
            terraform_path,
            "apply",
            "-auto-approve",
            "-input=false",
        ]
    else:
        action_args = [terraform_path, "plan", "-input=false"]
        if not lock:
            action_args.append("-lock=false")

    if var_file:
        action_args.extend(["--var-file", var_file])
    if extra_vars:
        for key, value in extra_vars.items():
            action_args.extend(["-var", f"{key}={value}"])

    _run_terraform_step(action_args, tf_dir=tf_dir, env_vars=env_vars)


def _run_terraform_step(
    args: list[str], *, tf_dir: Path, env_vars: dict[str, str] | None = None
) -> None:
    """Run one terraform step, reporting a failure without a traceback.

    Terraform has already printed its own errors by the time it exits non-zero,
    so the message only names the step and how to resume.
    """
    try:
        run_command(args, cwd=tf_dir, env_vars=env_vars)
    except subprocess.CalledProcessError as e:
        message = (
            f"`terraform {args[1]}` failed in {tf_dir} (exit code {e.returncode}).\n"
            "  Terraform's errors are printed above. Fix them and rerun the same "
            "command."
        )
        # Only apply writes state; after init or plan nothing was created.
        if args[1] == "apply":
            message += " Resources already created stay in the Terraform state."
        raise click.ClickException(message) from e


def validate_cloud_build_github_pat(token: str, installation_id: str) -> None:
    """Verify a GitHub token can create a Cloud Build connection.

    Rejects known unsupported token prefixes (``gho_`` OAuth tokens from
    ``gh auth token``, and ``github_pat_`` fine-grained PATs which Cloud Build
    does not support) and probes ``GET /user/installations/{id}/repositories``
    before any cloud write.
    """
    pat_guidance = (
        "Use a classic GitHub Personal Access Token (ghp_) with `repo` and "
        "`read:user` scopes (plus `read:org` for an organization installation), "
        "or re-run with --interactive (-i) to authorize Cloud Build via OAuth."
    )
    if token.startswith("gho_"):
        raise click.ClickException(
            "The token in --github-pat / $GH_TOKEN / $GITHUB_TOKEN is a GitHub "
            "OAuth token (gho_, such as from `gh auth token`), which Cloud Build "
            f"cannot use to access GitHub App installations. {pat_guidance}"
        )
    if token.startswith("github_pat_"):
        raise click.ClickException(
            "The token in --github-pat / $GH_TOKEN / $GITHUB_TOKEN is a "
            "fine-grained GitHub Personal Access Token (github_pat_), which "
            f"Cloud Build does not support for GitHub connections. {pat_guidance}"
        )

    import requests

    encoded_id = urllib.parse.quote(str(installation_id), safe="")
    url = f"https://api.github.com/user/installations/{encoded_id}/repositories"
    try:
        response = requests.get(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
            },
            params={"per_page": 1},
            timeout=15,
        )
    except requests.RequestException as e:
        logging.warning(
            "Could not preflight GitHub installation %s access: %s",
            installation_id,
            e,
        )
        return

    if response.status_code == 200:
        raw_scopes = response.headers.get("X-OAuth-Scopes")
        if isinstance(raw_scopes, str):
            scopes = {s.strip() for s in raw_scopes.split(",") if s.strip()}
            if "repo" not in scopes:
                raise click.ClickException(
                    "GitHub classic PAT is missing the required `repo` scope "
                    f"(token scopes: {raw_scopes or 'none'}). {pat_guidance}"
                )
        return

    api_message = ""
    try:
        body = response.json()
        if isinstance(body, dict) and isinstance(body.get("message"), str):
            api_message = body["message"]
    except ValueError:
        pass
    suffix = f" (GitHub API: {api_message})" if api_message else ""

    if response.status_code == 401:
        raise click.ClickException(
            f"GitHub rejected the token with HTTP 401{suffix}. {pat_guidance}"
        )
    if response.status_code == 403:
        raise click.ClickException(
            f"GitHub token does not have access to GitHub App installation "
            f"{installation_id} (HTTP 403){suffix}. {pat_guidance}"
        )
    if response.status_code == 404:
        raise click.ClickException(
            f"GitHub App installation {installation_id} was not found (HTTP 404)"
            f"{suffix}. Check --github-app-installation-id (the installation ID "
            f"is likely wrong or inaccessible to this token). {pat_guidance}"
        )
    logging.warning(
        "Unexpected HTTP %s when checking GitHub installation %s access%s",
        response.status_code,
        installation_id,
        suffix,
    )


def is_github_authenticated() -> bool:
    """Check if the user is authenticated with GitHub CLI.

    Returns:
        bool: True if authenticated, False otherwise
    """
    try:
        # Try to get the current user, which will fail if not authenticated
        result = run_command(
            ["gh", "auth", "status"], check=False, capture_output=True, retry=None
        )
        return result.returncode == 0
    except Exception:
        return False


def handle_github_authentication(interactive: bool = True) -> None:
    """Handle GitHub CLI authentication.

    Args:
        interactive: When True, prompts interactively. When False, raises UsageError.
    """
    if not interactive:
        raise click.UsageError(
            "GitHub authentication required. Run with --interactive (-i) to authenticate "
            "interactively, or set GITHUB_TOKEN env var."
        )

    click.secho("\n🔑 GitHub Authentication Required", bold=True, fg="yellow")
    click.echo("You need to authenticate with GitHub CLI to continue.")
    click.echo("Choose an authentication method:")
    click.echo("1. Login with browser")
    click.echo("2. Login with token")

    choice = click.prompt(
        "Select authentication method", type=click.Choice(["1", "2"]), default="1"
    )

    try:
        if choice == "1":
            # Browser-based authentication
            run_command(["gh", "auth", "login", "--web"])
        else:
            # Token-based authentication
            token = click.prompt(
                "Enter your GitHub Personal Access Token", hide_input=True
            )
            # Use a subprocess with pipe to avoid showing the token in process list
            process = popen_resolved(
                ["gh", "auth", "login", "--with-token"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
            )
            _stdout, stderr = process.communicate(input=token + "\n")

            if process.returncode != 0:
                raise click.ClickException(f"Authentication failed: {stderr.strip()}")

        click.secho("✅ Successfully authenticated with GitHub", fg="green")
    # Abort means the user cancelled a prompt; str(Abort()) is empty, so don't
    # turn it into "Authentication failed: ".
    except (click.ClickException, click.Abort):
        raise
    except Exception as e:
        raise click.ClickException(f"Authentication failed: {e}") from e


def _create_state_bucket(bucket_name: str, project_id: str, region: str) -> None:
    """Create a Terraform state GCS bucket in project_id and enable versioning."""
    click.echo(f"\n📦 Creating Terraform state bucket: {bucket_name}")
    run_command(
        [
            "gcloud",
            "storage",
            "buckets",
            "create",
            f"gs://{bucket_name}",
            f"--project={project_id}",
            f"--location={region}",
        ]
    )

    # Enable versioning on newly created bucket
    run_command(
        [
            "gcloud",
            "storage",
            "buckets",
            "update",
            f"gs://{bucket_name}",
            "--versioning",
        ]
    )


def ensure_bucket_exists(
    bucket_name: str,
    project_id: str,
    region: str,
    force_bucket: bool = False,
) -> None:
    """Ensure a GCS bucket exists and is owned by the expected project_id.

    Three possible states:
    1. It exists, and belongs to project_id -> no action needed, proceed.
    2. It exists, but belongs to a different project -> abort with Security Error (unless force_bucket=True).
    3. The bucket doesn't exist -> create it and enable versioning.
    """
    # Check if bucket exists globally
    describe_result = run_command(
        [
            "gcloud",
            "storage",
            "buckets",
            "describe",
            f"gs://{bucket_name}",
            "--raw",
            "--format=json",
        ],
        check=False,
        capture_output=True,
    )

    # State 3: Bucket doesn't exist anywhere -> create it
    if describe_result.returncode != 0:
        _create_state_bucket(bucket_name, project_id, region)
        return

    # Get the bucket's project number and target project number
    raw_data = json.loads(describe_result.stdout)
    bucket_project_number = str(raw_data["projectNumber"])
    target_project_number = get_gcp_project_number(project_id)

    # State 1: Bucket exists in project -> no action needed
    if target_project_number and bucket_project_number == target_project_number:
        click.echo(
            f"✅ Terraform state bucket 'gs://{bucket_name}' verified in project '{project_id}'"
        )
        return

    # State 2: Bucket exists, but belongs to a different project
    click.echo(
        f"⚠️ Terraform state bucket 'gs://{bucket_name}' exists in a different GCP project (project number '{bucket_project_number}')."
    )
    if not force_bucket:
        raise click.ClickException(
            f"Security Error: GCS bucket 'gs://{bucket_name}' exists in another GCP project, not in '{project_id}'. "
            "Using a foreign bucket for Terraform state poses a security risk (bucket squatting attack).\n"
            "To override and proceed anyway, re-run with --force-bucket."
        )
    click.echo("Proceeding anyway since --force-bucket flag was provided.")
