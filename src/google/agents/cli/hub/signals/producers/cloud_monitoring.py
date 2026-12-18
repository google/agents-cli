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

"""Firing Cloud Monitoring alerts on core deployments.

Error rate and latency breach only through Cloud Monitoring alert policies: the
hub never computes its own SLO breach. For each project a Cloud Run or Agent
Runtime row names, it lists the open alert incidents as the signed-in person
(`GET v3/projects/{p}/alerts?filter=state="OPEN"`) and attributes each to one
agent: a policy agents-cli manages names it (`userLabels.agent`); otherwise the
incident's resource (`cloud_run_revision` service name, Agent Runtime engine
id) must match a row's resource. An incident no row matches is skipped and
counted in a note. One signal per incident, so a new incident is open again.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, cast
from urllib.parse import quote

import click

from google.agents.cli._gcp_client import GcpHttpError
from google.agents.cli._targets import ALERTED_TARGETS
from google.agents.cli.deployments._alert_presets import (
    PRESET_ERROR_RATE,
    PRESET_LABEL_KEY,
    PRESET_LATENCY_P95,
)
from google.agents.cli.hub.contracts import (
    RequirementHow,
    SignalEvidence,
    SignalLinks,
    SignalProducer,
    SignalRecord,
    SignalScope,
    SignalSeverity,
    SourceRequirement,
)
from google.agents.cli.hub.signals.base import (
    MAX_REASON,
    MAX_TITLE,
    StaticProducer,
    agent_route,
    is_time,
    one_line,
)
from google.agents.cli.hub.signals.context import (
    ProducerContext,
    ProducerError,
    iso,
    signal_id,
)

SOURCE_ID = "cloud_monitoring"
KIND = "cloud-monitoring.alert"
MONITORING_API_BASE = "https://monitoring.googleapis.com/v3"
MAX_PAGES = 5
PAGE_SIZE = 200
_SEVERITY = {"CRITICAL": "critical", "ERROR": "high", "WARNING": "medium"}
_ENGINE_RESOURCE = "aiplatform.googleapis.com/ReasoningEngine"
_PRESET_TO_METRIC: Mapping[str, str] = {
    PRESET_ERROR_RATE: "error_rate",
    PRESET_LATENCY_P95: "latency_p95",
}

REQUIREMENTS = (
    SourceRequirement(
        kind="api",
        id="monitoring.googleapis.com",
        label="Cloud Monitoring API on each agent's project",
        satisfied=True,
        who="project_admin",
        how=RequirementHow(
            command="gcloud services enable monitoring.googleapis.com",
            docs_url="https://cloud.google.com/monitoring/api/enable-api",
        ),
        self_serve=True,
    ),
    SourceRequirement(
        kind="iam_role",
        id="roles/monitoring.alertViewer",
        label="Monitoring AlertViewer on each agent's project",
        satisfied=True,
        who="project_admin",
        how=RequirementHow(docs_url="https://cloud.google.com/monitoring/access-control"),
    ),
)


class CloudMonitoringProducer(StaticProducer):
    """Open alert incidents, read as the person; a refusal is reported, never raised past the feed.

    Requirements are declared satisfied and checked by reading: a disabled API
    or a missing role turns into `ProducerError` from `poll`.
    """

    source_id = SOURCE_ID
    category = "reliability"
    requirements = REQUIREMENTS
    emits_kinds = frozenset({KIND})
    emits_classes = frozenset()

    def __init__(self, context: ProducerContext) -> None:
        self._context = context
        self.notes: list[str] = []

    def poll(self, scope: SignalScope) -> Sequence[SignalRecord]:
        rows = [
            r
            for r in self._context.deployed_rows()
            if r.get("target") in ALERTED_TARGETS
            and (not scope.agents or r.get("agent") in scope.agents)
        ]
        client = self._context.client
        if not rows or client is None:
            return []
        by_project: dict[str, list[Mapping[str, Any]]] = {}
        for row in rows:
            by_project.setdefault(str(row["project"]), []).append(row)
        records: list[SignalRecord] = []
        failures: list[ProducerError] = []
        skipped = 0
        now = iso(self._context.now)
        for project, project_rows in by_project.items():
            try:
                alerts = _open_alerts(client, project)
            except ProducerError as e:
                failures.append(e)
                continue
            for alert in alerts:
                row = _attribute(alert, project_rows)
                if row is None:
                    skipped += 1
                    continue
                records.append(_signal(alert, row, project, now))
        if failures and len(failures) == len(by_project):
            raise failures[0]
        self.notes += [f"Cloud Monitoring: {e.note}" for e in failures]
        if skipped:
            self.notes.append(
                f"Skipped {skipped} open Cloud Monitoring "
                f"{'alert that names' if skipped == 1 else 'alerts that name'} "
                "no agent in ACC."
            )
        return records


def _open_alerts(client: Any, project: str) -> list[Mapping[str, Any]]:
    url = f"{MONITORING_API_BASE}/projects/{quote(project, safe='')}/alerts"
    params: dict[str, Any] = {"filter": 'state="OPEN"', "pageSize": PAGE_SIZE}
    alerts: list[Mapping[str, Any]] = []
    for _ in range(MAX_PAGES):
        try:
            page = client.get_json(project, url, params=params)
        except GcpHttpError as e:
            raise _refusal(e, project) from e
        except click.ClickException as e:
            raise ProducerError("no_access", e.format_message()) from e
        listed = page.get("alerts") if isinstance(page, Mapping) else None
        alerts += [a for a in listed or [] if isinstance(a, Mapping)]
        token = page.get("nextPageToken") if isinstance(page, Mapping) else None
        if not isinstance(token, str) or not token:
            break
        params = {**params, "pageToken": token}
    return [a for a in alerts if a.get("state", "OPEN") == "OPEN"]


def _refusal(error: GcpHttpError, project: str) -> ProducerError:
    if error.is_service_disabled:
        return ProducerError(
            "needs_setup", f"Turn on the Cloud Monitoring API in {project}."
        )
    if error.status_code == 403:
        return ProducerError(
            "no_access",
            f"You need roles/monitoring.alertViewer in {project} to see its alerts.",
        )
    return ProducerError(
        "unavailable", f"Could not list alerts in {project}: {error.message}"
    )


def _attribute(
    alert: Mapping[str, Any], rows: Sequence[Mapping[str, Any]]
) -> Mapping[str, Any] | None:
    """The one row the incident is about, or None."""
    policy = _mapping(alert.get("policy"))
    labels = _mapping(policy.get("userLabels"))
    named = labels.get("agent")
    if isinstance(named, str) and named:
        env = labels.get("env")
        matches = [r for r in rows if r.get("agent") == named]
        exact = [r for r in matches if env and r.get("env") == env]
        if exact or matches:
            return (exact or matches)[0]
    resource = _mapping(alert.get("resource"))
    kind, values = resource.get("type"), _mapping(resource.get("labels"))
    if kind == "cloud_run_revision":
        suffix = f"/services/{values.get('service_name')}"
        target = "cloud_run"
    elif kind == _ENGINE_RESOURCE:
        suffix = f"/reasoningEngines/{values.get('reasoning_engine_id')}"
        target = "agent_runtime"
    else:
        return None
    matches = [
        r
        for r in rows
        if r.get("target") == target and str(r.get("where", "")).endswith(suffix)
    ]
    return matches[0] if len(matches) == 1 else None


def _evidence_for(policy: Mapping[str, Any], raw_metric: object) -> SignalEvidence | None:
    """Canonical `fleet-metrics/v1` metric id only when declared by policy `preset` label."""
    raw = raw_metric if isinstance(raw_metric, str) and raw_metric else None
    preset = _mapping(policy.get("userLabels")).get(PRESET_LABEL_KEY)
    canonical: str | None = (
        _PRESET_TO_METRIC.get(preset) if isinstance(preset, str) else None
    )
    if canonical is None:
        return SignalEvidence(metric=raw) if raw is not None else None
    detail = raw if raw is not None and raw != canonical else None
    return SignalEvidence(metric=canonical, detail=detail)


def _signal(
    alert: Mapping[str, Any], row: Mapping[str, Any], project: str, now: str
) -> SignalRecord:
    policy = _mapping(alert.get("policy"))
    agent, env = str(row["agent"]), row.get("env")
    name = str(alert.get("name") or "")
    alert_id = name.rsplit("/", 1)[-1] if name else ""
    title = policy.get("displayName") or "Cloud Monitoring alert"
    opened = alert.get("openTime")
    opened = opened if isinstance(opened, str) and is_time(opened) else None
    env_text = f" ({env})" if isinstance(env, str) and env else ""
    since = f" since {opened}" if opened else ""
    evidence = _evidence_for(policy, _mapping(alert.get("metric")).get("type"))
    return SignalRecord(
        id=signal_id(KIND, project, alert_id or policy.get("name"), agent),
        agent=agent,
        env=env if isinstance(env, str) and env else None,
        category="reliability",
        kind=KIND,
        severity=cast(
            "SignalSeverity", _SEVERITY.get(str(policy.get("severity", "")), "high")
        ),
        title=one_line(f"{agent}: {title}", MAX_TITLE),
        reason=one_line(f"Alert open on {agent}{env_text}{since}.", MAX_REASON),
        links=SignalLinks(
            fix_route=agent_route(agent, "monitoring"),
            console_url=(
                f"https://console.cloud.google.com/monitoring/alerting/alerts/"
                f"{quote(alert_id, safe='')}?project={quote(project, safe='')}"
                if alert_id
                else f"https://console.cloud.google.com/monitoring/alerting?project="
                f"{quote(project, safe='')}"
            ),
        ),
        source=SOURCE_ID,
        first_seen=opened or now,
        last_seen=now,
        evidence=evidence,
    )


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def producers(context: ProducerContext) -> Sequence[SignalProducer]:
    return (CloudMonitoringProducer(context),)
