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

"""Cloud Monitoring alert policy presets and sync for Cloud Run and Agent Runtime."""

from __future__ import annotations

import re
import urllib.parse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import click

from google.agents.cli._local_repos import HUB_CONFIG_FILE, read_hub_yaml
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
from google.agents.cli.extension._paths import user_config_root

DEPLOYMENTS_ALERTS_SCHEMA = "deployments-alerts/v1"
MONITORING_API_BASE = "https://monitoring.googleapis.com/v3"

PRESET_ERROR_RATE = "error-rate"
PRESET_LATENCY_P95 = "latency-p95"
ALERT_PRESETS: tuple[str, ...] = (PRESET_ERROR_RATE, PRESET_LATENCY_P95)

MANAGED_BY_LABEL_KEY = "managed-by"
MANAGED_BY_LABEL_VALUE = "agents-cli"
AGENT_LABEL_KEY = "agent"
PRESET_LABEL_KEY = "preset"
ENV_LABEL_KEY = "env"

DEFAULT_ERROR_RATE_THRESHOLD = 0.05
DEFAULT_LATENCY_P95_THRESHOLD_MS = 5000.0
DEFAULT_ALIGNMENT_PERIOD = "300s"
DEFAULT_DURATION = "300s"

MONITORING_ALERT_VIEWER_ROLE = "roles/monitoring.alertViewer"
MONITORING_ALERT_EDITOR_ROLE = "roles/monitoring.alertPolicyEditor"

_MAX_PAGES = 10
_PAGE_SIZE = 100
_UPDATE_MASK = "displayName,combiner,enabled,conditions,userLabels,documentation"
_LABEL_DISALLOWED_RE = re.compile(r"[^a-z0-9_-]+")


@dataclass(frozen=True)
class AlertThresholdDefaults:
    """Alert preset thresholds loaded from `hub.yaml` with built-in defaults."""

    error_rate: float = DEFAULT_ERROR_RATE_THRESHOLD
    latency_p95_ms: float = DEFAULT_LATENCY_P95_THRESHOLD_MS


def read_alert_thresholds(
    user_config_dir: Path | None = None,
    notes: list[str] | None = None,
) -> AlertThresholdDefaults:
    """Read optional `alerts:` thresholds from `hub.yaml`, falling back to defaults."""
    config_dir = user_config_dir or user_config_root()
    path = config_dir / HUB_CONFIG_FILE
    sink = notes if notes is not None else []
    raw = read_hub_yaml(config_dir, sink, error_prefix="Ignored alert defaults in")
    if not raw:
        return AlertThresholdDefaults()
    alerts_cfg = raw.get("alerts")
    if alerts_cfg is None:
        return AlertThresholdDefaults()
    if not isinstance(alerts_cfg, Mapping):
        sink.append(f"Ignored alerts: in {path}: expected a mapping.")
        return AlertThresholdDefaults()

    error_rate = _read_positive_float(
        alerts_cfg,
        ("error_rate", "error-rate"),
        DEFAULT_ERROR_RATE_THRESHOLD,
        max_value=1.0,
        path=path,
        notes=sink,
    )
    latency_p95_ms = _read_positive_float(
        alerts_cfg,
        ("latency_p95_ms", "latency-p95", "latency_p95"),
        DEFAULT_LATENCY_P95_THRESHOLD_MS,
        max_value=None,
        path=path,
        notes=sink,
    )
    return AlertThresholdDefaults(
        error_rate=error_rate,
        latency_p95_ms=latency_p95_ms,
    )


def list_deployment_alerts(
    client: GcpClient,
    *,
    agent: str | None = None,
    env: str | None = None,
    project: str | None = None,
    region: str | None = None,
    target: str | None = None,
    resource: str | None = None,
    catalog_project: str | None = None,
    preset: str | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
) -> dict[str, Any]:
    """List Cloud Monitoring alert policies covering a deployed agent."""
    notes: list[str] = []
    if env == "local" or target == "local":
        return _empty_alerts_doc(
            action="list",
            agent=agent or "local",
            env=env or "local",
            notes=[
                "Cloud Monitoring alert policies apply to deployed Cloud Run and Agent Runtime environments, not local runs."
            ],
        )

    resolved, early_doc = _resolve_for_read(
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
    if early_doc is not None:
        return early_doc
    assert resolved is not None

    raw_policies = _list_alert_policies(client, resolved.project)
    open_counts = _list_open_alert_counts(client, resolved.project, notes)
    matched = _filter_agent_policies(raw_policies, resolved, preset=preset)
    policies = [
        _summarize_policy(p, resolved.project, open_counts=open_counts) for p in matched
    ]
    policies.sort(key=_policy_sort_key)
    return _alerts_doc(
        action="list",
        resolved=resolved,
        policies=policies,
        notes=notes,
    )


def create_deployment_alerts(
    client: GcpClient,
    *,
    agent: str | None = None,
    env: str | None = None,
    project: str | None = None,
    region: str | None = None,
    target: str | None = None,
    resource: str | None = None,
    catalog_project: str | None = None,
    preset: str | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
) -> dict[str, Any]:
    """Create missing `managed-by=agents-cli` alert policy presets without touching unmanaged policies."""
    return _apply_presets(
        client,
        action="create",
        update_existing=False,
        record_skipped_unmanaged=False,
        agent=agent,
        env=env,
        project=project,
        region=region,
        target=target,
        resource=resource,
        catalog_project=catalog_project,
        preset=preset,
        cwd=cwd,
        user_config_dir=user_config_dir,
    )


def sync_deployment_alerts(
    client: GcpClient,
    *,
    agent: str | None = None,
    env: str | None = None,
    project: str | None = None,
    region: str | None = None,
    target: str | None = None,
    resource: str | None = None,
    catalog_project: str | None = None,
    preset: str | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
    on_progress: Any | None = None,
) -> dict[str, Any]:
    """Create or update managed alert presets and leave unmanaged policies untouched."""
    return _apply_presets(
        client,
        action="sync",
        update_existing=True,
        record_skipped_unmanaged=True,
        agent=agent,
        env=env,
        project=project,
        region=region,
        target=target,
        resource=resource,
        catalog_project=catalog_project,
        preset=preset,
        cwd=cwd,
        user_config_dir=user_config_dir,
        on_progress=on_progress,
    )


def _apply_presets(
    client: GcpClient,
    *,
    action: str,
    update_existing: bool,
    record_skipped_unmanaged: bool,
    agent: str | None,
    env: str | None,
    project: str | None,
    region: str | None,
    target: str | None,
    resource: str | None,
    catalog_project: str | None,
    preset: str | None,
    cwd: Path | None,
    user_config_dir: Path | None,
    on_progress: Any | None = None,
) -> dict[str, Any]:
    if env == "local" or target == "local":
        raise click.ClickException(
            "Cloud Monitoring alert policies apply to deployed Cloud Run and Agent Runtime "
            "environments, not local runs."
        )

    notes: list[str] = []
    if on_progress is not None:
        on_progress("resolve", "Resolving deployment target...")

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
    if isinstance(resolved, ExtensionDeployment):
        raise extension_target_error(resolved)
    if resolved.from_local_record:
        raise click.ClickException(
            f"Agent '{resolved.agent}' ({resolved.env}) is a local catalog record; "
            "deploy to Cloud Run or Agent Runtime to manage Cloud Monitoring alert policies."
        )
    if not target_supports(resolved.target, "alerts"):
        raise click.ClickException(
            f"Managed Cloud Monitoring alert presets are not supported for target '{resolved.target}'."
        )

    thresholds = read_alert_thresholds(user_config_dir=user_config_dir, notes=notes)
    requested_presets = (preset,) if preset is not None else ALERT_PRESETS

    if on_progress is not None:
        on_progress(
            "list_policies", "Reading existing Cloud Monitoring alert policies..."
        )
    existing_all = _list_alert_policies(client, resolved.project)
    agent_policies = _filter_agent_policies(existing_all, resolved, preset=None)

    managed_by_preset: dict[str, dict[str, Any]] = {}
    unmanaged_policies: list[dict[str, Any]] = []
    for raw in agent_policies:
        if _is_managed_policy(raw):
            p_preset = _extract_preset(raw)
            if p_preset in ALERT_PRESETS and p_preset not in managed_by_preset:
                managed_by_preset[p_preset] = dict(raw)
        else:
            unmanaged_policies.append(dict(raw))

    changes: list[dict[str, Any]] = []
    resulting_managed: dict[str, dict[str, Any]] = dict(managed_by_preset)

    if record_skipped_unmanaged:
        for raw in unmanaged_policies:
            inferred = _extract_preset(raw)
            if preset is not None and inferred is not None and inferred != preset:
                continue
            p_name = _policy_name(raw)
            if p_name:
                changes.append(
                    {
                        "policy_name": p_name,
                        "preset": inferred,
                        "operation": "skipped_unmanaged",
                        "reason": (
                            "Unmanaged policy (missing managed-by=agents-cli); left untouched."
                        ),
                    }
                )

    total = len(requested_presets)
    for idx, p_name in enumerate(requested_presets, start=1):
        if on_progress is not None:
            on_progress(
                "sync_presets",
                f"Syncing alert preset '{p_name}'...",
                current=idx,
                total=total,
            )
        desired = _build_preset_policy(resolved, p_name, thresholds)
        existing = managed_by_preset.get(p_name)
        if existing is None:
            created = _create_alert_policy(client, resolved.project, desired)
            resulting_managed[p_name] = created
            changes.append(
                {
                    "policy_name": _policy_name(created),
                    "preset": p_name,
                    "operation": "created",
                }
            )
        elif not update_existing:
            changes.append(
                {
                    "policy_name": _policy_name(existing),
                    "preset": p_name,
                    "operation": "unchanged",
                    "reason": "Managed policy already exists; run `deployments alerts sync` to update.",
                }
            )
        elif _policy_needs_update(existing, desired):
            updated = _update_alert_policy(
                client, resolved.project, _policy_name(existing), desired
            )
            resulting_managed[p_name] = updated
            changes.append(
                {
                    "policy_name": _policy_name(updated),
                    "preset": p_name,
                    "operation": "updated",
                    "reason": "Updated managed policy to match preset configuration.",
                }
            )
        else:
            changes.append(
                {
                    "policy_name": _policy_name(existing),
                    "preset": p_name,
                    "operation": "unchanged",
                }
            )

    if on_progress is not None:
        on_progress("list_alerts", "Checking open alert incidents...")
    open_counts = _list_open_alert_counts(client, resolved.project, notes)

    combined = [*resulting_managed.values(), *unmanaged_policies]
    if preset is not None:
        combined = [
            raw
            for raw in combined
            if _extract_preset(raw) == preset
            or (not _is_managed_policy(raw) and _extract_preset(raw) is None)
        ]
    policies = [
        _summarize_policy(raw, resolved.project, open_counts=open_counts)
        for raw in combined
    ]
    policies.sort(key=_policy_sort_key)

    return _alerts_doc(
        action=action,
        resolved=resolved,
        policies=policies,
        changes=changes,
        notes=notes,
    )


def _resolve_for_read(
    client: GcpClient,
    *,
    agent: str | None,
    env: str | None,
    project: str | None,
    region: str | None,
    target: str | None,
    resource: str | None,
    catalog_project: str | None,
    cwd: Path | None,
    user_config_dir: Path | None,
    notes: list[str],
) -> tuple[ResolvedDeployment | None, dict[str, Any] | None]:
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
    except NotDeployedError as exc:
        return None, _empty_alerts_doc(
            action="list",
            agent=exc.agent,
            env=exc.env,
            notes=[*notes, f"{exc.note}."],
        )
    except UnresolvedAgentError as exc:
        if agent and not resource:
            msg = str(exc)
            if not msg.endswith("."):
                msg = f"{msg}."
            return None, _empty_alerts_doc(
                action="list",
                agent=agent,
                env=env,
                notes=[*notes, msg],
            )
        raise

    if isinstance(resolved, ExtensionDeployment):
        return None, _empty_alerts_doc(
            action="list",
            agent=resolved.agent,
            env=resolved.env,
            notes=[*notes, extension_target_error(resolved).message],
        )
    if resolved.from_local_record:
        raise click.ClickException(
            f"Agent '{resolved.agent}' ({resolved.env}) is a local catalog record, "
            "which only provides trajectories and eval sources; Cloud Monitoring alert "
            "policies are not available."
        )
    if resolved.target == "none":
        notes.append(
            f"Agent '{resolved.agent}' has no endpoint, so Cloud Monitoring alert policies do not apply."
        )
        return None, _empty_alerts_doc(
            action="list",
            agent=resolved.agent,
            env=resolved.env,
            project=resolved.project,
            notes=notes,
        )
    if not target_supports(resolved.target, "alerts"):
        schema_target = schema_user_target(resolved.target)
        label = unsupported_target_label(schema_target)
        notes.append(
            f"Cloud Monitoring alert policies are not available for {label} deployments yet."
        )
        return None, _empty_alerts_doc(
            action="list",
            agent=resolved.agent,
            env=resolved.env,
            project=resolved.project,
            region=resolved.region,
            target=schema_target,
            notes=notes,
        )
    return resolved, None


def _list_alert_policies(client: GcpClient, project: str) -> list[dict[str, Any]]:
    url = f"{MONITORING_API_BASE}/projects/{project}/alertPolicies"
    try:
        return _list_all_pages(client, project=project, url=url, item_key="alertPolicies")
    except GcpHttpError as exc:
        if exc.status_code == 403 or exc.reason == "PERMISSION_DENIED":
            raise click.ClickException(
                f"Access denied reading Cloud Monitoring alert policies in project '{project}' "
                f"(grant {MONITORING_ALERT_VIEWER_ROLE} on '{project}')."
            ) from exc
        raise click.ClickException(exc.message) from exc


def _list_open_alert_counts(
    client: GcpClient, project: str, notes: list[str]
) -> dict[str, int] | None:
    url = f"{MONITORING_API_BASE}/projects/{project}/alerts"
    try:
        alerts = _list_all_pages(
            client,
            project=project,
            url=url,
            item_key="alerts",
            params={"filter": 'state="OPEN"'},
        )
    except GcpHttpError as exc:
        notes.append(f"Could not read open Cloud Monitoring alerts: {exc.message}")
        return None

    counts: dict[str, int] = {}
    for item in alerts:
        policy = item.get("policy")
        policy_name = policy.get("name") if isinstance(policy, Mapping) else None
        if isinstance(policy_name, str) and policy_name:
            counts[policy_name] = counts.get(policy_name, 0) + 1
    return counts


def _list_all_pages(
    client: GcpClient,
    *,
    project: str,
    url: str,
    item_key: str,
    params: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    page_token: str | None = None
    for _ in range(_MAX_PAGES):
        call_params: dict[str, Any] = {"pageSize": _PAGE_SIZE, **(params or {})}
        if page_token:
            call_params["pageToken"] = page_token
        payload = client.get_json(project, url, params=call_params)
        raw_items = payload.get(item_key) if isinstance(payload, Mapping) else None
        if isinstance(raw_items, list):
            items.extend(dict(entry) for entry in raw_items if isinstance(entry, Mapping))
        next_tok = payload.get("nextPageToken") if isinstance(payload, Mapping) else None
        if not isinstance(next_tok, str) or not next_tok:
            break
        page_token = next_tok
    return items


def _create_alert_policy(
    client: GcpClient, project: str, policy: Mapping[str, Any]
) -> dict[str, Any]:
    url = f"{MONITORING_API_BASE}/projects/{project}/alertPolicies"
    try:
        created = client.post_json(project, url, json_body=dict(policy))
    except GcpHttpError as exc:
        if exc.status_code == 403 or exc.reason == "PERMISSION_DENIED":
            raise click.ClickException(
                f"Access denied creating Cloud Monitoring alert policy in project '{project}' "
                f"(grant {MONITORING_ALERT_EDITOR_ROLE} on '{project}')."
            ) from exc
        raise click.ClickException(exc.message) from exc
    return dict(created) if isinstance(created, Mapping) else dict(policy)


def _update_alert_policy(
    client: GcpClient,
    project: str,
    policy_name: str,
    policy: Mapping[str, Any],
) -> dict[str, Any]:
    url = f"{MONITORING_API_BASE}/{policy_name}"
    try:
        updated = client.patch_json(
            project,
            url,
            json_body=dict(policy),
            params={"updateMask": _UPDATE_MASK},
        )
    except GcpHttpError as exc:
        if exc.status_code == 403 or exc.reason == "PERMISSION_DENIED":
            raise click.ClickException(
                f"Access denied updating Cloud Monitoring alert policy '{policy_name}' "
                f"(grant {MONITORING_ALERT_EDITOR_ROLE} on '{project}')."
            ) from exc
        raise click.ClickException(exc.message) from exc
    return dict(updated) if isinstance(updated, Mapping) else dict(policy)


def _build_preset_policy(
    resolved: ResolvedDeployment,
    preset: str,
    thresholds: AlertThresholdDefaults,
) -> dict[str, Any]:
    labels: dict[str, str] = {
        MANAGED_BY_LABEL_KEY: MANAGED_BY_LABEL_VALUE,
        AGENT_LABEL_KEY: _sanitize_label_value(resolved.agent),
        PRESET_LABEL_KEY: preset,
    }
    if resolved.env:
        labels[ENV_LABEL_KEY] = _sanitize_label_value(resolved.env)

    resource_filter = _resource_filter(resolved)
    if resolved.target == "cloud_run":
        req_metric = "run.googleapis.com/request_count"
        lat_metric = "run.googleapis.com/request_latencies"
        logs_hint = (
            f"`agents-cli deployments logs --agent {resolved.agent} "
            f"--environment {resolved.env} --severity ERROR`"
        )
    else:
        req_metric = "aiplatform.googleapis.com/reasoning_engine/request_count"
        lat_metric = "aiplatform.googleapis.com/reasoning_engine/request_latencies"
        logs_hint = (
            f"`agents-cli deployments logs --agent {resolved.agent} "
            f"--environment {resolved.env} --severity ERROR`"
        )

    if preset == PRESET_ERROR_RATE:
        display_name = f"{resolved.agent} ({resolved.env}) error rate"
        conditions = [
            {
                "displayName": "5xx error ratio",
                "conditionThreshold": {
                    "filter": (
                        f'metric.type="{req_metric}" AND {resource_filter} '
                        'AND metric.labels.response_code_class="5xx"'
                    ),
                    "aggregations": [
                        {
                            "alignmentPeriod": DEFAULT_ALIGNMENT_PERIOD,
                            "perSeriesAligner": "ALIGN_DELTA",
                            "crossSeriesReducer": "REDUCE_SUM",
                        }
                    ],
                    "denominatorFilter": f'metric.type="{req_metric}" AND {resource_filter}',
                    "denominatorAggregations": [
                        {
                            "alignmentPeriod": DEFAULT_ALIGNMENT_PERIOD,
                            "perSeriesAligner": "ALIGN_DELTA",
                            "crossSeriesReducer": "REDUCE_SUM",
                        }
                    ],
                    "comparison": "COMPARISON_GT",
                    "thresholdValue": thresholds.error_rate,
                    "duration": DEFAULT_DURATION,
                },
            }
        ]
        doc_content = (
            f"5xx request error rate exceeded {thresholds.error_rate * 100:.1f}% for "
            f"{resolved.agent} ({resolved.env}). Inspect logs with {logs_hint}."
        )
    elif preset == PRESET_LATENCY_P95:
        display_name = f"{resolved.agent} ({resolved.env}) latency p95"
        conditions = [
            {
                "displayName": "p95 request latency",
                "conditionThreshold": {
                    "filter": f'metric.type="{lat_metric}" AND {resource_filter}',
                    "aggregations": [
                        {
                            "alignmentPeriod": DEFAULT_ALIGNMENT_PERIOD,
                            "perSeriesAligner": "ALIGN_DELTA",
                            "crossSeriesReducer": "REDUCE_PERCENTILE_95",
                        }
                    ],
                    "comparison": "COMPARISON_GT",
                    "thresholdValue": thresholds.latency_p95_ms,
                    "duration": DEFAULT_DURATION,
                },
            }
        ]
        doc_content = (
            f"Request p95 latency exceeded {thresholds.latency_p95_ms:.0f} ms for "
            f"{resolved.agent} ({resolved.env}). Inspect traces with "
            f"`agents-cli deployments traces --agent {resolved.agent} --environment {resolved.env}`."
        )
    else:
        raise click.ClickException(f"Unsupported alert preset '{preset}'.")

    return {
        "displayName": display_name,
        "combiner": "OR",
        "enabled": True,
        "conditions": conditions,
        "userLabels": labels,
        "documentation": {
            "content": doc_content,
            "mimeType": "text/markdown",
        },
    }


def _resource_filter(resolved: ResolvedDeployment) -> str:
    if resolved.target == "cloud_run":
        return (
            'resource.type="cloud_run_revision"'
            f' AND resource.labels.service_name="{_escape(resolved.service_name)}"'
            f' AND resource.labels.location="{_escape(resolved.region)}"'
        )
    return (
        'resource.type="aiplatform.googleapis.com/ReasoningEngine"'
        f' AND resource.labels.reasoning_engine_id="{_escape(resolved.service_name)}"'
        f' AND resource.labels.location="{_escape(resolved.region)}"'
    )


def _filter_agent_policies(
    raw_policies: Sequence[Mapping[str, Any]],
    resolved: ResolvedDeployment,
    *,
    preset: str | None,
) -> list[dict[str, Any]]:
    matched: list[dict[str, Any]] = []
    for raw in raw_policies:
        if not _policy_covers_deployment(raw, resolved):
            continue
        if preset is not None and _extract_preset(raw) != preset:
            continue
        matched.append(dict(raw))
    return matched


def _policy_covers_deployment(
    raw: Mapping[str, Any], resolved: ResolvedDeployment
) -> bool:
    labels = _user_labels(raw)
    agent_candidates = {resolved.agent, _sanitize_label_value(resolved.agent)}
    env_candidates = {resolved.env, _sanitize_label_value(resolved.env)}
    label_agent = labels.get(AGENT_LABEL_KEY)
    label_env = labels.get(ENV_LABEL_KEY)

    if _is_managed_policy(raw):
        if label_agent not in agent_candidates:
            return False
        if label_env and resolved.env and label_env not in env_candidates:
            return False
        if label_env:
            return True
        return _conditions_match_deployment(raw, resolved) or not _conditions_text(raw)

    if _conditions_match_deployment(raw, resolved):
        return True
    if label_agent in agent_candidates and (
        not label_env or not resolved.env or label_env in env_candidates
    ):
        return not _conditions_mention_other_deployment(raw, resolved)
    return False


def _conditions_match_deployment(
    raw: Mapping[str, Any], resolved: ResolvedDeployment
) -> bool:
    texts = _conditions_text(raw)
    if not texts:
        return False
    combined = "\n".join(texts)
    if resolved.target == "cloud_run":
        if "cloud_run_revision" not in combined:
            return False
        svc_re = re.compile(rf'service_name\s*=\s*"{re.escape(resolved.service_name)}"')
        if not svc_re.search(combined):
            return False
        return _location_matches_or_unspecified(combined, resolved.region)

    if "aiplatform.googleapis.com/ReasoningEngine" not in combined:
        return False
    eng_re = re.compile(
        rf'reasoning_engine_id\s*=\s*"{re.escape(resolved.service_name)}"'
    )
    if not eng_re.search(combined):
        return False
    return _location_matches_or_unspecified(combined, resolved.region)


def _conditions_mention_other_deployment(
    raw: Mapping[str, Any], resolved: ResolvedDeployment
) -> bool:
    combined = "\n".join(_conditions_text(raw))
    svc_match = re.search(r'service_name\s*=\s*"([^"]+)"', combined)
    if svc_match and (
        resolved.target != "cloud_run" or svc_match.group(1) != resolved.service_name
    ):
        return True
    eng_match = re.search(r'reasoning_engine_id\s*=\s*"([^"]+)"', combined)
    if eng_match and (
        resolved.target != "agent_runtime" or eng_match.group(1) != resolved.service_name
    ):
        return True
    return False


def _location_matches_or_unspecified(text: str, region: str) -> bool:
    loc_matches = re.findall(r'location\s*=\s*"([^"]+)"', text)
    if not loc_matches:
        return True
    return region in loc_matches


def _conditions_text(raw: Mapping[str, Any]) -> list[str]:
    conditions = raw.get("conditions")
    if not isinstance(conditions, list):
        return []
    texts: list[str] = []
    for cond in conditions:
        if not isinstance(cond, Mapping):
            continue
        for key in ("conditionThreshold", "conditionAbsent"):
            sub = cond.get(key)
            if isinstance(sub, Mapping):
                for f_key in ("filter", "denominatorFilter"):
                    val = sub.get(f_key)
                    if isinstance(val, str) and val:
                        texts.append(val)
        for key in (
            "conditionMonitoringQueryLanguage",
            "conditionPrometheusQueryLanguage",
        ):
            sub = cond.get(key)
            if isinstance(sub, Mapping):
                val = sub.get("query")
                if isinstance(val, str) and val:
                    texts.append(val)
    return texts


def _policy_needs_update(existing: Mapping[str, Any], desired: Mapping[str, Any]) -> bool:
    if existing.get("displayName") != desired.get("displayName"):
        return True
    if existing.get("combiner") != desired.get("combiner"):
        return True
    if bool(existing.get("enabled", True)) != bool(desired.get("enabled", True)):
        return True
    if _user_labels(existing) != _user_labels(desired):
        return True
    existing_doc = existing.get("documentation")
    desired_doc = desired.get("documentation")
    existing_content = (
        existing_doc.get("content") if isinstance(existing_doc, Mapping) else None
    )
    desired_content = (
        desired_doc.get("content") if isinstance(desired_doc, Mapping) else None
    )
    if existing_content != desired_content:
        return True
    return _normalize_conditions(existing.get("conditions")) != _normalize_conditions(
        desired.get("conditions")
    )


def _normalize_conditions(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for cond in raw:
        if not isinstance(cond, Mapping):
            continue
        item: dict[str, Any] = {"displayName": cond.get("displayName")}
        ct = cond.get("conditionThreshold")
        if isinstance(ct, Mapping):
            norm_ct: dict[str, Any] = {}
            for key in (
                "filter",
                "aggregations",
                "denominatorFilter",
                "denominatorAggregations",
                "comparison",
                "thresholdValue",
                "duration",
            ):
                if key in ct:
                    norm_ct[key] = ct[key]
            item["conditionThreshold"] = norm_ct
        out.append(item)
    return out


def _summarize_policy(
    raw: Mapping[str, Any],
    project: str,
    *,
    open_counts: Mapping[str, int] | None,
) -> dict[str, Any]:
    name = _policy_name(raw) or "projects/unknown/alertPolicies/unknown"
    display_name = raw.get("displayName")
    if not isinstance(display_name, str) or not display_name:
        display_name = name.rsplit("/", 1)[-1]
    preset = _extract_preset(raw)
    managed = _is_managed_policy(raw)
    enabled = bool(raw.get("enabled", True))
    threshold, unit = _extract_threshold_and_unit(raw, preset)

    summary: dict[str, Any] = {
        "name": name,
        "display_name": display_name,
        "preset": preset,
        "managed": managed,
        "enabled": enabled,
        "threshold": threshold,
        "unit": unit,
        "console_url": _policy_console_url(project, name),
    }
    if open_counts is not None:
        summary["open_alerts"] = open_counts.get(name, 0)
    return summary


def _extract_preset(raw: Mapping[str, Any]) -> str | None:
    labels = _user_labels(raw)
    labeled = labels.get(PRESET_LABEL_KEY)
    if labeled in ALERT_PRESETS:
        return labeled
    combined = "\n".join(_conditions_text(raw))
    if "request_count" in combined and "5xx" in combined:
        return PRESET_ERROR_RATE
    if "request_latencies" in combined and "95" in combined:
        return PRESET_LATENCY_P95
    return None


def _extract_threshold_and_unit(
    raw: Mapping[str, Any], preset: str | None
) -> tuple[float | int | None, str | None]:
    conditions = raw.get("conditions")
    if not isinstance(conditions, list) or not conditions:
        return None, None
    first = conditions[0]
    if not isinstance(first, Mapping):
        return None, None
    ct = first.get("conditionThreshold")
    if not isinstance(ct, Mapping):
        return None, None
    val = ct.get("thresholdValue")
    threshold: float | int | None = (
        val if isinstance(val, int | float) and not isinstance(val, bool) else None
    )
    if threshold is None:
        return None, None
    if preset == PRESET_ERROR_RATE or isinstance(ct.get("denominatorFilter"), str):
        return threshold, "ratio"
    if preset == PRESET_LATENCY_P95 or "request_latencies" in str(ct.get("filter") or ""):
        return threshold, "ms"
    return threshold, None


def _is_managed_policy(raw: Mapping[str, Any]) -> bool:
    return _user_labels(raw).get(MANAGED_BY_LABEL_KEY) == MANAGED_BY_LABEL_VALUE


def _user_labels(raw: Mapping[str, Any]) -> dict[str, str]:
    labels = raw.get("userLabels")
    if not isinstance(labels, Mapping):
        return {}
    return {
        str(k): str(v)
        for k, v in labels.items()
        if isinstance(k, str) and isinstance(v, str)
    }


def _policy_name(raw: Mapping[str, Any]) -> str:
    val = raw.get("name")
    return val if isinstance(val, str) else ""


def _policy_sort_key(policy: Mapping[str, Any]) -> tuple[bool, str, str, str]:
    return (
        not bool(policy.get("managed")),
        str(policy.get("preset") or "~"),
        str(policy.get("display_name") or ""),
        str(policy.get("name") or ""),
    )


def _alerts_doc(
    *,
    action: str,
    resolved: ResolvedDeployment,
    policies: list[dict[str, Any]],
    notes: list[str],
    changes: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "schema": DEPLOYMENTS_ALERTS_SCHEMA,
        "action": action,
        "agent": resolved.agent,
        "env": resolved.env,
        "project": resolved.project,
        "region": resolved.region,
        "target": resolved.target,
        "console_url": _project_alerts_console_url(resolved.project),
        "policies": policies,
        "notes": notes,
    }
    if changes is not None:
        doc["changes"] = changes
    return doc


def _empty_alerts_doc(
    *,
    action: str,
    agent: str,
    env: str | None = None,
    project: str | None = None,
    region: str | None = None,
    target: str | None = None,
    notes: Sequence[str] = (),
) -> dict[str, Any]:
    return {
        "schema": DEPLOYMENTS_ALERTS_SCHEMA,
        "action": action,
        "agent": agent,
        "env": env,
        "project": project,
        "region": region,
        "target": target if target_supports(target, "user_selectable") else None,
        "console_url": _project_alerts_console_url(project) if project else None,
        "policies": [],
        "notes": list(notes),
    }


def _project_alerts_console_url(project: str) -> str:
    return (
        "https://console.cloud.google.com/monitoring/alerting/policies"
        f"?project={urllib.parse.quote(project, safe='')}"
    )


def _policy_console_url(project: str, policy_name: str) -> str:
    if "/alertPolicies/" in policy_name:
        policy_id = policy_name.rsplit("/", 1)[-1]
        return (
            "https://console.cloud.google.com/monitoring/alerting/policies/"
            f"{urllib.parse.quote(policy_id, safe='')}"
            f"?project={urllib.parse.quote(project, safe='')}"
        )
    return _project_alerts_console_url(project)


def _read_positive_float(
    mapping: Mapping[str, Any],
    keys: tuple[str, ...],
    default: float,
    *,
    max_value: float | None,
    path: Path,
    notes: list[str],
) -> float:
    for key in keys:
        if key not in mapping:
            continue
        val = mapping[key]
        if isinstance(val, int | float) and not isinstance(val, bool) and val > 0:
            if max_value is None or val <= max_value:
                return float(val)
        notes.append(f"Ignored alerts.{key} in {path}: expected a valid positive number.")
        return default
    return default


def _sanitize_label_value(value: str) -> str:
    cleaned = _LABEL_DISALLOWED_RE.sub("-", value.lower()).strip("-")
    return cleaned[:63] or "unknown"


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')
