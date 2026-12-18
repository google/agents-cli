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

"""agents-cli hub remove."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

import click

from google.agents.cli._click import directory_option, is_set_on_command_line
from google.agents.cli._local_repos import scan_local_workspace
from google.agents.cli._trust import require_confirmation
from google.agents.cli.extension._paths import user_config_root
from google.agents.cli.hub import marker, records
from google.agents.cli.hub.fleet import fleet_resource_key
from google.agents.cli.hub.local_store import open_local_store
from google.agents.cli.hub.membership import leave_acc


def _confirm_prompt(kw: dict[str, Any]) -> str:
    if kw.get("local"):
        return "Delete this agent's local catalog record?"
    return "Take this agent out of ACC: remove its registry marker, its record and its eval summary?"


@click.command("remove")
@click.argument("agent")
@directory_option(
    help="Workspace directory for catalog project discovery (defaults to current directory)."
)
@click.option(
    "--environment",
    "env_name",
    default=None,
    help="Catalog environment, e.g. dev, staging, prod (defaults to dev with --local).",
)
@click.option(
    "--local",
    "local",
    is_flag=True,
    default=False,
    help="Delete the local record under ~/.config/agents-cli/registry/ instead of "
    "a remote catalog record. Not with --catalog-project.",
)
@click.option(
    "--catalog-project",
    "project",
    default=None,
    envvar=records.HOME_PROJECT_VAR,
    show_default="the one catalog that has the record",
    help="Catalog project: the home project whose gs://<P>-agents-cli holds the records.",
)
@click.option(
    "--resource",
    default=None,
    help="Resource name of one deployment when the agent has more than one in this env.",
)
@click.option(
    "--deployment-id",
    default=None,
    help="Deployment id of one deployment when the agent has more than one in this env.",
)
@require_confirmation(_confirm_prompt)
def cmd_remove(
    agent: str,
    *,
    directory: Path | None = None,
    env_name: str | None,
    local: bool,
    project: str | None,
    resource: str | None,
    deployment_id: str | None,
    auto_approve: bool,
) -> None:
    """Delete a stale or mistaken catalog record and its eval summary.

    Takes the ACC marker out of the agent's Agent Registry entry (the entry
    and the deployment stay), then deletes its record under registry/ and any
    old record under agents/. Needs write access to the catalog bucket and to
    the registry entry. Without --catalog-project, looks in the projects hub.yaml and
    your repos name and fails if the record is in none or in more than one.

    With --local, deletes the local record under
    ~/.config/agents-cli/registry/<agent>~<env>[~<deployment_id>].json with no network calls
    (--environment defaults to dev).

    \b
    Examples:
      agents-cli hub remove support-bot --environment staging
      agents-cli hub remove support-bot --environment prod --catalog-project acme-prod
      agents-cli hub remove --local bench-bot
      agents-cli hub remove --local bench-bot --environment prod
    """
    records.check_name(agent, "agent")
    if deployment_id is not None:
        records.check_deployment_id(deployment_id)
    if local:
        if is_set_on_command_line("project"):
            raise click.UsageError("--local and --catalog-project do not go together.")
        env = env_name or os.environ.get(records.ENV_VAR) or records.DEFAULT_ENV
        records.check_name(env, "env")
        store = open_local_store()
        dep_id = _resolve_local_deployment_id(
            store, agent, env, resource=resource, deployment_id=deployment_id
        )
        if not store.delete(agent, env, deployment_id=dep_id):
            others = [r.env for r in store.list() if r.agent == agent]
            hint = f" Found local env(s): {', '.join(others)}." if others else ""
            raise click.ClickException(
                f"No local record for agent {agent} in env {env} "
                f"(looked in {store.root}).{hint}"
            )
        click.echo(f"Removed local record for {agent} ({env}).")
        return

    if not env_name:
        raise click.UsageError("Missing option '--environment'.")
    records.check_name(env_name, "env")
    store = records.open_store()
    home = project or _find_home(
        store, agent, env_name, cwd=directory if directory is not None else Path.cwd()
    )
    dep_id = _resolve_remote_deployment_id(
        store, home, agent, env_name, resource=resource, deployment_id=deployment_id
    )
    left = leave_acc(store, home, agent, env_name, deployment_id=dep_id)
    # Only touch legacy `agents/` objects when removing the sole/legacy slot.
    if dep_id is None:
        store.delete_record(home, agent, env_name, missing_ok=left)
    click.echo(f"Removed {agent} ({env_name}) from the catalog of {home}.")


def _resolve_local_deployment_id(
    store: Any,
    agent: str,
    env: str,
    *,
    resource: str | None,
    deployment_id: str | None,
) -> str | None:
    if deployment_id is not None:
        return deployment_id
    recs = store.list_for(agent, env)
    if resource:
        for rec in recs:
            dep = rec.raw.get("deployment_id")
            if rec.resource == resource or fleet_resource_key(
                rec.resource, str(rec.raw.get("project") or "")
            ) == fleet_resource_key(resource, ""):
                return str(dep) if isinstance(dep, str) and dep else None
        return marker.deployment_id_for_resource(
            recs[0].target if recs else "other", resource
        )
    if len(recs) > 1:
        choices = "; ".join(
            f"--deployment-id {r.raw.get('deployment_id') or 'legacy'} ({r.resource})"
            for r in recs
        )
        raise click.ClickException(
            f"Agent {agent} has {len(recs)} local records in env {env}: {choices}."
        )
    if len(recs) == 1:
        dep = recs[0].raw.get("deployment_id")
        return str(dep) if isinstance(dep, str) and dep else None
    return None


def _resolve_remote_deployment_id(
    store: records.CatalogStore,
    home: str,
    agent: str,
    env: str,
    *,
    resource: str | None,
    deployment_id: str | None,
) -> str | None:
    if deployment_id is not None:
        return deployment_id
    matches = store.list_registry_records_for(home, agent, env)
    if resource:
        for name, meta in matches.items():
            rec_res = str(meta.get("resource") or "")
            proj_hint = str(meta.get("project") or home)
            if rec_res == resource or fleet_resource_key(
                rec_res, proj_hint
            ) == fleet_resource_key(resource, home):
                parsed = marker.parse_entry_name(name)
                return parsed[2] if parsed else None
        raise click.ClickException(
            f"No record for agent {agent} in env {env} matches resource {resource}."
        )
    if len(matches) > 1:
        choices = "; ".join(
            f"{'--deployment-id ' + parsed[2] if (parsed := marker.parse_entry_name(name)) and parsed[2] else 'legacy'} "
            f"({meta.get('resource') or name})"
            for name, meta in matches.items()
        )
        raise click.ClickException(
            f"Agent {agent} has {len(matches)} records in env {env} of {home}: "
            f"{choices}. Pass --resource or --deployment-id."
        )
    if len(matches) == 1:
        only_name = next(iter(matches))
        parsed = marker.parse_entry_name(only_name)
        return parsed[2] if parsed else None
    return None


def _find_home(
    store: records.CatalogStore,
    agent: str,
    env: str,
    *,
    cwd: Path | None = None,
) -> str:
    candidates = scan_local_workspace(
        cwd if cwd is not None else Path.cwd(), user_config_root()
    ).projects
    found: list[str] = []
    for home in dict.fromkeys(candidates):
        try:
            if store.has_record(home, agent, env):
                found.append(home)
        except click.ClickException as e:
            logging.warning("Could not look in the catalog of %s: %s", home, e.message)
    if len(found) == 1:
        return found[0]
    looked = ", ".join(candidates) or "no project"
    if not found:
        raise click.ClickException(
            f"No record for agent {agent} in env {env} (looked in {looked}). "
            "Pass --catalog-project to name the catalog."
        )
    raise click.ClickException(
        f"Agent {agent} in env {env} has a record in {', '.join(found)}. "
        "Pass --catalog-project to choose one."
    )
