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

"""Shared Cloud Run and Vertex AI Agent Runtime live status helpers.

Used by both `agents-cli deployments list` and `agents-cli hub agents list` so
live health, timestamps, endpoint URL, active revision, console deep links, and
404/403 probe classification come from one framework-agnostic source of truth.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

import click

from google.agents.cli._text import FREE_TEXT_CONTROL_CHARS_RUN
from google.agents.cli.deployments._gcp import (
    GcpClient,
    GcpHttpError,
    parse_resource_coordinates,
)

CLOUD_RUN_API_BASE = "https://run.googleapis.com/v2"
_CLOUD_RUN_SERVICE_RE = re.compile(
    r"^projects/([^/]+)/locations/([^/]+)/services/([^/]+)$"
)

ListOutcome = Literal["ok", "forbidden", "unavailable"]

MISSING_CLOUD_RUN_HINT = "roles/run.viewer"
MISSING_AGENT_RUNTIME_HINT = "roles/aiplatform.viewer"
MISSING_AGENT_RUNTIME_QUERY_HINT = "roles/aiplatform.user"

MISSING_CLOUD_RUN_REASON = "Deployment missing in Cloud Run"
MISSING_AGENT_RUNTIME_REASON = "Deployment missing in Vertex AI Agent Runtime"
FAILED_CLOUD_RUN_REASON = "Revision failed readiness check"
FAILED_AGENT_RUNTIME_REASON = "Agent Runtime deployment failed"

AGENT_SPEC_KEYS = ("packageSpec", "sourceCodeSpec", "containerSpec")
_MAX_REASON_LEN = 120
DEPLOYING_STALE_SECONDS = 1200


@dataclass(frozen=True)
class ReconciledDeployState:
    """Reconciled state when a catalog record carries `deploy_state`."""

    state: str
    you_can: list[str]
    attention: str | None = None
    last_deploy_status: str | None = None
    deploy_state_override: str | None = None


def parse_iso_utc(raw: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp into UTC, returning None when invalid."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def is_stale_deploying(
    deploy_started_at: str | None, *, now: datetime | None = None
) -> bool:
    """Whether an in-flight `deploying` record exceeded the stale window."""
    started = parse_iso_utc(deploy_started_at)
    if started is None:
        return True
    current = now if now is not None else datetime.now(tz=UTC)
    return (current - started).total_seconds() > DEPLOYING_STALE_SECONDS


def reconcile_deploy_state(
    *,
    target: str,
    deploy_state: str | None,
    deploy_started_at: str | None,
    deploy_error: str | None,
    live: LiveResourceStatus | None,
    serving_state: str,
    now: datetime | None = None,
) -> ReconciledDeployState | None:
    """Combine record `deploy_state` with live GCP status for list rows."""
    if deploy_state == "deploying":
        started = parse_iso_utc(deploy_started_at)
        live_updated = parse_iso_utc(live.update_time) if live is not None else None
        if (
            live is not None
            and live.state == "serving"
            and started is not None
            and live_updated is not None
            and live_updated > started
        ):
            return ReconciledDeployState(
                state=serving_state,
                you_can=["view", "chat"],
                deploy_state_override="ready",
            )
        stale = is_stale_deploying(deploy_started_at, now=now)
        if (
            live is not None
            and live.state == "failed"
            and (
                stale
                or (
                    started is not None
                    and live_updated is not None
                    and live_updated >= started
                )
            )
        ):
            return ReconciledDeployState(
                state="failed",
                you_can=["view"],
                last_deploy_status="failed",
                attention=concise_reason(
                    live.failure_reason, fallback=failed_reason_for_target(target)
                ),
            )
        if stale and (live is None or live.state != "updating"):
            if live is not None and live.state not in ("missing", "unknown"):
                return None
            return ReconciledDeployState(
                state="failed",
                you_can=["view"],
                last_deploy_status="failed",
                attention="Deploy timed out or did not finish.",
            )
        return ReconciledDeployState(state="deploying", you_can=["view"])

    if deploy_state == "failed":
        if live is not None and live.state == "serving":
            return ReconciledDeployState(
                state=serving_state,
                you_can=["view", "chat"],
                last_deploy_status="failed",
                attention=concise_reason(
                    deploy_error, fallback=failed_reason_for_target(target)
                ),
            )
        return ReconciledDeployState(
            state="failed",
            you_can=["view"],
            last_deploy_status="failed",
            attention=concise_reason(
                deploy_error or (live.failure_reason if live is not None else None),
                fallback=failed_reason_for_target(target),
            ),
        )
    return None


@dataclass(frozen=True)
class LiveResourceStatus:
    """Live metadata and readiness state for a Cloud Run or Agent Runtime resource."""

    target: str
    project: str
    region: str
    resource: str
    state: str
    console_url: str | None = None
    url: str | None = None
    create_time: str | None = None
    update_time: str | None = None
    active_revision: str | None = None
    failure_reason: str | None = None
    missing_role_hint: str | None = None
    display_name: str | None = None
    framework: str | None = None
    identity: str | None = None
    labels: Mapping[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "project": self.project,
            "region": self.region,
            "resource": self.resource,
            "state": self.state,
            "console_url": self.console_url,
            "url": self.url,
            "create_time": self.create_time,
            "update_time": self.update_time,
            "active_revision": self.active_revision,
            "failure_reason": self.failure_reason,
            "missing_role_hint": self.missing_role_hint,
            "display_name": self.display_name,
            "framework": self.framework,
            "identity": self.identity,
            "labels": dict(self.labels),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> LiveResourceStatus | None:
        target = opt_str(raw.get("target"))
        project = opt_str(raw.get("project"))
        region = opt_str(raw.get("region"))
        resource = opt_str(raw.get("resource"))
        state = opt_str(raw.get("state"))
        if not (target and project and region and resource and state):
            return None
        return cls(
            target=target,
            project=project,
            region=region,
            resource=resource,
            state=state,
            console_url=opt_str(raw.get("console_url")),
            url=opt_str(raw.get("url")),
            create_time=opt_str(raw.get("create_time")),
            update_time=opt_str(raw.get("update_time")),
            active_revision=opt_str(raw.get("active_revision")),
            failure_reason=opt_str(raw.get("failure_reason")),
            missing_role_hint=opt_str(raw.get("missing_role_hint")),
            display_name=opt_str(raw.get("display_name")),
            framework=opt_str(raw.get("framework")),
            identity=_normalize_identity(opt_str(raw.get("identity"))),
            labels=str_dict(raw.get("labels")),
        )


def cloud_run_console_url(project: str, region: str, service: str) -> str:
    return (
        f"https://console.cloud.google.com/run/detail/{region}/{service}/metrics"
        f"?project={project}"
    )


def agent_runtime_console_url(project: str, region: str, engine_id: str) -> str:
    return (
        f"https://console.cloud.google.com/vertex-ai/agents/agent-engines/"
        f"locations/{region}/agent-engines/{engine_id}?project={project}"
    )


def resource_console_url(
    target: str, project: str, region: str, short_name: str
) -> str | None:
    if target == "cloud_run":
        return cloud_run_console_url(project, region, short_name)
    if target == "agent_runtime":
        return agent_runtime_console_url(project, region, short_name)
    return None


def missing_role_for_target(target: str) -> str:
    return MISSING_CLOUD_RUN_HINT if target == "cloud_run" else MISSING_AGENT_RUNTIME_HINT


def missing_reason_for_target(target: str) -> str:
    return (
        MISSING_CLOUD_RUN_REASON
        if target == "cloud_run"
        else MISSING_AGENT_RUNTIME_REASON
    )


def failed_reason_for_target(target: str) -> str:
    return (
        FAILED_CLOUD_RUN_REASON if target == "cloud_run" else FAILED_AGENT_RUNTIME_REASON
    )


def concise_reason(text: str | None, *, fallback: str) -> str:
    """Normalize a failure/attention reason to one clean line of at most 120 characters."""
    cleaned = FREE_TEXT_CONTROL_CHARS_RUN.sub(" ", text or "").strip()
    cleaned = re.sub(r" {2,}", " ", cleaned)
    if not cleaned:
        return fallback
    if len(cleaned) <= _MAX_REASON_LEN:
        return cleaned
    return f"{cleaned[: _MAX_REASON_LEN - 3].rstrip()}..."


_CLOUD_RUN_LIST_FIELDS = (
    "services(name,uri,reconciling,terminalCondition,conditions,"
    "latestReadyRevision,trafficStatuses,traffic,createTime,updateTime,labels,"
    "template(serviceAccount)),"
    "nextPageToken"
)
_AR_LIST_FIELDS = (
    "reasoningEngines(name,displayName,createTime,updateTime,labels,"
    "spec(agentFramework,packageSpec,sourceCodeSpec,containerSpec,"
    "serviceAccount,identityType)),"
    "nextPageToken"
)


def fetch_cloud_run_services(
    client: GcpClient,
    project: str,
    region: str | None,
    notes: list[str],
) -> tuple[list[Mapping[str, Any]], ListOutcome]:
    """List Cloud Run v2 services in `project` (`locations/-` when `region` is None)."""
    loc = region or "-"
    url = f"{CLOUD_RUN_API_BASE}/projects/{project}/locations/{loc}/services"
    services: list[Mapping[str, Any]] = []
    page_token: str | None = None
    while True:
        params: dict[str, Any] = {"pageSize": 100, "fields": _CLOUD_RUN_LIST_FIELDS}
        if page_token:
            params["pageToken"] = page_token
        try:
            payload = client.get_json(project, url, params=params)
        except GcpHttpError as exc:
            if exc.status_code == 403:
                notes.append(
                    f"Cannot list Cloud Run services in project {project} "
                    f"(grant {MISSING_CLOUD_RUN_HINT})."
                )
                return [], "forbidden"
            if exc.status_code != 404:
                notes.append(f"Cloud Run list failed in {project}: {exc.message}")
            return [], "unavailable"
        except click.ClickException as exc:
            notes.append(f"Cloud Run list failed in {project}: {exc.message}")
            return [], "unavailable"
        batch = payload.get("services") if isinstance(payload, Mapping) else None
        if isinstance(batch, list):
            services.extend(s for s in batch if isinstance(s, Mapping))
        next_tok = payload.get("nextPageToken") if isinstance(payload, Mapping) else None
        if not isinstance(next_tok, str) or not next_tok:
            break
        page_token = next_tok
    return services, "ok"


def fetch_reasoning_engines(
    client: GcpClient,
    project: str,
    region: str,
    notes: list[str],
) -> tuple[list[Mapping[str, Any]], ListOutcome]:
    """List Vertex AI Agent Runtime `ReasoningEngine` resources in `(project, region)`."""
    url = (
        f"https://{region}-aiplatform.googleapis.com/v1/"
        f"projects/{project}/locations/{region}/reasoningEngines"
    )
    engines: list[Mapping[str, Any]] = []
    page_token: str | None = None
    while True:
        params: dict[str, Any] = {"pageSize": 100, "fields": _AR_LIST_FIELDS}
        if page_token:
            params["pageToken"] = page_token
        try:
            payload = client.get_json(project, url, params=params)
        except GcpHttpError as exc:
            if exc.status_code == 403:
                notes.append(
                    f"Cannot list Agent Runtime engines in {project}/{region} "
                    f"(grant {MISSING_AGENT_RUNTIME_HINT})."
                )
                return [], "forbidden"
            if exc.status_code != 404:
                notes.append(
                    f"Agent Runtime list failed in {project}/{region}: {exc.message}"
                )
            return [], "unavailable"
        except click.ClickException as exc:
            notes.append(
                f"Agent Runtime list failed in {project}/{region}: {exc.message}"
            )
            return [], "unavailable"
        batch = payload.get("reasoningEngines") if isinstance(payload, Mapping) else None
        if isinstance(batch, list):
            engines.extend(e for e in batch if isinstance(e, Mapping))
        next_tok = payload.get("nextPageToken") if isinstance(payload, Mapping) else None
        if not isinstance(next_tok, str) or not next_tok:
            break
        page_token = next_tok
    return engines, "ok"


def fetch_runtime_revisions(
    client: GcpClient,
    project: str,
    region: str,
    engine_resource: str,
) -> list[Mapping[str, Any]] | None:
    """Read v1beta1 `runtimeRevisions` for an engine, or None when unavailable."""
    url = (
        f"https://{region}-aiplatform.googleapis.com/v1beta1/"
        f"{engine_resource}/runtimeRevisions"
    )
    try:
        payload = client.get_json(project, url, params={"pageSize": 10})
    except (GcpHttpError, click.ClickException):
        return None
    revs = (
        payload.get("reasoningEngineRuntimeRevisions")
        if isinstance(payload, Mapping)
        else None
    )
    if not isinstance(revs, list):
        return []
    return [r for r in revs if isinstance(r, Mapping)]


def check_reasoning_engine_query_permission(
    client: GcpClient,
    project: str,
    region: str,
    engine_resource: str,
) -> bool:
    url = (
        f"https://{region}-aiplatform.googleapis.com/v1/"
        f"{engine_resource}:testIamPermissions"
    )
    wanted = ["aiplatform.reasoningEngines.get", "aiplatform.reasoningEngines.query"]
    try:
        payload = client.post_json(project, url, json_body={"permissions": wanted})
    except (GcpHttpError, click.ClickException):
        # When testIamPermissions is unavailable, assume queryable unless proven denied.
        return True
    granted = payload.get("permissions") if isinstance(payload, Mapping) else None
    if not isinstance(granted, list):
        return False
    return "aiplatform.reasoningEngines.query" in granted


def cloud_run_live_state_and_reason(
    svc: Mapping[str, Any],
) -> tuple[str, str | None]:
    if svc.get("reconciling") is True:
        return "updating", None
    term = svc.get("terminalCondition")
    if isinstance(term, Mapping):
        cond_state = str(term.get("state") or "")
        if cond_state == "CONDITION_SUCCEEDED":
            return "serving", None
        if cond_state in ("CONDITION_PENDING", "CONDITION_RECONCILING"):
            return "updating", None
        if cond_state == "CONDITION_FAILED":
            return "failed", concise_reason(
                opt_str(term.get("message")) or opt_str(term.get("reason")),
                fallback=FAILED_CLOUD_RUN_REASON,
            )
    conditions = svc.get("conditions")
    if isinstance(conditions, list):
        for cond in conditions:
            if isinstance(cond, Mapping) and cond.get("type") == "Ready":
                st = str(cond.get("state") or cond.get("status") or "")
                if st in ("CONDITION_SUCCEEDED", "True"):
                    return "serving", None
                if st in ("CONDITION_FAILED", "False"):
                    return "failed", concise_reason(
                        opt_str(cond.get("message")) or opt_str(cond.get("reason")),
                        fallback=FAILED_CLOUD_RUN_REASON,
                    )
                return "updating", None
    return ("serving", None) if svc.get("latestReadyRevision") else ("unknown", None)


def cloud_run_active_revision(svc: Mapping[str, Any]) -> str | None:
    latest_ready = short_name(svc.get("latestReadyRevision"))
    raw_traffic = svc.get("trafficStatuses") or svc.get("traffic")
    if isinstance(raw_traffic, list):
        best_rev: str | None = None
        best_pct = 0
        for item in raw_traffic:
            if not isinstance(item, Mapping):
                continue
            rev = short_name(item.get("revision")) or latest_ready
            pct = item.get("percent")
            if rev and isinstance(pct, int) and pct > best_pct:
                best_pct = pct
                best_rev = rev
        if best_rev:
            return best_rev
    return latest_ready


def cloud_run_live_status(
    project: str, svc: Mapping[str, Any]
) -> LiveResourceStatus | None:
    raw_name = svc.get("name")
    if not isinstance(raw_name, str) or "/services/" not in raw_name:
        return None
    match = _CLOUD_RUN_SERVICE_RE.match(raw_name)
    if match:
        _, reg, short = match.groups()
        full_res = raw_name
    else:
        _, _, reg, full_res, short = parse_resource_coordinates(
            raw_name, fallback_project=project, fallback_target="cloud_run"
        )
    state, failure_reason = cloud_run_live_state_and_reason(svc)
    tmpl = svc.get("template")
    identity = (
        _normalize_identity(opt_str(tmpl.get("serviceAccount")))
        if isinstance(tmpl, Mapping)
        else None
    )
    return LiveResourceStatus(
        target="cloud_run",
        project=project,
        region=reg,
        resource=full_res,
        state=state,
        console_url=cloud_run_console_url(project, reg, short),
        url=opt_str(svc.get("uri")),
        create_time=opt_str(svc.get("createTime")),
        update_time=opt_str(svc.get("updateTime")),
        active_revision=cloud_run_active_revision(svc),
        failure_reason=failure_reason,
        identity=identity,
        labels=str_dict(svc.get("labels")),
    )


def agent_runtime_live_state_and_reason(
    revisions: Sequence[Mapping[str, Any]] | None,
    *,
    has_code_spec: bool,
    engine: Mapping[str, Any] | None = None,
) -> tuple[str, str | None, str | None]:
    """Return `(state, active_revision, failure_reason)` for a ReasoningEngine."""
    if revisions:
        ordered = sorted(
            revisions, key=lambda r: str(r.get("createTime") or ""), reverse=True
        )
        active_rev: str | None = None
        failed_msg: str | None = None
        states: list[str] = []
        for rev in ordered:
            st = str(rev.get("state") or "")
            states.append(st)
            if st == "ACTIVE" and active_rev is None:
                active_rev = short_name(rev.get("name"))
            if st == "FAILED" and failed_msg is None:
                err = rev.get("error")
                if isinstance(err, Mapping):
                    failed_msg = opt_str(err.get("message"))
                elif isinstance(err, str):
                    failed_msg = opt_str(err)
        if "ACTIVE" in states:
            return "serving", active_rev, None
        if "CREATING" in states or "STATE_UNSPECIFIED" in states:
            return "updating", None, None
        if "FAILED" in states:
            return (
                "failed",
                None,
                concise_reason(failed_msg, fallback=FAILED_AGENT_RUNTIME_REASON),
            )
        return "unknown", None, None

    if isinstance(engine, Mapping):
        eng_state = str(engine.get("state") or "").upper()
        eng_err = engine.get("error")
        err_msg = (
            opt_str(eng_err.get("message"))
            if isinstance(eng_err, Mapping)
            else opt_str(eng_err)
        )
        if eng_state == "FAILED" or (err_msg and eng_state not in ("ACTIVE", "SERVING")):
            return (
                "failed",
                None,
                concise_reason(err_msg, fallback=FAILED_AGENT_RUNTIME_REASON),
            )
        if eng_state in ("CREATING", "UPDATING", "RECONCILING", "PENDING"):
            return "updating", None, None
        if eng_state in ("ACTIVE", "SERVING"):
            return "serving", None, None

    # When revisions was not probed (None), an existing ReasoningEngine is serving;
    # when probed and empty ([]), preserve cmd_list's code-spec distinction.
    if revisions is None:
        return "serving", None, None
    return ("serving", None, None) if has_code_spec else ("unknown", None, None)


def agent_runtime_live_status(
    project: str,
    region: str,
    engine: Mapping[str, Any],
    *,
    revisions: Sequence[Mapping[str, Any]] | None = None,
    known_agent: bool = False,
) -> LiveResourceStatus | None:
    raw_name = engine.get("name")
    if not isinstance(raw_name, str) or "/reasoningEngines/" not in raw_name:
        return None
    engine_id = raw_name.rsplit("/", 1)[-1]
    raw_spec = engine.get("spec")
    spec = raw_spec if isinstance(raw_spec, Mapping) else {}
    has_code_spec = known_agent or any(bool(spec.get(k)) for k in AGENT_SPEC_KEYS)
    state, active_rev, failure_reason = agent_runtime_live_state_and_reason(
        revisions, has_code_spec=has_code_spec, engine=engine
    )
    return LiveResourceStatus(
        target="agent_runtime",
        project=project,
        region=region,
        resource=raw_name,
        state=state,
        console_url=agent_runtime_console_url(project, region, engine_id),
        create_time=opt_str(engine.get("createTime")),
        update_time=opt_str(engine.get("updateTime")),
        active_revision=active_rev,
        failure_reason=failure_reason,
        display_name=opt_str(engine.get("displayName")),
        framework=opt_str(spec.get("agentFramework")),
        identity=_agent_runtime_identity(raw_name, spec),
        labels=str_dict(engine.get("labels")),
    )


def probe_single_resource(
    client: GcpClient,
    *,
    target: str,
    project: str,
    region: str,
    resource: str,
    short_name_str: str,
    notes: list[str] | None = None,
) -> LiveResourceStatus | None:
    """Probe one Cloud Run or Agent Runtime resource absent from a list response.

    Returns a `LiveResourceStatus` for 200, 404 (`missing`), and 403 (`no access`).
    On transient 5xx/network errors: appends to `notes` and returns `None` when
    `notes` is supplied (so `hub agents list` degrades to record metadata), or
    returns `state="unknown"` when `notes` is None (`deployments list`).
    """
    console_url = resource_console_url(target, project, region, short_name_str)
    url = (
        f"{CLOUD_RUN_API_BASE}/{resource}"
        if target == "cloud_run"
        else f"https://{region}-aiplatform.googleapis.com/v1/{resource}"
    )
    try:
        payload = client.get_json(project, url)
    except GcpHttpError as exc:
        if exc.status_code == 403:
            return LiveResourceStatus(
                target=target,
                project=project,
                region=region,
                resource=resource,
                state="no access",
                console_url=console_url,
                missing_role_hint=missing_role_for_target(target),
            )
        if exc.status_code == 404:
            return LiveResourceStatus(
                target=target,
                project=project,
                region=region,
                resource=resource,
                state="missing",
                console_url=console_url,
                failure_reason=missing_reason_for_target(target),
            )
        if notes is not None:
            notes.append(f"Could not check {resource}: {exc.message}")
            return None
        return LiveResourceStatus(
            target=target,
            project=project,
            region=region,
            resource=resource,
            state="unknown",
            console_url=console_url,
        )
    except click.ClickException as exc:
        if notes is not None:
            notes.append(f"Could not check {resource}: {exc.message}")
            return None
        return LiveResourceStatus(
            target=target,
            project=project,
            region=region,
            resource=resource,
            state="unknown",
            console_url=console_url,
        )

    if isinstance(payload, Mapping):
        if target == "cloud_run":
            parsed = cloud_run_live_status(
                project,
                payload if payload.get("name") else {**payload, "name": resource},
            )
            if parsed is not None:
                return parsed
        elif target == "agent_runtime":
            revs = fetch_runtime_revisions(client, project, region, resource)
            parsed = agent_runtime_live_status(
                project,
                region,
                payload if payload.get("name") else {**payload, "name": resource},
                revisions=revs,
                known_agent=True,
            )
            if parsed is not None:
                return parsed
    return LiveResourceStatus(
        target=target,
        project=project,
        region=region,
        resource=resource,
        state="serving",
        console_url=console_url,
    )


def short_name(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    return value.rsplit("/", 1)[-1]


def str_dict(value: Any) -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    return {
        str(k): str(v)
        for k, v in value.items()
        if isinstance(k, str) and isinstance(v, str)
    }


def opt_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _normalize_identity(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    trimmed = value.strip()
    if not trimmed:
        return None
    if trimmed.startswith("serviceAccount:"):
        trimmed = trimmed[len("serviceAccount:") :].strip()
    return trimmed or None


def _agent_runtime_identity(raw_name: str, spec: Mapping[str, Any]) -> str | None:
    effective = opt_str(spec.get("effectiveIdentity"))
    if effective:
        norm = _normalize_identity(effective)
        if norm and "@" not in norm and not norm.startswith("principal://"):
            return f"principal://{norm}"
        return norm
    sa = opt_str(spec.get("serviceAccount"))
    if sa:
        return _normalize_identity(sa)
    if opt_str(spec.get("identityType")) == "AGENT_IDENTITY":
        return "AGENT_IDENTITY"
    parts = raw_name.split("/")
    if len(parts) >= 2 and parts[0] == "projects" and parts[1].isdigit():
        return f"service-{parts[1]}@gcp-sa-aiplatform-re.iam.gserviceaccount.com"
    return None
