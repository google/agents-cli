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

"""Cloud Monitoring v3 reader for Cloud Run and Agent Runtime deployments (#142)."""

from __future__ import annotations

import contextvars
import datetime
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import click

from google.agents.cli._targets import (
    schema_user_target,
    target_supports,
    unsupported_target_label,
)
from google.agents.cli.deployments._gcp import (
    ExtensionDeployment,
    GcpClient,
    GcpHttpError,
    NotDeployedError,
    ResolvedDeployment,
    UnresolvedAgentError,
    extension_target_error,
    resolve_deployment,
)
from google.agents.cli.deployments._latency_histogram import (
    LatencyHistogram,
    histogram_from_distribution,
    merge_histograms,
    percentile,
)

DEPLOYMENT_METRICS_SCHEMA = "deployment-metrics/v1"
MONITORING_API_BASE = "https://monitoring.googleapis.com/v3"
DEFAULT_METRICS_RANGE = "1d"
_MAX_WORKERS = 8
_MAX_PAGES = 5
_PAGE_SIZE = 1000


@dataclass(frozen=True)
class MetricsRangeSpec:
    """Span, bucket width, and human label for one `--range` option."""

    range_id: str
    span_seconds: int
    bucket_seconds: int
    label: str


METRICS_RANGES: dict[str, MetricsRangeSpec] = {
    "1h": MetricsRangeSpec("1h", 3600, 60, "last hour"),
    "6h": MetricsRangeSpec("6h", 6 * 3600, 300, "last 6 hours"),
    "1d": MetricsRangeSpec("1d", 86400, 900, "last 24 hours"),
    "7d": MetricsRangeSpec("7d", 7 * 86400, 3600, "last 7 days"),
    "30d": MetricsRangeSpec("30d", 30 * 86400, 14400, "last 30 days"),
}


@dataclass(frozen=True)
class MetricsWindow:
    """Bucket grid covering `[start, end]` and prior window `[prev_start, start]`."""

    spec: MetricsRangeSpec
    prev_start_epoch: int
    start_epoch: int
    end_epoch: int
    bucket_epochs: tuple[int, ...]

    @property
    def start_iso(self) -> str:
        return _epoch_iso(self.start_epoch)

    @property
    def end_iso(self) -> str:
        return _epoch_iso(self.end_epoch)

    @property
    def prev_start_iso(self) -> str:
        return _epoch_iso(self.prev_start_epoch)


@dataclass(frozen=True)
class _SeriesQuery:
    key: str
    metric_type: str
    start_time: str
    end_time: str
    aligner: str
    reducer: str
    group_by_fields: tuple[str, ...] = ()
    # Defaults to the chart's bucket width; a whole-window read sets the window's span.
    alignment_seconds: int | None = None


@dataclass(frozen=True)
class RequestBucket:
    """One step of a deployment's request rollup within the current window."""

    start_epoch: int
    requests: int
    server_errors: int


@dataclass(frozen=True)
class RequestRollup:
    """One deployment's request facts over a window and the prior window of the same length.

    Counts are None when their read failed; a successful read with no traffic is 0.
    `latency` is the window's merged request-latency distribution (None without
    requests or when the read failed), so fleets merge it before taking a percentile.
    """

    requests: int | None
    server_errors: int | None
    previous_requests: int | None
    previous_server_errors: int | None
    latency: LatencyHistogram | None
    previous_latency: LatencyHistogram | None
    latency_read: bool
    errors: tuple[str, ...] = ()
    series: tuple[RequestBucket, ...] = ()


# Request metrics per core target: (request_count, request_latencies).
_REQUEST_METRICS: dict[str, tuple[str, str]] = {
    "cloud_run": (
        "run.googleapis.com/request_count",
        "run.googleapis.com/request_latencies",
    ),
    "agent_runtime": (
        "aiplatform.googleapis.com/reasoning_engine/request_count",
        "aiplatform.googleapis.com/reasoning_engine/request_latencies",
    ),
}
_COUNTED_CODE_CLASSES = ("2xx", "4xx", "5xx")


def resolve_metrics_window(
    range_id: str = DEFAULT_METRICS_RANGE,
    *,
    now: datetime.datetime | None = None,
) -> MetricsWindow:
    """Build the aligned time window and bucket end timestamps for `range_id`."""
    spec = METRICS_RANGES.get(range_id)
    if spec is None:
        valid = ", ".join(METRICS_RANGES)
        raise click.BadParameter(
            f"Unsupported range '{range_id}'. Choose from: {valid}.",
            param_hint="--range",
        )
    if now is None:
        anchor = datetime.datetime.now(datetime.UTC).replace(second=0, microsecond=0)
    else:
        anchor = now.astimezone(datetime.UTC).replace(microsecond=0)
    end_epoch = int(anchor.timestamp())
    start_epoch = end_epoch - spec.span_seconds
    prev_start_epoch = start_epoch - spec.span_seconds
    count = spec.span_seconds // spec.bucket_seconds
    bucket_epochs = tuple(
        start_epoch + spec.bucket_seconds * (idx + 1) for idx in range(count)
    )
    return MetricsWindow(
        spec=spec,
        prev_start_epoch=prev_start_epoch,
        start_epoch=start_epoch,
        end_epoch=end_epoch,
        bucket_epochs=bucket_epochs,
    )


def empty_deployment_metrics_doc(
    *,
    agent: str,
    window: MetricsWindow,
    env: str | None = None,
    project: str | None = None,
    region: str | None = None,
    target: str | None = None,
    resource: str | None = None,
    revision: str | None = None,
    notes: Sequence[str] = (),
) -> dict[str, Any]:
    """Build an honest unmeasured `deployment-metrics/v1` document."""
    doc: dict[str, Any] = {
        "schema": DEPLOYMENT_METRICS_SCHEMA,
        "agent": agent,
    }
    if env:
        doc["env"] = env
    if project:
        doc["project"] = project
    if region:
        doc["region"] = region
    if target_supports(target, "user_selectable"):
        doc["target"] = target
    if resource:
        doc["resource"] = resource
    if revision:
        doc["revision"] = revision
    doc.update(
        {
            "range": window.spec.range_id,
            "start": window.start_iso,
            "end": window.end_iso,
            "bucket_seconds": window.spec.bucket_seconds,
            "summaries": [],
            "charts": [],
        }
    )
    if notes:
        doc["notes"] = list(notes)
    return doc


def fetch_deployment_metrics(
    client: GcpClient,
    *,
    agent: str | None = None,
    env: str | None = None,
    project: str | None = None,
    region: str | None = None,
    target: str | None = None,
    resource: str | None = None,
    catalog_project: str | None = None,
    range_id: str = DEFAULT_METRICS_RANGE,
    revision: str | None = None,
    now: datetime.datetime | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
) -> dict[str, Any]:
    """Read Cloud Monitoring v3 time series for a Cloud Run or Agent Runtime deployment."""
    window = resolve_metrics_window(range_id, now=now)
    notes: list[str] = []

    if env == "local" or target == "local":
        return empty_deployment_metrics_doc(
            agent=agent or "local",
            env=env or "local",
            window=window,
            notes=[
                "Cloud Monitoring metrics apply to deployed Cloud Run and Agent Runtime environments, not local runs."
            ],
        )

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
            allow_local_without_env=True,
        )
    except NotDeployedError as exc:
        return empty_deployment_metrics_doc(
            agent=exc.agent,
            env=exc.env,
            window=window,
            notes=[*notes, f"{exc.note}."],
        )
    except UnresolvedAgentError as exc:
        if agent and not resource:
            msg = str(exc)
            if not msg.endswith("."):
                msg = f"{msg}."
            return empty_deployment_metrics_doc(
                agent=agent,
                env=env,
                window=window,
                notes=[*notes, msg],
            )
        raise

    if isinstance(resolved, ExtensionDeployment):
        return empty_deployment_metrics_doc(
            agent=resolved.agent,
            env=resolved.env,
            window=window,
            notes=[*notes, extension_target_error(resolved).message],
        )

    if resolved.from_local_record:
        raise click.ClickException(
            f"Agent '{resolved.agent}' ({resolved.env}) is a local catalog record, "
            "which only provides trajectories and eval sources; Cloud Monitoring "
            "metrics are not available."
        )

    if resolved.target == "cloud_run":
        return _fetch_cloud_run_metrics(
            client, resolved, window, revision=revision, notes=notes
        )
    if resolved.target == "agent_runtime":
        if revision:
            notes.append(
                "Agent Runtime metrics do not filter by revision; showing engine-wide metrics."
            )
        return _fetch_agent_runtime_metrics(client, resolved, window, notes=notes)

    if resolved.target == "none":
        notes.append(
            f"Agent '{resolved.agent}' has no endpoint, so Cloud Monitoring metrics do not apply."
        )
        return empty_deployment_metrics_doc(
            agent=resolved.agent,
            env=resolved.env,
            project=resolved.project,
            window=window,
            notes=notes,
        )

    schema_target = schema_user_target(resolved.target)
    label = unsupported_target_label(schema_target)
    notes.append(
        f"Cloud Monitoring metrics are not available for {label} deployments yet."
    )
    return empty_deployment_metrics_doc(
        agent=resolved.agent,
        env=resolved.env,
        project=resolved.project,
        region=resolved.region,
        target=schema_target,
        resource=resolved.resource,
        revision=revision,
        window=window,
        notes=notes,
    )


def _fetch_cloud_run_metrics(
    client: GcpClient,
    resolved: ResolvedDeployment,
    window: MetricsWindow,
    *,
    revision: str | None,
    notes: list[str],
) -> dict[str, Any]:
    resource_filter = _cloud_run_filter(resolved, revision)

    queries = (
        _SeriesQuery(
            key="requests",
            metric_type="run.googleapis.com/request_count",
            start_time=window.prev_start_iso,
            end_time=window.end_iso,
            aligner="ALIGN_DELTA",
            reducer="REDUCE_SUM",
            group_by_fields=("metric.labels.response_code_class",),
        ),
        # One distribution query replaces 4 separate percentile/window RPCs.
        _SeriesQuery(
            key="latency",
            metric_type="run.googleapis.com/request_latencies",
            start_time=window.start_iso,
            end_time=window.end_iso,
            aligner="ALIGN_DELTA",
            reducer="REDUCE_SUM",
        ),
        _SeriesQuery(
            key="cpu",
            metric_type="run.googleapis.com/container/cpu/utilizations",
            start_time=window.start_iso,
            end_time=window.end_iso,
            aligner="ALIGN_PERCENTILE_95",
            reducer="REDUCE_MEAN",
        ),
        _SeriesQuery(
            key="memory",
            metric_type="run.googleapis.com/container/memory/utilizations",
            start_time=window.start_iso,
            end_time=window.end_iso,
            aligner="ALIGN_PERCENTILE_95",
            reducer="REDUCE_MEAN",
        ),
        _SeriesQuery(
            key="instances",
            metric_type="run.googleapis.com/container/instance_count",
            start_time=window.start_iso,
            end_time=window.end_iso,
            aligner="ALIGN_MAX",
            reducer="REDUCE_SUM",
            group_by_fields=("metric.labels.state",),
        ),
    )

    results = _execute_queries(
        client,
        project=resolved.project,
        resource_filter=resource_filter,
        bucket_seconds=window.spec.bucket_seconds,
        queries=queries,
    )
    console_url = (
        f"https://console.cloud.google.com/run/detail/{resolved.region}/"
        f"{resolved.service_name}/metrics?project={resolved.project}"
    )
    return _assemble_metrics_doc(
        resolved=resolved,
        window=window,
        results=results,
        console_url=console_url,
        cpu_unit="%",
        cpu_scale=100.0,
        memory_unit="%",
        memory_scale=100.0,
        include_instances=True,
        revision=revision,
        notes=notes,
    )


def _fetch_agent_runtime_metrics(
    client: GcpClient,
    resolved: ResolvedDeployment,
    window: MetricsWindow,
    *,
    notes: list[str],
) -> dict[str, Any]:
    resource_filter = _agent_runtime_filter(resolved)
    queries = (
        _SeriesQuery(
            key="requests",
            metric_type="aiplatform.googleapis.com/reasoning_engine/request_count",
            start_time=window.prev_start_iso,
            end_time=window.end_iso,
            aligner="ALIGN_DELTA",
            reducer="REDUCE_SUM",
            group_by_fields=("metric.labels.response_code_class",),
        ),
        # One distribution query replaces 4 separate percentile/window RPCs.
        _SeriesQuery(
            key="latency",
            metric_type="aiplatform.googleapis.com/reasoning_engine/request_latencies",
            start_time=window.start_iso,
            end_time=window.end_iso,
            aligner="ALIGN_DELTA",
            reducer="REDUCE_SUM",
        ),
        _SeriesQuery(
            key="cpu",
            metric_type="aiplatform.googleapis.com/reasoning_engine/cpu/allocation_time",
            start_time=window.start_iso,
            end_time=window.end_iso,
            aligner="ALIGN_RATE",
            reducer="REDUCE_SUM",
        ),
        _SeriesQuery(
            key="memory",
            metric_type="aiplatform.googleapis.com/reasoning_engine/memory/allocation_time",
            start_time=window.start_iso,
            end_time=window.end_iso,
            aligner="ALIGN_RATE",
            reducer="REDUCE_SUM",
        ),
    )

    results = _execute_queries(
        client,
        project=resolved.project,
        resource_filter=resource_filter,
        bucket_seconds=window.spec.bucket_seconds,
        queries=queries,
    )
    console_url = (
        "https://console.cloud.google.com/vertex-ai/agents/agent-engines/"
        f"locations/{resolved.region}/agent-engines/{resolved.service_name}"
        f"?project={resolved.project}"
    )
    return _assemble_metrics_doc(
        resolved=resolved,
        window=window,
        results=results,
        console_url=console_url,
        cpu_unit="vCPU",
        cpu_scale=1.0,
        memory_unit="GiB",
        memory_scale=1.0,
        include_instances=False,
        revision=None,
        notes=notes,
    )


def _rollup_step_seconds(window: MetricsWindow) -> int:
    span = window.spec.span_seconds
    return 86400 if span >= 7 * 86400 else max(60, span // 12)


def read_request_rollup(
    client: GcpClient,
    resolved: ResolvedDeployment,
    window: MetricsWindow,
) -> RequestRollup | None:
    """Read a deployment's request counts (stepped) and merged latency distribution.

    Request counts align with `ALIGN_DELTA` over one step (`1d` on >=7d windows,
    12 steps otherwise) so the same RPC supplies window totals, prior-window
    totals, and current-window sparkline buckets. Latency keeps whole-window
    alignment (`REDUCE_SUM` merges histograms). Returns None for a target Cloud
    Monitoring has no request metrics for. Read errors are kept in `errors`,
    never raised, so one deployment never fails a fleet read.
    """
    metric_types = _REQUEST_METRICS.get(resolved.target)
    if metric_types is None:
        return None
    count_type, latency_type = metric_types
    if resolved.target == "cloud_run":
        resource_filter = _cloud_run_filter(resolved, None)
    else:
        resource_filter = _agent_runtime_filter(resolved)
    span = window.spec.span_seconds
    step_seconds = _rollup_step_seconds(window)
    results = _execute_queries(
        client,
        project=resolved.project,
        resource_filter=resource_filter,
        bucket_seconds=span,
        queries=(
            _SeriesQuery(
                key="requests",
                metric_type=count_type,
                start_time=window.prev_start_iso,
                end_time=window.end_iso,
                aligner="ALIGN_DELTA",
                reducer="REDUCE_SUM",
                group_by_fields=("metric.labels.response_code_class",),
                alignment_seconds=step_seconds,
            ),
            _SeriesQuery(
                key="latency",
                metric_type=latency_type,
                start_time=window.prev_start_iso,
                end_time=window.end_iso,
                aligner="ALIGN_DELTA",
                reducer="REDUCE_SUM",
            ),
        ),
    )
    errors: list[str] = []
    counts = results["requests"]
    if isinstance(counts, GcpHttpError):
        errors.append(_chart_error_message("Requests", counts))
        current: tuple[int | None, int | None] = (None, None)
        previous: tuple[int | None, int | None] = (None, None)
        req_series: tuple[RequestBucket, ...] = ()
    else:
        current, previous, req_series = _window_request_counts_and_series(
            counts, window, step_seconds
        )
    latency = results["latency"]
    if isinstance(latency, GcpHttpError):
        errors.append(_chart_error_message("Request latency", latency))
        latency_now = latency_prev = None
    else:
        latency_now, latency_prev = _window_distributions(latency, window)
    return RequestRollup(
        requests=current[0],
        server_errors=current[1],
        previous_requests=previous[0],
        previous_server_errors=previous[1],
        latency=latency_now,
        previous_latency=latency_prev,
        latency_read=not isinstance(latency, GcpHttpError),
        errors=tuple(errors),
        series=req_series,
    )


def _resource_label(series: Mapping[str, Any], key: str) -> str:
    resource = series.get("resource")
    if isinstance(resource, Mapping):
        labels = resource.get("labels")
        if isinstance(labels, Mapping):
            val = labels.get(key)
            if isinstance(val, str):
                return val
    return ""


def read_fleet_request_rollups(
    client: GcpClient,
    deployments: Sequence[ResolvedDeployment],
    window: MetricsWindow,
    *,
    single_reader: (
        Callable[[ResolvedDeployment, MetricsWindow], RequestRollup | None] | None
    ) = None,
) -> dict[str, RequestRollup | None]:
    """Batch Cloud Monitoring request rollups by `(project, target)` using `groupByFields`.

    Returns a map from `f"{d.project}:{d.target}:{d.region}:{d.service_name}"` to `RequestRollup | None`.
    Cuts `2N` per-deployment RPCs down to `2 * len(project_target_groups)`.
    """
    groups: dict[tuple[str, str], list[ResolvedDeployment]] = {}
    out: dict[str, RequestRollup | None] = {}
    for dep in deployments:
        key = f"{dep.project}:{dep.target}:{dep.region}:{dep.service_name}"
        if dep.target not in _REQUEST_METRICS:
            out[key] = None
            continue
        groups.setdefault((dep.project, dep.target), []).append(dep)
    if not groups:
        return out

    span = window.spec.span_seconds
    step_seconds = _rollup_step_seconds(window)

    def _run_group(
        project: str, target: str, deps: list[ResolvedDeployment]
    ) -> dict[str, RequestRollup]:
        count_type, latency_type = _REQUEST_METRICS[target]
        if target == "cloud_run":
            res_type = "cloud_run_revision"
            id_label = "service_name"
        else:
            res_type = "aiplatform.googleapis.com/ReasoningEngine"
            id_label = "reasoning_engine_id"
        if len(deps) == 1:
            dep = deps[0]
            rollup = (
                single_reader(dep, window)
                if single_reader is not None
                else read_request_rollup(client, dep, window)
            )
            if rollup is None:
                return {}
            return {f"{dep.project}:{dep.target}:{dep.region}:{dep.service_name}": rollup}

        # Filter explicitly to our known service/engine IDs (chunked at 25) so unrelated
        # services in the project never truncate our deployments at _MAX_PAGES into fake zeros.
        chunk_size = 25
        group_out: dict[str, RequestRollup] = {}
        for offset in range(0, len(deps), chunk_size):
            chunk = deps[offset : offset + chunk_size]
            unique_ids = list(dict.fromkeys(d.service_name for d in chunk))
            id_clauses = " OR ".join(
                f'resource.labels.{id_label}="{_escape(sid)}"' for sid in unique_ids
            )
            resource_filter = (
                f'resource.type="{res_type}" AND ({id_clauses})'
                if len(unique_ids) > 1
                else f'resource.type="{res_type}" AND {id_clauses}'
            )
            results = _execute_queries(
                client,
                project=project,
                resource_filter=resource_filter,
                bucket_seconds=span,
                queries=(
                    _SeriesQuery(
                        key="requests",
                        metric_type=count_type,
                        start_time=window.prev_start_iso,
                        end_time=window.end_iso,
                        aligner="ALIGN_DELTA",
                        reducer="REDUCE_SUM",
                        group_by_fields=(
                            f"resource.labels.{id_label}",
                            "resource.labels.location",
                            "metric.labels.response_code_class",
                        ),
                        alignment_seconds=step_seconds,
                    ),
                    _SeriesQuery(
                        key="latency",
                        metric_type=latency_type,
                        start_time=window.prev_start_iso,
                        end_time=window.end_iso,
                        aligner="ALIGN_DELTA",
                        reducer="REDUCE_SUM",
                        group_by_fields=(
                            f"resource.labels.{id_label}",
                            "resource.labels.location",
                        ),
                    ),
                ),
            )
            counts_res = results["requests"]
            latency_res = results["latency"]
            counts_by_dep: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
            if not isinstance(counts_res, GcpHttpError):
                for s in counts_res:
                    pair = (_resource_label(s, "location"), _resource_label(s, id_label))
                    counts_by_dep.setdefault(pair, []).append(s)
            latency_by_dep: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
            if not isinstance(latency_res, GcpHttpError):
                for s in latency_res:
                    pair = (_resource_label(s, "location"), _resource_label(s, id_label))
                    latency_by_dep.setdefault(pair, []).append(s)

            for dep in chunk:
                dkey = f"{dep.project}:{dep.target}:{dep.region}:{dep.service_name}"
                pair = (dep.region, dep.service_name)
                errors: list[str] = []
                if isinstance(counts_res, GcpHttpError):
                    errors.append(_chart_error_message("Requests", counts_res))
                    current: tuple[int | None, int | None] = (None, None)
                    previous: tuple[int | None, int | None] = (None, None)
                    req_series: tuple[RequestBucket, ...] = ()
                else:
                    current, previous, req_series = _window_request_counts_and_series(
                        counts_by_dep.get(pair, ()), window, step_seconds
                    )
                if isinstance(latency_res, GcpHttpError):
                    errors.append(_chart_error_message("Request latency", latency_res))
                    lat_now = lat_prev = None
                else:
                    lat_now, lat_prev = _window_distributions(
                        latency_by_dep.get(pair, ()), window
                    )
                group_out[dkey] = RequestRollup(
                    requests=current[0],
                    server_errors=current[1],
                    previous_requests=previous[0],
                    previous_server_errors=previous[1],
                    latency=lat_now,
                    previous_latency=lat_prev,
                    latency_read=not isinstance(latency_res, GcpHttpError),
                    errors=tuple(errors),
                    series=req_series,
                )
        return group_out

    if len(groups) == 1:
        (proj, tgt), deps = next(iter(groups.items()))
        out.update(_run_group(proj, tgt, deps))
        return out

    with ThreadPoolExecutor(max_workers=min(_MAX_WORKERS, len(groups))) as pool:
        futs = [
            pool.submit(
                lambda ctx, p, t, d: ctx.run(_run_group, p, t, d),
                contextvars.copy_context(),
                proj,
                tgt,
                deps,
            )
            for (proj, tgt), deps in groups.items()
        ]
        for fut in futs:
            out.update(fut.result())
    return out


def _window_request_counts_and_series(
    series_list: Sequence[Mapping[str, Any]],
    window: MetricsWindow,
    step_seconds: int,
) -> tuple[tuple[int, int], tuple[int, int], tuple[RequestBucket, ...]]:
    """`((requests, server_errors), (previous_requests, previous_server_errors), series)`."""
    now = [0, 0]
    prev = [0, 0]
    step_count = window.spec.span_seconds // step_seconds if step_seconds > 0 else 0
    step_requests = [0] * step_count
    step_errors = [0] * step_count
    for series in series_list:
        code_class = _metric_label(series, "response_code_class")
        if code_class not in _COUNTED_CODE_CLASSES:
            continue
        for end_epoch, raw_val in _iter_points(series):
            slot = _window_slot(end_epoch, window)
            if slot is None:
                continue
            count = max(0, round(raw_val))
            target = now if slot == "now" else prev
            target[0] += count
            if code_class == "5xx":
                target[1] += count
            if slot == "now" and step_count > 0:
                idx = max(
                    0,
                    min(
                        step_count - 1,
                        (end_epoch - window.start_epoch - 1) // step_seconds,
                    ),
                )
                step_requests[idx] += count
                if code_class == "5xx":
                    step_errors[idx] += count
    buckets = tuple(
        RequestBucket(
            start_epoch=window.start_epoch + i * step_seconds,
            requests=step_requests[i],
            server_errors=step_errors[i],
        )
        for i in range(step_count)
    )
    return (now[0], now[1]), (prev[0], prev[1]), buckets


def _window_distributions(
    series_list: Sequence[Mapping[str, Any]], window: MetricsWindow
) -> tuple[LatencyHistogram | None, LatencyHistogram | None]:
    now: list[LatencyHistogram] = []
    prev: list[LatencyHistogram] = []
    for series in series_list:
        raw_points = series.get("points")
        if not isinstance(raw_points, list):
            continue
        for pt in raw_points:
            if not isinstance(pt, Mapping):
                continue
            interval = pt.get("interval")
            end_str = interval.get("endTime") if isinstance(interval, Mapping) else None
            end_epoch = _parse_iso_epoch(end_str)
            value = pt.get("value")
            hist = histogram_from_distribution(
                value.get("distributionValue") if isinstance(value, Mapping) else None
            )
            slot = _window_slot(end_epoch, window) if end_epoch is not None else None
            if hist is None or slot is None:
                continue
            (now if slot == "now" else prev).append(hist)
    return merge_histograms(now), merge_histograms(prev)


def _window_slot(end_epoch: int, window: MetricsWindow) -> str | None:
    if window.start_epoch < end_epoch <= window.end_epoch:
        return "now"
    if window.prev_start_epoch < end_epoch <= window.start_epoch:
        return "prev"
    return None


def _cloud_run_filter(resolved: ResolvedDeployment, revision: str | None) -> str:
    resource_filter = (
        'resource.type="cloud_run_revision"'
        f' AND resource.labels.service_name="{_escape(resolved.service_name)}"'
        f' AND resource.labels.location="{_escape(resolved.region)}"'
    )
    if revision:
        resource_filter += f' AND resource.labels.revision_name="{_escape(revision)}"'
    return resource_filter


def _agent_runtime_filter(resolved: ResolvedDeployment) -> str:
    return (
        'resource.type="aiplatform.googleapis.com/ReasoningEngine"'
        f' AND resource.labels.reasoning_engine_id="{_escape(resolved.service_name)}"'
        f' AND resource.labels.location="{_escape(resolved.region)}"'
    )


def _execute_queries(
    client: GcpClient,
    *,
    project: str,
    resource_filter: str,
    bucket_seconds: int,
    queries: Sequence[_SeriesQuery],
) -> dict[str, list[Mapping[str, Any]] | GcpHttpError]:
    url = f"{MONITORING_API_BASE}/projects/{project}/timeSeries"

    def run_one(query: _SeriesQuery) -> list[Mapping[str, Any]] | GcpHttpError:
        full_filter = f'metric.type="{query.metric_type}" AND {resource_filter}'
        params: dict[str, Any] = {
            "filter": full_filter,
            "interval.startTime": query.start_time,
            "interval.endTime": query.end_time,
            "aggregation.alignmentPeriod": f"{query.alignment_seconds or bucket_seconds}s",
            "aggregation.perSeriesAligner": query.aligner,
            "aggregation.crossSeriesReducer": query.reducer,
            "pageSize": _PAGE_SIZE,
        }
        if query.group_by_fields:
            params["aggregation.groupByFields"] = list(query.group_by_fields)
        try:
            return _list_all_series(client, project=project, url=url, params=params)
        except GcpHttpError as exc:
            return exc

    # Copy contextvars per task so remote `acting_as(person)` credentials flow to every worker.
    contexts = [contextvars.copy_context() for _ in queries]
    with ThreadPoolExecutor(max_workers=_MAX_WORKERS) as pool:
        outcomes = list(pool.map(lambda ctx, q: ctx.run(run_one, q), contexts, queries))
    return {q.key: out for q, out in zip(queries, outcomes, strict=True)}


def _list_all_series(
    client: GcpClient,
    *,
    project: str,
    url: str,
    params: Mapping[str, Any],
) -> list[Mapping[str, Any]]:
    collected: list[Mapping[str, Any]] = []
    page_token: str | None = None
    for _ in range(_MAX_PAGES):
        call_params = dict(params)
        if page_token:
            call_params["pageToken"] = page_token
        payload = client.get_json(project, url, params=call_params)
        raw_series = payload.get("timeSeries") if isinstance(payload, Mapping) else None
        if isinstance(raw_series, list):
            collected.extend(s for s in raw_series if isinstance(s, Mapping))
        next_tok = payload.get("nextPageToken") if isinstance(payload, Mapping) else None
        if not isinstance(next_tok, str) or not next_tok:
            break
        page_token = next_tok
    return collected


def _assemble_metrics_doc(
    *,
    resolved: ResolvedDeployment,
    window: MetricsWindow,
    results: Mapping[str, list[Mapping[str, Any]] | GcpHttpError],
    console_url: str,
    cpu_unit: str,
    cpu_scale: float,
    memory_unit: str,
    memory_scale: float,
    include_instances: bool,
    revision: str | None,
    notes: list[str],
) -> dict[str, Any]:
    # Check for 403 PERMISSION_DENIED on primary queries (or all queries).
    primary_keys = ("requests", "latency")
    for key in primary_keys:
        err = results.get(key)
        if isinstance(err, GcpHttpError) and (
            err.status_code == 403 or err.reason == "PERMISSION_DENIED"
        ):
            raise click.ClickException(
                f"Access denied reading Cloud Monitoring in project '{resolved.project}' "
                f"(grant roles/monitoring.viewer on '{resolved.project}')."
            ) from err

    if all(isinstance(v, GcpHttpError) for v in results.values()):
        first_err = next(v for v in results.values() if isinstance(v, GcpHttpError))
        if first_err.status_code == 403 or first_err.reason == "PERMISSION_DENIED":
            raise click.ClickException(
                f"Access denied reading Cloud Monitoring in project '{resolved.project}' "
                f"(grant roles/monitoring.viewer on '{resolved.project}')."
            ) from first_err
        raise click.ClickException(first_err.message) from first_err

    req_out = results["requests"]
    lat_out = results["latency"]
    if isinstance(req_out, GcpHttpError) and isinstance(lat_out, GcpHttpError):
        raise click.ClickException(req_out.message) from req_out

    req_chart, req_summary, err_summary, bucket_req_totals = _build_requests(
        req_out, window, notes
    )
    lat_chart, lat_summary = _build_latency_from_distribution(
        lat_out,
        window,
        bucket_req_totals,
        notes,
    )
    cpu_chart = _build_single_line_chart(
        chart_id="cpu",
        title="CPU",
        unit=cpu_unit,
        series_name="Used",
        color="primary",
        scale=cpu_scale,
        precision=2 if cpu_unit == "%" else 3,
        outcome=results["cpu"],
        window=window,
        notes=notes,
    )
    mem_chart = _build_single_line_chart(
        chart_id="memory",
        title="Memory",
        unit=memory_unit,
        series_name="Used",
        color="secondary",
        scale=memory_scale,
        precision=2 if memory_unit == "%" else 3,
        outcome=results["memory"],
        window=window,
        notes=notes,
    )

    summaries: list[dict[str, Any]] = [req_summary, err_summary, lat_summary]
    charts: list[dict[str, Any]] = [req_chart, lat_chart, cpu_chart, mem_chart]

    if include_instances:
        inst_chart, inst_summary = _build_instances(results["instances"], window, notes)
        summaries.append(inst_summary)
        charts.append(inst_chart)

    doc: dict[str, Any] = {
        "schema": DEPLOYMENT_METRICS_SCHEMA,
        "agent": resolved.agent,
        "env": resolved.env,
        "project": resolved.project,
        "region": resolved.region,
        "target": resolved.target,
        "resource": resolved.resource,
        "range": window.spec.range_id,
        "start": window.start_iso,
        "end": window.end_iso,
        "bucket_seconds": window.spec.bucket_seconds,
        "console_url": console_url,
        "summaries": summaries,
        "charts": charts,
    }
    if revision:
        doc["revision"] = revision
    if notes:
        doc["notes"] = notes
    return doc


def _build_requests(
    outcome: list[Mapping[str, Any]] | GcpHttpError,
    window: MetricsWindow,
    notes: list[str],
) -> tuple[
    dict[str, Any],
    dict[str, Any],
    dict[str, Any],
    dict[int, int] | None,
]:
    if isinstance(outcome, GcpHttpError):
        err_msg = _chart_error_message("Requests", outcome)
        notes.append(err_msg)
        null_pts = _null_points(window)
        chart: dict[str, Any] = {
            "id": "requests",
            "title": "Requests",
            "unit": "requests",
            "kind": "bars",
            "series": [
                {"name": "2xx", "color": "success", "points": null_pts},
                {"name": "4xx", "color": "warning", "points": _null_points(window)},
                {"name": "5xx", "color": "error", "points": _null_points(window)},
            ],
            "error": outcome.message,
        }
        req_summary = {
            "id": "requests",
            "label": "Requests",
            "value": None,
            "unit": "requests",
        }
        err_summary = {
            "id": "errors",
            "label": "Server errors",
            "value": None,
            "unit": "requests",
        }
        return chart, req_summary, err_summary, None

    by_class: dict[str, dict[int, int]] = {"2xx": {}, "4xx": {}, "5xx": {}}
    prev_total = 0
    prev_server = 0

    for series in outcome:
        code_class = _metric_label(series, "response_code_class")
        for end_epoch, raw_val in _iter_points(series):
            count = max(0, round(raw_val))
            if window.prev_start_epoch < end_epoch <= window.start_epoch:
                if code_class in ("2xx", "4xx", "5xx"):
                    prev_total += count
                    if code_class == "5xx":
                        prev_server += count
            elif window.start_epoch < end_epoch <= window.end_epoch:
                bucket_key = _snap_bucket(end_epoch, window)
                if code_class in by_class:
                    by_class[code_class][bucket_key] = (
                        by_class[code_class].get(bucket_key, 0) + count
                    )

    ok_pts: list[dict[str, Any]] = []
    client_pts: list[dict[str, Any]] = []
    server_pts: list[dict[str, Any]] = []
    bucket_totals: dict[int, int] = {}
    total_requests = 0
    server_errors = 0

    for epoch in window.bucket_epochs:
        iso_time = _epoch_iso(epoch)
        ok = by_class["2xx"].get(epoch, 0)
        client_err = by_class["4xx"].get(epoch, 0)
        server_err = by_class["5xx"].get(epoch, 0)
        b_total = ok + client_err + server_err
        bucket_totals[epoch] = b_total
        total_requests += b_total
        server_errors += server_err
        ok_pts.append({"time": iso_time, "value": ok})
        client_pts.append({"time": iso_time, "value": client_err})
        server_pts.append({"time": iso_time, "value": server_err})

    req_summary = {
        "id": "requests",
        "label": "Requests",
        "value": total_requests,
        "unit": "requests",
    }
    err_summary: dict[str, Any] = {
        "id": "errors",
        "label": "Server errors",
        "value": server_errors,
        "unit": "requests",
    }
    if total_requests > 0:
        rate = server_errors / total_requests
        err_summary["rate"] = round(rate, 6)
        err_summary["detail"] = f"{rate * 100:.1f}% of requests, {window.spec.label}"
    if prev_total > 0:
        err_summary["previous_rate"] = round(prev_server / prev_total, 6)

    chart = {
        "id": "requests",
        "title": "Requests",
        "unit": "requests",
        "kind": "bars",
        "series": [
            {"name": "2xx", "color": "success", "points": ok_pts},
            {"name": "4xx", "color": "warning", "points": client_pts},
            {"name": "5xx", "color": "error", "points": server_pts},
        ],
    }
    return chart, req_summary, err_summary, bucket_totals


def _build_latency_from_distribution(
    outcome: list[Mapping[str, Any]] | GcpHttpError,
    window: MetricsWindow,
    bucket_req_totals: Mapping[int, int] | None,
    notes: list[str],
) -> tuple[dict[str, Any], dict[str, Any]]:
    specs = (
        ("p50", "primary", 50.0),
        ("p95", "tertiary", 95.0),
        ("p99", "warning", 99.0),
    )
    if isinstance(outcome, GcpHttpError):
        notes.append(f"Could not read Request latency metrics: {outcome.message}")
        series_out = [
            {"name": name, "color": color, "points": _null_points(window)}
            for name, color, _ in specs
        ]
        chart: dict[str, Any] = {
            "id": "latency",
            "title": "Request latency",
            "unit": "ms",
            "kind": "lines",
            "series": series_out,
            "error": outcome.message,
        }
        summary: dict[str, Any] = {
            "id": "latency",
            "label": "p95 latency",
            "value": None,
            "unit": "ms",
        }
        return chart, summary

    by_bucket_hists: dict[int, list[LatencyHistogram]] = {}
    all_hists: list[LatencyHistogram] = []
    # Also tolerate legacy scalar doubleValue points if a test fixture provides them.
    scalar_by_bucket: dict[int, list[float]] = {}
    for series in outcome:
        raw_points = series.get("points")
        if not isinstance(raw_points, list):
            continue
        for pt in raw_points:
            if not isinstance(pt, Mapping):
                continue
            interval = pt.get("interval")
            end_str = interval.get("endTime") if isinstance(interval, Mapping) else None
            end_epoch = _parse_iso_epoch(end_str)
            if end_epoch is None or not (
                window.start_epoch < end_epoch <= window.end_epoch
            ):
                continue
            value = pt.get("value")
            if not isinstance(value, Mapping):
                continue
            bucket_key = _snap_bucket(end_epoch, window)
            hist = histogram_from_distribution(value.get("distributionValue"))
            if hist is not None:
                by_bucket_hists.setdefault(bucket_key, []).append(hist)
                all_hists.append(hist)
            elif isinstance(value.get("doubleValue"), (int, float)):
                scalar_by_bucket.setdefault(bucket_key, []).append(
                    float(value["doubleValue"])
                )

    merged_by_bucket = {
        epoch: merge_histograms(hists) for epoch, hists in by_bucket_hists.items()
    }
    series_out = []
    for name, color, pct in specs:
        pts: list[dict[str, Any]] = []
        for epoch in window.bucket_epochs:
            has_reqs = bucket_req_totals is None or bucket_req_totals.get(epoch, 0) > 0
            raw: float | None = None
            if has_reqs:
                hist = merged_by_bucket.get(epoch)
                if hist is not None:
                    raw = percentile(hist, pct)
                elif epoch in scalar_by_bucket:
                    vals = scalar_by_bucket[epoch]
                    raw = sum(vals) / len(vals)
            val = round(raw, 1) if raw is not None else None
            pts.append({"time": _epoch_iso(epoch), "value": val})
        series_out.append({"name": name, "color": color, "points": pts})

    chart = {
        "id": "latency",
        "title": "Request latency",
        "unit": "ms",
        "kind": "lines",
        "series": series_out,
    }
    whole_hist = merge_histograms(all_hists)
    p95 = percentile(whole_hist, 95.0) if whole_hist is not None else None
    if p95 is None and scalar_by_bucket:
        p95 = max(v for vals in scalar_by_bucket.values() for v in vals)
    if bucket_req_totals is not None and not any(bucket_req_totals.values()):
        p95 = None
    summary = {
        "id": "latency",
        "label": "p95 latency",
        "value": round(p95) if p95 is not None else None,
        "unit": "ms",
    }
    if p95 is not None:
        summary["detail"] = f"p95 of all requests, {window.spec.label}"
    return chart, summary


def _build_single_line_chart(
    *,
    chart_id: str,
    title: str,
    unit: str,
    series_name: str,
    color: str,
    scale: float,
    precision: int,
    outcome: list[Mapping[str, Any]] | GcpHttpError,
    window: MetricsWindow,
    notes: list[str],
) -> dict[str, Any]:
    if isinstance(outcome, GcpHttpError):
        notes.append(_chart_error_message(title, outcome))
        return {
            "id": chart_id,
            "title": title,
            "unit": unit,
            "kind": "lines",
            "series": [
                {"name": series_name, "color": color, "points": _null_points(window)}
            ],
            "error": outcome.message,
        }
    by_bucket = _collapse_numeric_series(outcome, window)
    points = [
        {
            "time": _epoch_iso(epoch),
            "value": round(by_bucket[epoch] * scale, precision)
            if epoch in by_bucket
            else None,
        }
        for epoch in window.bucket_epochs
    ]
    return {
        "id": chart_id,
        "title": title,
        "unit": unit,
        "kind": "lines",
        "series": [{"name": series_name, "color": color, "points": points}],
    }


def _build_instances(
    outcome: list[Mapping[str, Any]] | GcpHttpError,
    window: MetricsWindow,
    notes: list[str],
) -> tuple[dict[str, Any], dict[str, Any]]:
    if isinstance(outcome, GcpHttpError):
        notes.append(_chart_error_message("Instances", outcome))
        chart: dict[str, Any] = {
            "id": "instances",
            "title": "Instances",
            "unit": "instances",
            "kind": "lines",
            "series": [
                {"name": "Active", "color": "primary", "points": _null_points(window)},
                {"name": "Idle", "color": "secondary", "points": _null_points(window)},
            ],
            "error": outcome.message,
        }
        summary = {
            "id": "instances",
            "label": "Peak instances",
            "value": None,
            "unit": "instances",
        }
        return chart, summary

    by_state: dict[str, dict[int, int]] = {"active": {}, "idle": {}}
    for series in outcome:
        state = (_metric_label(series, "state") or "").lower()
        if state not in by_state:
            continue
        for end_epoch, raw_val in _iter_points(series):
            if window.start_epoch < end_epoch <= window.end_epoch:
                bucket_key = _snap_bucket(end_epoch, window)
                count = max(0, round(raw_val))
                by_state[state][bucket_key] = by_state[state].get(bucket_key, 0) + count

    active_pts: list[dict[str, Any]] = []
    idle_pts: list[dict[str, Any]] = []
    peak_instances: int | None = None

    for epoch in window.bucket_epochs:
        iso_time = _epoch_iso(epoch)
        act = by_state["active"].get(epoch)
        idl = by_state["idle"].get(epoch)
        if act is not None or idl is not None:
            total_inst = (act or 0) + (idl or 0)
            peak_instances = (
                total_inst if peak_instances is None else max(peak_instances, total_inst)
            )
        active_pts.append({"time": iso_time, "value": act})
        idle_pts.append({"time": iso_time, "value": idl})

    chart = {
        "id": "instances",
        "title": "Instances",
        "unit": "instances",
        "kind": "lines",
        "series": [
            {"name": "Active", "color": "primary", "points": active_pts},
            {"name": "Idle", "color": "secondary", "points": idle_pts},
        ],
    }
    summary = {
        "id": "instances",
        "label": "Peak instances",
        "value": peak_instances,
        "unit": "instances",
    }
    return chart, summary


def _collapse_numeric_series(
    series_list: Sequence[Mapping[str, Any]], window: MetricsWindow
) -> dict[int, float]:
    out: dict[int, float] = {}
    for series in series_list:
        for end_epoch, raw_val in _iter_points(series):
            if window.start_epoch < end_epoch <= window.end_epoch:
                bucket_key = _snap_bucket(end_epoch, window)
                out[bucket_key] = out.get(bucket_key, 0.0) + max(0.0, raw_val)
    return out


def _iter_points(series: Mapping[str, Any]) -> list[tuple[int, float]]:
    raw_points = series.get("points")
    if not isinstance(raw_points, list):
        return []
    parsed: list[tuple[int, float]] = []
    for pt in raw_points:
        if not isinstance(pt, Mapping):
            continue
        interval = pt.get("interval")
        end_str = interval.get("endTime") if isinstance(interval, Mapping) else None
        end_epoch = _parse_iso_epoch(end_str)
        val = _extract_point_value(pt.get("value"))
        if end_epoch is not None and val is not None:
            parsed.append((end_epoch, val))
    return parsed


def _extract_point_value(raw: Any) -> float | None:
    if not isinstance(raw, Mapping):
        return None
    if "doubleValue" in raw:
        v = raw["doubleValue"]
        if isinstance(v, int | float) and not isinstance(v, bool):
            return float(v)
    if "int64Value" in raw:
        v = raw["int64Value"]
        if isinstance(v, int) and not isinstance(v, bool):
            return float(v)
        if isinstance(v, str):
            try:
                return float(int(v))
            except ValueError:
                return None
    return None


def _metric_label(series: Mapping[str, Any], key: str) -> str | None:
    metric = series.get("metric")
    labels = metric.get("labels") if isinstance(metric, Mapping) else None
    val = labels.get(key) if isinstance(labels, Mapping) else None
    return val if isinstance(val, str) and val else None


def _snap_bucket(end_epoch: int, window: MetricsWindow) -> int:
    idx = (end_epoch - window.start_epoch - 1) // window.spec.bucket_seconds
    clamped = max(0, min(len(window.bucket_epochs) - 1, idx))
    return window.bucket_epochs[clamped]


def _null_points(window: MetricsWindow) -> list[dict[str, Any]]:
    return [{"time": _epoch_iso(epoch), "value": None} for epoch in window.bucket_epochs]


def _chart_error_message(title: str, err: GcpHttpError) -> str:
    if err.status_code == 403 or err.reason == "PERMISSION_DENIED":
        return f"Could not read {title} metrics: access denied (grant roles/monitoring.viewer)."
    return f"Could not read {title} metrics: {err.message}"


def _parse_iso_epoch(value: Any) -> int | None:
    if not isinstance(value, str) or not value:
        return None
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        dt = datetime.datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.UTC)
    return int(dt.timestamp())


def _epoch_iso(epoch: int) -> str:
    return datetime.datetime.fromtimestamp(epoch, datetime.UTC).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')
