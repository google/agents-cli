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

"""Target-agnostic core agent spend (`flow`) and month-to-date (`stock`) calculator."""

from __future__ import annotations

import contextvars
import datetime
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, TypeVar, cast

import click

from google.agents.cli._gcp_client import GcpClient, GcpHttpError
from google.agents.cli._local_repos import scan_local_workspace
from google.agents.cli._targets import CORE_TARGETS, target_supports
from google.agents.cli.deployments._gcp import (
    configured_catalog_projects,
    parse_resource_coordinates,
    remote_trajectories,
)
from google.agents.cli.hub.record_check import is_extension_target
from google.agents.cli.hub.records import list_catalog_records

from ._providers import prices_digest
from ._types import (
    PRICING_METADATA_SOURCE,
    SNAPSHOT_FALLBACK_CAVEAT,
    format_unpriced_models_caveat,
    parse_iso_datetime,
)

CORE_SPEND_TARGETS = frozenset(CORE_TARGETS)
_MAX_WORKERS = 6

_SOURCE_LABELS: dict[str, str] = {
    PRICING_METADATA_SOURCE: "Estimated · Cloud Billing catalog",
    "customer_override": "Estimated · Price override",
    "mixed": "Estimated · Mixed pricing",
    "reported": "Reported cost",
}
_READ_ERROR_PREFIXES = (
    "Access denied",
    "Could not read",
    "Could not resolve",
    "Cloud Trace read budget reached",
)

BasisKind = Literal["measured", "estimated", "reported", "unmeasured"]
SeriesReader = Callable[..., dict[str, Any]]
_T = TypeVar("_T")


@dataclass(frozen=True)
class CoreAgentTarget:
    """One core agent deployment or local checkout eligible for spend reads."""

    agent: str
    env: str | None = None
    target: str | None = None
    project: str | None = None
    region: str | None = None
    resource: str | None = None
    trajectories: str | None = None
    catalog_project: str | None = None
    billing_project: str | None = None
    cwd: Path | None = None
    user_config_dir: Path | None = None
    has_traces: bool | None = None
    repo: Path | None = None


@dataclass(frozen=True)
class SpendProvenance:
    """Pricing provenance distilled from a trace-series `cost` metadata block."""

    cost_source: str | None = None
    snapshot_date: str = ""
    assumptions: str = ""
    fallback: bool = False
    priced_turns: int = 0
    unpriced_turns: int = 0
    trace_source: str | None = None
    prices_digest: str = ""
    unpriced_models: tuple[str, ...] = ()


@dataclass(frozen=True)
class SpendBasis:
    """Attribution and estimation basis matching `fleet-metrics/v1` `$defs/basis`."""

    kind: BasisKind
    source: str = "pricing"
    label: str | None = None
    caveats: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"kind": self.kind, "source": self.source}
        if self.label:
            out["label"] = self.label
        if self.caveats:
            out["caveats"] = list(self.caveats)
        return out


@dataclass(frozen=True)
class SpendSeriesPoint:
    """One time-bucketed spend observation matching `fleet-metrics/v1` `$defs/seriesPoint`."""

    start: str
    value: float | None

    def to_dict(self) -> dict[str, Any]:
        return {"start": self.start, "value": self.value}


@dataclass(frozen=True)
class AgentSpendResult:
    """Range-windowed Spend (`flow`) and Month to date (`stock`) for one core target."""

    agent: str
    env: str | None
    target: str | None
    range_id: str
    spend_usd: float | None
    previous_spend_usd: float | None
    delta_usd: float | None
    spend_mtd_usd: float | None
    series: tuple[SpendSeriesPoint, ...]
    basis: SpendBasis
    mtd_basis: SpendBasis
    provenance: SpendProvenance | None = None
    mtd_provenance: SpendProvenance | None = None
    complete: bool = True
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class AgentSpikeWindow:
    """Trailing 24 h and 7 d spend totals for spend-spike evaluation."""

    agent: str
    env: str | None
    target: str | None
    spend_24h_usd: float | None
    spend_7d_usd: float | None
    daily_avg_7d_usd: float | None
    basis: SpendBasis
    provenance: SpendProvenance | None = None
    complete: bool = True
    notes: tuple[str, ...] = ()


def core_targets_from_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    catalog_project: str | None = None,
    billing_project: str | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
) -> tuple[CoreAgentTarget, ...]:
    """Extract deduplicated core-target descriptors from `agents-list/v1` rows."""
    out: list[CoreAgentTarget] = []
    seen: set[tuple[str, str, str, str]] = set()
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        if row.get("extension") or row.get("other_service"):
            continue
        if row.get("state") == "unlisted":
            continue
        agent = row.get("agent")
        target = row.get("target")
        if not isinstance(agent, str) or not agent.strip():
            continue
        if not isinstance(target, str) or target not in CORE_SPEND_TARGETS:
            continue
        if is_extension_target(target):
            continue

        env = _opt_str(row.get("env"))
        where = _opt_str(row.get("where"))
        project = _opt_str(row.get("project"))
        trajectories = _opt_str(row.get("trajectories"))
        if trajectories is None and env:
            from google.agents.cli.deployments._gcp import ResolvedDeployment
            from google.agents.cli.hub.fleet_snapshot import current_fleet_snapshot

            active = current_fleet_snapshot()
            if active is not None:
                peeked = active.peek_deployment(
                    agent,
                    env,
                    catalog_project=catalog_project,
                    resource=where if target != "none" else None,
                )
                if isinstance(peeked, ResolvedDeployment) and peeked.trajectories:
                    trajectories = peeked.trajectories

        if target == "local":
            repo_raw = _opt_str(row.get("repo")) or where
            key = (agent, "local", "local", repo_raw or "")
            if key in seen:
                continue
            seen.add(key)
            repo_path = Path(repo_raw) if repo_raw else None
            effective_cwd = cwd if cwd is not None else repo_path
            out.append(
                CoreAgentTarget(
                    agent=agent,
                    env="local",
                    target="local",
                    cwd=effective_cwd,
                    user_config_dir=user_config_dir,
                    repo=repo_path,
                )
            )
            continue

        eff_catalog = catalog_project or project or (where if target == "none" else None)
        resource = None if target == "none" else where
        region: str | None = _opt_str(row.get("region"))
        if resource and not project and target_supports(target, "live_status"):
            try:
                _, parsed_proj, parsed_reg, _, _ = parse_resource_coordinates(
                    resource,
                    fallback_project=eff_catalog,
                    fallback_region=region,
                    fallback_target=target,
                )
                project = project or parsed_proj
                region = region or parsed_reg
            except click.ClickException:
                pass
        key = (agent, env or "", target, resource or eff_catalog or "")
        if key in seen:
            continue
        seen.add(key)
        has_traces = row.get("has_traces")
        out.append(
            CoreAgentTarget(
                agent=agent,
                env=env,
                target=target,
                project=project,
                region=region,
                resource=resource,
                trajectories=trajectories,
                catalog_project=eff_catalog,
                billing_project=billing_project,
                user_config_dir=user_config_dir,
                has_traces=has_traces if isinstance(has_traces, bool) else None,
            )
        )
    return tuple(out)


def discover_core_targets(
    client: GcpClient,
    *,
    project: str | None = None,
    catalog_projects: Sequence[str] = (),
    agents: Sequence[str] = (),
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
    notes: list[str] | None = None,
) -> tuple[CoreAgentTarget, ...]:
    """Discover core agent deployments and local repos in scope."""
    sink = notes if notes is not None else []
    wanted = set(agents)
    out: list[CoreAgentTarget] = []
    seen: set[tuple[str, str, str, str]] = set()

    workspace = scan_local_workspace(cwd, user_config_dir)
    sink.extend(workspace.config_notes)
    for repo in workspace.repos:
        if wanted and repo.agent not in wanted:
            continue
        key = (repo.agent, "local", "local", str(repo.root))
        if key not in seen:
            seen.add(key)
            out.append(
                CoreAgentTarget(
                    agent=repo.agent,
                    env="local",
                    target="local",
                    cwd=repo.root,
                    user_config_dir=user_config_dir,
                )
            )

    homes = list(catalog_projects)
    if not homes:
        homes = configured_catalog_projects(
            explicit_catalog_project=project,
            user_config_dir=user_config_dir,
            notes=sink,
        )
    elif project and project not in homes:
        homes.append(project)

    if homes:
        try:
            records = list_catalog_records(client, homes, sink)
        except GcpHttpError as exc:
            if exc.status_code != 404:
                sink.append(f"Skipped catalog read: {exc.message}")
            records = []
        for rec in records:
            if wanted and rec.agent not in wanted:
                continue
            if rec.target not in CORE_SPEND_TARGETS or is_extension_target(rec.target):
                continue
            home = rec.home_project or homes[0]
            rec_proj = _opt_str(rec.raw.get("project")) or home
            resource = None if rec.target == "none" else rec.resource
            trajectories = remote_trajectories(rec.raw)
            key = (rec.agent, rec.env, rec.target, resource or home)
            if key in seen:
                continue
            seen.add(key)
            out.append(
                CoreAgentTarget(
                    agent=rec.agent,
                    env=rec.env,
                    target=rec.target,
                    project=rec_proj,
                    resource=resource,
                    trajectories=trajectories,
                    catalog_project=home,
                    user_config_dir=user_config_dir,
                    has_traces=bool(trajectories) if rec.target == "none" else None,
                )
            )

    discovered_agents = {t.agent for t in out}
    if project:
        for name in agents:
            if name in discovered_agents:
                continue
            out.append(
                CoreAgentTarget(
                    agent=name,
                    env=None,
                    target=None,
                    project=project,
                    catalog_project=project,
                    user_config_dir=user_config_dir,
                )
            )
    return tuple(out)


def compute_fleet_mtd_spend(
    client: GcpClient,
    targets: Sequence[CoreAgentTarget],
    *,
    now: datetime.datetime | None = None,
    series_reader: SeriesReader | None = None,
    max_workers: int = _MAX_WORKERS,
) -> tuple[AgentSpendResult, ...]:
    """Compute Month to date (`stock`) spend per core target without prior-window reads."""
    end = _utc_anchor(now)
    month_start = end.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    deduped = _dedupe_targets(targets)
    reader = series_reader or _default_series_reader

    def _one(target: CoreAgentTarget) -> AgentSpendResult:
        if (
            target.target == "none"
            and target.has_traces is False
            and not target.trajectories
        ):
            basis = SpendBasis(
                kind="unmeasured",
                source="pricing",
                label="Unmeasured · No trace source",
                caveats=("Agent has no trajectories configured.",),
            )
            return AgentSpendResult(
                agent=target.agent,
                env=target.env,
                target=target.target,
                range_id="mtd",
                spend_usd=None,
                previous_spend_usd=None,
                delta_usd=None,
                spend_mtd_usd=None,
                series=(),
                basis=basis,
                mtd_basis=basis,
            )
        notes: list[str] = []
        if end <= month_start:
            mtd_usd: float | None = 0.0
            mtd_basis = SpendBasis(
                kind="estimated",
                source="pricing",
                label="Estimated · Pricing (0 runs)",
            )
            mtd_prov: SpendProvenance | None = None
            mtd_complete = True
        else:
            mtd_usd, mtd_basis, mtd_prov, mtd_complete = _read_mtd_spend(
                reader,
                client,
                target,
                month_start=month_start,
                end=end,
                notes=notes,
            )
        return AgentSpendResult(
            agent=target.agent,
            env=target.env,
            target=target.target,
            range_id="mtd",
            spend_usd=None,
            previous_spend_usd=None,
            delta_usd=None,
            spend_mtd_usd=mtd_usd,
            series=(),
            basis=mtd_basis,
            mtd_basis=mtd_basis,
            mtd_provenance=mtd_prov,
            complete=mtd_complete,
            notes=tuple(dict.fromkeys(notes)),
        )

    return _parallel_map(_one, deduped, max_workers)


def _read_mtd_spend(
    reader: SeriesReader,
    client: GcpClient,
    target: CoreAgentTarget,
    *,
    month_start: datetime.datetime,
    end: datetime.datetime,
    notes: list[str],
) -> tuple[float | None, SpendBasis, SpendProvenance | None, bool]:
    mtd_bucket = _mtd_bucket(end - month_start)
    mtd_doc, mtd_err = _read_series(
        reader,
        client,
        target,
        since=_iso(month_start),
        until=_iso(end),
        bucket=mtd_bucket,
    )
    if mtd_err:
        notes.append(mtd_err)
    mtd_usd, _, _, mtd_basis, mtd_prov, mtd_complete = _interpret_range_doc(
        mtd_doc,
        start=month_start,
        err=mtd_err,
        notes=notes,
    )
    return mtd_usd, mtd_basis, mtd_prov, mtd_complete


def compute_agent_spike_windows(
    client: GcpClient,
    targets: Sequence[CoreAgentTarget],
    *,
    now: datetime.datetime | None = None,
    series_reader: SeriesReader | None = None,
    max_workers: int = _MAX_WORKERS,
) -> tuple[AgentSpikeWindow, ...]:
    """Compute trailing 24 h and 7 d spend per target in one hourly trace-series read."""
    end = _utc_anchor(now)
    week_start = end - datetime.timedelta(days=7)
    day_start = end - datetime.timedelta(hours=24)
    deduped = _dedupe_targets(targets)
    reader = series_reader or _default_series_reader

    def _one(target: CoreAgentTarget) -> AgentSpikeWindow:
        if (
            target.target == "none"
            and target.has_traces is False
            and not target.trajectories
        ):
            basis = SpendBasis(kind="unmeasured", source="pricing")
            return AgentSpikeWindow(
                agent=target.agent,
                env=target.env,
                target=target.target,
                spend_24h_usd=None,
                spend_7d_usd=None,
                daily_avg_7d_usd=None,
                basis=basis,
            )
        notes: list[str] = []
        doc, err = _read_series(
            reader,
            client,
            target,
            since=_iso(week_start),
            until=_iso(end),
            bucket="1h",
        )
        if err:
            notes.append(err)
        spend_7d, _, _, basis, prov, complete = _interpret_range_doc(
            doc, start=week_start, err=err, notes=notes
        )
        if spend_7d is None:
            return AgentSpikeWindow(
                agent=target.agent,
                env=target.env,
                target=target.target,
                spend_24h_usd=None,
                spend_7d_usd=None,
                daily_avg_7d_usd=None,
                basis=basis,
                provenance=prov,
                complete=complete,
                notes=tuple(dict.fromkeys(notes)),
            )
        spend_24h, _, _, _, _, _ = _interpret_range_doc(
            doc, start=day_start, err=err, notes=notes, skip_prior=True
        )
        daily_avg = round(spend_7d / 7.0, 6)
        return AgentSpikeWindow(
            agent=target.agent,
            env=target.env,
            target=target.target,
            spend_24h_usd=spend_24h if spend_24h is not None else 0.0,
            spend_7d_usd=spend_7d,
            daily_avg_7d_usd=daily_avg,
            basis=basis,
            provenance=prov,
            complete=complete,
            notes=tuple(dict.fromkeys(notes)),
        )

    return _parallel_map(_one, deduped, max_workers)


def _parallel_map(
    fn: Callable[[CoreAgentTarget], _T],
    targets: Sequence[CoreAgentTarget],
    max_workers: int,
) -> tuple[_T, ...]:
    if len(targets) <= 1 or max_workers <= 1:
        return tuple(fn(t) for t in targets)
    with ThreadPoolExecutor(max_workers=min(max_workers, len(targets))) as pool:
        futures = [pool.submit(contextvars.copy_context().run, fn, t) for t in targets]
        return tuple(cast(_T, f.result()) for f in futures)


def _default_series_reader(*args: Any, **kwargs: Any) -> dict[str, Any]:
    # Lazy import avoids circular import with `cmd_trace_series` and keeps CLI startup fast.
    from google.agents.cli.deployments.cmd_trace_series import deployment_trace_series

    kwargs.setdefault("cost_only", True)
    return deployment_trace_series(*args, **kwargs)


def _read_series(
    reader: SeriesReader,
    client: GcpClient,
    target: CoreAgentTarget,
    *,
    since: str,
    until: str,
    bucket: str,
) -> tuple[dict[str, Any] | None, str | None]:
    eff_resource = None if target.target == "none" else target.resource
    eff_project = target.project or (target.catalog_project if eff_resource else None)

    def _call(call_cwd: Path | None) -> dict[str, Any]:
        return reader(
            client,
            agent=target.agent,
            env=target.env,
            project=eff_project,
            region=target.region,
            target=target.target,
            resource=eff_resource,
            catalog_project=target.catalog_project,
            billing_project=target.billing_project,
            trajectories_override=target.trajectories,
            since=since,
            until=until,
            bucket=bucket,
            align="since",
            cwd=call_cwd,
            user_config_dir=target.user_config_dir,
        )

    try:
        doc = _call(target.cwd)
        if (
            target.target == "local"
            and target.repo is not None
            and target.cwd != target.repo
            and isinstance(doc, Mapping)
            and doc.get("location") is None
        ):
            doc = _call(target.repo)
        return doc, None
    except (click.ClickException, GcpHttpError, OSError, ValueError) as exc:
        return None, str(exc)


def _interpret_range_doc(
    doc: Mapping[str, Any] | None,
    *,
    start: datetime.datetime,
    err: str | None,
    notes: list[str],
    skip_prior: bool = False,
) -> tuple[
    float | None,
    float | None,
    tuple[SpendSeriesPoint, ...],
    SpendBasis,
    SpendProvenance | None,
    bool,
]:
    if doc is None:
        basis = SpendBasis(
            kind="unmeasured",
            source="pricing",
            label="Unmeasured",
            caveats=(err,) if err else (),
        )
        return None, None, (), basis, None, False

    raw_notes = [n for n in (doc.get("notes") or ()) if isinstance(n, str) and n]
    notes.extend(raw_notes)
    buckets = [b for b in (doc.get("buckets") or ()) if isinstance(b, Mapping)]
    complete = bool(doc.get("complete", True))
    trace_source = _opt_str(doc.get("source"))
    location = doc.get("location")
    cost_meta = doc.get("cost") if isinstance(doc.get("cost"), Mapping) else None

    curr_buckets: list[Mapping[str, Any]] = []
    prev_buckets: list[Mapping[str, Any]] = []
    for b in buckets:
        b_start = parse_iso_datetime(b.get("start"))
        if b_start is None:
            continue
        if b_start >= start:
            curr_buckets.append(b)
        elif not skip_prior:
            prev_buckets.append(b)

    total_turns = sum(_int_or_zero(b.get("turns")) for b in curr_buckets)
    prev_turns = sum(_int_or_zero(b.get("turns")) for b in prev_buckets)
    priced_turns = _int_or_zero(cost_meta.get("priced_turns")) if cost_meta else 0
    unpriced_turns = _int_or_zero(cost_meta.get("unpriced_turns")) if cost_meta else 0
    cost_source = _opt_str(cost_meta.get("source")) if cost_meta else None
    snapshot = str(cost_meta.get("snapshot") or "") if cost_meta else ""
    assumptions = str(cost_meta.get("assumptions") or "") if cost_meta else ""
    fallback = bool(cost_meta.get("fallback")) if cost_meta else False
    raw_unpriced = cost_meta.get("unpriced_models") if cost_meta else None
    unpriced_models = (
        tuple(
            sorted(
                {str(m).strip() for m in raw_unpriced if isinstance(m, str) and m.strip()}
            )
        )
        if isinstance(raw_unpriced, Sequence) and not isinstance(raw_unpriced, str)
        else ()
    )

    provenance = (
        SpendProvenance(
            cost_source=cost_source,
            snapshot_date=snapshot,
            assumptions=assumptions,
            fallback=fallback,
            priced_turns=priced_turns,
            unpriced_turns=unpriced_turns,
            trace_source=trace_source,
            prices_digest=prices_digest(),
            unpriced_models=unpriced_models,
        )
        if cost_meta is not None
        else None
    )

    read_error = _first_read_error(raw_notes)
    curr_costs = [_opt_float(b.get("cost_usd")) for b in curr_buckets]
    curr_priced = [c for c in curr_costs if c is not None]

    # No location means deployment/repo could not be resolved; read errors make 0 unreliable.
    if location is None or (read_error and not curr_priced):
        caveats = tuple(
            dict.fromkeys([*([read_error] if read_error else []), *raw_notes[:2]])
        )
        basis = SpendBasis(
            kind="unmeasured",
            source="pricing",
            label="Unmeasured",
            caveats=caveats,
        )
        return None, None, (), basis, provenance, complete

    if total_turns > 0 and not curr_priced:
        caveat = (
            next(
                (n for n in raw_notes if "Cost unavailable" in n or "gen_ai.usage" in n),
                None,
            )
            or "Turns in window lacked token usage or catalog pricing."
        )
        unmeasured_caveats: list[str] = [caveat]
        if unpriced_caveat := format_unpriced_models_caveat(unpriced_models):
            unmeasured_caveats.append(unpriced_caveat)
        basis = SpendBasis(
            kind="unmeasured",
            source="pricing",
            label="Unmeasured · No priced turns",
            caveats=tuple(dict.fromkeys(unmeasured_caveats)),
        )
        return None, None, (), basis, provenance, complete

    curr_spend = round(sum(curr_priced), 6) if curr_priced else 0.0

    prev_spend: float | None = None
    if not skip_prior and prev_buckets:
        prev_costs = [_opt_float(b.get("cost_usd")) for b in prev_buckets]
        prev_priced = [c for c in prev_costs if c is not None]
        if prev_priced:
            prev_spend = round(sum(prev_priced), 6)
        elif prev_turns == 0 and not read_error:
            prev_spend = 0.0

    series = tuple(
        SpendSeriesPoint(
            start=str(b["start"]),
            value=(
                _opt_float(b.get("cost_usd"))
                if _opt_float(b.get("cost_usd")) is not None
                else (0.0 if _int_or_zero(b.get("turns")) == 0 else None)
            ),
        )
        for b in curr_buckets
        if isinstance(b.get("start"), str)
    )

    basis_kind: BasisKind = "reported" if cost_source == "reported" else "estimated"
    base_label = _SOURCE_LABELS.get(
        cost_source or "",
        "Estimated · Pricing (0 runs)"
        if total_turns == 0
        else "Estimated · Vertex AI pricing",
    )
    if snapshot and basis_kind == "estimated":
        base_label = f"{base_label} ({snapshot})"

    caveats_list: list[str] = []
    if unpriced_turns > 0:
        total_seen = priced_turns + unpriced_turns
        caveats_list.append(
            f"{unpriced_turns} of {total_seen} turns had unpriced models."
        )
    if unpriced_caveat := format_unpriced_models_caveat(unpriced_models):
        caveats_list.append(unpriced_caveat)
    if fallback:
        caveats_list.append(SNAPSHOT_FALLBACK_CAVEAT)
    if not complete:
        caveats_list.append(
            "Trace read reached its page cap; earlier spend may undercount."
        )
    if assumptions:
        caveats_list.append(assumptions)

    basis = SpendBasis(
        kind=basis_kind,
        source="pricing",
        label=base_label,
        caveats=tuple(dict.fromkeys(caveats_list)),
    )
    return curr_spend, prev_spend, series, basis, provenance, complete


def _dedupe_targets(targets: Sequence[CoreAgentTarget]) -> list[CoreAgentTarget]:
    out: list[CoreAgentTarget] = []
    seen: set[tuple[str, str, str, str, str]] = set()
    for t in targets:
        key = (
            t.agent,
            t.env or "",
            t.target or "",
            t.resource or t.trajectories or t.catalog_project or "",
            str(t.cwd or ""),
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(t)
    return out


def _mtd_bucket(elapsed: datetime.timedelta) -> str:
    seconds = elapsed.total_seconds()
    if seconds < 3600:
        return "1m"
    if seconds < 86400:
        return "1h"
    return "1d"


def _utc_anchor(now: datetime.datetime | None) -> datetime.datetime:
    if now is None:
        return datetime.datetime.now(datetime.UTC).replace(microsecond=0)
    dt = (
        now.replace(tzinfo=datetime.UTC)
        if now.tzinfo is None
        else now.astimezone(datetime.UTC)
    )
    return dt.replace(microsecond=0)


def _iso(dt: datetime.datetime) -> str:
    return (
        dt.astimezone(datetime.UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    )


def _first_read_error(notes: Sequence[str]) -> str | None:
    for note in notes:
        if any(note.startswith(prefix) for prefix in _READ_ERROR_PREFIXES):
            return note
    return None


def _opt_str(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _opt_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _int_or_zero(value: Any) -> int:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return 0
