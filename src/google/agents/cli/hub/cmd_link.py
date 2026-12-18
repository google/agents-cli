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

"""agents-cli hub link."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import click
import yaml

from google.agents.cli import __version__
from google.agents.cli._click import directory_option
from google.agents.cli._local_repos import (
    add_agent_path,
    has_project_extensions,
    is_listed,
)
from google.agents.cli._project import (
    MANIFEST_RELPATH,
    ProjectConfig,
    find_project_root,
    manifest_relpath_for_project,
    read_project_config,
)
from google.agents.cli._trust import require_confirmation
from google.agents.cli.extension._paths import user_config_root
from google.agents.cli.hub import records
from google.agents.cli.hub.extension_review import echo_extension_review, safe_text
from google.agents.cli.hub.membership import put
from google.agents.cli.hub.record_check import is_extension_target
from google.agents.cli.hub.tiers import declared_tier, env_order


@click.command("link")
@click.argument("resource")
@click.argument("repo", required=False, default=None)
@directory_option(help="Project directory (defaults to current directory).")
@click.option(
    "--agent",
    default=None,
    show_default="the name in the repo's manifest",
    help="Name the agent shows under.",
)
@click.option(
    "--environment",
    "env_name",
    default=None,
    envvar=records.ENV_VAR,
    show_default="the manifest's environment for the project, else dev",
    help="Catalog environment, e.g. dev, staging, prod.",
)
@click.option(
    "--catalog-project",
    "project",
    default=None,
    envvar=records.HOME_PROJECT_VAR,
    show_default="the manifest's create_params.home_project, else the resource's project",
    help="Catalog project: the home project whose gs://<P>-agents-cli holds the records.",
)
@click.option(
    "--target",
    default=None,
    callback=lambda _ctx, _param, value: _check_target(value),
    help=f"What the resource is: {', '.join(records.USER_TARGETS)}. Needed only for a bare name.",
)
@click.option(
    "--region",
    default=None,
    help="Location of a bare name. Also the catalog bucket's location if it is created.",
)
@require_confirmation("Write a catalog record linking this agent to its repo?")
def cmd_link(
    resource: str,
    repo: str | None,
    *,
    directory: Path | None = None,
    agent: str | None,
    env_name: str | None,
    project: str | None,
    target: str | None,
    region: str | None,
    auto_approve: bool,
) -> None:
    """Pair a running agent with its repo and write its catalog record.

    Puts the ACC marker in the agent's Agent Registry entry, keeping its
    description (Cloud Run services and URLs are registered first), then writes
    gs://<project>-agents-cli/registry/<agent>~<env>.json.

    RESOURCE is a Cloud Run or Agent Runtime resource name, or a URL. REPO is a
    local checkout, which also goes into hub.yaml so agents list shows it (it asks
    first if the repo carries extensions, after showing what they would run), or a
    git URL, which only names the repo in the record.

    \b
    Examples:
      agents-cli hub link projects/acme/locations/us-central1/services/bot ./bot --environment prod
      agents-cli hub link https://bot.example.com github.com/acme/bot --agent bot --environment prod --catalog-project acme
    """
    if repo is None:
        if directory is None:
            raise click.UsageError(
                "Missing argument 'REPO' (or pass -C/--directory PATH)."
            )
        repo = str(directory)
    target_cwd = directory if directory is not None else Path.cwd()
    root, config = _local_checkout(repo, directory=directory)
    name = agent or (config.project_name if config else None)
    if not name:
        raise click.ClickException(
            "Pass --agent: a git URL carries no agent name and the repo has no manifest name."
        )
    if root is not None:
        _confirm_listing(root, auto_approve, cwd=target_cwd)
    resource_project, resource_region = records.resource_project_and_region(resource)
    kind, full_resource = records.classify_resource(
        resource, target=target, project=project or resource_project, region=region
    )
    destination = records.resolve_outside_target(
        env_flag=env_name,
        home_flag=project,
        resource_project=resource_project,
        config=config,
        environ=os.environ,
    )
    if root is not None and config is not None:
        repo_name, ref = records.git_repo_and_ref(root)
        env_fields = (
            {
                "tier": declared_tier(config.environments[destination.env]),
                "order": env_order(destination.env, config.environments),
            }
            if destination.env in config.environments
            else {}
        )
        details = {
            **env_fields,
            "ref": ref,
            "framework": config.framework,
            "framework_version": records.framework_version(root, config.framework),
            "manifest_path": manifest_relpath_for_project(root),
            "language": config.language,
        }
    else:
        repo_name, details = records.normalize_repo(repo), {}
        if not repo_name:
            raise click.ClickException(
                f"Cannot read a repo host and path from '{repo}'. Pass a local "
                "checkout or a URL such as https://github.com/acme/bot."
            )
    owned_fields = {
        "repo": repo_name,
        "agents_cli_version": __version__,
        **details,
    }
    result = put(
        records.open_store(),
        destination.home,
        name,
        destination.env,
        owned_fields,
        resource=full_resource,
        target=kind,
        written_by="link",
        location=region or resource_region or records.DEFAULT_BUCKET_LOCATION,
        retry=f"agents-cli hub link {full_resource} {repo} --agent {name} "
        f"--environment {destination.env}",
    )
    click.echo(f"Wrote {result.url}")
    if root is not None and add_agent_path(user_config_root(), root):
        click.echo(f"Added {safe_text(root)} to hub.yaml.")


def _confirm_listing(root: Path, auto_approve: bool, *, cwd: Path | None = None) -> None:
    """Show what the repo's own extensions would run and ask once before listing it.

    Listing is the moment the person trusts the repo, as running agents-cli in its
    folder is: nothing to ask when the repo has no extensions, is already listed,
    or is the folder the person is in.
    """
    if (
        not has_project_extensions(root)
        or is_listed(user_config_root(), root)
        or find_project_root(cwd if cwd is not None else Path.cwd()) == root
    ):
        return
    echo_extension_review(root)
    if auto_approve:
        return
    if not _is_interactive():
        raise click.ClickException(
            "Cannot ask without a terminal. Review the extensions above, then pass "
            "--yes to add the repo."
        )
    if not click.confirm(
        "Add this repo and let ACC run the extensions above?", default=False
    ):
        raise click.ClickException("Nothing was written: the repo was not added.")


def _is_interactive() -> bool:
    return sys.stdin.isatty()


def _local_checkout(
    repo: str, *, directory: Path | None = None
) -> tuple[Path | None, ProjectConfig | None]:
    """The repo's root and manifest config, or (None, None) for a git URL."""
    if "://" in repo or repo.startswith("git@"):
        return None, None
    path = Path(repo).expanduser()
    if directory is not None and not path.is_absolute():
        dir_candidate = directory / path
        if dir_candidate.is_dir():
            path = dir_candidate
    if not path.is_dir():
        raise click.ClickException(
            f"{safe_text(repo)} is not a folder. Pass a local checkout or a git URL."
        )
    root = find_project_root(path)
    if root is None:
        raise click.ClickException(
            f"{safe_text(path)} has no {MANIFEST_RELPATH} (or agents-cli-manifest.yaml). "
            "Run `agents-cli scaffold enhance` in it first."
        )
    try:
        return root.resolve(), read_project_config(str(root))
    except (OSError, yaml.YAMLError) as e:
        raise click.ClickException(
            f"Cannot read the manifest in {safe_text(root)}: {safe_text(e)}"
        ) from e


def _check_target(target: str | None) -> str | None:
    if target is None or target in records.USER_TARGETS:
        return target
    if is_extension_target(target):
        # An extension's fleet is no repo's deployment: its record names the fleet.
        raise click.UsageError(
            f"hub link pairs a repo with a {', '.join(records.USER_TARGETS)} resource. "
            f"For an extension's fleet, run agents-cli hub add RESOURCE --target {target} "
            "--fleet PROJECT/ZONE/CLUSTER/NAMESPACE."
        )
    raise click.BadParameter(
        f"'{target}' is not one of {', '.join(records.USER_TARGETS)}.",
        param_hint="'--target'",
    )
