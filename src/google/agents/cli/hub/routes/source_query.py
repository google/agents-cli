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

"""GET /api/v1/sources/{source}/query: batched per-source queries (`source-query/v1`)."""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from google.agents.cli.extension._shared_sets import extension_set
from google.agents.cli.hub.api import (
    ApiRequest,
    ApiResponse,
    Route,
    cli_response,
    error_response,
)
from google.agents.cli.hub.contracts.sources import SourceQueryRequest, SourceScope
from google.agents.cli.hub.executor import (
    AgentsListOp,
    EvalRunsSummaryOp,
    FleetMetricsOp,
    MetricsOp,
    SignalsOp,
)
from google.agents.cli.hub.fleet_metrics import MAX_AGENTS
from google.agents.cli.hub.freshness import ACTIVITY, CATALOG
from google.agents.cli.hub.runner import (
    CliResult,
    ExtensionScope,
    ParamError,
    RunPlan,
    name_param,
)
from google.agents.cli.hub.sources.extensions import (
    ExtensionSourceProvider,
    project_extension_hook_batch,
    resolve_extension_hook_window,
    try_project_metrics_v1_for_extension,
)
from google.agents.cli.hub.sources.query import (
    VALID_RANGES,
    MeasureNotFoundError,
    SourceNotFoundError,
    cloud_monitoring_measures,
    cloud_trace_measures,
    default_provider_registry,
    project_agents_query,
    project_evals_query,
    project_fleet_metrics_query,
    project_signals_query,
    validate_query_request,
)

FRESHNESS = ACTIVITY.lasting(60)
_EXT_WAIT_SECONDS = 30
_EVAL_MAX_PARALLEL = 4
_FLEET_SOURCES = frozenset(
    {
        "gcp.cloud_monitoring",
        "cloud_monitoring",
        "gcp.cloud_trace",
        "cloud_trace",
        "fleet_metrics",
    }
)
_SIGNAL_SOURCES = frozenset({"core.signals", "signals"})
_AGENT_SOURCES = frozenset({"core.agents", "agents"})
_EVAL_SOURCES = frozenset({"core.evals", "evals"})


def _parse_query_request(request: ApiRequest) -> SourceQueryRequest:
    source = name_param(request.params["source"], "source")
    raw_measures = [m for m in request.query.get("measure", []) if m]
    measures = tuple(name_param(m, "measure") for m in raw_measures)
    group_by = request.query_name("group_by")
    range_id = request.query.get("range", ["7d"])[0] or "7d"
    if range_id not in VALID_RANGES:
        raise ParamError(f"range must be one of {', '.join(VALID_RANGES)}.")
    raw_agents = [a for a in request.query.get("agent", []) if a]
    agents = tuple(sorted({name_param(a, "agent") for a in raw_agents}))
    if len(agents) > MAX_AGENTS:
        raise ParamError(f"Send at most {MAX_AGENTS} agents per request.")
    env = request.query_name("env")
    project = request.query_name("project")
    catalog_project = request.query_name("catalog_project")
    query_req = SourceQueryRequest(
        source=source,
        measures=measures,
        group_by=group_by,
        range_id=range_id,
        agents=agents,
        env=env,
        project=project,
        catalog_projects=(catalog_project,) if catalog_project else (),
    )
    validate_query_request(query_req)
    return query_req


def _canonical_and_allowed(source: str) -> tuple[str, tuple[str, ...] | None]:
    if source in ("gcp.cloud_monitoring", "cloud_monitoring"):
        return "gcp.cloud_monitoring", tuple(m.id for m in cloud_monitoring_measures())
    if source in ("gcp.cloud_trace", "cloud_trace"):
        return "gcp.cloud_trace", tuple(m.id for m in cloud_trace_measures())
    return "fleet_metrics", None


def get_source_query(request: ApiRequest) -> ApiResponse:
    """Return batched `source-query/v1` sharing warmed `HubCache` SWR state."""
    try:
        query_req = _parse_query_request(request)
    except (MeasureNotFoundError, ValueError) as exc:
        raise ParamError(str(exc)) from exc

    source = query_req.source
    catalog_project = (
        query_req.catalog_projects[0] if query_req.catalog_projects else None
    )

    try:
        if source in _FLEET_SOURCES:
            op = FleetMetricsOp(
                range_id=query_req.range_id,
                agents=query_req.agents,
                project=query_req.project,
                catalog_project=catalog_project,
            )
            resp = request.run_op(op, FRESHNESS)
            if resp.status != 200 or not isinstance(resp.body, Mapping):
                return resp
            canonical, allowed = _canonical_and_allowed(source)
            projected = project_fleet_metrics_query(
                resp.body,
                query_req,
                canonical_source=canonical,
                allowed_measure_ids=allowed,
            )
            return ApiResponse(resp.status, projected, headers=resp.headers)

        if source in _SIGNAL_SOURCES:
            user_plan = replace(request.context.fleet_plan(), scope=ExtensionScope.USER)
            sig_op = SignalsOp(
                view="all",
                project=query_req.project,
                catalog_project=catalog_project,
            )
            resp = request.run_op(sig_op, FRESHNESS, plan=user_plan)
            if resp.status != 200 or not isinstance(resp.body, Mapping):
                return resp
            projected = project_signals_query(
                resp.body, query_req, canonical_source="core.signals"
            )
            return ApiResponse(resp.status, projected, headers=resp.headers)

        if source in _AGENT_SOURCES:
            needs_lifecycle = (not query_req.measures) or (
                "eval_coverage" in query_req.measures
            )
            agents_op = AgentsListOp(
                project=query_req.project,
                include_all=False,
                include_unlisted=False,
                with_lifecycle=needs_lifecycle,
            )
            resp = request.run_op(agents_op, CATALOG)
            if resp.status != 200 or not isinstance(resp.body, Mapping):
                return resp
            projected = project_agents_query(
                resp.body, query_req, canonical_source="core.agents"
            )
            return ApiResponse(resp.status, projected, headers=resp.headers)

        if source in _EVAL_SOURCES:
            return _query_core_evals(request, query_req, catalog_project=catalog_project)

        specs = extension_set(None, request.context.user_config_dir).extensions
        registry = default_provider_registry(
            cwd=request.context.project_dir,
            user_config_dir=request.context.user_config_dir,
            extensions=specs,
        )
        provider = registry.resolve(source)
        if provider is None:
            raise SourceNotFoundError(f"Unknown data source {source!r}.")
        if isinstance(provider, ExtensionSourceProvider):
            return _query_extension_provider(
                request, query_req, provider, catalog_project=catalog_project
            )
        started = time.monotonic()
        doc: Mapping[str, Any] = provider.query(query_req)
        request.note_usage(["sources", "query"], 0, started)
        return ApiResponse(200, doc)
    except SourceNotFoundError as exc:
        return error_response(404, "not_found", str(exc))
    except MeasureNotFoundError as exc:
        raise ParamError(str(exc)) from exc


def _query_core_evals(
    request: ApiRequest,
    query_req: SourceQueryRequest,
    *,
    catalog_project: str | None,
) -> ApiResponse:
    agents_op = AgentsListOp(
        project=query_req.project,
        include_all=False,
        include_unlisted=False,
        with_lifecycle=True,
    )
    agents_resp = request.run_op(agents_op, CATALOG)
    if agents_resp.status != 200 or not isinstance(agents_resp.body, Mapping):
        return agents_resp

    scoped_agents = sorted(
        {
            str(row["agent"])
            for row in agents_resp.body.get("rows", ())
            if isinstance(row, Mapping)
            and not row.get("unlisted")
            and row.get("agent")
            and (not query_req.agents or row.get("agent") in query_req.agents)
            and (query_req.env is None or row.get("env") == query_req.env)
        }
    )[:MAX_AGENTS]

    evals_doc: dict[str, Any] | None = None
    if scoped_agents:
        groups: dict[RunPlan, list[str]] = {}
        for agent in scoped_agents:
            groups.setdefault(request.context.agent_plan(agent), []).append(agent)
        items = [
            (
                EvalRunsSummaryOp(
                    agents=tuple(names),
                    project=query_req.project,
                    catalog_project=catalog_project,
                ),
                plan,
            )
            for plan, names in groups.items()
        ]
        results = request.read_ops_parallel(
            items, FRESHNESS, max_workers=_EVAL_MAX_PARALLEL
        )
        docs: list[Any] = []
        unread: list[Any] = []
        for _args, result in results:
            payload = result.payload
            if (
                result.returncode != 0
                or result.timed_out
                or not isinstance(payload, Mapping)
            ):
                continue
            docs.extend(payload.get("agents", ()))
            for u in payload.get("unread", ()):
                if u not in unread:
                    unread.append(u)
        evals_doc = {"agents": docs, **({"unread": unread} if unread else {})}

    projected = project_evals_query(
        agents_resp.body, evals_doc, query_req, canonical_source="core.evals"
    )
    return ApiResponse(200, projected, headers=agents_resp.headers)


def _query_extension_provider(
    request: ApiRequest,
    query_req: SourceQueryRequest,
    provider: ExtensionSourceProvider,
    *,
    catalog_project: str | None,
) -> ApiResponse:
    started = time.monotonic()
    hook_window, window_note = resolve_extension_hook_window(query_req.range_id)
    user_plan = replace(request.context.fleet_plan(), scope=ExtensionScope.USER)
    if not request.is_refresh:
        kept = request.peek_op(MetricsOp(window=hook_window), plan=user_plan)
        if (
            kept is not None
            and kept.returncode == 0
            and isinstance(kept.payload, Mapping)
        ):
            projected = try_project_metrics_v1_for_extension(
                kept.payload,
                provider.spec,
                query_req,
                window_note=window_note,
            )
            if projected is not None:
                request.note_usage(["sources", "query"], 0, started)
                return ApiResponse(200, projected)

    scope = SourceScope(
        project=query_req.project,
        catalog_projects=(catalog_project,) if catalog_project else (),
    )
    argv: list[str] = ["sources", "ext-metrics", provider.spec.name, hook_window]
    if query_req.project is not None:
        argv.extend(["--project", query_req.project])
    if catalog_project is not None:
        argv.extend(["--catalog-project", catalog_project])
    slots = request.context.metrics_reads_semaphore()

    def _run_bounded(args: Sequence[str], plan: RunPlan) -> CliResult:
        del args, plan
        if not slots.acquire(timeout=_EXT_WAIT_SECONDS):
            return CliResult(
                1, error="Too many metrics reads at once; try again shortly."
            )
        try:
            batch = provider.fetch_hook_batch(hook_window, scope)
            return CliResult(0, payload=batch)
        finally:
            slots.release()

    result = request.context.cache.get_read(
        _run_bounded,
        argv,
        user_plan,
        FRESHNESS.ttl_seconds,
        stale_seconds=FRESHNESS.stale_seconds,
        refresh=request.is_refresh,
    )
    request.note_usage(["sources", "query"], result.returncode, started)
    if result.returncode != 0 or not isinstance(result.payload, Mapping):
        return cli_response(argv, result)
    projected = project_extension_hook_batch(
        provider.spec,
        result.payload,
        query_req,
        window_note=window_note,
    )
    return ApiResponse(200, projected)


ROUTE = Route("GET", "/sources/{source}/query", get_source_query, warm=False)
