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

"""`agents-cli deployments logs`."""

from __future__ import annotations

import json
import urllib.parse
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import click

from google.agents.cli._click import directory_option
from google.agents.cli._json_output import CommandError, ErrorCode, json_error_boundary
from google.agents.cli._output import Console, emit
from google.agents.cli._targets import (
    USER_TARGETS,
    target_supports,
    unsupported_target_label,
)
from google.agents.cli.deployments._gcp import (
    LOGGING_API_BASE,
    GcpClient,
    GcpHttpError,
    NotDeployedError,
    ResolvedDeployment,
    format_rfc3339_utc,
    parse_time_window,
    require_core_deployment,
    resolve_deployment,
)
from google.agents.cli.deployments._telemetry_status import (
    CLOUD_LOGGING_API,
    api_disabled_telemetry,
    enabled_telemetry,
)

DEPLOYMENTS_LOGS_SCHEMA = "deployments-logs/v1"
_SEVERITIES = (
    "DEFAULT",
    "DEBUG",
    "INFO",
    "NOTICE",
    "WARNING",
    "ERROR",
    "CRITICAL",
    "ALERT",
    "EMERGENCY",
)


def build_log_filter(
    resolved: ResolvedDeployment,
    *,
    revision: str | None = None,
    severity: str | None = None,
    since: str | None = None,
    until: str | None = None,
    query: str | None = None,
) -> str:
    """Build the Cloud Logging resource filter for Cloud Run or Agent Runtime."""
    start_dt, end_dt = parse_time_window(since, until)
    if resolved.target == "cloud_run":
        lines = [
            'resource.type="cloud_run_revision"',
            f'resource.labels.service_name="{_escape(resolved.service_name)}"',
            f'resource.labels.location="{_escape(resolved.region)}"',
        ]
        if revision:
            lines.append(f'resource.labels.revision_name="{_escape(revision)}"')
    elif resolved.target == "agent_runtime":
        lines = [
            'resource.type="aiplatform.googleapis.com/ReasoningEngine"',
            f'resource.labels.reasoning_engine_id="{_escape(resolved.service_name)}"',
            f'resource.labels.location="{_escape(resolved.region)}"',
        ]
    else:
        raise click.ClickException(
            f"Logs are not available for {resolved.target.upper()} deployments yet."
        )

    if severity:
        lines.append(f"severity>={severity.upper()}")
    if start_dt is not None:
        lines.append(f'timestamp>="{_escape(format_rfc3339_utc(start_dt))}"')
    if end_dt is not None:
        lines.append(f'timestamp<="{_escape(format_rfc3339_utc(end_dt))}"')
    if query:
        lines.append(f'SEARCH("{_escape(query)}")')
    return "\n".join(lines)


def fetch_deployment_logs(
    client: GcpClient,
    *,
    agent: str | None = None,
    env: str | None = None,
    project: str | None = None,
    region: str | None = None,
    target: str | None = None,
    resource: str | None = None,
    catalog_project: str | None = None,
    revision: str | None = None,
    severity: str | None = None,
    since: str | None = None,
    until: str | None = None,
    query: str | None = None,
    limit: int = 100,
    page_token: str | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
) -> dict[str, Any]:
    """Query Cloud Logging `entries:list` as the signed-in person."""
    notes: list[str] = []
    if env == "local" or target == "local":
        return {
            "schema": DEPLOYMENTS_LOGS_SCHEMA,
            "agent": agent or "local",
            "env": env or "local",
            "entries": [],
            "notes": [
                "Cloud Logging entries apply to deployed Cloud Run and Agent Runtime environments, not local runs."
            ],
        }
    parse_time_window(since, until)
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
        return {
            "schema": DEPLOYMENTS_LOGS_SCHEMA,
            "agent": exc.agent,
            "env": exc.env,
            "entries": [],
            "notes": [*notes, f"{exc.note}."],
        }
    resolved = require_core_deployment(resolved)
    if resolved.from_local_record:
        raise click.ClickException(
            f"Agent '{resolved.agent}' ({resolved.env}) is a local catalog record, "
            "which only provides trajectories and eval sources; logs are not available."
        )
    if resolved.target == "none":
        raise click.ClickException(
            f"Agent '{resolved.agent}' has no endpoint, so logs are not available."
        )
    if not target_supports(resolved.target, "logs"):
        label = unsupported_target_label(resolved.target)
        raise click.ClickException(f"Logs are not available for {label} deployments yet.")

    log_filter = build_log_filter(
        resolved,
        revision=revision,
        severity=severity,
        since=since,
        until=until,
        query=query,
    )
    url = f"{LOGGING_API_BASE}/entries:list"
    body: dict[str, Any] = {
        "resourceNames": [f"projects/{resolved.project}"],
        "filter": log_filter,
        "orderBy": "timestamp desc",
        "pageSize": min(1000, max(1, limit)),
    }
    if page_token:
        body["pageToken"] = page_token

    encoded_filter = urllib.parse.quote(log_filter, safe="")
    console_url = (
        f"https://console.cloud.google.com/logs/query;query={encoded_filter}"
        f"?project={resolved.project}"
    )

    try:
        payload = client.post_json(resolved.project, url, json_body=body)
    except GcpHttpError as exc:
        if exc.is_service_disabled:
            doc_off: dict[str, Any] = {
                "schema": DEPLOYMENTS_LOGS_SCHEMA,
                "project": resolved.project,
                "agent": resolved.agent,
                "env": resolved.env if env else None,
                "target": resolved.target,
                "resource": resolved.resource,
                "entries": [],
                "filter": log_filter,
                "consoleUrl": console_url,
                "telemetry": api_disabled_telemetry(CLOUD_LOGGING_API, resolved.project),
            }
            if notes:
                doc_off["notes"] = notes
            return doc_off
        if exc.status_code == 403:
            raise CommandError(
                ErrorCode.FORBIDDEN,
                f"Access denied reading Cloud Logging in project '{resolved.project}' "
                "(grant roles/logging.viewer).",
            ) from exc
        raise click.ClickException(exc.message) from exc

    raw_entries = payload.get("entries") if isinstance(payload, Mapping) else None
    items = (
        [e for e in raw_entries if isinstance(e, Mapping)]
        if isinstance(raw_entries, list)
        else []
    )
    entries = [_normalize_log_entry(e, idx) for idx, e in enumerate(items)]

    doc: dict[str, Any] = {
        "schema": DEPLOYMENTS_LOGS_SCHEMA,
        "project": resolved.project,
        "agent": resolved.agent,
        "env": resolved.env if env else None,
        "target": resolved.target,
        "resource": resolved.resource,
        "entries": entries,
        "filter": log_filter,
        "consoleUrl": console_url,
    }
    if not entries and not page_token and not severity and not query and not revision:
        doc["telemetry"] = enabled_telemetry(
            project=resolved.project, api=CLOUD_LOGGING_API
        )
    next_tok = payload.get("nextPageToken") if isinstance(payload, Mapping) else None
    if isinstance(next_tok, str) and next_tok:
        doc["nextPageToken"] = next_tok
        doc["next_page_token"] = next_tok
    if notes:
        doc["notes"] = notes
    return doc


def _normalize_log_entry(entry: Mapping[str, Any], index: int) -> dict[str, Any]:
    insert_id = _opt_str(entry.get("insertId")) or f"log-{index}"
    timestamp = _opt_str(entry.get("timestamp")) or "1970-01-01T00:00:00Z"
    severity = _opt_str(entry.get("severity")) or "DEFAULT"
    log_name = _short_log_name(entry.get("logName"))

    json_payload = (
        dict(entry["jsonPayload"])
        if isinstance(entry.get("jsonPayload"), Mapping)
        else None
    )
    message = _extract_log_message(entry, json_payload)

    out: dict[str, Any] = {
        "id": insert_id,
        "timestamp": timestamp,
        "severity": severity,
        "message": message,
        "log": log_name,
    }

    raw_res = entry.get("resource")
    res = raw_res if isinstance(raw_res, Mapping) else {}
    raw_res_labels = res.get("labels")
    res_labels = raw_res_labels if isinstance(raw_res_labels, Mapping) else {}
    rev = _opt_str(res_labels.get("revision_name"))
    if rev:
        out["revision"] = rev

    labels = _str_dict(entry.get("labels"))
    instance = labels.get("instanceId") or _opt_str(res_labels.get("instance_id"))
    if instance:
        out["instance"] = instance
    if labels:
        out["labels"] = labels

    trace = _opt_str(entry.get("trace"))
    if trace:
        out["trace"] = trace

    http_req = _normalize_http_request(entry.get("httpRequest"))
    if http_req:
        out["httpRequest"] = http_req

    if json_payload is not None:
        out["payload"] = json_payload

    return out


def _extract_log_message(
    entry: Mapping[str, Any], json_payload: dict[str, Any] | None
) -> str:
    text = entry.get("textPayload")
    if isinstance(text, str):
        return text
    if json_payload is not None:
        for key in ("message", "msg", "error"):
            val = json_payload.get(key)
            if isinstance(val, str) and val:
                return val
        return json.dumps(json_payload, sort_keys=True)
    proto = entry.get("protoPayload")
    if isinstance(proto, Mapping):
        status = proto.get("status")
        if isinstance(status, Mapping) and isinstance(status.get("message"), str):
            return status["message"]
        return json.dumps(dict(proto), sort_keys=True)
    return ""


def _normalize_http_request(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping):
        return None
    out: dict[str, Any] = {}
    method = _opt_str(raw.get("requestMethod"))
    if method:
        out["method"] = method
    req_url = _opt_str(raw.get("requestUrl"))
    if req_url:
        parsed = urllib.parse.urlsplit(req_url)
        out["path"] = parsed.path or req_url
    status = raw.get("status")
    if isinstance(status, int):
        out["status"] = status
    elif isinstance(status, str) and status.isdigit():
        out["status"] = int(status)
    latency = raw.get("latency")
    if isinstance(latency, str) and latency.endswith("s"):
        try:
            out["latencyMs"] = round(float(latency[:-1]) * 1000, 2)
        except ValueError:
            pass
    return out or None


def _short_log_name(raw: Any) -> str:
    if not isinstance(raw, str) or not raw:
        return "stdout"
    tail = raw.rsplit("/logs/", 1)[-1]
    decoded = urllib.parse.unquote(tail)
    return decoded.removeprefix("run.googleapis.com/")


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _str_dict(value: Any) -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    return {
        str(k): str(v)
        for k, v in value.items()
        if isinstance(k, str) and isinstance(v, str)
    }


def _opt_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _format_log_line(entry: Mapping[str, Any]) -> str:
    """Plain-text body for one log entry, formatting `httpRequest` when `message` is empty."""
    message = entry.get("message")
    if isinstance(message, str) and message:
        return message
    http_req = entry.get("httpRequest")
    if isinstance(http_req, Mapping):
        parts: list[str] = []
        method = http_req.get("method")
        if isinstance(method, str) and method:
            parts.append(method)
        status = http_req.get("status")
        if isinstance(status, int) and not isinstance(status, bool):
            parts.append(str(status))
        path = http_req.get("path")
        if isinstance(path, str) and path:
            parts.append(path)
        latency_ms = http_req.get("latencyMs")
        if isinstance(latency_ms, (int, float)) and not isinstance(latency_ms, bool):
            parts.append(f"{round(latency_ms)} ms")
        if parts:
            return " ".join(parts)
    return ""


@click.command("logs")
@directory_option(help="Project directory (defaults to current directory).")
@click.option("--agent", default=None, help="Agent name.")
@click.option(
    "--environment",
    "env",
    default=None,
    help="Catalog environment, e.g. dev, staging, prod.",
)
@click.option("--project", default=None, help="GCP project ID.")
@click.option("--region", default=None, help="GCP region.")
@click.option(
    "--target",
    type=click.Choice(USER_TARGETS),
    default=None,
    help="Deployment target.",
)
@click.option("--resource", default=None, help="Full or short GCP resource name.")
@click.option(
    "--catalog-project",
    default=None,
    help="Catalog home project hosting gs://<home>-agents-cli.",
)
@click.option("--revision", default=None, help="Cloud Run revision filter.")
@click.option(
    "--severity",
    type=click.Choice(_SEVERITIES, case_sensitive=False),
    default=None,
    help="Minimum log severity.",
)
@click.option("--since", default=None, help="ISO-8601 lower timestamp bound.")
@click.option("--until", default=None, help="ISO-8601 upper timestamp bound.")
@click.option("--query", default=None, help="Free-text SEARCH() filter.")
@click.option(
    "--limit",
    type=click.IntRange(1, 1000),
    default=100,
    show_default=True,
    help="Maximum entries to return.",
)
@click.option("--page-token", default=None, help="Pagination token from a prior call.")
@click.option("--json", "as_json", is_flag=True, default=False, help="Output as JSON.")
def cmd_logs(
    *,
    directory: Path | None,
    agent: str | None,
    env: str | None,
    project: str | None,
    region: str | None,
    target: str | None,
    resource: str | None,
    catalog_project: str | None,
    revision: str | None,
    severity: str | None,
    since: str | None,
    until: str | None,
    query: str | None,
    limit: int,
    page_token: str | None,
    as_json: bool,
) -> None:
    """List recent Cloud Logging entries for a deployed agent."""
    client = GcpClient()
    doc = json_error_boundary(
        as_json,
        lambda: fetch_deployment_logs(
            client,
            agent=agent,
            env=env,
            project=project,
            region=region,
            target=target,
            resource=resource,
            catalog_project=catalog_project,
            revision=revision,
            severity=severity,
            since=since,
            until=until,
            query=query,
            limit=limit,
            page_token=page_token,
            cwd=directory.resolve() if directory is not None else None,
        ),
    )
    if as_json:
        emit(doc)
        return

    console = Console()
    for entry in doc["entries"]:
        body = _format_log_line(entry)
        suffix = f" {body}" if body else ""
        console.print(
            f"{entry['timestamp']} [{entry['severity']}]{suffix}",
            markup=False,
        )
    if not doc["entries"]:
        console.print("No log entries matched.")
    for note in doc.get("notes") or []:
        console.print(f"Note: {note}", markup=False)
