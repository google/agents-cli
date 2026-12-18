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

import logging
import re
import subprocess
import tempfile
import time
from pathlib import Path

import click
import yaml

from google.agents.cli._click import directory_option, preserve_cwd
from google.agents.cli._defaults import DEFAULT_REGION
from google.agents.cli._local_repos import remember_home_projects
from google.agents.cli._output import (
    INTERACTIVE_FIX,
    Console,
    configure_logging,
    programmatic_mode_error,
)
from google.agents.cli._project import (
    chdir_project_root,
    manifest_relpath_for_project,
    read_project_config,
    resolve_manifest_path,
)
from google.agents.cli._tools import (
    ToolNotFoundError,
    require_tool,
)
from google.agents.cli.infra._cicd_utils import (
    ProjectConfig,
    create_github_connection,
    describe_github_connection,
    ensure_bucket_exists,
    handle_github_authentication,
    is_github_authenticated,
    run_command,
    run_terraform,
    validate_cloud_build_github_pat,
)
from google.agents.cli.scaffold.utils.logging import display_welcome_banner

console = Console()


def display_intro_message() -> None:
    """Display introduction and warning messages about the setup-cicd command."""
    console.print("\n📋 About this command:", style="bold blue")
    console.print(
        "This command helps set up a basic CI/CD pipeline for development and testing purposes."
    )
    console.print("It will:")
    console.print("- Create a GitHub repository and connect it to your CI/CD runner")
    console.print("- Set up development environment infrastructure")
    console.print("- Configure basic CI/CD triggers for PR checks and deployments")
    console.print(
        "- Configure remote Terraform state in GCS (use --local-state to use local state instead)"
    )


def check_gh_cli_installed() -> bool:
    """Check if GitHub CLI is installed.

    Returns:
        bool: True if GitHub CLI is installed, False otherwise
    """
    try:
        require_tool("gh")
        return True
    except ToolNotFoundError:
        return False


def check_github_scopes(cicd_runner: str) -> None:
    """Check if GitHub CLI has required scopes for the CI/CD runner.

    Args:
        cicd_runner: Either 'github_actions' or 'google_cloud_build'

    Raises:
        click.ClickException: If required scopes are missing
    """
    try:
        # Get scopes from gh auth status
        result = run_command(["gh", "auth", "status"], capture_output=True, check=True)

        # Parse scopes from the output
        scopes = []
        for line in result.stdout.split("\n"):
            if "Token scopes:" in line:
                # Extract scopes from line like "- Token scopes: 'gist', 'read:org', 'repo', 'workflow'"
                scopes_part = line.split("Token scopes:")[1].strip()
                # Remove quotes and split by comma
                scopes = [
                    s.strip().strip("'\"") for s in scopes_part.split(",") if s.strip()
                ]
                break

        # Define required scopes based on CI/CD runner
        if cicd_runner == "github_actions":
            required_scopes = ["repo", "workflow"]
            missing_scopes = [scope for scope in required_scopes if scope not in scopes]

            if missing_scopes:
                raise click.ClickException(
                    "GitHub CLI authentication lacks required scopes: "
                    f"{', '.join(missing_scopes)}\n"
                    "To fix this: gh auth login --scopes repo,workflow"
                )

        elif cicd_runner == "google_cloud_build":
            required_scopes = ["repo"]
            missing_scopes = [scope for scope in required_scopes if scope not in scopes]

            if missing_scopes:
                raise click.ClickException(
                    "GitHub CLI authentication lacks required scopes: "
                    f"{', '.join(missing_scopes)}\n"
                    "To fix this: gh auth login --scopes repo"
                )

        console.print("✅ GitHub CLI scopes verified")

    except subprocess.CalledProcessError:
        logging.warning("Could not verify GitHub CLI scopes")


def prompt_gh_cli_installation() -> None:
    """Raise an error with instructions for installing GitHub CLI."""
    raise click.ClickException(
        "GitHub CLI not found.\n"
        "This command requires the GitHub CLI (gh) to be installed.\n"
        "Please install GitHub CLI from: https://cli.github.com/\n"
        "After installation, run this command again."
    )


def setup_git_repository(config: ProjectConfig) -> str:
    """Set up Git repository and remote.

    Args:
        config: Project configuration containing repository details

    Returns:
        str: Repository owner from the config
    """
    console.print("\n🔧 Setting up Git repository...")

    # Initialize git if not already initialized
    if not (Path.cwd() / ".git").exists():
        run_command(["git", "init", "-b", "main"])
        console.print("✅ Git repository initialized")

    # Add remote if it doesn't exist
    remote_url = (
        f"https://github.com/{config.repository_owner}/{config.repository_name}.git"
    )
    try:
        run_command(
            ["git", "remote", "get-url", "origin"],
            capture_output=True,
            check=True,
            retry=None,
        )
        console.print("✅ Git remote already configured")
    except subprocess.CalledProcessError:
        try:
            run_command(
                ["git", "remote", "add", "--", "origin", remote_url],
                capture_output=True,
                check=True,
            )
            console.print(f"✅ Added git remote: {remote_url}")
        except subprocess.CalledProcessError as e:
            raise click.ClickException(f"Failed to add git remote: {e}") from e

    console.print(
        "\n💡 Tip: Don't forget to commit and push your changes to the repository!"
    )
    return config.repository_owner


def get_project_name_from_config() -> str | None:
    """Get project name from agents-cli-manifest.yaml.

    Returns:
        Project name if found, None otherwise.
    """
    try:
        cfg = read_project_config(".")
        if cfg.project_name:
            return cfg.project_name
    except Exception:
        pass
    return None


def detect_region_from_terraform_vars() -> str | None:
    """Detect region from Terraform vars file.

    Returns:
        str | None: The detected region, or None if not found or is default
    """
    try:
        tf_vars_path = Path("deployment/terraform/cicd/vars/env.tfvars")
        if not tf_vars_path.exists():
            return None

        with open(tf_vars_path, encoding="utf-8") as f:
            content = f.read()

        # Look for region = "value" pattern
        region_match = re.search(r'region\s*=\s*"([^"]+)"', content)
        if region_match:
            detected_region = region_match.group(1)
            # Don't auto-detect if it's the default value
            if detected_region != DEFAULT_REGION:
                return detected_region

        return None
    except Exception:
        # If any error occurs, return None to use default
        return None


def prompt_for_repository_details(
    repository_name: str | None = None,
    repository_owner: str | None = None,
    create_repository: bool = False,
) -> tuple[str, str, bool]:
    """Interactive prompt for repository details."""
    # Get current GitHub username as default owner
    result = run_command(["gh", "api", "user", "--jq", ".login"], capture_output=True)
    default_owner = result.stdout.strip()

    # Get repository name if missing
    if not repository_name:
        # Get project name from config as default
        default_name = get_project_name_from_config() or f"genai-app-{int(time.time())}"

        prompt_text = (
            "Enter new repository name"
            if create_repository
            else "Enter existing repository name"
        )
        repository_name = click.prompt(prompt_text, default=default_name)

    # Get repository owner if missing
    if not repository_owner:
        prompt_text = (
            "Enter repository owner"
            if create_repository
            else "Enter existing repository owner"
        )
        repository_owner = click.prompt(prompt_text, default=default_owner)

    if repository_name is None or repository_owner is None:
        raise ValueError("Repository name and owner must be provided")
    return repository_name, repository_owner, create_repository


def _record_manifest_environments(
    *,
    project_dir: Path,
    staging_project: str,
    prod_project: str,
    region: str,
    dev_project: str | None = None,
) -> bool:
    """Record staging/prod (and optional dev) environments in agents-cli-manifest.yaml.

    Preserves any existing keys on each environment (such as ``tier``) and does
    nothing if the manifest is absent. Returns whether the manifest was written.
    """
    manifest_path = resolve_manifest_path(project_dir)
    if manifest_path is None:
        return False
    try:
        raw = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
        data = raw if isinstance(raw, dict) else {}
        create_params = data.get("create_params")
        if not isinstance(create_params, dict):
            create_params = {}
            data["create_params"] = create_params
        environments = create_params.get("environments")
        if not isinstance(environments, dict):
            environments = {}
            create_params["environments"] = environments

        targets: list[tuple[str, str]] = [
            ("staging", staging_project),
            ("prod", prod_project),
        ]
        if dev_project:
            targets.insert(0, ("dev", dev_project))
        for env_name, project_id in targets:
            existing = environments.get(env_name)
            entry = dict(existing) if isinstance(existing, dict) else {}
            entry["project"] = project_id
            entry["region"] = region
            environments[env_name] = entry

        manifest_path.write_text(
            yaml.safe_dump(data, default_flow_style=False, sort_keys=False),
            encoding="utf-8",
        )
        return True
    except Exception as e:
        logging.warning(
            "Could not update environments in %s: %s",
            manifest_path,
            getattr(e, "message", None) or str(e),
        )
        return False


def setup_terraform_backend(
    tf_dir: Path,
    project_id: str,
    region: str,
    repository_name: str,
    force_bucket: bool = False,
) -> None:
    """Setup terraform backend configuration with GCS bucket"""
    console.print("\n🔧 Setting up Terraform backend...")

    bucket_name = f"{project_id}-terraform-state"

    # Ensure bucket exists and is owned by project_id
    ensure_bucket_exists(
        bucket_name=bucket_name,
        project_id=project_id,
        region=region,
        force_bucket=force_bucket,
    )

    # Create backend.tf in both cicd and single-project directories
    tf_dirs = [
        tf_dir,  # CI/CD terraform directory
        tf_dir.parent / "single-project",  # Single-project terraform directory
    ]

    for dir_path in tf_dirs:
        if dir_path.exists():
            # Use different state prefixes for single-project and prod
            is_single_project = dir_path.name == "single-project"
            state_prefix = f"{repository_name}/{(is_single_project and 'dev') or 'prod'}"

            backend_file = dir_path / "backend.tf"
            backend_content = f'''terraform {{
  backend "gcs" {{
    bucket = "{bucket_name}"
    prefix = "{state_prefix}"
  }}
}}
'''
            with open(backend_file, "w", encoding="utf-8") as f:
                f.write(backend_content)

            console.print(
                f"✅ Terraform backend configured in {dir_path} to use bucket: {bucket_name} with prefix: {state_prefix}"
            )


def create_or_update_secret(secret_id: str, secret_value: str, project_id: str) -> None:
    """Create or update a secret in Google Cloud Secret Manager.

    Args:
        secret_id: The ID of the secret to create/update
        secret_value: The value to store in the secret
        project_id: The Google Cloud project ID

    Raises:
        subprocess.CalledProcessError: If secret creation/update fails
    """
    # Check if the secret exists first
    secret_exists = (
        run_command(
            ["gcloud", "secrets", "describe", secret_id, f"--project={project_id}"],
            capture_output=True,
            check=False,
            retry=None,
        ).returncode
        == 0
    )

    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as temp_file:
        temp_file.write(secret_value)
        temp_file.flush()

        if secret_exists:
            try:
                run_command(
                    [
                        "gcloud",
                        "secrets",
                        "versions",
                        "add",
                        secret_id,
                        "--data-file",
                        temp_file.name,
                        f"--project={project_id}",
                    ]
                )
                console.print("✅ Updated existing GitHub PAT secret")
            except subprocess.CalledProcessError as e:
                raise click.ClickException(
                    f"Failed to update GitHub PAT secret: {e!s}"
                ) from e
        else:
            try:
                run_command(
                    [
                        "gcloud",
                        "secrets",
                        "create",
                        secret_id,
                        "--data-file",
                        temp_file.name,
                        f"--project={project_id}",
                        "--replication-policy",
                        "automatic",
                    ]
                )
                console.print("✅ Created new GitHub PAT secret")
            except subprocess.CalledProcessError as e:
                raise click.ClickException(
                    f"Failed to create GitHub PAT secret: {e!s}"
                ) from e


@click.command()
@directory_option()
@click.option("--dev-project", help="Development project ID")
@click.option("--staging-project", help="Staging project ID")
@click.option("--prod-project", help="Production project ID")
@click.option(
    "--cicd-project", help="CICD project ID (defaults to prod project if not specified)"
)
@click.option(
    "--region", help="GCP region (auto-detects from Terraform vars if not specified)"
)
@click.option("--repository-name", help="Repository name (optional)")
@click.option(
    "--repository-owner",
    help="Repository owner (optional, defaults to current GitHub user)",
)
@click.option("--host-connection-name", help="Host connection name (optional)")
@click.option(
    "--github-pat",
    envvar=["GH_TOKEN", "GITHUB_TOKEN"],
    help="GitHub Personal Access Token for programmatic auth",
)
@click.option(
    "--github-app-installation-id",
    help="GitHub App Installation ID for programmatic auth",
)
@click.option(
    "--local-state",
    is_flag=True,
    default=False,
    help="Use local Terraform state instead of remote GCS backend (defaults to remote)",
)
@click.option("--debug", is_flag=True, help="Enable debug logging")
@click.option(
    "--interactive",
    "-i",
    is_flag=True,
    default=False,
    help="Enable interactive prompts for human use.",
)
@click.option(
    "--create",
    "create_repository",
    is_flag=True,
    default=False,
    help="Create a new GitHub repository (default: use existing).",
)
@click.option(
    "--cicd-runner",
    type=click.Choice(["google_cloud_build", "github_actions"]),
    help="CI/CD runner to use",
)
@click.option(
    "--apply",
    "apply_changes",
    is_flag=True,
    default=False,
    help="Apply changes. Without this flag, only a plan is shown.",
)
@click.option(
    "--force-bucket",
    "--force",
    "force_bucket",
    is_flag=True,
    default=False,
    help="Allow usage of a terraform config bucket that exists in a different GCP project. By default, this is disallowed to guard against bucket squatting attacks.",
)
def setup_cicd(
    *,
    directory: Path | None = None,
    dev_project: str | None,
    staging_project: str | None,
    prod_project: str | None,
    cicd_project: str | None,
    region: str | None,
    repository_name: str | None,
    repository_owner: str | None,
    host_connection_name: str | None,
    github_pat: str | None,
    github_app_installation_id: str | None,
    local_state: bool,
    debug: bool,
    interactive: bool,
    create_repository: bool,
    apply_changes: bool,
    force_bucket: bool = False,
    cicd_runner: str | None = None,
) -> None:
    """Set up CI/CD pipelines and Terraform infrastructure for your agent project.

    Provisions GitHub Actions or Cloud Build pipelines with staging and production
    environments. Requires staging, prod, and CI/CD project IDs as flags.
    Pass --interactive to be guided through missing values interactively.

    \b
    By default, runs terraform plan to preview changes without creating or
    modifying cloud resources or overwriting local env.tfvars.
    Use --apply to write env.tfvars, create secrets, the GCS state bucket,
    GitHub connections, and apply Terraform infrastructure.
    """
    with preserve_cwd():
        _run_setup_cicd(
            directory=directory,
            dev_project=dev_project,
            staging_project=staging_project,
            prod_project=prod_project,
            cicd_project=cicd_project,
            region=region,
            repository_name=repository_name,
            repository_owner=repository_owner,
            host_connection_name=host_connection_name,
            github_pat=github_pat,
            github_app_installation_id=github_app_installation_id,
            local_state=local_state,
            debug=debug,
            interactive=interactive,
            create_repository=create_repository,
            apply_changes=apply_changes,
            force_bucket=force_bucket,
            cicd_runner=cicd_runner,
        )


def _run_setup_cicd(
    *,
    directory: Path | None,
    dev_project: str | None,
    staging_project: str | None,
    prod_project: str | None,
    cicd_project: str | None,
    region: str | None,
    repository_name: str | None,
    repository_owner: str | None,
    host_connection_name: str | None,
    github_pat: str | None,
    github_app_installation_id: str | None,
    local_state: bool,
    debug: bool,
    interactive: bool,
    create_repository: bool,
    apply_changes: bool,
    force_bucket: bool = False,
    cicd_runner: str | None = None,
) -> None:
    display_welcome_banner(setup_cicd_mode=True, quiet=not interactive)

    chdir_project_root(directory) if directory is not None else chdir_project_root()

    # Prompt for staging and prod projects if not provided
    if staging_project is None:
        if interactive:
            staging_project = click.prompt(
                "Enter your staging project ID (where tests will be run)", type=str
            )
        else:
            raise programmatic_mode_error(
                "--staging-project is required",
                ("--staging-project <id>", "the project where tests run"),
                INTERACTIVE_FIX,
            )

    if prod_project is None:
        if interactive:
            prod_project = click.prompt("Enter your production project ID", type=str)
        else:
            raise programmatic_mode_error(
                "--prod-project is required",
                ("--prod-project <id>", "the production project"),
                INTERACTIVE_FIX,
            )

    # If cicd_project is not provided, default to prod_project
    if cicd_project is None:
        cicd_project = prod_project
        console.print(f"Using production project '{prod_project}' for CI/CD resources")

    # Auto-detect region if not provided
    if region is None:
        detected_region = detect_region_from_terraform_vars()
        if detected_region:
            region = detected_region
            console.print(f"Auto-detected region from Terraform vars: {region}")
        else:
            region = DEFAULT_REGION
            console.print(f"Using default region: {region}")
    else:
        console.print(f"Using provided region: {region}")

    # Define tf_dir unconditionally (used later)
    tf_dir = Path("deployment/terraform/cicd")

    # Check if Terraform structure exists (prototype projects may lack it)
    if not (tf_dir / "variables.tf").exists():
        raise click.ClickException(
            "Terraform configuration not found in deployment/terraform/cicd/\n"
            "This project appears to have been created without full deployment "
            "configuration (e.g., in prototype mode).\n"
            "To add deployment and CI/CD configuration, run:\n"
            "  agents-cli scaffold enhance"
        )

    # Auto-detect CI/CD runner based on Terraform files (moved earlier)
    if cicd_runner is None:
        is_github_actions = (tf_dir / "wif.tf").exists() and (
            tf_dir / "github.tf"
        ).exists()
        cicd_runner = "github_actions" if is_github_actions else "google_cloud_build"

    display_intro_message()

    if interactive:
        if apply_changes:
            confirm_msg = "\nDo you want to continue with the setup?"
        else:
            confirm_msg = (
                "\nThis will run terraform plan "
                "(no cloud resources or config files will be modified).\n"
                "Do you want to continue with the preview?"
            )
        if not click.confirm(confirm_msg, default=True):
            console.print("\n🛑 Setup cancelled by user", style="bold yellow")
            return

    if debug:
        configure_logging(logging.DEBUG)
        console.print("> Debug mode enabled")
        logging.debug("Detected CI/CD runner: %s", cicd_runner)

    # Ensure GitHub CLI is available and authenticated
    if not check_gh_cli_installed():
        prompt_gh_cli_installation()
    if not is_github_authenticated():
        logging.warning("Not authenticated with GitHub CLI")
        handle_github_authentication(interactive=interactive)
    else:
        console.print("✅ GitHub CLI authentication verified")

    # Check if GitHub CLI has required scopes for the CI/CD runner
    console.print("\n🔍 Checking GitHub CLI scopes...")
    check_github_scopes(cicd_runner)

    # Gather repository details
    if interactive:
        # Use prompt_for_repository_details to fill in any missing information
        repository_name, repository_owner, create_repository = (
            prompt_for_repository_details(
                repository_name,
                repository_owner,
                create_repository,
            )
        )
    else:
        # Non-interactive: require --repository-name, auto-detect owner if missing
        if not repository_name:
            raise programmatic_mode_error(
                "--repository-name is required",
                ("--repository-name <name>", "the GitHub repository to connect"),
                INTERACTIVE_FIX,
            )
        if not repository_owner:
            repository_owner = run_command(
                ["gh", "api", "user", "--jq", ".login"], capture_output=True
            ).stdout.strip()

    assert repository_name is not None, "Repository name must be provided"
    assert repository_owner is not None, "Repository owner must be provided"

    # Verify repository state matches the user's intent
    repo_exists = (
        run_command(
            ["gh", "repo", "view", f"{repository_owner}/{repository_name}"],
            capture_output=True,
            check=False,
            retry=None,
        ).returncode
        == 0
    )
    if create_repository and repo_exists:
        raise click.UsageError(
            f"Repository {repository_owner}/{repository_name} already exists on GitHub. "
            "Omit --create to use the existing repository, or pick a different name."
        )
    if not create_repository and not repo_exists:
        raise click.UsageError(
            f"Repository {repository_owner}/{repository_name} does not exist on GitHub. "
            "Use --create to create it, or verify the name and owner are correct."
        )

    # Set default host connection name if not provided
    if not host_connection_name:
        host_connection_name = f"git-{repository_name}"

    # For Cloud Build, determine mode and handle connection creation
    oauth_token_secret_id = None
    # Track original repository state for Terraform (before we create it)
    terraform_create_repository = create_repository

    if cicd_runner == "google_cloud_build":
        if interactive:
            if not apply_changes:
                # Match interactive --apply, which creates the connection via
                # gcloud rather than through Terraform's github_connection resource.
                create_cb_connection = True
                existing_conn = describe_github_connection(
                    project_id=cicd_project,
                    region=region,
                    connection_name=host_connection_name,
                )
                if existing_conn is not None:
                    oauth_token_secret_id, github_app_installation_id = existing_conn
                    console.print(
                        f"✅ Found existing Cloud Build GitHub connection "
                        f"'{host_connection_name}' (secret: {oauth_token_secret_id})"
                    )
                else:
                    console.print(
                        f"\n📝 [plan] Would create or verify Cloud Build GitHub connection "
                        f"'{host_connection_name}' in project '{cicd_project}' "
                        f"(region '{region}') (skipped in plan mode; will run with --apply)"
                    )
                    oauth_token_secret_id = "github-pat"
            else:
                console.print(
                    "\n🔗 Interactive mode: Creating GitHub connection using gcloud CLI..."
                )

                # Create connection using gcloud CLI (interactive approach)
                try:
                    oauth_token_secret_id, github_app_installation_id = (
                        create_github_connection(
                            project_id=cicd_project,
                            region=region,
                            connection_name=host_connection_name,
                        )
                    )
                    create_cb_connection = (
                        True  # Connection created by gcloud, Terraform will reference it
                    )
                    console.print("✅ GitHub connection created successfully")
                except click.ClickException:
                    raise
                except Exception as e:
                    raise click.ClickException(
                        f"Failed to create GitHub connection: {e}"
                    ) from e

        else:
            # Programmatic mode: require both --github-pat or $GH_TOKEN/$GITHUB_TOKEN and --github-app-installation-id
            if not github_pat or not github_app_installation_id:
                raise programmatic_mode_error(
                    "--github-pat and --github-app-installation-id are required for Cloud Build",
                    (
                        "--github-pat <token>",
                        "with --github-app-installation-id <id>; "
                        "$GH_TOKEN or $GITHUB_TOKEN can stand in for --github-pat",
                    ),
                    ("-i, --interactive", "connect GitHub through the OAuth flow"),
                )

            validate_cloud_build_github_pat(github_pat, github_app_installation_id)

            oauth_token_secret_id = "github-pat"
            create_cb_connection = (
                False  # Terraform creates connection, referencing secret
            )

            if apply_changes:
                console.print(
                    "\n🔐 Programmatic mode: Creating GitHub PAT secret using gcloud CLI..."
                )
                console.print("📝 Creating GitHub PAT secret using gcloud CLI...")
                create_or_update_secret(oauth_token_secret_id, github_pat, cicd_project)
                console.print("✅ GitHub PAT secret created using gcloud CLI")
            else:
                console.print(
                    f"\n📝 [plan] Would create or update Secret Manager secret "
                    f"'{oauth_token_secret_id}' in project '{cicd_project}' "
                    "(skipped in plan mode; will run with --apply)"
                )

    # For GitHub Actions, no connection management needed
    if cicd_runner == "github_actions":
        create_cb_connection = False

    console.print("\n📦 Starting CI/CD Infrastructure Setup", style="bold blue")
    console.print("=====================================")

    # Setup Terraform backend if not using local state (writes only on --apply)
    cicd_local_state = local_state
    if not local_state:
        if apply_changes:
            console.print("\n🔧 Setting up remote Terraform backend...")
            setup_terraform_backend(
                tf_dir=tf_dir,
                project_id=cicd_project,
                region=region,
                repository_name=repository_name,
                force_bucket=force_bucket,
            )
            console.print("✅ Remote Terraform backend configured")
        else:
            bucket_name = f"{cicd_project}-terraform-state"
            if (tf_dir / "backend.tf").exists():
                console.print(
                    f"\n📝 [plan] Using existing backend.tf (skipping bucket setup for "
                    f"'gs://{bucket_name}' in plan mode)"
                )
            else:
                # Plan without a remote backend when backend.tf does not exist yet
                # so plan mode makes no cloud writes.
                cicd_local_state = True
                console.print(
                    f"\n📝 [plan] Would ensure GCS state bucket 'gs://{bucket_name}' "
                    f"in project '{cicd_project}' (region '{region}') and write "
                    "backend.tf (skipped in plan mode; planning with local state "
                    "until --apply)"
                )
    else:
        console.print("\n📝 Using local Terraform state (remote backend disabled)")

    # Prepare Terraform variables
    env_vars_path = tf_dir / "vars" / "env.tfvars"
    terraform_vars = {
        "staging_project_id": staging_project,
        "prod_project_id": prod_project,
        "cicd_runner_project_id": cicd_project,
        "region": region,
        "repository_name": repository_name,
        "repository_owner": repository_owner
        or run_command(
            ["gh", "api", "user", "--jq", ".login"], capture_output=True
        ).stdout.strip(),
    }

    # Add CI/CD runner specific variables
    if cicd_runner == "google_cloud_build":
        terraform_vars.update(
            {
                "host_connection_name": host_connection_name,
                "create_cb_connection": str(create_cb_connection).lower(),
                "create_repository": str(
                    terraform_create_repository
                ).lower(),  # Use original state
                "github_app_installation_id": github_app_installation_id,
                "github_pat_secret_id": oauth_token_secret_id,
            }
        )
    else:  # github_actions
        terraform_vars["create_repository"] = str(
            terraform_create_repository
        ).lower()  # Use original state

    # Write env.tfvars only on --apply; in plan mode pass values via -var flags
    # so vars/env.tfvars is never overwritten with preview/placeholder values.
    if apply_changes:
        with open(env_vars_path, "w", encoding="utf-8") as f:
            for var_name, var_value in terraform_vars.items():
                if var_value in ("true", "false"):  # Boolean values
                    f.write(f"{var_name} = {var_value}\n")
                elif var_value is not None:  # String values
                    f.write(f'{var_name} = "{var_value}"\n')

        console.print("✅ Updated env.tfvars with variables")

        # Update single-project environment vars if dev project provided
        if dev_project:
            sp_tf_vars_path = tf_dir.parent / "single-project" / "vars" / "env.tfvars"
            if sp_tf_vars_path.exists():
                with open(sp_tf_vars_path, "w", encoding="utf-8") as f:
                    f.write(f'project_id = "{dev_project}"\n')
                console.print("✅ Updated single-project env.tfvars")

    action_label = "Applying" if apply_changes else "Planning"

    # Run single-project Terraform if dev project is provided
    if dev_project:
        sp_tf_dir = tf_dir.parent / "single-project"
        if sp_tf_dir.exists():
            console.print(f"\n🏗️ {action_label} single-project Terraform configuration...")
            sp_has_backend = (sp_tf_dir / "backend.tf").exists()
            sp_local_state = local_state or (not apply_changes and not sp_has_backend)
            sp_var_file = (
                "vars/env.tfvars"
                if apply_changes or (sp_tf_dir / "vars" / "env.tfvars").exists()
                else None
            )
            run_terraform(
                tf_dir=sp_tf_dir,
                apply=apply_changes,
                local_state=sp_local_state,
                lock=apply_changes or sp_local_state,
                var_file=sp_var_file,
                extra_vars=None if apply_changes else {"project_id": dev_project},
            )

            if apply_changes:
                console.print("✅ Single-project environment deployed")
        else:
            console.print("ℹ️ No single-project Terraform directory found")

    # Run CI/CD Terraform
    console.print(f"\n🚀 {action_label} CI/CD Terraform configuration...")

    # Prepare environment variables for Terraform
    terraform_env_vars = {}
    if cicd_runner == "google_cloud_build" and not interactive and github_pat:
        terraform_env_vars["GITHUB_TOKEN"] = (
            github_pat  # For GitHub provider authentication
        )

    cicd_var_file = "vars/env.tfvars" if apply_changes or env_vars_path.exists() else None
    cicd_extra_vars = (
        None
        if apply_changes
        else {k: v for k, v in terraform_vars.items() if v is not None}
    )

    run_terraform(
        tf_dir=tf_dir,
        apply=apply_changes,
        local_state=cicd_local_state,
        lock=apply_changes or cicd_local_state,
        var_file=cicd_var_file,
        extra_vars=cicd_extra_vars,
        env_vars=terraform_env_vars or None,
    )

    if not apply_changes:
        console.print(
            "\nTo apply these changes, re-run the same command with [bold]--apply[/bold]."
        )
        return

    console.print("✅ Prod/Staging infrastructure deployed")

    if _record_manifest_environments(
        project_dir=Path.cwd(),
        staging_project=staging_project,
        prod_project=prod_project,
        region=region,
        dev_project=dev_project,
    ):
        console.print(
            f"✅ Recorded environments in {manifest_relpath_for_project(Path.cwd())}"
        )

    added_home = remember_home_projects(
        [p for p in (prod_project, staging_project, dev_project) if p]
    )
    if added_home:
        console.print(f"✅ Connected {', '.join(added_home)} in local hub.yaml for ACC")

    config = ProjectConfig(
        staging_project_id=staging_project,
        prod_project_id=prod_project,
        cicd_project_id=cicd_project,
        agent="",  # Not used in git setup
        deployment_target="",  # Not used in git setup
        region=region,
        repository_name=repository_name,
        repository_owner=repository_owner,
    )

    setup_git_repository(config)

    console.print("\n✅ CI/CD infrastructure setup complete!")

    # Print useful information
    repo_url = f"https://github.com/{repository_owner}/{repository_name}"

    console.print("\n📋 Summary:")
    console.print(f"• Repository: {repo_url}")
    console.print(f"• CI/CD Runner: {cicd_runner.replace('_', ' ').title()}")

    if cicd_runner == "google_cloud_build":
        console.print(
            f"• Cloud Build: https://console.cloud.google.com/cloud-build/builds?project={cicd_project}"
        )
    else:
        console.print(f"• GitHub Actions: {repo_url}/actions")

    if not local_state:
        console.print(f"• Terraform State: gs://{cicd_project}-terraform-state")
    else:
        console.print("• Terraform State: Local")

    console.print("\n💡 Next steps:")
    console.print("1. Commit and push your code to the repository")
    console.print("2. Your CI/CD pipeline will automatically trigger on pushes")
