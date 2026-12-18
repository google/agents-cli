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

"""Put an agent in ACC, or take it out: the registry entry first, the record second.

`deploy`, `hub add`, `hub link`, `hub remove` and `hub migrate-registry` all
go through here, so they write the same marker and the same record.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import click

from google.agents.cli._gcp_client import CLOUD_RUN_API_BASE, GcpClient, GcpHttpError
from google.agents.cli._targets import target_supports
from google.agents.cli.deployments._live_status import is_stale_deploying, opt_str
from google.agents.cli.hub import marker, registry
from google.agents.cli.hub.fleet import fleet_resource_key
from google.agents.cli.hub.local_store import (
    LOCAL_NONE_RESOURCE,
    LocalRecordStore,
)
from google.agents.cli.hub.record_check import (
    CLOUD_RUN,
    ENGINE,
    PROJECT_ID,
    none_service_id,
    none_service_name,
    valid_entry,
)
from google.agents.cli.hub.records import (
    DEFAULT_BUCKET_LOCATION,
    CatalogRecord,
    CatalogStore,
    RecordConflictError,
    RecordExistsError,
    merge,
)

_REGISTRY_ROLES = (
    "Writing Agent Registry needs roles/agentregistry.editor on the home project, "
    "and roles/aiplatform.user for an Agent Runtime engine."
)
# Keys tied to the specific deployed resource; cleared when replacing a missing
# resource so agent/env metadata (`owners`, `eval_sources`, `harness`, `repo`) survives.
_RESOURCE_BOUND_KEYS = frozenset(
    {
        "entry",
        "url",
        "trajectories",
        "run_url",
        "fleet",
        "project",
        "deployed_by",
        "ref",
        "protocols",
        "framework_version",
        "deploy_state",
        "deploy_started_at",
        "deploy_error",
        "deploy_operation",
    }
)


@dataclass(frozen=True)
class PutPlan:
    """What `put` would write, computed from the existing record and Agent Registry."""

    record: dict[str, Any]
    existing: dict[str, Any] | None
    generation: str
    # One of "create", "mark", "unchanged", "delete-old", "none".
    registry: str
    # Old `none` Service to delete after writing the upgraded record, if any.
    old_none_entry: str | None = None
    # Old resource replaced because it no longer exists (404), if any.
    replaced_resource: str | None = None
    # Old Agent Registry Service whose marker is stripped after replacing a missing resource.
    replaced_entry: str | None = None
    # Non-null when written to `registry/<agent>~<env>~<deployment_id>.json`.
    deployment_id: str | None = None


@dataclass(frozen=True)
class PutResult:
    """Result of `put`: record URL, written record, and any non-fatal warnings."""

    url: str
    record: dict[str, Any]
    warnings: tuple[str, ...] = ()
    replaced_resource: str | None = None


def _cloud_run_registry_service_id(
    service: str, res_project: str, home: str, deployment_id: str | None
) -> str:
    if deployment_id and res_project != home:
        return registry.service_id(f"{service}-{deployment_id}")
    return registry.service_id(service)


def _url_registry_service_id(agent: str, env: str, deployment_id: str | None) -> str:
    if deployment_id:
        return registry.service_id(f"{agent}-{env}-{deployment_id}")
    return registry.service_id(f"{agent}-{env}")


def _same_resource(
    home: str, existing: CatalogRecord, resource: str, project_hint: str
) -> bool:
    existing_proj = str(existing.raw.get("project") or home)
    new_proj = project_hint or home
    return fleet_resource_key(existing.resource, existing_proj) == fleet_resource_key(
        resource, new_proj
    )


def inspect_registry_action(
    store: CatalogStore,
    home: str,
    record: Mapping[str, Any],
    path: marker.RecordPath,
) -> str:
    """Read-only check of what `register` would do: `'create'`, `'mark'`, or `'unchanged'`."""
    target = str(record["target"])
    resource = str(record["resource"])
    dep_raw = record.get("deployment_id")
    dep_id = str(dep_raw) if isinstance(dep_raw, str) and dep_raw else None
    client = store.client
    try:
        if target == "agent_runtime" and ENGINE.fullmatch(resource):
            return registry.engine_marker_state(client, resource, path)
        if target == "cloud_run" and (match := CLOUD_RUN.fullmatch(resource)):
            res_project, location, service = match.groups()
            sid = _cloud_run_registry_service_id(service, res_project, home, dep_id)
            name = f"projects/{home}/locations/{location}/services/{sid}"
            return registry.service_marker_state(client, name, path)
        if target_supports(target, "url_resource") and resource.startswith("https://"):
            sid = _url_registry_service_id(
                str(record["agent"]), str(record["env"]), dep_id
            )
            name = f"projects/{home}/locations/{registry.GLOBAL}/services/{sid}"
            return registry.service_marker_state(client, name, path)
        if target == "none":
            name = none_service_name(home, str(record["agent"]), str(record["env"]))
            return registry.service_marker_state(client, name, path)
    except GcpHttpError as e:
        raise click.ClickException(
            f"Could not read Agent Registry for {record['agent']}: {e.message}."
        ) from e
    raise click.ClickException(
        f"A {target} agent at {resource} cannot go in Agent Registry: use an Agent "
        "Runtime or Cloud Run resource name, or an https URL."
    )


class _RemoteStoreAdapter:
    """Adapts `(CatalogStore, home, location)` to `RecordStore` for the shared put/merge path."""

    def __init__(
        self,
        store: CatalogStore,
        home: str,
        *,
        location: str = DEFAULT_BUCKET_LOCATION,
    ) -> None:
        self._store = store
        self._home = home
        self._location = location

    def read(
        self, agent: str, env: str, *, deployment_id: str | None = None
    ) -> tuple[CatalogRecord | None, str]:
        return self._store.read_registry_record(
            self._home, agent, env, deployment_id=deployment_id
        )

    def list_deployment_ids(self, agent: str, env: str) -> list[tuple[str | None, str]]:
        """List `(deployment_id, resource)` pairs stored in `registry/` for `(agent, env)`."""
        found: list[tuple[str | None, str]] = []
        for name, meta in self._store.list_registry_records_for(
            self._home, agent, env
        ).items():
            parsed = marker.parse_entry_name(name)
            dep_id = parsed[2] if parsed else None
            found.append((dep_id, str(meta.get("resource") or "")))
        return found

    def write(self, record: Mapping[str, Any], *, if_version: str | None = None) -> str:
        return self._store.write_registry_record(
            self._home,
            record,
            location=self._location,
            if_generation_match=if_version,
        )

    def check_eval_source_conflicts(
        self, agent: str, env: str, eval_sources: Mapping[str, str]
    ) -> None:
        self._store.check_eval_source_conflicts(self._home, agent, env, eval_sources)


def _check_existing_resource(
    client: GcpClient, home: str, existing: CatalogRecord
) -> tuple[str, str | None]:
    """Check whether an existing record's cloud resource still exists (using caller creds).

    Returns `("missing", None)` only on a confirmed 404 from Cloud Run or
    Vertex AI Agent Runtime, `("exists", None)` on 2xx, `("unknown", reason)` on
    other errors (403, 5xx, network), and `("unsupported", None)` when the target
    has no GCP resource endpoint (such as `gke` or `other` URLs).
    """
    # An active first deploy may still be building before Cloud Run creates the
    # service resource, so do not treat it as missing and overwrite the slot.
    if existing.raw.get("deploy_state") == "deploying" and not is_stale_deploying(
        opt_str(existing.raw.get("deploy_started_at"))
    ):
        return "exists", None
    target = existing.target
    resource = existing.resource
    if target == "cloud_run":
        match = CLOUD_RUN.fullmatch(resource)
        if not match or match.group(2) == registry.GLOBAL:
            return "unsupported", None
        url = f"{CLOUD_RUN_API_BASE}/{resource}"
        match_project = match.group(1)
    elif target == "agent_runtime":
        match = ENGINE.fullmatch(resource)
        if not match or match.group(2) == registry.GLOBAL:
            return "unsupported", None
        match_project, location = match.group(1), match.group(2)
        url = f"https://{location}-aiplatform.googleapis.com/v1/{resource}"
    else:
        return "unsupported", None

    raw_project = existing.raw.get("project")
    if isinstance(raw_project, str) and PROJECT_ID.fullmatch(raw_project):
        billing = raw_project
    elif PROJECT_ID.fullmatch(match_project):
        billing = match_project
    else:
        billing = home

    try:
        client.get_json(billing, url, params={"fields": "name"})
    except GcpHttpError as e:
        if e.status_code == 404:
            return "missing", None
        return "unknown", e.message
    except click.ClickException as e:
        return "unknown", e.message
    return "exists", None


def _plan_store(
    store: Any,
    agent: str,
    env: str,
    owned_fields: Mapping[str, Any],
    *,
    home: str,
    resource: str | None,
    target: str | None,
    written_by: str,
    replace: bool,
    default_none_resource: str,
    include_entry_for_none: bool,
    check_missing: Callable[[CatalogRecord], tuple[str, str | None]] | None = None,
) -> tuple[
    dict[str, Any],
    CatalogRecord | None,
    str,
    str | None,
    str | None,
    str | None,
    str | None,
]:
    """Read, resolve slot/target/resource, merge, and check eval_source conflicts."""
    legacy_rec, legacy_gen = store.read(agent, env)
    old_none_entry: str | None = None
    replaced_resource: str | None = None
    replaced_entry: str | None = None
    slot_dep_id: str | None = None
    existing_rec: CatalogRecord | None = legacy_rec
    version: str = legacy_gen

    if resource is None:
        if legacy_rec is not None:
            resolved_target = legacy_rec.target
            resolved_resource = legacy_rec.resource
        else:
            candidates = (
                store.list_deployment_ids(agent, env)
                if hasattr(store, "list_deployment_ids")
                else [
                    (
                        (
                            str(r.raw.get("deployment_id"))
                            if isinstance(r.raw.get("deployment_id"), str)
                            and r.raw.get("deployment_id")
                            else None
                        ),
                        r.resource,
                    )
                    for r in store.list_for(agent, env)
                ]
            )
            if len(candidates) == 1:
                slot_dep_id = candidates[0][0]
                existing_rec, version = store.read(agent, env, deployment_id=slot_dep_id)
                assert existing_rec is not None
                resolved_target = existing_rec.target
                resolved_resource = existing_rec.resource
            elif len(candidates) > 1:
                resources_list = ", ".join(r for _, r in candidates)
                raise click.ClickException(
                    f"Agent {agent} has multiple deployments in env {env} "
                    f"({resources_list}). Pass RESOURCE to update one."
                )
            else:
                resolved_target = "none"
                resolved_resource = default_none_resource
    else:
        resolved_target = target or ""
        resolved_resource = resource
        project_hint = str(owned_fields.get("project") or home)
        computed_dep_id = marker.deployment_id_for_resource(
            resolved_target, resource, project=project_hint
        )
        if legacy_rec is not None:
            if legacy_rec.target == "none":
                if include_entry_for_none:
                    old_none_entry = str(
                        legacy_rec.raw.get("entry") or legacy_rec.resource
                    )
            elif _same_resource(home, legacy_rec, resource, project_hint):
                pass
            else:
                status, _ = (
                    check_missing(legacy_rec)
                    if check_missing is not None
                    else ("unsupported", None)
                )
                if status == "missing":
                    replaced_resource = legacy_rec.resource
                    if include_entry_for_none:
                        raw_entry = legacy_rec.raw.get("entry")
                        if isinstance(raw_entry, str) and raw_entry:
                            replaced_entry = raw_entry
                else:
                    slot_dep_id = computed_dep_id
                    existing_rec, version = store.read(
                        agent, env, deployment_id=slot_dep_id
                    )
        else:
            keyed_rec, keyed_gen = store.read(agent, env, deployment_id=computed_dep_id)
            if keyed_rec is not None:
                slot_dep_id = computed_dep_id
                existing_rec, version = keyed_rec, keyed_gen

    caller_fields: dict[str, Any] = {
        **owned_fields,
        "agent": agent,
        "env": env,
        "target": resolved_target,
        "resource": resolved_resource,
        "written_by": written_by,
    }
    if slot_dep_id is not None:
        caller_fields["deployment_id"] = slot_dep_id
    if resolved_target == "none" and include_entry_for_none:
        caller_fields["entry"] = resolved_resource

    existing_raw: Mapping[str, Any] | None = (
        existing_rec.raw if existing_rec is not None else None
    )
    if replaced_resource is not None and existing_raw is not None:
        existing_raw = {
            k: v for k, v in existing_raw.items() if k not in _RESOURCE_BOUND_KEYS
        }
    merged = merge(
        existing_raw,
        caller_fields,
        replace=replace,
    )
    if not include_entry_for_none:
        merged.pop("entry", None)
    eval_sources = merged.get("eval_sources")
    if isinstance(eval_sources, Mapping) and eval_sources:
        store.check_eval_source_conflicts(agent, env, eval_sources)
    return (
        merged,
        existing_rec,
        version,
        old_none_entry,
        replaced_resource,
        replaced_entry,
        slot_dep_id,
    )


def plan_put(
    store: CatalogStore,
    home: str,
    agent: str,
    env: str,
    owned_fields: Mapping[str, Any],
    *,
    resource: str | None = None,
    target: str | None = None,
    written_by: str,
    replace: bool = False,
    inspect_registry: bool = False,
    replace_if_missing: bool = False,
) -> PutPlan:
    """Read the existing registry record, check conflicts, and compute the merged record."""
    check_missing = (
        (lambda rec: _check_existing_resource(store.client, home, rec))
        if replace_if_missing
        else None
    )
    (
        merged,
        existing_rec,
        generation,
        old_none_entry,
        replaced_resource,
        replaced_entry,
        slot_dep_id,
    ) = _plan_store(
        _RemoteStoreAdapter(store, home),
        agent,
        env,
        owned_fields,
        home=home,
        resource=resource,
        target=target,
        written_by=written_by,
        replace=replace,
        default_none_resource=none_service_name(home, agent, env),
        include_entry_for_none=True,
        check_missing=check_missing,
    )
    reg_action = "delete-old" if old_none_entry else "mark"
    if inspect_registry and not old_none_entry:
        reg_action = inspect_registry_action(
            store,
            home,
            merged,
            marker.record_path(home, agent, env, deployment_id=slot_dep_id),
        )
    return PutPlan(
        record=merged,
        existing=dict(existing_rec.raw) if existing_rec is not None else None,
        generation=generation,
        registry=reg_action,
        old_none_entry=old_none_entry,
        replaced_resource=replaced_resource,
        replaced_entry=replaced_entry,
        deployment_id=slot_dep_id,
    )


def plan_put_local(
    store: LocalRecordStore,
    agent: str,
    env: str,
    owned_fields: Mapping[str, Any],
    *,
    resource: str | None = None,
    target: str | None = None,
    written_by: str = "add",
    replace: bool = False,
) -> PutPlan:
    """Read the existing local record, check conflicts, and compute the merged record (offline)."""
    merged, existing_rec, version, _, _, _, slot_dep_id = _plan_store(
        store,
        agent,
        env,
        owned_fields,
        home="",
        resource=resource,
        target=target,
        written_by=written_by,
        replace=replace,
        default_none_resource=LOCAL_NONE_RESOURCE,
        include_entry_for_none=False,
    )
    return PutPlan(
        record=merged,
        existing=dict(existing_rec.raw) if existing_rec is not None else None,
        generation=version,
        registry="none",
        old_none_entry=None,
        deployment_id=slot_dep_id,
    )


def put_local(
    store: LocalRecordStore,
    agent: str,
    env: str,
    owned_fields: Mapping[str, Any],
    *,
    resource: str | None = None,
    target: str | None = None,
    written_by: str = "add",
    retry: str,
    replace: bool = False,
) -> PutResult:
    """Read, merge, and version-checked write one local record; retries once on conflict."""
    for attempt in range(2):
        plan = plan_put_local(
            store,
            agent,
            env,
            owned_fields,
            resource=resource,
            target=target,
            written_by=written_by,
            replace=replace,
        )
        try:
            where = store.write(plan.record, if_version=plan.generation)
        except RecordConflictError as e:
            if attempt == 0:
                continue
            raise click.ClickException(
                f"{e.url} changed while it was being written. Run `{retry}` again."
            ) from e
        return PutResult(url=where, record=plan.record)
    raise AssertionError("unreachable")


def put(
    store: CatalogStore,
    home: str,
    agent: str,
    env: str,
    owned_fields: Mapping[str, Any],
    *,
    resource: str | None = None,
    target: str | None = None,
    written_by: str,
    location: str,
    retry: str,
    replace: bool = False,
    replace_if_missing: bool = False,
) -> PutResult:
    """Read, merge, mark Agent Registry, and generation-checked write one catalog record.

    Retries once on HTTP 412 (rereading the latest generation and re-merging); on a
    second 412, fails naming `retry`. Upgrades an existing `none` record by writing
    the new record first and then deleting the old `none` Service. With
    `replace_if_missing=True`, replaces an existing record whose cloud resource
    returns 404 and strips only our ACC marker from its previous registry Service.
    """
    adapter = _RemoteStoreAdapter(store, home, location=location)
    aborted_path: marker.RecordPath | None = None
    for attempt in range(2):
        plan = plan_put(
            store,
            home,
            agent,
            env,
            owned_fields,
            resource=resource,
            target=target,
            written_by=written_by,
            replace=replace,
            replace_if_missing=replace_if_missing,
        )
        path = marker.record_path(home, agent, env, deployment_id=plan.deployment_id)
        if aborted_path is not None and aborted_path != path:
            # Attempt 0 marked this entry for the legacy slot right before GCS 412
            # revealed another resource took it; strip that aborted marker first.
            _strip_aborted_marker(store, home, plan.record, aborted_path)
        entry = register(store, home, plan.record, path)
        to_write = {**plan.record, "entry": entry}
        try:
            url = adapter.write(to_write, if_version=plan.generation)
        except RecordConflictError as e:
            if attempt == 0:
                aborted_path = path
                continue
            raise click.ClickException(
                f"{path.url} changed while it was being written. Run `{retry}` again."
            ) from e
        except click.ClickException as e:
            raise click.ClickException(
                f"{agent} is in Agent Registry, but its record was not written: "
                f"{e.message} ACC shows it as 'registered, no record' until you run "
                f"`{retry}` again."
            ) from e
        warnings: list[str] = []
        if plan.old_none_entry:
            old_match = valid_entry(plan.old_none_entry)
            if (
                old_match
                and old_match.group(5)
                and old_match.group(1) == home
                and old_match.group(2) == registry.GLOBAL
                and old_match.group(6) == none_service_id(agent, env)
            ):
                try:
                    registry.remove_none_service(store.client, plan.old_none_entry, path)
                except GcpHttpError as e:
                    delete_cmd = (
                        f"gcloud agent-registry services delete {old_match.group(6)} "
                        f"--project={home} --location=global"
                    )
                    warning = (
                        f"Wrote {url}, but could not delete the old no-endpoint "
                        f"Service {plan.old_none_entry}: {e.message}. Run `{delete_cmd}`."
                    )
                    logging.warning("%s", warning)
                    warnings.append(warning)
        if plan.replaced_entry and plan.replaced_entry != entry:
            old_match = valid_entry(plan.replaced_entry)
            if old_match and old_match.group(5) and old_match.group(1) == home:
                try:
                    registry.remove_service_marker(
                        store.client,
                        plan.replaced_entry,
                        path,
                        delete_if_ours=False,
                    )
                except GcpHttpError as e:
                    if e.status_code != 404:
                        warning = (
                            f"Wrote {url}, but could not remove the ACC marker from "
                            f"the previous Agent Registry Service "
                            f"{plan.replaced_entry}: {e.message}."
                        )
                        logging.warning("%s", warning)
                        warnings.append(warning)
        return PutResult(
            url=url,
            record=to_write,
            warnings=tuple(warnings),
            replaced_resource=plan.replaced_resource,
        )
    raise AssertionError("unreachable")


def _strip_aborted_marker(
    store: CatalogStore,
    home: str,
    record: Mapping[str, Any],
    aborted_path: marker.RecordPath,
) -> None:
    target = str(record["target"])
    resource = str(record["resource"])
    dep_raw = record.get("deployment_id")
    dep_id = str(dep_raw) if isinstance(dep_raw, str) and dep_raw else None
    try:
        if target == "agent_runtime" and ENGINE.fullmatch(resource):
            registry.remove_engine_marker(store.client, resource, home, aborted_path)
        elif target == "cloud_run" and (match := CLOUD_RUN.fullmatch(resource)):
            res_project, location, service = match.groups()
            sid = _cloud_run_registry_service_id(service, res_project, home, dep_id)
            svc_name = f"projects/{home}/locations/{location}/services/{sid}"
            registry.remove_service_marker(store.client, svc_name, aborted_path)
        elif target_supports(target, "url_resource") and resource.startswith("https://"):
            sid = _url_registry_service_id(
                str(record["agent"]), str(record["env"]), dep_id
            )
            svc_name = f"projects/{home}/locations/{registry.GLOBAL}/services/{sid}"
            registry.remove_service_marker(store.client, svc_name, aborted_path)
    except GcpHttpError:
        pass


def join_acc(
    store: CatalogStore,
    home: str,
    record: Mapping[str, Any],
    *,
    location: str,
    retry: str,
    if_absent: bool = False,
) -> str:
    """Mark the agent's registry entry, then write its record; return the record's URL.

    `retry` is the command to run again, named in the error when either write fails.
    """
    dep_raw = record.get("deployment_id")
    dep_id = str(dep_raw) if isinstance(dep_raw, str) and dep_raw else None
    path = marker.record_path(
        home, str(record["agent"]), str(record["env"]), deployment_id=dep_id
    )
    entry = register(store, home, record, path)
    try:
        return store.write_registry_record(
            home, {**record, "entry": entry}, location=location, if_absent=if_absent
        )
    except RecordExistsError:
        raise
    except click.ClickException as e:
        raise click.ClickException(
            f"{record['agent']} is in Agent Registry, but its record was not written: "
            f"{e.message} ACC shows it as 'registered, no record' until you run "
            f"`{retry}` again."
        ) from e


def register(
    store: CatalogStore, home: str, record: Mapping[str, Any], path: marker.RecordPath
) -> str:
    """Add the marker to the agent's registry entry, creating a Service where needed; the entry's resource.

    Agent Runtime registers each engine itself, so only its description
    changes. Cloud Run and URL agents get a no-spec Service in the home project.
    """
    target = str(record["target"])
    resource = str(record["resource"])
    dep_raw = record.get("deployment_id")
    dep_id = str(dep_raw) if isinstance(dep_raw, str) and dep_raw else None
    client = store.client
    try:
        if target == "agent_runtime" and ENGINE.fullmatch(resource):
            registry.ensure_engine_marker(client, resource, path)
            return resource
        if target == "cloud_run" and (match := CLOUD_RUN.fullmatch(resource)):
            res_project, location, service = match.groups()
            url = str(record.get("url") or "") or cloud_run_url(store, home, resource)
            sid = _cloud_run_registry_service_id(service, res_project, home, dep_id)
            return registry.ensure_service(
                client,
                project=home,
                location=location,
                sid=sid,
                display_name=str(record["agent"]),
                url=url,
                path=path,
            )
        if target_supports(target, "url_resource") and resource.startswith("https://"):
            sid = _url_registry_service_id(
                str(record["agent"]), str(record["env"]), dep_id
            )
            return registry.ensure_service(
                client,
                project=home,
                location=registry.GLOBAL,
                sid=sid,
                display_name=str(record["agent"]),
                url=resource,
                path=path,
                description=registry.URL_SERVICE_DESCRIPTION,
            )
        if target == "none":
            sid = none_service_id(str(record["agent"]), str(record["env"]))
            return registry.ensure_service(
                client,
                project=home,
                location=registry.GLOBAL,
                sid=sid,
                display_name=str(record["agent"]),
                url=registry.no_endpoint_url(sid),
                path=path,
                description=registry.NO_ENDPOINT_DESCRIPTION,
                adopt_unmarked=False,
            )
    except GcpHttpError as e:
        raise click.ClickException(
            f"Could not write Agent Registry for {record['agent']}: {e.message}. "
            f"Nothing was written to the catalog. {_REGISTRY_ROLES}"
        ) from e
    raise click.ClickException(
        f"A {target} agent at {resource} cannot go in Agent Registry: use an Agent "
        "Runtime or Cloud Run resource name, or an https URL."
    )


def cloud_run_url(store: CatalogStore, home: str, resource: str) -> str:
    """The service's run.app URL, read as the writer."""
    try:
        doc = store.client.get_json(
            home, f"{CLOUD_RUN_API_BASE}/{resource}", params={"fields": "uri"}
        )
    except GcpHttpError as e:
        raise click.ClickException(
            f"Could not read Cloud Run service {resource}: {e.message}"
        ) from e
    uri = doc.get("uri") if isinstance(doc, Mapping) else None
    if not isinstance(uri, str) or not uri.startswith("https://"):
        raise click.ClickException(f"Cloud Run service {resource} has no URL yet.")
    return uri


def leave_acc(
    store: CatalogStore,
    home: str,
    agent: str,
    env: str,
    *,
    deployment_id: str | None = None,
) -> bool:
    """Take this record's marker off its registry entry, then delete the record; False if there was none.

    The record's `entry` is checked first: anyone with write access to the
    bucket can write it, so only a strictly formed engine (the record's own
    resource) or a Service in the home project is ever patched, and only to
    remove the marker that names this record.
    """
    meta = store.read_registry_metadata(home, agent, env, deployment_id=deployment_id)
    if meta is None:
        return False
    path = marker.record_path(home, agent, env, deployment_id=deployment_id)
    target = str(meta.get("target", ""))
    entry = str(meta.get("entry", ""))
    match = valid_entry(entry)
    try:
        if match and match.group(3) and entry == meta.get("resource"):
            registry.remove_engine_marker(store.client, entry, home, path)
        elif match and match.group(5) and match.group(1) == home:
            if (
                target == "none"
                and match.group(2) == registry.GLOBAL
                and match.group(6) == none_service_id(agent, env)
                and entry == meta.get("resource")
            ):
                registry.remove_none_service(store.client, entry, path)
            else:
                registry.remove_service_marker(
                    store.client,
                    entry,
                    path,
                    delete_if_ours=target_supports(target, "url_resource"),
                )
        else:
            logging.warning(
                "Did not touch Agent Registry for %s (%s): its record names no "
                "engine or Service of project %s.",
                agent,
                env,
                home,
            )
    except GcpHttpError as e:
        if e.status_code != 404:
            raise click.ClickException(
                f"Could not take {agent} out of Agent Registry: {e.message}. The "
                f"record stays. {_REGISTRY_ROLES}"
            ) from e
    return store.delete_registry_record(home, agent, env, deployment_id=deployment_id)
