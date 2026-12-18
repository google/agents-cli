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

"""`agents-cli deployments revisions`."""

from __future__ import annotations

import contextvars
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import click

from google.agents.cli._click import directory_option
from google.agents.cli._json_output import json_error_boundary
from google.agents.cli._output import Console, emit
from google.agents.cli._targets import USER_TARGETS, schema_user_target
from google.agents.cli.deployments._gcp import (
    CLOUD_RUN_API_BASE,
    GcpClient,
    GcpHttpError,
    NotDeployedError,
    ResolvedDeployment,
    require_core_deployment,
    resolve_deployment,
)

REVISIONS_SCHEMA = "revisions/v1"
_MAX_REVISIONS = 10


def fetch_deployment_revisions(
    client: GcpClient,
    *,
    agent: str | None = None,
    env: str | None = None,
    project: str | None = None,
    region: str | None = None,
    target: str | None = None,
    resource: str | None = None,
    catalog_project: str | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
) -> dict[str, Any]:
    """Read live revisions and traffic split as `revisions/v1`."""
    notes: list[str] = []
    if env == "local" or target == "local":
        return {
            "schema": REVISIONS_SCHEMA,
            "agent": agent or "local",
            "env": env or "local",
            "traffic": [],
            "revisions": [],
            "notes": [
                "Live revisions apply to deployed Cloud Run and Agent Runtime environments, not local runs."
            ],
        }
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
            "schema": REVISIONS_SCHEMA,
            "agent": exc.agent,
            "env": exc.env or "local",
            "traffic": [],
            "revisions": [],
            "notes": [*notes, f"{exc.note}."],
        }
    resolved = require_core_deployment(resolved)

    if resolved.from_local_record:
        raise click.ClickException(
            f"Agent '{resolved.agent}' ({resolved.env}) is a local catalog record, "
            "which only provides trajectories and eval sources; revisions are not available."
        )
    if resolved.target == "none":
        raise click.ClickException(
            f"Agent '{resolved.agent}' has no endpoint, so revisions are not available."
        )
    if resolved.target == "cloud_run":
        return _fetch_cloud_run_revisions(client, resolved, notes)
    if resolved.target == "agent_runtime":
        return _fetch_agent_runtime_revisions(client, resolved, notes)

    schema_target = schema_user_target(resolved.target)
    notes.append(
        f"Live revision listing is not supported for target '{resolved.target}'."
    )
    doc: dict[str, Any] = {
        "schema": REVISIONS_SCHEMA,
        "agent": resolved.agent,
        "env": resolved.env,
        "target": schema_target,
        "resource": resolved.resource,
        "traffic": [],
        "revisions": [],
        "notes": notes,
    }
    if resolved.url:
        doc["endpoint"] = resolved.url
    return _with_protocols(doc, resolved)


def _with_protocols(doc: dict[str, Any], resolved: ResolvedDeployment) -> dict[str, Any]:
    """Adds what the deployment serves and its app name, when known."""
    if resolved.protocols:
        doc["protocols"] = list(resolved.protocols)
    if resolved.app_name:
        doc["app_name"] = resolved.app_name
    return doc


def _fetch_cloud_run_revisions(
    client: GcpClient,
    resolved: ResolvedDeployment,
    notes: list[str],
) -> dict[str, Any]:
    svc_url = f"{CLOUD_RUN_API_BASE}/{resolved.resource}"
    revs_url = f"{CLOUD_RUN_API_BASE}/{resolved.resource}/revisions"

    def _get_svc() -> Any:
        return client.get_json(resolved.project, svc_url)

    def _get_revs() -> tuple[Any, GcpHttpError | None]:
        try:
            return (
                client.get_json(
                    resolved.project, revs_url, params={"pageSize": _MAX_REVISIONS}
                ),
                None,
            )
        except GcpHttpError as exc:
            return {}, exc

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_svc = pool.submit(lambda ctx: ctx.run(_get_svc), contextvars.copy_context())
        f_revs = pool.submit(lambda ctx: ctx.run(_get_revs), contextvars.copy_context())
        try:
            svc = f_svc.result()
        except GcpHttpError as exc:
            if exc.status_code == 404:
                f_revs.cancel()
                notes.append(
                    f"Cloud Run service '{resolved.resource}' was not found; "
                    "it may still be deploying or deleted."
                )
                return _with_protocols(
                    {
                        "schema": REVISIONS_SCHEMA,
                        "agent": resolved.agent,
                        "env": resolved.env,
                        "target": "cloud_run",
                        "resource": resolved.resource,
                        "traffic": [],
                        "revisions": [],
                        "notes": notes,
                    },
                    resolved,
                )
            if exc.status_code == 403:
                raise click.ClickException(
                    f"Access denied reading '{resolved.resource}' (grant roles/run.viewer)."
                ) from exc
            raise click.ClickException(exc.message) from exc
        revs_payload, revs_err = f_revs.result()

    if revs_err is not None:
        notes.append(f"Could not list Cloud Run revisions: {revs_err.message}")

    latest_ready = _short_name(svc.get("latestReadyRevision"))
    traffic_entries = _parse_cloud_run_traffic(svc, latest_ready)
    serving_percents = {t["revision"]: t["percent"] for t in traffic_entries}

    raw_revs = (
        revs_payload.get("revisions") if isinstance(revs_payload, Mapping) else None
    )
    rev_items = (
        [r for r in raw_revs if isinstance(r, Mapping)]
        if isinstance(raw_revs, list)
        else []
    )
    rev_items.sort(key=lambda r: str(r.get("createTime") or ""), reverse=True)

    revisions: list[dict[str, Any]] = []
    for item in rev_items[:_MAX_REVISIONS]:
        rev_id = _short_name(item.get("name"))
        created = _opt_str(item.get("createTime")) or "1970-01-01T00:00:00Z"
        if not rev_id:
            continue
        state = _cloud_run_revision_state(
            item, traffic_percent=serving_percents.get(rev_id, 0)
        )
        entry: dict[str, Any] = {
            "id": rev_id,
            "created": created,
            "state": state,
        }
        image = _extract_cloud_run_image(item)
        if image:
            entry["image"] = image
        ref = _extract_revision_ref(
            item, fallback_ref=resolved.ref if state == "serving" else None
        )
        if ref:
            entry["ref"] = ref
        entry.update(_extract_cloud_run_details(item, svc))
        revisions.append(entry)

    current = _pick_current_revision(traffic_entries)
    doc: dict[str, Any] = {
        "schema": REVISIONS_SCHEMA,
        "agent": resolved.agent,
        "env": resolved.env,
        "target": "cloud_run",
        "resource": resolved.resource,
        "traffic": traffic_entries,
        "revisions": revisions,
    }
    service_uri = _opt_str(svc.get("uri"))
    endpoint = service_uri or resolved.url
    if endpoint:
        doc["endpoint"] = endpoint
        # Tells a caller whether the address is the service's own or a record's.
        doc["endpoint_source"] = "service_uri" if service_uri else "record"
    if current:
        doc["current"] = current
    if notes:
        doc["notes"] = notes
    return _with_protocols(doc, resolved)


def _parse_cloud_run_traffic(
    svc: Mapping[str, Any], latest_ready: str | None
) -> list[dict[str, Any]]:
    raw_traffic = svc.get("trafficStatuses") or svc.get("traffic")
    if not isinstance(raw_traffic, list):
        return []
    entries: list[dict[str, Any]] = []
    for item in raw_traffic:
        if not isinstance(item, Mapping):
            continue
        rev = _short_name(item.get("revision")) or latest_ready
        pct = item.get("percent")
        if not rev or not isinstance(pct, int):
            continue
        entry: dict[str, Any] = {"revision": rev, "percent": max(0, min(100, pct))}
        tag = _opt_str(item.get("tag"))
        if tag:
            entry["tag"] = tag
        entries.append(entry)
    return entries


def _cloud_run_revision_state(item: Mapping[str, Any], *, traffic_percent: int) -> str:
    if traffic_percent > 0:
        return "serving"
    if item.get("reconciling") is True:
        return "pending"
    conditions = item.get("conditions")
    if isinstance(conditions, list):
        for cond in conditions:
            if isinstance(cond, Mapping) and cond.get("type") == "Ready":
                st = str(cond.get("state") or cond.get("status") or "")
                if st in ("CONDITION_SUCCEEDED", "True"):
                    return "ready"
                if st in ("CONDITION_FAILED", "False"):
                    return "failed"
                if st in ("CONDITION_PENDING", "CONDITION_RECONCILING"):
                    return "pending"
    return "unknown"


def _extract_cloud_run_image(item: Mapping[str, Any]) -> str | None:
    containers = item.get("containers")
    if isinstance(containers, list) and containers:
        first = containers[0]
        if isinstance(first, Mapping):
            return _opt_str(first.get("image"))
    return None


def _opt_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _extract_cloud_run_details(
    item: Mapping[str, Any], svc: Mapping[str, Any]
) -> dict[str, Any]:
    details: dict[str, Any] = {}
    deployed_by = _opt_str(item.get("lastModifier")) or _opt_str(svc.get("lastModifier"))
    if deployed_by:
        details["deployed_by"] = deployed_by
    containers = item.get("containers")
    container = (
        containers[0]
        if isinstance(containers, list)
        and containers
        and isinstance(containers[0], Mapping)
        else {}
    )
    limits = (
        (container.get("resources") or {}).get("limits")
        if isinstance(container.get("resources"), Mapping)
        else None
    )
    if isinstance(limits, Mapping):
        if cpu := _opt_str(limits.get("cpu")):
            details["cpu"] = cpu
        if memory := _opt_str(limits.get("memory")):
            details["memory"] = memory
    ports = container.get("ports")
    if isinstance(ports, list) and ports and isinstance(ports[0], Mapping):
        if (port := _opt_int(ports[0].get("containerPort"))) is not None:
            details["port"] = port
    scaling = item.get("scaling")
    if isinstance(scaling, Mapping):
        if (min_inst := _opt_int(scaling.get("minInstanceCount"))) is not None:
            details["min_instances"] = min_inst
        if (max_inst := _opt_int(scaling.get("maxInstanceCount"))) is not None:
            details["max_instances"] = max_inst
    if (concurrency := _opt_int(item.get("maxInstanceRequestConcurrency"))) is not None:
        details["concurrency"] = concurrency
    if timeout := _opt_str(item.get("timeout")):
        details["timeout"] = timeout
    tmpl = svc.get("template")
    sa = _opt_str(item.get("serviceAccount")) or (
        _opt_str(tmpl.get("serviceAccount")) if isinstance(tmpl, Mapping) else None
    )
    if sa:
        details["service_account"] = sa
    if ingress := _opt_str(svc.get("ingress")):
        details["ingress"] = ingress
    env_keys: list[str] = []
    secret_keys: list[str] = []
    raw_env = container.get("env")
    if isinstance(raw_env, list):
        for var in raw_env:
            if not isinstance(var, Mapping):
                continue
            name = _opt_str(var.get("name"))
            if not name:
                continue
            vs = var.get("valueSource")
            if isinstance(vs, Mapping) and "secretKeyRef" in vs:
                secret_keys.append(name)
            else:
                env_keys.append(name)
    if env_keys:
        details["env_keys"] = list(dict.fromkeys(env_keys))
    if secret_keys:
        details["secret_keys"] = list(dict.fromkeys(secret_keys))
    return details


def _extract_agent_runtime_details(
    item: Mapping[str, Any], engine: Mapping[str, Any]
) -> dict[str, Any]:
    details: dict[str, Any] = {}
    raw_spec = item.get("spec")
    raw_engine_spec = engine.get("spec")
    spec: Mapping[str, Any] = raw_spec if isinstance(raw_spec, Mapping) else {}
    engine_spec: Mapping[str, Any] = (
        raw_engine_spec if isinstance(raw_engine_spec, Mapping) else {}
    )
    raw_dep = spec.get("deploymentSpec") or engine_spec.get("deploymentSpec")
    dep = raw_dep if isinstance(raw_dep, Mapping) else {}
    limits = dep.get("resourceLimits")
    if isinstance(limits, Mapping):
        if cpu := _opt_str(limits.get("cpu")):
            details["cpu"] = cpu
        if memory := _opt_str(limits.get("memory")):
            details["memory"] = memory
    if (min_inst := _opt_int(dep.get("minInstances"))) is not None:
        details["min_instances"] = min_inst
    if (max_inst := _opt_int(dep.get("maxInstances"))) is not None:
        details["max_instances"] = max_inst
    if (concurrency := _opt_int(dep.get("containerConcurrency"))) is not None:
        details["concurrency"] = concurrency
    cspec = spec.get("containerSpec") or engine_spec.get("containerSpec")
    if isinstance(cspec, Mapping):
        ports = cspec.get("ports")
        if isinstance(ports, list) and ports and isinstance(ports[0], Mapping):
            if (port := _opt_int(ports[0].get("containerPort"))) is not None:
                details["port"] = port
    sa = _opt_str(spec.get("serviceAccount")) or _opt_str(
        engine_spec.get("serviceAccount")
    )
    if sa:
        details["service_account"] = sa
    identity_type = _opt_str(spec.get("identityType")) or _opt_str(
        engine_spec.get("identityType")
    )
    if identity_type:
        details["identity_type"] = identity_type
    framework = _opt_str(spec.get("agentFramework")) or _opt_str(
        engine_spec.get("agentFramework")
    )
    if framework:
        details["framework"] = framework
    if psc := spec.get("pscInterfaceConfig") or engine_spec.get("pscInterfaceConfig"):
        if isinstance(psc, Mapping) and psc.get("networkAttachment"):
            details["ingress"] = "psc"
    env_keys: list[str] = []
    raw_env = dep.get("env")
    if isinstance(raw_env, list):
        for var in raw_env:
            if isinstance(var, Mapping) and (name := _opt_str(var.get("name"))):
                env_keys.append(name)
    secret_keys: list[str] = []
    raw_secrets = dep.get("secretEnv")
    if isinstance(raw_secrets, list):
        for sec in raw_secrets:
            if isinstance(sec, Mapping) and (name := _opt_str(sec.get("name"))):
                secret_keys.append(name)
    if env_keys:
        details["env_keys"] = list(dict.fromkeys(env_keys))
    if secret_keys:
        details["secret_keys"] = list(dict.fromkeys(secret_keys))
    return details


def _extract_revision_ref(
    item: Mapping[str, Any], *, fallback_ref: str | None
) -> str | None:
    labels = item.get("labels")
    if isinstance(labels, Mapping):
        for k in ("commit-sha", "git-sha", "ref"):
            val = _opt_str(labels.get(k))
            if val:
                return val
    annotations = item.get("annotations")
    if isinstance(annotations, Mapping):
        val = _opt_str(annotations.get("agents-cli.google.com/commit"))
        if val:
            return val
    return fallback_ref


def _fetch_agent_runtime_revisions(
    client: GcpClient,
    resolved: ResolvedDeployment,
    notes: list[str],
) -> dict[str, Any]:
    engine_url = (
        f"https://{resolved.region}-aiplatform.googleapis.com/v1/{resolved.resource}"
    )
    revs_url = (
        f"https://{resolved.region}-aiplatform.googleapis.com/v1beta1/"
        f"{resolved.resource}/runtimeRevisions"
    )

    def _get_engine() -> Any:
        return client.get_json(resolved.project, engine_url)

    def _get_revs() -> tuple[Any, GcpHttpError | None]:
        try:
            return (
                client.get_json(
                    resolved.project, revs_url, params={"pageSize": _MAX_REVISIONS}
                ),
                None,
            )
        except GcpHttpError as exc:
            return {}, exc

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_engine = pool.submit(
            lambda ctx: ctx.run(_get_engine), contextvars.copy_context()
        )
        f_revs = pool.submit(lambda ctx: ctx.run(_get_revs), contextvars.copy_context())
        try:
            engine = f_engine.result()
        except GcpHttpError as exc:
            if exc.status_code == 404:
                raise click.ClickException(
                    f"Agent Runtime engine '{resolved.resource}' was not found."
                ) from exc
            if exc.status_code == 403:
                raise click.ClickException(
                    f"Access denied reading '{resolved.resource}' "
                    "(grant roles/aiplatform.viewer)."
                ) from exc
            raise click.ClickException(exc.message) from exc
        revs_payload, revs_err = f_revs.result()

    if revs_err is not None:
        notes.append(f"Could not read v1beta1 runtimeRevisions: {revs_err.message}")

    raw_revs = (
        revs_payload.get("reasoningEngineRuntimeRevisions")
        if isinstance(revs_payload, Mapping)
        else None
    )
    rev_items = (
        [r for r in raw_revs if isinstance(r, Mapping)]
        if isinstance(raw_revs, list)
        else []
    )
    rev_items.sort(key=lambda r: str(r.get("createTime") or ""), reverse=True)

    revisions: list[dict[str, Any]] = []
    active_id: str | None = None
    for item in rev_items[:_MAX_REVISIONS]:
        rev_id = _short_name(item.get("name"))
        if not rev_id:
            continue
        created = (
            _opt_str(item.get("createTime"))
            or _opt_str(engine.get("createTime"))
            or "1970-01-01T00:00:00Z"
        )
        raw_state = str(item.get("state") or "")
        if raw_state == "ACTIVE":
            state = "serving"
            if active_id is None:
                active_id = rev_id
        elif raw_state == "ARCHIVED":
            state = "retired"
        elif raw_state == "FAILED":
            state = "failed"
        elif raw_state in ("CREATING", "STATE_UNSPECIFIED"):
            state = "pending"
        else:
            state = "unknown"

        entry: dict[str, Any] = {
            "id": rev_id,
            "created": created,
            "state": state,
        }
        raw_spec = item.get("spec")
        spec = raw_spec if isinstance(raw_spec, Mapping) else {}
        raw_cspec = spec.get("containerSpec")
        cspec = raw_cspec if isinstance(raw_cspec, Mapping) else {}
        image = _opt_str(cspec.get("imageUri"))
        if image:
            entry["image"] = image
        if state == "serving" and resolved.ref:
            entry["ref"] = resolved.ref
        entry.update(_extract_agent_runtime_details(item, engine))
        revisions.append(entry)

    traffic = [{"revision": active_id, "percent": 100}] if active_id else []
    doc: dict[str, Any] = {
        "schema": REVISIONS_SCHEMA,
        "agent": resolved.agent,
        "env": resolved.env,
        "target": "agent_runtime",
        "resource": resolved.resource,
        "traffic": traffic,
        "revisions": revisions,
    }
    if resolved.url:
        doc["endpoint"] = resolved.url
    if active_id:
        doc["current"] = active_id
    if notes:
        doc["notes"] = notes
    return _with_protocols(doc, resolved)


def _pick_current_revision(traffic: list[dict[str, Any]]) -> str | None:
    serving = [t for t in traffic if t.get("percent", 0) > 0]
    if not serving:
        return None
    best = max(serving, key=lambda t: int(t["percent"]))
    return str(best["revision"])


def _short_name(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    return value.rsplit("/", 1)[-1]


def _opt_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


@click.command("revisions")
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
@click.option("--json", "as_json", is_flag=True, default=False, help="Output as JSON.")
def cmd_revisions(
    *,
    directory: Path | None,
    agent: str | None,
    env: str | None,
    project: str | None,
    region: str | None,
    target: str | None,
    resource: str | None,
    catalog_project: str | None,
    as_json: bool,
) -> None:
    """Show live revisions and traffic split for a deployed agent."""
    client = GcpClient()
    doc = json_error_boundary(
        as_json,
        lambda: fetch_deployment_revisions(
            client,
            agent=agent,
            env=env,
            project=project,
            region=region,
            target=target,
            resource=resource,
            catalog_project=catalog_project,
            cwd=directory.resolve() if directory is not None else None,
        ),
    )
    if as_json:
        emit(doc)
        return

    console = Console()
    if "resource" in doc:
        console.print(
            f"{doc['agent']} ({doc['env']}) [{doc['target']}] {doc['resource']}",
            markup=False,
        )
    else:
        console.print(f"{doc['agent']} ({doc['env']}): no deployment", markup=False)
    if doc.get("current"):
        console.print(f"Current revision: {doc['current']}", markup=False)
    for rev in doc["revisions"]:
        console.print(f"  {rev['id']}  {rev['state']}  {rev['created']}", markup=False)
    for note in doc.get("notes") or []:
        console.print(f"Note: {note}", markup=False)
