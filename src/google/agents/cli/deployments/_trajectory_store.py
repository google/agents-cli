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

"""Orchestrate listing and fetching trajectories across all deployment sources.

Source dispatch order for core deployments:
1. Explicit `trajectories` source: `gs://` prefix (`_gcs_trajectories.py`), `file://`
   folder (`_file_trajectories.py`, local hub only), or `bq://[project.]dataset`
   (`_bq_trajectories.py`)
2. Cloud Trace when no `trajectories` source is configured (`_cloud_trace.py`)

`env="local"` reads `<repo>/artifacts/agent_events/*.jsonl` (`_local_traces.py`),
and extension-owned deployments delegate to the owning extension's traces hook
(`_served_traces.py`).
"""

from __future__ import annotations

import datetime
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import click

from google.agents.cli._json_output import CommandError
from google.agents.cli._local_repos import scan_local_workspace
from google.agents.cli._trajectory_source import (
    BQ_IDENTIFIER_RE,
    TRAJECTORY_SOURCE_EXPECTED,
    InvalidTrajectorySourceError,
    TrajectorySource,
    parse_trajectory_source,
)
from google.agents.cli.deployments._atif import (
    InvalidTrajectoryError,
    TrajectoryDocument,
)
from google.agents.cli.deployments._bq_trajectories import (
    LANGCHAIN_CLOUD_TRACE_NOTE,
    Telemetry,
    list_sessions,
    open_session,
    summary_to_trace_row,
)
from google.agents.cli.deployments._cloud_trace import (
    LABEL_SCAN_LIMIT,
    get_cloud_trace_trajectory,
    read_agent_traces,
    trace_has_label,
)
from google.agents.cli.deployments._cloud_trace_atif import (
    cloud_trace_has_content,
    cloud_trace_to_summary_row,
)
from google.agents.cli.deployments._file_trajectories import (
    get_file_trace,
    list_file_traces,
)
from google.agents.cli.deployments._gcp import (
    ExtensionDeployment,
    GcpClient,
    NotDeployedError,
    ResolvedDeployment,
    UnresolvedAgentError,
    extension_target_error,
    parse_time_window,
    resolve_bigquery_billing_project,
    resolve_deployment,
)
from google.agents.cli.deployments._gcs_trajectories import (
    get_gcs_trace,
    list_gcs_traces,
)
from google.agents.cli.deployments._local_traces import (
    LOCAL_ENV,
    list_local_traces,
    open_local_tree,
    require_local_hub,
)
from google.agents.cli.deployments._served_traces import (
    ServedTraces,
    prepare_served_trace,
    served_trace,
    served_trace_list,
)
from google.agents.cli.deployments._telemetry_status import (
    CLOUD_TRACE_API,
    ServiceDisabledError,
    api_disabled_telemetry,
    probe_trace_telemetry,
)

TRACE_LIST_SCHEMA = "trace-list/v1"
# ATIF 2.0 is the default for every source except Cloud Trace: BigQuery and local sessions are
# folded to it, and GCS, file, or extension documents are read as 2.0 (upgrading 1.x). `--atif 1`
# remains available for legacy readers (Substrate, Harbor); Cloud Trace keeps 1.8.
DEFAULT_ATIF = "2"
ATIF_CHOICES = ("1", "2")
DEFAULT_TRACE_LIMIT = 50
_ATIF2_SOURCES = ("bigquery", "local")
# Only these mean "no deployment of this name": any other error is shown as it is.
_NOT_SERVED_ERRORS = (NotDeployedError, UnresolvedAgentError)


def label_atif(doc: dict[str, Any], atif: str) -> dict[str, Any]:
    """The version each row of a trace list opens as: 2.0 for BigQuery and local.

    A row whose document later fails the 2.0 model opens as 1.8; its `schema_version` says so.
    GCS rows are labelled when listed, from the document itself. Existing ATIF 2.x labels (such
    as `ATIF-v2.1` from local ATIF NDJSON) are preserved.
    """
    if atif == "2" and doc.get("source") in _ATIF2_SOURCES:
        for row in doc.get("traces") or []:
            version = str(row.get("schema_version") or "")
            if not version.startswith("ATIF-v2."):
                row["schema_version"] = "ATIF-v2.0"
    return doc


def filter_trace_doc_by_session(
    doc: dict[str, Any], session: str | None, *, limit: int
) -> dict[str, Any]:
    """Filter a `trace-list/v1` document to rows matching `session`."""
    if not session:
        return doc
    traces = doc.get("traces")
    if isinstance(traces, list):
        filtered = [
            row
            for row in traces
            if isinstance(row, dict)
            and (row.get("session_id") == session or row.get("id") == session)
        ][:limit]
        doc = {**doc, "traces": filtered}
    doc.pop("next_page_token", None)
    return doc


_filter_trace_doc_by_session = filter_trace_doc_by_session


def list_deployment_traces(
    client: GcpClient,
    *,
    agent: str | None = None,
    env: str | None = None,
    project: str | None = None,
    region: str | None = None,
    target: str | None = None,
    resource: str | None = None,
    catalog_project: str | None = None,
    billing_project: str | None = None,
    trajectories_override: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = DEFAULT_TRACE_LIMIT,
    page_token: str | None = None,
    search: str | None = None,
    session: str | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
    atif: str = DEFAULT_ATIF,
) -> dict[str, Any]:
    """List deployed trajectories from GCS, a local file:// folder, BigQuery, or Cloud Trace.

    `env="local"` lists the sessions on disk instead (`_local_traces.py`).
    """
    notes: list[str] = []
    fetch_limit = max(limit, LABEL_SCAN_LIMIT) if session else limit
    if env == LOCAL_ENV:
        require_local_hub()
        root = local_repo_root(agent, cwd, user_config_dir, notes)
        if root is None:
            return _local_trace_list_without_repo(agent, notes)
        return _filter_trace_doc_by_session(
            list_local_traces(
                root,
                agent=agent or root.name,
                limit=fetch_limit,
                page_token=None if session else page_token,
                since=since,
                until=until,
                notes=notes,
                atif=atif,
            ),
            session,
            limit=limit,
        )
    start_dt, end_dt = parse_time_window(since, until)
    try:
        resolved = resolve_deployment(
            client,
            agent=agent,
            env=env,
            project=project,
            region=region,
            target=target,
            resource=resource,
            catalog_project=catalog_project,
            cwd=cwd,
            user_config_dir=user_config_dir,
            notes=notes,
        )
    except _NOT_SERVED_ERRORS as exc:
        served = (
            served_trace_list(
                client,
                agent,
                catalog_project=catalog_project,
                project=project,
                since=since,
                until=until,
                limit=fetch_limit,
            )
            if agent
            else ServedTraces()
        )
        if served.doc is not None:
            return _filter_trace_doc_by_session(served.doc, session, limit=limit)
        if isinstance(exc, NotDeployedError):
            return _not_deployed_trace_list(exc, [*notes, *served.notes])
        if served.notes:
            raise _with_notes(exc, served) from exc
        raise
    if isinstance(resolved, ExtensionDeployment):
        served = served_trace_list(
            client,
            resolved.agent,
            catalog_project=catalog_project,
            project=project,
            since=since,
            until=until,
            limit=fetch_limit,
            extension_deployment=resolved,
        )
        if served.doc is not None:
            return _filter_trace_doc_by_session(served.doc, session, limit=limit)
        exc = extension_target_error(resolved)
        if served.notes:
            raise _with_notes(exc, served) from exc
        raise exc
    source = resolve_trajectory_source(resolved, trajectories_override)
    if source is not None:
        if source.kind == "gs":
            return _filter_trace_doc_by_session(
                list_gcs_traces(
                    client,
                    resolved=resolved,
                    gs_uri=source.uri,
                    limit=fetch_limit,
                    since=start_dt,
                    until=end_dt,
                    page_token=None if session else page_token,
                    notes=notes,
                    atif=atif,
                ),
                session,
                limit=limit,
            )
        if source.kind == "file":
            return _filter_trace_doc_by_session(
                list_file_traces(
                    resolved=resolved,
                    file_uri=source.uri,
                    limit=fetch_limit,
                    since=start_dt,
                    until=end_dt,
                    page_token=None if session else page_token,
                    notes=notes,
                    atif=atif,
                ),
                session,
                limit=limit,
            )
        eff_billing = resolve_bigquery_billing_project(
            explicit_billing_project=billing_project,
            env_project=resolved.project,
            user_config_dir=user_config_dir,
        )
        tel = resolve_telemetry(resolved, source, billing_project=eff_billing)
        return _list_bigquery_traces(
            client,
            tel=tel,
            resolved=resolved,
            since=since,
            until=until,
            limit=limit,
            page_token=page_token,
            search=search,
            session=session,
            notes=notes,
            cwd=cwd,
            user_config_dir=user_config_dir,
        )

    if search:
        notes.append("Search needs the BigQuery telemetry dataset; it is ignored here.")

    return _list_cloud_trace_traces(
        client,
        resolved=resolved,
        since=since,
        until=until,
        limit=limit,
        page_token=page_token,
        session=session,
        notes=notes,
        cwd=cwd,
        user_config_dir=user_config_dir,
    )


def get_deployment_trace(
    client: GcpClient,
    *,
    trace_id: str,
    agent: str | None = None,
    env: str | None = None,
    project: str | None = None,
    region: str | None = None,
    target: str | None = None,
    resource: str | None = None,
    catalog_project: str | None = None,
    billing_project: str | None = None,
    trajectories_override: str | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
    refresh: bool = False,
    atif: str = DEFAULT_ATIF,
) -> dict[str, Any]:
    """Fetch a single ATIF trajectory by `trace_id`; `env="local"` reads a session file.

    `refresh` skips the kept BigQuery document and reads again. `atif="2"` (the default) serves
    ATIF 2.0 for BigQuery and local sessions (a bundle when the local file holds AgentTool
    children), and for GCS, file, and extension hooks: a 2.0 document is served as written, a 1.x
    one is upgraded. `atif="1"` keeps 1.x documents un-upgraded (a 2.0 document is still served
    as written; nothing converts it down). Cloud Trace keeps 1.8; `schema_version` names the
    version of every answer.
    """
    notes: list[str] = []
    if env == LOCAL_ENV:
        require_local_hub()
        return _get_local_trace(trace_id, agent, cwd, user_config_dir, notes, atif=atif)
    try:
        resolved = resolve_deployment(
            client,
            agent=agent,
            env=env,
            project=project,
            region=region,
            target=target,
            resource=resource,
            catalog_project=catalog_project,
            cwd=cwd,
            user_config_dir=user_config_dir,
            notes=notes,
        )
    except _NOT_SERVED_ERRORS as exc:
        served = (
            served_trace(
                client,
                agent,
                trace_id,
                catalog_project=catalog_project,
                project=project,
            )
            if agent
            else ServedTraces()
        )
        if served.doc is not None:
            return prepare_served_trace(served.doc, source=served.extension, atif=atif)
        if isinstance(exc, NotDeployedError):
            raise _with_notes(
                CommandError(
                    "not_found",
                    f"No trace '{trace_id}': no deployment found for {exc.agent} ({exc.env}).",
                ),
                served,
            ) from exc
        if served.notes:
            raise _with_notes(exc, served) from exc
        raise
    if isinstance(resolved, ExtensionDeployment):
        served = served_trace(
            client,
            resolved.agent,
            trace_id,
            catalog_project=catalog_project,
            project=project,
            extension_deployment=resolved,
        )
        if served.doc is not None:
            return prepare_served_trace(served.doc, source=served.extension, atif=atif)
        exc = extension_target_error(resolved)
        if served.notes:
            raise _with_notes(exc, served) from exc
        raise exc
    source = resolve_trajectory_source(resolved, trajectories_override)
    if source is not None:
        if source.kind == "gs":
            return get_gcs_trace(
                client,
                resolved=resolved,
                gs_uri=source.uri,
                trace_id=trace_id,
                atif=atif,
            )
        if source.kind == "file":
            return get_file_trace(
                file_uri=source.uri,
                trace_id=trace_id,
                atif=atif,
            )
        eff_billing = resolve_bigquery_billing_project(
            explicit_billing_project=billing_project,
            env_project=resolved.project,
            user_config_dir=user_config_dir,
        )
        tel = resolve_telemetry(resolved, source, billing_project=eff_billing)
        bq_notes: list[str] = []
        bq_doc, bq_provisioned = open_session(
            client,
            tel,
            trace_id,
            agent_name=resolved.agent,
            notes=bq_notes,
            refresh=refresh,
        )
        if bq_doc is not None:
            notes.extend(bq_notes)
            try:
                return TrajectoryDocument.load(
                    bq_doc,
                    source="bigquery",
                    bigquery_provisioned=True,
                    target_version=atif,
                    reader_notes=notes,
                ).as_dict()
            except InvalidTrajectoryError as exc:
                raise click.ClickException(str(exc)) from exc
        if (
            LANGCHAIN_CLOUD_TRACE_NOTE in bq_notes
            and resolved.target != "none"
            and not resolved.from_local_record
        ):
            notes.extend(bq_notes)
            try:
                return get_cloud_trace_trajectory(
                    client,
                    resolved=resolved,
                    trace_id=trace_id,
                    bigquery_provisioned=bq_provisioned,
                    reader_notes=notes,
                    scan_limit=DEFAULT_TRACE_LIMIT,
                )
            except click.ClickException as exc:
                raise _append_notes(exc, bq_notes) from exc
        if bq_notes:
            raise click.ClickException(" ".join(bq_notes))
        raise CommandError("not_found", f"Trace '{trace_id}' not found in {tel.uri}.")

    return get_cloud_trace_trajectory(
        client,
        resolved=resolved,
        trace_id=trace_id,
        bigquery_provisioned=False,
        reader_notes=notes,
        scan_limit=DEFAULT_TRACE_LIMIT,
    )


def local_repo_root(
    agent: str | None,
    cwd: Path | None,
    user_config_dir: Path | None,
    notes: list[str],
) -> Path | None:
    """The repo of the named agent (or the one at `cwd`) on this machine."""
    from google.agents.cli.hub.fleet_snapshot import current_fleet_snapshot

    active = current_fleet_snapshot()
    if active is not None:
        cached = active.find_cached_local_root(agent, cwd=cwd)
        if cached is not None:
            root, config_notes = cached
            notes.extend(config_notes)
            return root
        workspace = active.local_workspace(
            cwd,
            user_config_dir,
            loader=lambda: scan_local_workspace(cwd, user_config_dir),
        )
    else:
        workspace = scan_local_workspace(cwd, user_config_dir)
    notes.extend(workspace.config_notes)
    repo = (
        workspace.find(agent)
        if agent is not None
        else (workspace.repos[0] if workspace.repos else None)
    )
    return repo.root if repo else None


def resolve_trajectory_source(
    resolved: ResolvedDeployment,
    trajectories_override: str | None,
) -> TrajectorySource | None:
    """Parse the explicit trajectory source for `resolved`, or None for Cloud Trace."""
    traj_loc = trajectories_override or resolved.trajectories
    if resolved.from_local_record and not traj_loc:
        raise click.ClickException(
            f"Agent '{resolved.agent}' ({resolved.env}) is a local catalog record "
            "with no trajectories configured."
        )
    if not traj_loc:
        return None
    try:
        source = parse_trajectory_source(traj_loc)
    except InvalidTrajectorySourceError as exc:
        if trajectories_override:
            raise click.ClickException(
                f"Invalid --trajectories for '{resolved.agent}' ({resolved.env}): "
                f"{exc} Got '{traj_loc}'."
            ) from exc
        raise click.ClickException(
            f"Invalid trajectories in catalog record for '{resolved.agent}' "
            f"({resolved.env}): {exc} Got '{traj_loc}'. "
            f"Update it with `agents-cli hub add --agent {resolved.agent} "
            f"--environment {resolved.env} --trajectories bq://project.dataset`."
        ) from exc
    if source.kind == "file":
        require_local_hub()
    return source


def resolve_telemetry(
    resolved: ResolvedDeployment,
    source: TrajectorySource,
    *,
    billing_project: str,
) -> Telemetry:
    """Build `Telemetry` for a parsed `bq://[project.]dataset[.table]` source."""
    if source.kind != "bq" or not source.dataset:
        raise click.ClickException(
            f"Invalid BigQuery trajectories '{source.uri}': {TRAJECTORY_SOURCE_EXPECTED}."
        )
    project = source.project or resolved.project
    if not project or not BQ_IDENTIFIER_RE.match(project):
        raise click.ClickException(f"Invalid project '{project}'.")
    return Telemetry(
        billing_project,
        project,
        source.dataset,
        agent=resolved.agent,
        table_name=source.table,
    )


def _local_trace_list_without_repo(agent: str | None, notes: list[str]) -> dict[str, Any]:
    return {
        "schema": TRACE_LIST_SCHEMA,
        "agent": agent or "unknown",
        "env": LOCAL_ENV,
        "source": "local",
        "content_captured": False,
        "bigquery_provisioned": False,
        "traces": [],
        "notes": [*notes, f"No local repo found for {agent or 'this directory'}."],
    }


def _get_local_trace(
    trace_id: str,
    agent: str | None,
    cwd: Path | None,
    user_config_dir: Path | None,
    notes: list[str],
    *,
    atif: str = DEFAULT_ATIF,
) -> dict[str, Any]:
    root = local_repo_root(agent, cwd, user_config_dir, notes)
    if root is None:
        raise CommandError(
            "not_found",
            f"No trace '{trace_id}': no local repo found for {agent or 'this directory'}.",
        )
    try:
        found = open_local_tree(root, trace_id, agent=agent, link=atif == "2")
    except (OSError, ValueError) as exc:
        raise click.ClickException(
            f"Trace '{trace_id}' could not be read: {exc}"
        ) from exc
    if found is None:
        raise CommandError(
            "not_found",
            f"Trace '{trace_id}' not found in the local agent_events files.",
        )
    folded, children, reader_notes = found
    try:
        return TrajectoryDocument.load(
            folded,
            source="local",
            bigquery_provisioned=False,
            target_version=atif,
            children=children,
            reader_notes=reader_notes,
        ).as_dict()
    except InvalidTrajectoryError as exc:
        raise click.ClickException(str(exc)) from exc


def _append_notes(
    exc: click.ClickException, extra_notes: Sequence[str]
) -> click.ClickException:
    joined = " ".join([exc.message, *extra_notes])
    if isinstance(exc, CommandError):
        return CommandError(exc.code, joined, exit_code=exc.exit_code)
    return click.ClickException(joined)


def _with_notes(exc: click.ClickException, served: ServedTraces) -> click.ClickException:
    return _append_notes(exc, served.notes)


def _not_deployed_trace_list(exc: NotDeployedError, notes: list[str]) -> dict[str, Any]:
    return {
        "schema": TRACE_LIST_SCHEMA,
        "agent": exc.agent,
        "env": exc.env or "local",
        "source": "local",
        "content_captured": False,
        "bigquery_provisioned": False,
        "traces": [],
        "notes": [*notes, f"{exc.note}."],
    }


def _manifest_observability_for_deployment(
    resolved: ResolvedDeployment,
    *,
    cwd: Path | None,
    user_config_dir: Path | None,
) -> tuple[bool | None, str | None, str | None]:
    """Read local manifest observability config for `resolved`, fail-soft.

    Returns ``(enabled, backend, dataset)`` or ``(None, None, None)`` when no
    local repo or manifest entry is present.
    """
    try:
        root = local_repo_root(resolved.agent, cwd, user_config_dir, [])
        if root is None:
            return None, None, None
        from google.agents.cli._project import read_project_config

        cfg = read_project_config(str(root))
        obs = cfg.observability_for_env(resolved.env)
        if obs is None:
            return None, None, None
        return obs.enabled, obs.backend, obs.dataset
    except Exception:
        return None, None, None


def _bigquery_observability_signal(
    tel: Telemetry,
    resolved: ResolvedDeployment,
    *,
    cwd: Path | None,
    user_config_dir: Path | None,
) -> dict[str, Any]:
    enabled, backend, _dataset = _manifest_observability_for_deployment(
        resolved, cwd=cwd, user_config_dir=user_config_dir
    )
    if enabled is False:
        return {
            "state": "off",
            "backend": backend or "bqaa",
            "dataset": tel.dataset,
            "reason": "disabled_history_retained",
            "action_command": f"agents-cli observability enable --environment {resolved.env}",
        }
    return {
        "state": "on",
        "backend": backend or "bqaa",
        "dataset": tel.dataset,
        "reason": "active",
    }


def _cloud_trace_observability_signal(
    resolved: ResolvedDeployment,
    *,
    cwd: Path | None,
    user_config_dir: Path | None,
) -> dict[str, Any]:
    from google.agents.cli.deploy._bq_telemetry import dataset_name, setup_command

    enabled, backend, manifest_dataset = _manifest_observability_for_deployment(
        resolved, cwd=cwd, user_config_dir=user_config_dir
    )
    if enabled is True and (backend or "bqaa") == "bqaa":
        ds = manifest_dataset or dataset_name(resolved.service_name)
        return {
            "state": "waiting",
            "backend": "bqaa",
            "dataset": ds,
            "reason": "bq_setup_incomplete",
            "action_command": setup_command(
                agent=resolved.service_name,
                project=resolved.project,
                region=resolved.region,
                writers=[],
                dataset=ds,
            ),
        }
    return {
        "state": "off",
        "backend": backend or "bqaa",
        "reason": "not_enabled",
        "action_command": f"agents-cli observability enable --environment {resolved.env}",
    }


def _list_bigquery_traces(
    client: GcpClient,
    *,
    tel: Telemetry,
    resolved: ResolvedDeployment,
    since: str | None,
    until: str | None,
    limit: int,
    page_token: str | None,
    search: str | None,
    session: str | None = None,
    notes: list[str],
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
) -> dict[str, Any]:
    start, end = _time_window(since, until)
    bq_notes: list[str] = []
    fetch_limit = max(limit, LABEL_SCAN_LIMIT) if session else limit
    found = list_sessions(
        client,
        tel,
        since=start,
        until=end,
        limit=fetch_limit,
        page_token=None if session else page_token,
        search=session or search,
        notes=bq_notes,
    )
    if found is None:
        reason = (
            " ".join(bq_notes)
            if bq_notes
            else f"Could not read trajectories for '{resolved.agent}' from {tel.uri}."
        )
        raise click.ClickException(reason)
    notes.extend(bq_notes)
    sessions, next_token = found
    if session:
        sessions = [s for s in sessions if s.session_id == session][:limit]
        next_token = None
    doc: dict[str, Any] = {
        "schema": TRACE_LIST_SCHEMA,
        "agent": resolved.agent,
        "env": resolved.env,
        "source": "bigquery",
        # Titles are the opening messages: none in a page means no content was written.
        "content_captured": any(s.title for s in sessions) or not sessions,
        "bigquery_provisioned": True,
        "location": {"kind": "bigquery", "uri": tel.uri},
        "traces": [summary_to_trace_row(s) for s in sessions],
        "observability": _bigquery_observability_signal(
            tel, resolved, cwd=cwd, user_config_dir=user_config_dir
        ),
    }
    if next_token:
        doc["next_page_token"] = next_token
    if not sessions and not page_token and not search and not session:
        doc["telemetry"] = probe_trace_telemetry(client, resolved)
    if notes:
        doc["notes"] = notes
    return doc


def _time_window(
    since: str | None, until: str | None
) -> tuple[datetime.datetime, datetime.datetime]:
    """`[since, until)`, the last 24 hours by default; raises `UsageError` on a bad bound."""
    parsed_start, parsed_end = parse_time_window(since, until)
    end = parsed_end or datetime.datetime.now(tz=datetime.UTC)
    start = parsed_start or end - datetime.timedelta(hours=24)
    return start, end


def _list_cloud_trace_traces(
    client: GcpClient,
    *,
    resolved: ResolvedDeployment,
    since: str | None,
    until: str | None,
    limit: int,
    page_token: str | None,
    session: str | None = None,
    notes: list[str],
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
) -> dict[str, Any]:
    start_dt, _ = parse_time_window(since, until)
    if start_dt is not None and start_dt < datetime.datetime.now(
        tz=datetime.UTC
    ) - datetime.timedelta(days=30, hours=1):
        notes.append(
            "Cloud Trace retains spans for 30 days; older runs are unavailable without a BigQuery trajectory dataset."
        )
    scan_limit = max(limit, LABEL_SCAN_LIMIT) if session else limit
    try:
        found = read_agent_traces(
            client,
            resolved,
            since=since,
            until=until,
            limit=scan_limit,
            page_token=None if session else page_token,
        )
    except ServiceDisabledError:
        out: dict[str, Any] = {
            "schema": TRACE_LIST_SCHEMA,
            "agent": resolved.agent,
            "env": resolved.env,
            "source": "cloud_trace",
            "content_captured": False,
            "bigquery_provisioned": False,
            "location": {
                "kind": "cloud_trace",
                "uri": f"https://console.cloud.google.com/traces/list?project={resolved.project}",
            },
            "traces": [],
            "telemetry": api_disabled_telemetry(CLOUD_TRACE_API, resolved.project),
            "observability": _cloud_trace_observability_signal(
                resolved, cwd=cwd, user_config_dir=user_config_dir
            ),
        }
        if notes:
            out["notes"] = notes
        return out
    traces = (
        [tr for tr in found.traces if trace_has_label(tr, session)][:limit]
        if session
        else found.traces
    )

    rows: list[dict[str, Any]] = []
    any_content_captured = False
    for tr in traces:
        if not any_content_captured and cloud_trace_has_content(tr):
            any_content_captured = True
        rows.append(cloud_trace_to_summary_row(tr))

    if not found.traces and found.skipped:
        notes.append(
            f"{found.skipped} Cloud Trace "
            f"{'trace' if found.skipped == 1 else 'traces'} for this service had no "
            "agent span (HTTP or platform calls) and are hidden."
        )
    if not any_content_captured:
        notes.append(
            "Cloud Trace spans do not capture prompt or response text by default "
            "(NO_CONTENT). Run `agents-cli hub add RESOURCE --telemetry-dataset "
            "<dataset>` to enable BigQuery trajectory storage with message content."
        )

    out: dict[str, Any] = {
        "schema": TRACE_LIST_SCHEMA,
        "agent": resolved.agent,
        "env": resolved.env,
        "source": "cloud_trace",
        "content_captured": any_content_captured,
        "bigquery_provisioned": False,
        "location": {
            "kind": "cloud_trace",
            "uri": f"https://console.cloud.google.com/traces/list?project={resolved.project}",
        },
        "traces": rows,
        "observability": _cloud_trace_observability_signal(
            resolved, cwd=cwd, user_config_dir=user_config_dir
        ),
    }
    if not rows and not found.skipped and not page_token and not session:
        out["telemetry"] = probe_trace_telemetry(client, resolved)
    if found.next_page_token and not session:
        out["next_page_token"] = found.next_page_token
    if notes:
        out["notes"] = notes
    return out
