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

"""agents-cli hub agents list."""

from __future__ import annotations

import datetime
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import click

from google.agents.cli._click import directory_option
from google.agents.cli._experiments import resolve_experiment
from google.agents.cli._gcp_client import GcpClient
from google.agents.cli._output import emit
from google.agents.cli.extension._paths import user_cache_root, user_config_root
from google.agents.cli.extension._spec import ExtensionSpec
from google.agents.cli.hub import timing
from google.agents.cli.hub._tab_target import load_specs
from google.agents.cli.hub.agents_stream import AgentsStream
from google.agents.cli.hub.catalog import read_agents
from google.agents.cli.hub.lifecycle import (
    attach_lifecycle,
    managed_agents,
    read_lifecycle_policy,
)
from google.agents.cli.hub.live_cache import LiveListingCache
from google.agents.cli.hub.remote import (
    PROCESS_PROJECT_IDS,
    ProjectIdCache,
    RemoteReader,
    read_with_known_ids,
)


@click.command("list")
@directory_option(
    help="Workspace directory to scan for local agents (defaults to current directory)."
)
@click.option(
    "--project",
    default=None,
    help="Also read this project's Agent Registry (and with --unlisted or --all its "
    "Cloud Run services). Defaults to projects in hub.yaml; ignores GOOGLE_CLOUD_PROJECT "
    "so CLI scope matches the hub.",
)
@click.option(
    "--all",
    "include_all",
    is_flag=True,
    default=False,
    help="Also show registry entries that are not in ACC, and the Cloud Run "
    "services of your home projects and --project, as unlisted rows "
    "(other_service when one does not look like an agent).",
)
@click.option(
    "--unlisted",
    "include_unlisted",
    is_flag=True,
    default=False,
    help="Also show registry entries that are not in ACC, and the Cloud Run services "
    "of your home projects and --project that look like agents, as unlisted rows "
    "(--all adds the other services). GET /api/v1/agents passes it.",
)
@click.option(
    "--refresh",
    is_flag=True,
    default=False,
    help="List the project again instead of reusing the last minute's listing.",
)
@click.option(
    "--extensions/--no-extensions",
    "extension_rows",
    default=True,
    show_default=True,
    help="Add the rows of installed extensions. --no-extensions skips their hooks "
    "and lists the local repos and Agent Registry only, which is faster.",
)
@click.option(
    "--lifecycle/--no-lifecycle",
    "with_lifecycle",
    default=None,
    help="Include each agent's lifecycle stage/block (stage, gates, blockers, "
    "next action). Defaults to on for text output and off for --json / --events; "
    "pass --no-lifecycle to skip the eval read in text output, or --lifecycle "
    "for row.lifecycle in JSON (row.stage is the deprecated environment label). "
    "GET /api/v1/agents passes --lifecycle for ?lifecycle=1.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    default=False,
    help="Output as agents-list/v1 JSON. Pass --lifecycle for lifecycle.stage "
    "(row.stage is the deprecated environment label).",
)
@click.option(
    "--events",
    "events_format",
    type=click.Choice(["jsonl"], case_sensitive=False),
    default=None,
    help="Stream JSONL events: a `rows` line as each source finishes (every row "
    "known so far), then one `result` line with the agents-list/v1 document.",
)
def cmd_agents_list(
    *,
    directory: Path | None = None,
    project: str | None,
    include_all: bool,
    include_unlisted: bool,
    refresh: bool,
    extension_rows: bool,
    with_lifecycle: bool | None,
    as_json: bool,
    events_format: str | None,
) -> None:
    """List the agents you can see, as agents-list/v1.

    Lists the repo in the current folder and the repos named in hub.yaml in the
    user config folder, the agents in ACC, and the rows of installed
    extensions. An agent is in ACC when its Agent Registry entry, in a home
    project (`hub.yaml` `projects:`), in a
    region your repos or records name or global, carries the ACC marker; its
    record in gs://<home>-agents-cli/registry/ fills in the row. --unlisted
    adds the entries without the marker, in every Agent Registry location, and
    the Cloud Run services of your home projects and --project that look like
    agents, as unlisted rows; --all adds the other services too (the service
    listing is kept for a minute). GET /api/v1/agents runs this command with
    --json, and with --unlisted for ?unlisted=1.

    \b
    Examples:
      agents-cli hub agents list
      agents-cli hub agents list --project my-project --json
      agents-cli hub agents list --project my-project --all
      agents-cli hub agents list --no-extensions
      agents-cli hub agents list --lifecycle --json
      agents-cli hub agents list --events jsonl
    """
    stream = AgentsStream(click.echo) if events_format else None
    # Default: on for human text output (matching ACC), off for --json/--events; explicit flag wins.
    effective_lifecycle = (
        (not as_json and events_format is None)
        if with_lifecycle is None
        else with_lifecycle
    )
    try:
        listing = _listing(
            project=project,
            include_all=include_all,
            include_unlisted=include_unlisted,
            refresh=refresh,
            extension_rows=extension_rows,
            with_lifecycle=effective_lifecycle,
            stream=stream,
            cwd=directory,
        )
    except click.ClickException as e:
        if stream is not None:
            stream.error(e.format_message())
        raise
    if stream is not None:
        stream.result(listing)
        return
    if as_json:
        emit(listing)
        return
    rows = listing["rows"]
    if not rows:
        click.echo("No agents found.")
    for row in rows:
        env = f" ({row['env']})" if row.get("env") else ""
        other = "  other service" if row.get("other_service") else ""
        stage = (row.get("lifecycle") or {}).get("stage")
        staged = f"  {stage}" if stage else ""
        click.echo(
            f"{row['agent']}{env}  {row['target']}  {row['state']}  {row['where']}"
            f"{other}{staged}"
        )
    for note in listing["notes"]:
        click.echo(f"Note: {note}")


def _listing(
    *,
    project: str | None,
    include_all: bool,
    include_unlisted: bool,
    refresh: bool,
    extension_rows: bool,
    with_lifecycle: bool,
    stream: AgentsStream | None,
    cwd: Path | None = None,
) -> dict[str, Any]:
    effective_cwd = cwd if cwd is not None else Path.cwd()
    specs = (
        (load_specs(cwd=cwd).extensions if cwd is not None else load_specs().extensions)
        if extension_rows
        else ()
    )
    return agents_listing(
        GcpClient(),
        project=project,
        include_all=include_all,
        include_unlisted=include_unlisted,
        refresh=refresh,
        cwd=effective_cwd,
        extensions=specs,
        extension_rows=extension_rows,
        with_lifecycle=with_lifecycle,
        stream=stream,
    )


@dataclass(frozen=True)
class AgentsListingResult:
    """Typed result of `read_agents_listing`: wire document plus pre-resolved deployments."""

    document: dict[str, Any]
    from google.agents.cli.hub.fleet_snapshot import DeploymentKey

    deployments: Mapping[DeploymentKey, Any]
    workspace: Any = None


def _deployments_from_remote_data(
    remote_data: Any,
) -> dict[Any, Any]:
    if remote_data is None or not remote_data.records:
        return {}
    from google.agents.cli.deployments._gcp import (
        ResolvedDeployment,
        resolved_from_record_metadata,
    )
    from google.agents.cli.hub.fleet_snapshot import DeploymentKey

    deployments: dict[DeploymentKey, Any] = {}
    slots: dict[tuple[str, str, str | None], list[Any]] = {}
    for rec_entry in remote_data.records:
        if rec_entry.local or not rec_entry.home:
            continue
        resolved = resolved_from_record_metadata(
            rec_entry.home,
            rec_entry.raw,
            project_ids=remote_data.project_ids,
        )
        if resolved is None:
            continue
        res_name = resolved.resource if isinstance(resolved, ResolvedDeployment) else None
        if res_name:
            deployments.setdefault(
                (resolved.agent, resolved.env, None, res_name), resolved
            )
            deployments.setdefault(
                (resolved.agent, resolved.env, rec_entry.home, res_name), resolved
            )
        slots.setdefault((resolved.agent, resolved.env, None), []).append(resolved)
        slots.setdefault((resolved.agent, resolved.env, rec_entry.home), []).append(
            resolved
        )
    for (agent, env, home), items in slots.items():
        resources = {
            r.resource for r in items if isinstance(r, ResolvedDeployment) and r.resource
        }
        if len(items) == 1 or (len(resources) == 1 and len(resources) == len(items)):
            deployments.setdefault((agent, env, home, None), items[0])
    return deployments


def read_agents_listing(
    client: GcpClient,
    *,
    project: str | None,
    include_all: bool,
    include_unlisted: bool,
    refresh: bool,
    cwd: Path,
    extensions: Sequence[ExtensionSpec],
    extension_rows: bool,
    with_lifecycle: bool = False,
    stream: AgentsStream | None = None,
    summarize_evals: Callable[[Sequence[str]], Mapping[str, Any]] | None = None,
    project_ids: ProjectIdCache | None = None,
) -> AgentsListingResult:
    """Return `AgentsListingResult(document, deployments)` without side-channel out-params."""
    config_dir = user_config_root()
    if (
        with_lifecycle
        and stream is None
        and not refresh
        and not include_all
        and not include_unlisted
        and extension_rows
        and project is None
    ):
        from google.agents.cli.hub.fleet_snapshot import read_env_fleet_snapshot

        seeded = read_env_fleet_snapshot()
        if seeded is not None and seeded.include_extensions:
            doc = attach_lifecycle_to_listing(
                seeded.listing,
                client,
                config_dir,
                cwd=cwd,
                summarize=summarize_evals,
            )
            return AgentsListingResult(doc, {})
    id_cache = project_ids if project_ids is not None else PROCESS_PROJECT_IDS
    remote = RemoteReader(
        extension_rows=extension_rows,
        legacy=bool(resolve_experiment("legacy_catalog_records")),
        client=client,
        live_project=project,
        extensions=extensions,
        cwd=cwd,
        user_config_dir=config_dir,
        include_all=include_all,
        include_unlisted=include_unlisted,
        live_cache=LiveListingCache(user_cache_root() / "hub"),
        refresh=refresh,
        project_ids=id_cache,
        on_partial=stream.partial if stream is not None else None,
    )
    on_local = stream.local if stream is not None else None
    on_manifest_envs = stream.set_manifest_envs if stream is not None else None
    remote_data_holder: list[Any] = []
    workspace_holder: list[Any] = []

    def _read_doc() -> dict[str, Any]:
        doc, remote_data = read_agents(
            cwd,
            config_dir,
            remote,
            on_local=on_local,
            on_manifest_envs=on_manifest_envs,
            on_workspace=workspace_holder.append,
        )
        remote_data_holder.append(remote_data)
        return doc

    listing = read_with_known_ids(id_cache, _read_doc)
    deployments = _deployments_from_remote_data(
        remote_data_holder[0] if remote_data_holder else None
    )
    if with_lifecycle:
        listing = attach_lifecycle_to_listing(
            listing,
            client,
            config_dir,
            cwd=cwd,
            summarize=summarize_evals,
        )
    return AgentsListingResult(
        listing,
        deployments,
        workspace=workspace_holder[0] if workspace_holder else None,
    )


def agents_listing(
    client: GcpClient,
    *,
    project: str | None,
    include_all: bool,
    include_unlisted: bool,
    refresh: bool,
    cwd: Path,
    extensions: Sequence[ExtensionSpec],
    extension_rows: bool,
    with_lifecycle: bool = False,
    stream: AgentsStream | None = None,
    summarize_evals: Callable[[Sequence[str]], Mapping[str, Any]] | None = None,
    project_ids: ProjectIdCache | None = None,
) -> dict[str, Any]:
    """The `agents-list/v1` document, read with `client`; the hub calls it in process.

    `stream` is told each source's rows as it finishes. With `with_lifecycle`,
    each row carries its agent's `lifecycle` block, read from its eval runs.
    """
    return read_agents_listing(
        client,
        project=project,
        include_all=include_all,
        include_unlisted=include_unlisted,
        refresh=refresh,
        cwd=cwd,
        extensions=extensions,
        extension_rows=extension_rows,
        with_lifecycle=with_lifecycle,
        stream=stream,
        summarize_evals=summarize_evals,
        project_ids=project_ids,
    ).document


_DEFAULT_AGENTS_LISTING = agents_listing


def attach_lifecycle_to_listing(
    listing: dict[str, Any],
    client: GcpClient,
    config_dir: Path,
    *,
    cwd: Path | None = None,
    summarize: Callable[[Sequence[str]], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Attach each managed agent's lifecycle block to `listing` and record `Server-Timing: lifecycle`."""
    # Lazy import: the eval readers are heavy and only this flag needs them.
    from google.agents.cli.eval._bundles import summarize_eval_runs

    started = time.monotonic()
    notes = list(listing["notes"])
    policy = read_lifecycle_policy(config_dir, notes)
    agents = managed_agents(listing["rows"])
    evals: dict[str, dict[str, Any]] = {}
    eval_errors: dict[str, str] = {}
    if agents:
        try:
            summary = (
                summarize(agents)
                if summarize is not None
                else summarize_eval_runs(
                    agents, client=client, cwd=cwd, user_config_dir=config_dir
                )
            )
        except click.ClickException as e:
            notes.append(f"Did not read eval runs for the lifecycle: {e.message}")
            eval_errors = dict.fromkeys(
                agents, f"Could not read eval runs ({e.message})."
            )
        else:
            evals = {str(doc["agent"]): doc for doc in summary["agents"]}
            for err in summary["errors"]:
                err_agent = str(err["agent"])
                msg = str(err["message"])
                eval_errors[err_agent] = f"Could not read eval runs ({msg})."
                notes.append(
                    f"No lifecycle for {err_agent}: could not read its eval runs ({msg})."
                )
    rows = attach_lifecycle(
        listing["rows"],
        evals,
        policy=policy,
        now=datetime.datetime.now(datetime.UTC),
        eval_errors=eval_errors,
    )
    timing.record_entry("lifecycle", "evals", (time.monotonic() - started) * 1000)
    return {**listing, "rows": rows, "notes": notes}
