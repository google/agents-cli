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

"""Catalog records: `acc-record/v1` objects in `gs://<home>-agents-cli`.

The first half is pure: building a record, validating it, and choosing the
environment and home project. `CatalogStore` is the Cloud Storage edge: it
checks the bucket, writes a record with its list metadata, and deletes it.
"""

from __future__ import annotations

import contextvars
import datetime
import json
import logging
import re
import subprocess
import tomllib
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import click

from google.agents.cli import __version__
from google.agents.cli._credentials import WriterCredentials
from google.agents.cli._defaults import DEFAULT_REGION
from google.agents.cli._gcp_client import (
    HTTP_POOL_SIZE,
    STORAGE_API_BASE,
    GcpClient,
    GcpHttpError,
    catalog_bucket_name,
    list_gcs_objects,
    read_gcs_json,
)
from google.agents.cli._local_repos import parse_eval_sources
from google.agents.cli._project import ProjectConfig
from google.agents.cli._runner import run_resolved
from google.agents.cli._targets import (
    NONE,
    OTHER,
    get_target_spec,
    target_for_resource_collection,
)
from google.agents.cli._tools import ToolNotFoundError
from google.agents.cli.hub import marker
from google.agents.cli.hub.record_check import (
    CHECKED_KEYS,
    PROJECT_ID,
    TARGETS,
    USER_TARGETS,
    is_deployment_id,
    is_extension_target,
    is_name,
    record_problem,
)
from google.agents.cli.hub.tiers import PROD, TIERS, tier_for_env

RECORD_SCHEMA = "acc-record/v1"
ENV_VAR = "AGENTS_CLI_ENVIRONMENT"
HOME_PROJECT_VAR = "AGENTS_CLI_CATALOG_PROJECT"
DEFAULT_ENV = "dev"
DEFAULT_BUCKET_LOCATION = DEFAULT_REGION
WRITTEN_BY = ("deploy", "link", "add")
# Keys `objects.list` returns for every row ; the JSON body holds the rest.
METADATA_KEYS = (
    "schema",
    "agent",
    "env",
    "tier",
    "target",
    "resource",
    "fleet",
    "repo",
    "ref",
    "written_by",
    "written_at",
    "deployed_by",
    "agents_cli_version",
    "framework",
    "framework_version",
    "url",
    # Shown on the fleet row.
    "harness",
    # Stable id for additional deployments within `(agent, env)`, plus display name.
    "deployment_id",
    "display_name",
    # Two-phase deploy state, start stamp, and short error summary for list reads.
    "deploy_state",
    "deploy_started_at",
    "deploy_error",
    # The registry entry the record belongs to (a registry record only).
    "entry",
    # The project id deployed to; an Agent Runtime resource names the number.
    "project",
    # So `fleet.record_row` knows whether a `none` record has trajectories.
    "trajectories",
    # Governance facts captured at deploy time (G14, G20).
    "identity",
    "model",
)
_REGISTRY_OBJECT_FIELDS = "items(name,metadata,generation),nextPageToken"
_FULL_RESOURCE = re.compile(
    r"^projects/([^/]+)/locations/([^/]+)/(?:services|reasoningEngines)/[^/]+$"
)
_UPLOAD_API_BASE = "https://storage.googleapis.com/upload/storage/v1"
_RESOURCE_MANAGER_API_BASE = "https://cloudresourcemanager.googleapis.com/v3"


@dataclass(frozen=True)
class CatalogRecord:
    """A parsed `acc-record/v1` entry from `gs://<home>-agents-cli`."""

    home_project: str
    agent: str
    env: str
    target: str
    resource: str
    raw: Mapping[str, Any]
    # The object it was listed from; empty when it was read by agent and env.
    object_name: str = ""


@dataclass(frozen=True)
class RecordTarget:
    """Where a record goes: its environment and its home project."""

    env: str
    home: str


def resolve_record_env(
    *,
    env_flag: str | None,
    project: str,
    config: ProjectConfig | None,
    environ: Mapping[str, str],
) -> str:
    """The target environment name, highest source first (no home-project validation)."""
    declared = config.environments if config else {}
    matches = [
        name for name, env_cfg in declared.items() if env_cfg.get("project") == project
    ]
    manifest_env = matches[0] if len(matches) == 1 else None
    return env_flag or environ.get(ENV_VAR) or manifest_env or DEFAULT_ENV


def resolve_record_target(
    *,
    env_flag: str | None,
    home_flag: str | None,
    project: str,
    config: ProjectConfig | None,
    environ: Mapping[str, str],
) -> RecordTarget:
    """The environment and home project, highest source first.

    Flags, then `AGENTS_CLI_ENVIRONMENT` and `AGENTS_CLI_CATALOG_PROJECT`, then the manifest's
    `create_params` (the env is the declared environment when a single declared
    environment matches the project deployed to), then env `dev` and the project
    the agent went to.
    """
    declared = config.environments if config else {}
    env = resolve_record_env(
        env_flag=env_flag, project=project, config=config, environ=environ
    )
    home = home_flag or environ.get(HOME_PROJECT_VAR)
    if not home and env != DEFAULT_ENV and config is not None:
        # Dev stays in the developer's own project, so the manifest never moves it.
        prod_project = next(
            (
                project_id
                for name, settings in declared.items()
                if tier_for_env(name, settings)[0] == PROD
                and isinstance(project_id := settings.get("project"), str)
                and project_id
            ),
            "",
        )
        home = config.home_project or prod_project
    home = home or project
    if home:
        check_project(home)
    return RecordTarget(env=env, home=home)


def resolve_outside_target(
    *,
    env_flag: str | None,
    home_flag: str | None,
    resource_project: str | None,
    config: ProjectConfig | None,
    environ: Mapping[str, str],
) -> RecordTarget:
    """`resolve_record_target` for an agent agents-cli did not deploy: the resource's project is the last resort."""
    target = resolve_record_target(
        env_flag=env_flag,
        home_flag=home_flag,
        project=resource_project or "",
        config=config,
        environ=environ,
    )
    if not target.home:
        raise click.ClickException(
            "No home project. Pass --catalog-project, or use a full resource name that has "
            "a project id in it."
        )
    return target


def check_project(value: str) -> str:
    """`value` as a GCP project id, or a ClickException; it goes into URLs and a bucket name."""
    if not PROJECT_ID.fullmatch(value):
        raise click.ClickException(
            f"Home project '{value}' is not a project id: use 6 to 30 lowercase "
            "letters, digits or hyphens, starting with a letter."
        )
    return value


def check_name(value: str, field: str) -> str:
    """`value` as a record name, or a ClickException saying what is allowed."""
    if not is_name(value):
        raise click.ClickException(
            f"{field} {value!r} must be 1 to 128 letters, digits, '_', '.' or '-', "
            "starting with a letter or digit."
        )
    return value


def check_deployment_id(value: str) -> str:
    """`value` as a deployment id, or a ClickException saying what is allowed."""
    if not is_deployment_id(value):
        raise click.ClickException(
            f"deployment_id {value!r} must be 1 to 64 lowercase letters, digits, "
            "'_' or '-', starting with a letter or digit."
        )
    return value


def build_record(
    *,
    agent: str,
    env: str,
    target: str,
    resource: str,
    written_by: str,
    written_at: datetime.datetime | None = None,
    **optional: Any,
) -> dict[str, Any]:
    """An `acc-record/v1` document. Optional fields set to None or "" are left out."""
    check_name(agent, "agent")
    check_name(env, "env")
    if target not in TARGETS and not is_extension_target(target):
        raise click.ClickException(
            f"Unknown target '{target}'. Use one of: {', '.join(TARGETS)}, "
            "or the target of the extension that serves the agent."
        )
    if written_by not in WRITTEN_BY:
        raise click.ClickException(
            f"Unknown writer '{written_by}'. Use one of: {', '.join(WRITTEN_BY)}."
        )
    if not resource.strip():
        raise click.ClickException("A record needs the agent's resource name or URL.")
    stamp = written_at or datetime.datetime.now(tz=datetime.UTC)
    record: dict[str, Any] = {
        "schema": RECORD_SCHEMA,
        "agent": agent,
        "env": env,
        "target": target,
        "resource": resource,
        "written_by": written_by,
        "written_at": stamp.isoformat(timespec="seconds").replace("+00:00", "Z"),
    }
    record.update({k: v for k, v in optional.items() if v not in (None, "", [])})
    if "deployment_id" in record:
        check_deployment_id(str(record["deployment_id"]))
    _check_tier_and_order(record)
    check_metadata_size(record)
    return record


def merge(
    existing: Mapping[str, Any] | None,
    caller_fields: Mapping[str, Any],
    *,
    replace: bool = False,
) -> dict[str, Any]:
    """Merge `caller_fields` onto `existing` (an `acc-record/v1` doc, or None).

    - Scalars replace when given (non-empty); absent fields are kept from
      `existing` unless `replace=True`.
    - `eval_sources` merges per extension (`replace=True` replaces wholesale).
    - `owners` and `protocols` replace when given (non-empty).
    - `written_by` and `agents_cli_version` restamp on every write.
    - `written_at` restamps only when `existing` is None or `resource` changes.
    - `replace=True` keeps only identity (`schema`, `agent`, `env`,
      `deployment_id`, `target`, `resource`, `entry` if resource unchanged),
      stamps, and the given fields.
    """
    incoming = {k: v for k, v in caller_fields.items() if v not in (None, "", [], {})}
    out: dict[str, Any] = {} if (existing is None or replace) else dict(existing)

    if (
        replace
        and existing is not None
        and isinstance(existing.get("deployment_id"), str)
        and existing["deployment_id"]
    ):
        out["deployment_id"] = existing["deployment_id"]

    for key in ("agent", "env", "target", "resource", "deployment_id"):
        if key in incoming:
            out[key] = incoming[key]

    resource_changed = existing is None or existing.get("resource") != out.get("resource")
    if resource_changed and "entry" not in incoming:
        out.pop("entry", None)
    elif (
        not resource_changed
        and "entry" not in incoming
        and existing is not None
        and existing.get("entry")
    ):
        out["entry"] = existing["entry"]

    skip = frozenset(
        {
            "schema",
            "agent",
            "env",
            "deployment_id",
            "target",
            "resource",
            "written_at",
            "written_by",
            "agents_cli_version",
        }
    )
    for key, value in incoming.items():
        if key in skip:
            continue
        if key == "eval_sources":
            prev = (
                dict(out["eval_sources"])
                if not replace and isinstance(out.get("eval_sources"), Mapping)
                else {}
            )
            out["eval_sources"] = {**prev, **dict(value)}
        elif key in ("owners", "protocols"):
            out[key] = list(value)
        else:
            out[key] = value
    # Deploy and local link own manifest tier and order; deploy also clears transient rollout fields.
    if caller_fields.get("written_by") in ("deploy", "link"):
        for manifest_key in ("tier", "order"):
            if manifest_key in caller_fields and caller_fields[manifest_key] is None:
                out.pop(manifest_key, None)
    if caller_fields.get("written_by") == "deploy":
        for deploy_key in (
            "deploy_state",
            "deploy_started_at",
            "deploy_error",
            "deploy_operation",
        ):
            if deploy_key in caller_fields and caller_fields[deploy_key] is None:
                out.pop(deploy_key, None)

    out["schema"] = RECORD_SCHEMA
    if "written_by" in incoming:
        out["written_by"] = incoming["written_by"]
    out["agents_cli_version"] = str(incoming.get("agents_cli_version") or __version__)

    if (
        not resource_changed
        and existing is not None
        and isinstance(existing.get("written_at"), str)
        and existing["written_at"]
    ):
        out["written_at"] = existing["written_at"]
    else:
        raw_at = incoming.get("written_at")
        if isinstance(raw_at, datetime.datetime):
            out["written_at"] = raw_at.isoformat(timespec="seconds").replace(
                "+00:00", "Z"
            )
        elif isinstance(raw_at, str) and raw_at:
            out["written_at"] = raw_at
        else:
            out["written_at"] = (
                datetime.datetime.now(tz=datetime.UTC)
                .isoformat(timespec="seconds")
                .replace("+00:00", "Z")
            )

    agent = str(out.get("agent") or "")
    env = str(out.get("env") or "")
    target = str(out.get("target") or "")
    resource = str(out.get("resource") or "")
    written_by = str(out.get("written_by") or "")
    check_name(agent, "agent")
    check_name(env, "env")
    if target not in TARGETS and not is_extension_target(target):
        raise click.ClickException(
            f"Unknown target '{target}'. Use one of: {', '.join(TARGETS)}, "
            "or the target of the extension that serves the agent."
        )
    if written_by not in WRITTEN_BY:
        raise click.ClickException(
            f"Unknown writer '{written_by}'. Use one of: {', '.join(WRITTEN_BY)}."
        )
    if not resource.strip():
        raise click.ClickException("A record needs the agent's resource name or URL.")
    if "deployment_id" in out:
        check_deployment_id(str(out["deployment_id"]))
    _check_tier_and_order(out)
    check_metadata_size(out)
    return out


def _check_tier_and_order(record: Mapping[str, Any]) -> None:
    if "tier" in record:
        tier = record["tier"]
        if not isinstance(tier, str) or tier not in TIERS:
            raise click.ClickException(
                f"Unknown tier {tier!r}. Use one of: {', '.join(TIERS)}."
            )
    if "order" in record:
        order = record["order"]
        if isinstance(order, bool) or not isinstance(order, int) or order < 0:
            raise click.ClickException(f"order {order!r} must be a non-negative integer.")


# Cloud Storage allows 8 KiB of custom metadata per object, keys and values together.
MAX_METADATA_BYTES = 8192


def check_metadata_size(record: Mapping[str, Any]) -> None:
    """Refuse a record whose list metadata would not fit, before anything is written."""
    if "entry" not in record:
        # Set when the registry entry is marked, after this check: leave room for it.
        record = {**record, "entry": "x" * 160}
    size = sum(
        len(k.encode()) + len(v.encode()) for k, v in record_metadata(record).items()
    )
    if size > MAX_METADATA_BYTES:
        raise click.ClickException(
            f"The record's list metadata is {size} bytes, over the {MAX_METADATA_BYTES} "
            "Cloud Storage allows per object. Shorten the repo, url or other text "
            "fields, or drop some eval sources; nothing was written."
        )


def record_metadata(record: Mapping[str, Any]) -> dict[str, str]:
    """The record's list fields as GCS custom metadata, which `objects.list` returns."""
    meta = {
        key: str(record[key])
        for key in METADATA_KEYS
        if isinstance(record.get(key), str) and record[key]
    }
    order = record.get("order")
    if isinstance(order, int) and not isinstance(order, bool) and order >= 0:
        meta["order"] = str(order)
    protocols = record.get("protocols")
    if isinstance(protocols, list) and protocols:
        meta["protocols"] = ",".join(str(p) for p in protocols)
    # JSON, so the evals reader gets the sources from one listing, with no object reads.
    sources = record.get("eval_sources")
    if isinstance(sources, Mapping) and sources:
        meta["eval_sources"] = json.dumps(dict(sources), separators=(",", ":"))
    return meta


def record_object(agent: str, env: str) -> str:
    return f"agents/{agent}/{env}.json"


def record_uri(
    home: str,
    agent: str,
    env: str,
    target: str,
    *,
    deployment_id: str | None = None,
) -> str:
    """The `gs://` URL where the record for `(agent, env[, deployment_id])` lives for `target`."""
    if is_extension_target(target):
        return f"gs://{catalog_bucket_name(home)}/{record_object(agent, env)}"
    return marker.record_path(home, agent, env, deployment_id=deployment_id).url


def read_catalog_record(
    client: GcpClient,
    *,
    home_project: str,
    agent: str,
    env: str,
    deployment_id: str | None = None,
) -> CatalogRecord | None:
    """The agent's record in one home, or None: `registry/` first, then `agents/`."""
    return read_registry_record(
        client,
        home_project=home_project,
        agent=agent,
        env=env,
        deployment_id=deployment_id,
    ) or read_legacy_record(client, home_project=home_project, agent=agent, env=env)


def read_registry_record(
    client: GcpClient,
    *,
    home_project: str,
    agent: str,
    env: str,
    deployment_id: str | None = None,
) -> CatalogRecord | None:
    """`registry/<agent>~<env>[~<deployment_id>].json`, checked as the fleet list checks it; None if there is none.

    Its body and its custom metadata must agree on agent, env, target, resource
    and entry, and the metadata must pass `record_problem`. A record that is
    there but fails raises, so nothing falls back to an older record behind it.
    """
    rec, _ = read_registry_record_with_generation(
        client,
        home_project=home_project,
        agent=agent,
        env=env,
        deployment_id=deployment_id,
    )
    return rec


def read_registry_record_with_generation(
    client: GcpClient,
    *,
    home_project: str,
    agent: str,
    env: str,
    deployment_id: str | None = None,
) -> tuple[CatalogRecord | None, str]:
    """Read `registry/<agent>~<env>[~<deployment_id>].json` and its generation (`"0"` if absent).

    Reads metadata+generation first, then reads the JSON body pinned to that
    exact generation so body and custom metadata come from one version. If the
    object changes between the two reads (body GET 404), rereads once. Never
    falls back to `agents/`. A bad existing record raises naming `hub remove`.
    """
    if not (is_name(agent) and is_name(env)):
        return None, "0"
    if deployment_id is not None and not is_deployment_id(deployment_id):
        return None, "0"
    bucket = catalog_bucket_name(home_project)
    path = marker.record_path(home_project, agent, env, deployment_id=deployment_id)
    dep_flag = f" --deployment-id {deployment_id}" if deployment_id else ""
    remove_cmd = (
        f"agents-cli hub remove {agent} --environment {env}{dep_flag} "
        f"--catalog-project {home_project}"
    )
    info: Any = None
    doc: Any = None
    generation = "0"
    for attempt in range(2):
        try:
            info = client.get_json(
                home_project,
                _object_url(bucket, path.name),
                params={"fields": "metadata,generation"},
            )
        except GcpHttpError as exc:
            if exc.status_code == 404:
                return None, "0"
            raise
        raw_gen = info.get("generation") if isinstance(info, Mapping) else None
        generation = str(raw_gen) if raw_gen else ""
        try:
            doc = read_gcs_json(
                client,
                billing_project=home_project,
                bucket=bucket,
                object_name=path.name,
                generation=generation or None,
            )
            break
        except GcpHttpError as exc:
            if exc.status_code == 404:
                if attempt == 0:
                    continue
                return None, "0"
            raise
        except click.ClickException as exc:
            raise click.ClickException(
                f"The record {path.url} can't be used: {exc.message} "
                f"Remove it first with `{remove_cmd}`."
            ) from exc
    meta = info.get("metadata") if isinstance(info, Mapping) else None
    meta = meta if isinstance(meta, Mapping) else {}
    body = doc if isinstance(doc, Mapping) else {}
    problem = record_problem(meta, path)
    if problem is None and (
        any(body.get(k) != meta.get(k) for k in CHECKED_KEYS)
        or (body.get("deployment_id") or "") != (meta.get("deployment_id") or "")
    ):
        problem = "its body and its metadata disagree"
    rec = _parse_catalog_record(home_project, doc) if problem is None else None
    if rec is None:
        raise click.ClickException(
            f"The record {path.url} can't be used: {problem or 'it is not acc-record/v1'}. "
            f"Remove it first with `{remove_cmd}`."
        )
    return rec, generation or "0"


def read_legacy_record(
    client: GcpClient,
    *,
    home_project: str,
    agent: str,
    env: str,
) -> CatalogRecord | None:
    """`agents/<agent>/<env>.json`, the record from before Agent Registry, or None on 404."""
    try:
        doc = read_gcs_json(
            client,
            billing_project=home_project,
            bucket=catalog_bucket_name(home_project),
            object_name=record_object(agent, env),
        )
    except GcpHttpError as exc:
        if exc.status_code == 404:
            return None
        raise
    return _parse_catalog_record(home_project, doc)


def list_catalog_records(
    client: GcpClient,
    home_projects: Sequence[str],
    notes: list[str],
    *,
    agent_filter: str | None = None,
) -> list[CatalogRecord]:
    """Read all `acc-record/v1` entries under `agents/` across `home_projects`."""
    records: list[CatalogRecord] = []
    seen_projects: set[str] = set()
    for home in home_projects:
        if not home or home in seen_projects:
            continue
        seen_projects.add(home)
        bucket = catalog_bucket_name(home)
        prefix = f"agents/{agent_filter}/" if agent_filter else "agents/"
        try:
            objects = list_gcs_objects(
                client, billing_project=home, bucket=bucket, prefix=prefix
            )
        except GcpHttpError as exc:
            if exc.status_code == 404:
                continue
            if exc.status_code == 403:
                notes.append(
                    f"Cannot read catalog bucket gs://{bucket} in project {home} "
                    "(grant roles/storage.objectViewer)."
                )
                continue
            notes.append(f"Could not read catalog bucket gs://{bucket}: {exc.message}")
            continue

        names = [
            name
            for obj in objects
            if isinstance(name := obj.get("name"), str) and _is_record_object(name)
        ]

        def read(name: str, bucket: str = bucket, home: str = home) -> Any:
            try:
                return read_gcs_json(
                    client, billing_project=home, bucket=bucket, object_name=name
                )
            except (GcpHttpError, click.ClickException) as exc:
                return exc

        # One GET per record: in sequence they cost about 0.3 s each. Each read
        # runs in its own copy of the caller's context, so it reads as the same
        # person (a context can't be entered by two threads at once).
        contexts = [contextvars.copy_context() for _ in names]
        with ThreadPoolExecutor(max_workers=HTTP_POOL_SIZE) as pool:
            docs = list(pool.map(lambda c, n: c.run(read, n), contexts, names))
        for name, doc in zip(names, docs, strict=True):
            if isinstance(doc, Exception):
                notes.append(f"Ignored gs://{bucket}/{name}: {doc}")
                continue
            rec = _parse_catalog_record(home, doc)
            if rec is not None:
                rec = replace(rec, object_name=name)
            if rec is None:
                notes.append(
                    f"Ignored gs://{bucket}/{name}: not a valid acc-record/v1 document."
                )
                continue
            records.append(rec)
    return records


def list_registry_records(client: GcpClient, home: str) -> dict[str, Mapping[str, str]]:
    """Each `registry/` object's custom metadata, from one listing (no object reads)."""
    bucket = urllib.parse.quote(catalog_bucket_name(home), safe="")
    url = f"{STORAGE_API_BASE}/b/{bucket}/o"
    found: dict[str, Mapping[str, str]] = {}
    token: str | None = None
    while True:
        params: dict[str, Any] = {
            "prefix": marker.RECORD_PREFIX,
            "maxResults": 1000,
            "fields": _REGISTRY_OBJECT_FIELDS,
        }
        if token:
            params["pageToken"] = token
        payload = client.get_json(home, url, params=params)
        for item in payload.get("items") or [] if isinstance(payload, Mapping) else []:
            name, meta = item.get("name"), item.get("metadata")
            if isinstance(name, str) and name.endswith(".json"):
                found[name] = (
                    {k: v for k, v in meta.items() if isinstance(v, str)}
                    if isinstance(meta, Mapping)
                    else {}
                )
        token = payload.get("nextPageToken") if isinstance(payload, Mapping) else None
        if not isinstance(token, str) or not token:
            return found


def _is_record_object(name: str) -> bool:
    """Catalog record shape: agents/<agent>/<env>.json (3 segments)."""
    parts = name.split("/")
    return name.endswith(".json") and len(parts) == 3 and parts[0] == "agents"


def _parse_catalog_record(home_project: str, doc: Any) -> CatalogRecord | None:
    if not isinstance(doc, Mapping) or doc.get("schema") != RECORD_SCHEMA:
        return None
    agent = doc.get("agent")
    env = doc.get("env")
    target = doc.get("target")
    resource = doc.get("resource")
    if not all(isinstance(v, str) and v for v in (agent, env, target, resource)):
        return None
    return CatalogRecord(
        home_project=home_project,
        agent=str(agent),
        env=str(env),
        target=str(target),
        resource=str(resource),
        raw=dict(doc),
    )


def open_store() -> CatalogStore:
    """A store that writes as whoever runs the command."""
    credentials = WriterCredentials()
    return CatalogStore(GcpClient(credentials=credentials), credentials.email)


def classify_resource(
    resource: str, *, target: str | None, project: str | None, region: str | None
) -> tuple[str, str]:
    """The `target` and full resource name for what the person typed.

    A full Cloud Run or Agent Runtime resource name or a URL needs nothing
    else. A bare name needs `--target`, `--catalog-project` and `--region`.
    """
    if target == NONE:
        raise click.UsageError(
            "--target none cannot be used with a RESOURCE. Drop RESOURCE and "
            "--target to register an agent with no endpoint."
        )
    text = resource.strip()
    spec = get_target_spec(target)
    if (
        target is None or (spec is not None and spec.resource_collection)
    ) and _FULL_RESOURCE.match(text):
        collection = "services" if "/services/" in text else "reasoningEngines"
        kind = target_for_resource_collection(collection)
        if target not in (None, kind):
            raise click.ClickException(
                f"{text} is a {kind} resource, not {target}. Drop --target or fix it."
            )
        return kind, text
    if target is None:
        if text.startswith(("http://", "https://")):
            return OTHER, text
        raise click.ClickException(
            f"Cannot tell what '{text}' is. Pass a full resource name "
            "(projects/P/locations/R/services/S or .../reasoningEngines/E), a URL, "
            f"or --target ({', '.join(USER_TARGETS)})."
        )
    if spec is not None and spec.resource_collection and "/" not in text:
        if not project or not region:
            raise click.ClickException(
                f"A bare name needs --catalog-project and --region to build the {target} "
                "resource name."
            )
        return (
            target,
            f"projects/{project}/locations/{region}/{spec.resource_collection}/{text}",
        )
    return target, text


def resource_project_and_region(resource: str) -> tuple[str | None, str | None]:
    """The project id and location a full resource name carries; a project number is no id."""
    match = _FULL_RESOURCE.match(resource)
    if not match:
        return None, None
    project = match.group(1)
    return (None if project.isdigit() else project), match.group(2)


def normalize_repo(remote: str) -> str:
    """`git@github.com:acme/bot.git` or an https URL as `github.com/acme/bot`, without credentials."""
    text = remote.strip()
    if "://" not in text and "@" in text and ":" in text:
        host, _, path = text.partition("@")[2].partition(":")
    else:
        parsed = urllib.parse.urlsplit(text)
        host, path = parsed.hostname or "", parsed.path
    return f"{host}/{path.strip('/').removesuffix('.git')}" if host else ""


def git_repo_and_ref(root: Path) -> tuple[str | None, str | None]:
    """The `origin` repo and the commit at HEAD of the checkout at `root`; None where unknown."""

    def git(*args: str) -> str | None:
        try:
            proc = run_resolved(
                ["git", "-C", str(root), *args],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (ToolNotFoundError, OSError, subprocess.SubprocessError):
            return None
        return proc.stdout.strip() or None if proc.returncode == 0 else None

    remote = git("remote", "get-url", "origin")
    return (normalize_repo(remote) or None) if remote else None, git("rev-parse", "HEAD")


def framework_version(root: Path, framework: str) -> str | None:
    """The locked version of the package named `framework` in `uv.lock`, if any."""
    try:
        lock = tomllib.loads((root / "uv.lock").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return None
    for package in lock.get("package", []):
        if package.get("name") == framework:
            return package.get("version")
    return None


def run_url(environ: Mapping[str, str]) -> str | None:
    """The CI run that is writing the record, from GitHub Actions or Cloud Build."""
    if run_id := environ.get("GITHUB_RUN_ID"):
        server = environ.get("GITHUB_SERVER_URL", "https://github.com")
        repo = environ.get("GITHUB_REPOSITORY")
        return f"{server}/{repo}/actions/runs/{run_id}" if repo else None
    if build_id := environ.get("BUILD_ID"):
        project = environ.get("PROJECT_ID")
        suffix = f"?project={project}" if project else ""
        return f"https://console.cloud.google.com/cloud-build/builds/{build_id}{suffix}"
    return None


class CatalogStore:
    """Reads and writes catalog records in a home project's bucket."""

    def __init__(
        self, client: GcpClient, writer_email: Callable[[], str | None] = lambda: None
    ) -> None:
        self._client = client
        self._writer_email = writer_email

    def writer_email(self) -> str | None:
        """Who writes through this store, for `deployed_by`."""
        return self._writer_email()

    def read_records(
        self, projects: list[str], notes: list[str], *, agent_filter: str | None = None
    ) -> list[CatalogRecord]:
        return list_catalog_records(
            self._client, projects, notes, agent_filter=agent_filter
        )

    def read_record(self, home: str, agent: str, env: str) -> CatalogRecord | None:
        _check_target(home, agent, env)
        try:
            return read_catalog_record(
                self._client, home_project=home, agent=agent, env=env
            )
        except GcpHttpError as e:
            raise _access_error(home, e) from e

    def read_registry_record(
        self,
        home: str,
        agent: str,
        env: str,
        *,
        deployment_id: str | None = None,
    ) -> tuple[CatalogRecord | None, str]:
        """Read `registry/<agent>~<env>[~<deployment_id>].json` and its generation (`"0"` if absent).

        Body and metadata come from that one generation; never falls back to `agents/`.
        """
        _check_target(home, agent, env)
        if deployment_id is not None:
            check_deployment_id(deployment_id)
        try:
            return read_registry_record_with_generation(
                self._client,
                home_project=home,
                agent=agent,
                env=env,
                deployment_id=deployment_id,
            )
        except GcpHttpError as e:
            raise _access_error(home, e) from e

    def check_eval_source_conflicts(
        self,
        home: str,
        agent: str,
        env: str,
        eval_sources: Mapping[str, str],
    ) -> None:
        """Refuse if another env of `agent` in `home` names a different location for an extension.

        `eval_sources` merges across envs per agent, so one extension can only point
        to one location for a given agent in a home project.
        """
        if not eval_sources:
            return
        _check_target(home, agent, env)
        try:
            listed = list_registry_records(self._client, home)
        except GcpHttpError as e:
            if e.status_code == 404:
                return
            raise _access_error(home, e) from e
        for name, meta in sorted(listed.items()):
            if record_problem(meta, marker.RecordPath(home, name)) is not None:
                continue
            if meta.get("agent") != agent or meta.get("env") == env:
                continue
            raw_sources = meta.get("eval_sources")
            if not raw_sources:
                continue
            try:
                other_sources = json.loads(raw_sources)
            except ValueError:
                continue
            if not isinstance(other_sources, Mapping):
                continue
            other_env = meta.get("env", "")
            for ext, location in eval_sources.items():
                existing_loc = other_sources.get(ext)
                if isinstance(existing_loc, str) and existing_loc != location:
                    raise click.ClickException(
                        f"Agent '{agent}' already sets eval source '{ext}' to "
                        f"{existing_loc} in env '{other_env}' (project {home}), which "
                        f"conflicts with {location} for env '{env}'. Eval sources apply "
                        f"per agent across envs: use the same location, update env "
                        f"'{other_env}', or remove it first with "
                        f"`agents-cli hub remove {agent} --environment {other_env} --catalog-project {home}`."
                    )

    def has_record(
        self,
        home: str,
        agent: str,
        env: str,
        *,
        deployment_id: str | None = None,
    ) -> bool:
        """Whether `home` holds a record for `(agent, env)` in `registry/` or `agents/`.

        Checks `registry/` metadata without validating its body so a corrupt
        registry record can still be found and removed, then falls back to `agents/`.
        """
        _check_target(home, agent, env)
        if (
            self.read_registry_metadata(home, agent, env, deployment_id=deployment_id)
            is not None
        ):
            return True
        if deployment_id is None and self.list_registry_records_for(home, agent, env):
            return True
        try:
            return (
                read_legacy_record(self._client, home_project=home, agent=agent, env=env)
                is not None
            )
        except GcpHttpError as e:
            raise _access_error(home, e) from e

    def list_registry_records(self, home: str) -> dict[str, Mapping[str, str]]:
        """Each `registry/` object's custom metadata in `home`, from one listing."""
        check_project(home)
        return list_registry_records(self._client, home)

    def list_registry_records_for(
        self, home: str, agent: str, env: str
    ) -> dict[str, Mapping[str, str]]:
        """Each `registry/` object's custom metadata for `(agent, env)` in `home`."""
        _check_target(home, agent, env)
        try:
            listed = list_registry_records(self._client, home)
        except GcpHttpError as e:
            if e.status_code == 404:
                return {}
            raise _access_error(home, e) from e
        matches: dict[str, Mapping[str, str]] = {}
        for name, meta in sorted(listed.items()):
            parsed = marker.parse_entry_name(name)
            if parsed is not None and parsed[0] == agent and parsed[1] == env:
                matches[name] = meta
        return matches

    def list_verified_registry_records(
        self, home: str
    ) -> tuple[dict[str, Mapping[str, str]], list[str]]:
        """Verified `registry/` custom metadata in `home` and any read notes.

        Drops entries that fail `record_problem`; a missing bucket returns `{}`.
        """
        try:
            listed = list_registry_records(self._client, home)
        except GcpHttpError as e:
            if e.status_code == 404:
                return {}, []
            return {}, [f"Did not read the registry records of {home}: {e.message}"]
        except click.ClickException as e:
            return {}, [f"Did not read the registry records of {home}: {e.message}"]
        verified = {
            name: meta
            for name, meta in listed.items()
            if not record_problem(meta, marker.RecordPath(home, name))
        }
        return verified, []

    def list_existing(self, home: str, *, env: str | None = None) -> dict[str, str]:
        """Existing `agent -> resource` across both `registry/` and `agents/` in `home`.

        When `env` is given, only records for that environment are included.
        Raises `click.ClickException` if either prefix cannot be read; a missing
        bucket returns `{}`.
        """
        check_project(home)
        if env is not None:
            check_name(env, "env")
        notes: list[str] = []
        found = self.read_records([home], notes)
        if notes:
            # An unread catalog could hide a record that a write would replace.
            raise click.ClickException(
                f"Could not read the catalog of {home}, so nothing is "
                f"written: {' '.join(notes)}"
            )
        existing = {r.agent: r.resource for r in found if env is None or r.env == env}
        try:
            listed = self.list_registry_records(home)
        except GcpHttpError as e:
            if e.status_code != 404:
                raise click.ClickException(
                    f"Could not read gs://{catalog_bucket_name(home)}/registry/, so "
                    f"nothing is written: {e.message}"
                ) from e
            listed = {}
        for meta in listed.values():
            agent_name = meta.get("agent")
            if agent_name and (env is None or meta.get("env") == env):
                resource = meta.get("resource", "")
                if resource or agent_name not in existing:
                    existing[agent_name] = resource
        return existing

    def eval_sources(
        self,
        homes: Sequence[str],
        agent: str,
        notes: list[str],
        *,
        legacy_records: Sequence[tuple[str, str, Mapping[str, Any]]] | None = None,
        read_registry: Callable[[str], tuple[Mapping[str, Mapping[str, str]], list[str]]]
        | None = None,
        verify_registry: Callable[
            [Mapping[str, Mapping[str, Mapping[str, str]]], Sequence[str], list[str]],
            Mapping[str, Mapping[str, Mapping[str, str]]],
        ]
        | None = None,
    ) -> dict[str, str]:
        """Verified `eval_sources` (`extension -> location`) from `agent`'s catalog records.

        Merges `registry/` custom metadata (verified with `record_problem` and a
        marked Agent Registry entry pointing at the record) and
        `agents/<agent>/<env>.json` records. Precedence across homes is home
        order, then object name, and each source passes the `hub.yaml` rules.
        """
        ordered_homes = list(dict.fromkeys(h for h in homes if h))
        home_order = {home: idx for idx, home in enumerate(ordered_homes)}
        if legacy_records is None:
            found = self.read_records(ordered_homes, notes, agent_filter=agent)
            legacy_items: list[tuple[str, str, Mapping[str, Any]]] = [
                (r.home_project, r.object_name, r.raw) for r in found
            ]
        else:
            legacy_items = list(legacy_records)
        named: list[tuple[int, str, Any]] = [
            (home_order.get(home, len(ordered_homes)), name, raw.get("eval_sources"))
            for home, name, raw in legacy_items
            if raw.get("agent") == agent
            and is_extension_target(raw.get("target"))
            and isinstance(env := raw.get("env"), str)
            and name == record_object(agent, env)
        ]
        fetch_registry = read_registry or self.list_verified_registry_records
        candidates: dict[str, dict[str, Mapping[str, str]]] = {}
        for home in ordered_homes:
            listing, read_notes = fetch_registry(home)
            notes.extend(read_notes)
            mine = {
                name: meta
                for name, meta in listing.items()
                if meta.get("agent") == agent and meta.get("eval_sources")
            }
            if mine:
                candidates[home] = mine
        if candidates:
            if verify_registry is None:
                from google.agents.cli.hub import registry

                verified: Mapping[str, Mapping[str, Mapping[str, str]]] = (
                    registry.marked_records(
                        self._client, candidates, ordered_homes, notes
                    )
                )
            else:
                verified = verify_registry(candidates, ordered_homes, notes)
            for home in ordered_homes:
                for name, meta in verified.get(home, {}).items():
                    try:
                        named.append(
                            (
                                home_order[home],
                                name,
                                json.loads(meta.get("eval_sources", "null")),
                            )
                        )
                    except ValueError:
                        notes.append(
                            f"Ignored the eval sources of {agent} in {name}: not JSON."
                        )
        sources: dict[str, str] = {}
        # Precedence across homes: home order, then object name.
        for _, _, raw in sorted(named, key=lambda item: (item[0], item[1])):
            for extension, results in (
                parse_eval_sources(
                    {agent: raw} if raw else None,
                    f"the catalog record of {agent}",
                    notes,
                )
                .get(agent, {})
                .items()
            ):
                sources.setdefault(extension, results)
        return sources

    def write_record(
        self,
        home: str,
        record: Mapping[str, Any],
        *,
        location: str,
        if_absent: bool = False,
    ) -> str:
        """Check the bucket (creating it on the first write), write the record, return its gs:// URL.

        With `if_absent`, an existing record is never replaced: `RecordExistsError`.
        """
        _check_target(home, record["agent"], record["env"])
        bucket = self.ensure_bucket(home, location=location)
        name = record_object(record["agent"], record["env"])
        self._upload(home, bucket, name, record, if_absent=if_absent)
        encoded = urllib.parse.quote(name, safe="")
        url = f"{STORAGE_API_BASE}/b/{urllib.parse.quote(bucket, safe='')}/o/{encoded}"
        try:
            self._client.patch_json(
                home, url, json_body={"metadata": record_metadata(record)}
            )
        except GcpHttpError as e:
            raise _access_error(home, e) from e
        return f"gs://{bucket}/{name}"

    def write_registry_record(
        self,
        home: str,
        record: Mapping[str, Any],
        *,
        location: str,
        if_absent: bool = False,
        if_generation_match: str | None = None,
    ) -> str:
        """Write `registry/<agent>~<env>[~<deployment_id>].json` with its list metadata; return its gs:// URL.

        Both the upload and the metadata patch carry a generation precondition,
        so a concurrent writer raises `RecordConflictError` instead of being
        overwritten silently. With `if_absent`, an existing record raises
        `RecordExistsError`.
        """
        _check_target(home, record["agent"], record["env"])
        dep_raw = record.get("deployment_id")
        dep_id = (
            check_deployment_id(str(dep_raw))
            if isinstance(dep_raw, str) and dep_raw
            else None
        )
        bucket = self.ensure_bucket(home, location=location)
        path = marker.record_path(
            home, record["agent"], record["env"], deployment_id=dep_id
        )
        if if_absent:
            generation = "0"
        elif if_generation_match is not None:
            generation = if_generation_match
        else:
            generation = self._generation(home, bucket, path.name)
        try:
            uploaded = self._client.post_json(
                home,
                f"{_UPLOAD_API_BASE}/b/{urllib.parse.quote(bucket, safe='')}/o",
                params={
                    "uploadType": "media",
                    "name": path.name,
                    "ifGenerationMatch": generation,
                },
                json_body=dict(record),
            )
            self._client.patch_json(
                home,
                _object_url(bucket, path.name),
                params={"ifGenerationMatch": str(uploaded.get("generation", ""))},
                json_body={"metadata": record_metadata(record)},
            )
        except GcpHttpError as e:
            if e.status_code == 412:
                if if_absent:
                    raise RecordExistsError(path.name) from e
                raise RecordConflictError(path.url) from e
            raise _access_error(home, e) from e
        return path.url

    def read_registry_metadata(
        self,
        home: str,
        agent: str,
        env: str,
        *,
        deployment_id: str | None = None,
    ) -> Mapping[str, str] | None:
        """The custom metadata of the agent's registry record, or None if there is none."""
        _check_target(home, agent, env)
        if deployment_id is not None:
            check_deployment_id(deployment_id)
        path = marker.record_path(home, agent, env, deployment_id=deployment_id)
        try:
            doc = self._client.get_json(
                home,
                _object_url(catalog_bucket_name(home), path.name),
                params={"fields": "metadata"},
            )
        except GcpHttpError as e:
            if e.status_code == 404:
                return None
            raise _access_error(home, e) from e
        meta = doc.get("metadata") if isinstance(doc, Mapping) else None
        return dict(meta) if isinstance(meta, Mapping) else {}

    def delete_registry_record(
        self,
        home: str,
        agent: str,
        env: str,
        *,
        deployment_id: str | None = None,
    ) -> bool:
        """Delete the agent's registry record; False if there was none."""
        _check_target(home, agent, env)
        if deployment_id is not None:
            check_deployment_id(deployment_id)
        path = marker.record_path(home, agent, env, deployment_id=deployment_id)
        try:
            self._client.delete(home, _object_url(catalog_bucket_name(home), path.name))
        except GcpHttpError as e:
            if e.status_code == 404:
                return False
            raise _access_error(home, e) from e
        return True

    @property
    def client(self) -> GcpClient:
        """The client this store writes with, for the registry writes beside the record."""
        return self._client

    def _generation(self, home: str, bucket: str, name: str) -> str:
        """The object's generation, or "0" (matches only a missing object)."""
        try:
            doc = self._client.get_json(
                home, _object_url(bucket, name), params={"fields": "generation"}
            )
        except GcpHttpError as e:
            if e.status_code == 404:
                return "0"
            raise _access_error(home, e) from e
        generation = doc.get("generation") if isinstance(doc, Mapping) else None
        return str(generation) if generation else "0"

    def read_bytes_with_generation(
        self,
        home: str,
        object_name: str,
        *,
        max_bytes: int,
    ) -> tuple[bytes | None, str]:
        """Read raw bytes of `object_name` in `home`'s catalog bucket and its generation.

        Returns `(None, "0")` when the object does not exist. Reads metadata
        generation first and pins the media download to that generation, retrying
        once if the object mutates between the two requests.
        """
        check_project(home)
        _check_object_name(object_name)
        bucket = catalog_bucket_name(home)
        obj_url = _object_url(bucket, object_name)
        for attempt in range(2):
            try:
                info = self._client.get_json(
                    home, obj_url, params={"fields": "generation,size"}
                )
            except GcpHttpError as e:
                if e.status_code == 404:
                    return None, "0"
                raise _access_error(home, e) from e
            raw_gen = info.get("generation") if isinstance(info, Mapping) else None
            generation = str(raw_gen).strip() if raw_gen else ""
            if not generation:
                raise click.ClickException(
                    f"Catalog object gs://{bucket}/{object_name} metadata is missing a generation."
                )
            raw_size = info.get("size") if isinstance(info, Mapping) else None
            if raw_size is not None:
                try:
                    size_int = int(raw_size)
                except (TypeError, ValueError):
                    size_int = 0
                if size_int > max_bytes:
                    raise click.ClickException(
                        f"Catalog object gs://{bucket}/{object_name} exceeds "
                        f"maximum supported size ({max_bytes} bytes)."
                    )
            params: dict[str, str] = {"alt": "media", "generation": generation}
            try:
                data = self._client.get_bytes(
                    home, obj_url, params=params, max_bytes=max_bytes
                )
            except GcpHttpError as e:
                if e.status_code == 404:
                    if attempt == 0:
                        continue
                    raise RecordConflictError(f"gs://{bucket}/{object_name}") from e
                raise _access_error(home, e) from e
            return data, generation
        raise RecordConflictError(f"gs://{bucket}/{object_name}")

    def upload_bytes(
        self,
        home: str,
        object_name: str,
        data: bytes,
        *,
        content_type: str,
        if_absent: bool = False,
        if_generation_match: str | None = None,
    ) -> None:
        """Upload raw bytes to `object_name` in `home`'s catalog bucket.

        Callers are expected to call `ensure_bucket` once beforehand. With
        `if_absent`, an existing object raises `RecordExistsError`. With
        `if_generation_match`, a generation mismatch raises `RecordConflictError`.
        """
        check_project(home)
        _check_object_name(object_name)
        bucket = catalog_bucket_name(home)
        url, params = _upload_request(
            bucket,
            object_name,
            if_absent=if_absent,
            if_generation_match=if_generation_match,
        )
        try:
            self._client.post_bytes(
                home, url, body=data, content_type=content_type, params=params
            )
        except GcpHttpError as e:
            if e.status_code == 412:
                if if_generation_match is not None:
                    raise RecordConflictError(f"gs://{bucket}/{object_name}") from e
                if if_absent:
                    raise RecordExistsError(object_name) from e
            raise _access_error(home, e) from e

    def delete_object(
        self, home: str, object_name: str, *, missing_ok: bool = False
    ) -> bool:
        """Delete `object_name` from `home`'s catalog bucket.

        Returns True when deleted, or False when `missing_ok` and nothing was there.
        """
        check_project(home)
        _check_object_name(object_name)
        bucket = catalog_bucket_name(home)
        try:
            self._client.delete(home, _object_url(bucket, object_name))
        except GcpHttpError as e:
            if e.status_code == 404:
                if missing_ok:
                    return False
                raise click.ClickException(
                    f"No catalog object gs://{bucket}/{object_name}."
                ) from e
            raise _access_error(home, e) from e
        return True

    def delete_record(
        self, home: str, agent: str, env: str, *, missing_ok: bool = False
    ) -> None:
        """Delete the record and everything under `agents/<agent>/<env>/`, even if the record is gone.

        With `missing_ok`, finding nothing to delete is not an error.
        """
        _check_target(home, agent, env)
        bucket = catalog_bucket_name(home)
        try:
            objects = list_gcs_objects(
                self._client,
                billing_project=home,
                bucket=bucket,
                prefix=f"agents/{agent}/{env}/",
            )
            deleted = False
            for name in [record_object(agent, env)] + [o["name"] for o in objects]:
                try:
                    self._client.delete(home, _object_url(bucket, name))
                    deleted = True
                except GcpHttpError as e:
                    if e.status_code != 404:
                        raise
            if not deleted and not missing_ok:
                raise _no_record(agent, env, home, bucket)
        except GcpHttpError as e:
            if e.status_code == 404:
                if missing_ok:
                    return
                raise _no_record(agent, env, home, bucket) from e
            raise _access_error(home, e) from e

    def ensure_bucket(self, home: str, *, location: str) -> str:
        """The home bucket's name, after checking it is ours and uniform; created if missing."""
        check_project(home)
        bucket = catalog_bucket_name(home)
        url = f"{STORAGE_API_BASE}/b/{urllib.parse.quote(bucket, safe='')}"
        try:
            meta = self._client.get_json(home, url)
        except GcpHttpError as e:
            if e.status_code == 404:
                self._create_bucket(home, bucket, location)
                return bucket
            if e.status_code == 403:
                raise click.ClickException(
                    f"Cannot check gs://{bucket}: either it belongs to another project "
                    "(bucket names are global) or you can't read its settings. "
                    f"If it is project {home}'s own, the writer needs a role with "
                    "storage.buckets.get on it, such as roles/storage.legacyBucketWriter "
                    "(roles/storage.objectAdmin does not include it), or use another "
                    "--catalog-project."
                ) from e
            raise click.ClickException(
                f"Could not check gs://{bucket}: {e.message}"
            ) from e
        check_bucket(meta, bucket, home, self._project_number(home))
        return bucket

    def _create_bucket(self, home: str, bucket: str, location: str) -> None:
        try:
            self._client.post_json(
                home,
                f"{STORAGE_API_BASE}/b",
                params={"project": home},
                json_body={
                    "name": bucket,
                    "location": location,
                    "iamConfiguration": {
                        "uniformBucketLevelAccess": {"enabled": True},
                        "publicAccessPrevention": "enforced",
                    },
                },
            )
            logging.info(
                "Created gs://%s. To let your team read the catalog, run: gcloud "
                "storage buckets add-iam-policy-binding gs://%s "
                "--member=group:TEAM@EXAMPLE.COM --role=roles/storage.objectViewer. "
                "A CI service account that writes records needs roles/storage.objectAdmin "
                "and roles/storage.legacyBucketWriter (for storage.buckets.get) on it.",
                bucket,
                bucket,
            )
        except GcpHttpError as e:
            if e.status_code == 409:
                raise click.ClickException(
                    f"The bucket name gs://{bucket} is taken by another project. "
                    "Bucket names are global; use a different --catalog-project."
                ) from e
            raise click.ClickException(
                f"Could not create gs://{bucket}: {e.message}. Create it yourself with "
                f"`gcloud storage buckets create gs://{bucket} --project {home} "
                f"--location {location} --uniform-bucket-level-access`."
            ) from e

    def _project_number(self, project: str) -> str:
        try:
            doc = self._client.get_json(
                project, f"{_RESOURCE_MANAGER_API_BASE}/projects/{project}"
            )
        except GcpHttpError as e:
            raise click.ClickException(
                f"Could not look up project {project} to check its catalog bucket: "
                f"{e.message}"
            ) from e
        name = doc.get("name") if isinstance(doc, Mapping) else None
        if not isinstance(name, str) or not name.startswith("projects/"):
            raise click.ClickException(f"Could not read the project number of {project}.")
        return name.removeprefix("projects/")

    def _upload(
        self,
        home: str,
        bucket: str,
        name: str,
        doc: Mapping[str, Any],
        *,
        if_absent: bool = False,
    ) -> None:
        url, params = _upload_request(bucket, name, if_absent=if_absent)
        try:
            self._client.post_json(home, url, params=params, json_body=doc)
        except GcpHttpError as e:
            if if_absent and e.status_code == 412:
                raise RecordExistsError(name) from e
            raise _access_error(home, e) from e


class RecordExistsError(click.ClickException):
    """A create-only write found a record already there."""

    def __init__(self, name: str) -> None:
        self.name = name
        super().__init__(f"A record already exists at {name}.")


class RecordConflictError(click.ClickException):
    """A generation-checked write raced with a concurrent writer (HTTP 412)."""

    def __init__(self, url: str) -> None:
        self.url = url
        super().__init__(
            f"{url} changed while it was being written. Run the command again."
        )


def check_bucket(
    meta: Mapping[str, Any], bucket: str, home: str, home_number: str
) -> None:
    """Refuse a bucket from another project or without uniform bucket-level access."""
    if str(meta.get("projectNumber")) != home_number:
        raise click.ClickException(
            f"gs://{bucket} belongs to project {meta.get('projectNumber')}, not to "
            f"{home} ({home_number}). Bucket names are global, so someone else holds "
            "this name; use a different --catalog-project."
        )
    uniform = (meta.get("iamConfiguration") or {}).get("uniformBucketLevelAccess") or {}
    if uniform.get("enabled") is not True:
        raise click.ClickException(
            f"gs://{bucket} does not use uniform bucket-level access, so object ACLs "
            "could widen who reads the catalog. Run "
            f"`gcloud storage buckets update gs://{bucket} --uniform-bucket-level-access`."
        )


def _upload_request(
    bucket: str,
    name: str,
    *,
    if_absent: bool,
    if_generation_match: str | None = None,
) -> tuple[str, dict[str, str]]:
    url = f"{_UPLOAD_API_BASE}/b/{urllib.parse.quote(bucket, safe='')}/o"
    params = {"uploadType": "media", "name": name}
    if if_generation_match is not None:
        params["ifGenerationMatch"] = str(if_generation_match)
    elif if_absent:
        # Generation 0 matches only an object that does not exist yet.
        params["ifGenerationMatch"] = "0"
    return url, params


def _object_url(bucket: str, name: str) -> str:
    return (
        f"{STORAGE_API_BASE}/b/{urllib.parse.quote(bucket, safe='')}"
        f"/o/{urllib.parse.quote(name, safe='')}"
    )


def _check_object_name(name: str) -> None:
    if not name or any(part in ("", ".", "..") for part in name.split("/")):
        raise click.ClickException(f"Invalid catalog object name '{name}'.")


def _check_target(home: str, agent: str, env: str) -> None:
    check_project(home)
    check_name(agent, "agent")
    check_name(env, "env")


def _no_record(agent: str, env: str, home: str, bucket: str) -> click.ClickException:
    return click.ClickException(
        f"No record for agent {agent} in env {env} in project {home} "
        f"(looked in gs://{bucket})."
    )


def _access_error(home: str, error: GcpHttpError) -> click.ClickException:
    bucket = catalog_bucket_name(home)
    if error.status_code == 403:
        if (
            "serviceusage.services.use" in error.message
            or error.reason == "USER_PROJECT_DENIED"
        ):
            return click.ClickException(
                f"Cannot access gs://{bucket}: caller lacks "
                f"roles/serviceusage.serviceUsageConsumer on project {home} "
                f"({error.message})."
            )
        detail = f" ({error.message})" if error.message else ""
        return click.ClickException(
            f"No access to gs://{bucket}{detail}. Reading needs roles/storage.objectViewer. "
            "Writing needs roles/storage.objectAdmin and a role with "
            "storage.buckets.get, such as roles/storage.legacyBucketWriter; "
            "ask the project owner."
        )
    return click.ClickException(
        f"Catalog request to gs://{bucket} failed: {error.message}"
    )
