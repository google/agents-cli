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

"""Whether a `registry/` record can be trusted for its path.

Anyone with write access to a home bucket can write a record, so the fleet
list, the chat and trace resolver and the writes all check it the same way.
Pure and light: `deployments/_gcp.py` imports it.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Collection, Mapping, Sequence
from typing import Any

from google.agents.cli._targets import (
    CATALOG_TARGETS as TARGETS,
)
from google.agents.cli._targets import (
    USER_TARGETS as USER_TARGETS,
)
from google.agents.cli._targets import (
    is_core_target,
    target_supports,
)
from google.agents.cli._text import (
    PROJECT_ID as PROJECT_ID,
)
from google.agents.cli._text import (
    PROJECT_ID_OR_NUMBER_PATTERN as PROJECT_ID_OR_NUMBER_PATTERN,
)
from google.agents.cli.hub.marker import RecordPath, entry_name, record_path

_PROTOCOLS = ("adk", "a2a")

EXTENSION_TARGET = re.compile(r"^[a-z][a-z0-9_-]{0,62}$")
DEPLOYMENT_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
# Agent and env become object names, so no `/` and no leading dot.
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
# The keys a registry record's body and its custom metadata must agree on.
CHECKED_KEYS = ("agent", "env", "target", "resource", "entry")
_PROJECT = PROJECT_ID_OR_NUMBER_PATTERN
_LOCATION = r"(global|[a-z][a-z0-9-]{1,40})"
# A record's `entry`, strictly: a project id or number, a location, then a
# numeric engine id or a registry Service id, and nothing after.
ENTRY = re.compile(
    rf"projects/{_PROJECT}/locations/{_LOCATION}"
    r"/(?:(reasoningEngines)/([0-9]{1,30})|(services)/([a-z0-9-]{4,63}))"
)
ENGINE = re.compile(
    rf"projects/{_PROJECT}/locations/{_LOCATION}/reasoningEngines/[0-9]{{1,30}}"
)
CLOUD_RUN = re.compile(
    rf"projects/{_PROJECT}/locations/{_LOCATION}/services/([a-z][a-z0-9-]{{0,62}})"
)


def is_name(value: str) -> bool:
    """Whether `value` may name an agent or env in a record."""
    return bool(NAME.fullmatch(value))


def _coerce_slug(raw: str) -> str:
    slug = re.sub(r"[^a-z0-9_.-]+", "-", raw.lower())
    slug = re.sub(r"\.{2,}", "-", slug)
    slug = re.sub(r"-{2,}", "-", slug)
    slug = re.sub(r"^[^a-z0-9]+", "", slug)
    return slug.rstrip("-_.")[:128].rstrip("-_.")


def slugify_agent_name(raw: str, *, fallback: str = "agent") -> str:
    """Return `raw` unchanged when a valid record name, else derive a safe slug."""
    trimmed = raw.strip()
    if trimmed and ".." not in trimmed and is_name(trimmed):
        return trimmed
    slug = _coerce_slug(trimmed)
    if slug and ".." not in slug and is_name(slug):
        return slug
    fb_slug = _coerce_slug(fallback.strip())
    if fb_slug and ".." not in fb_slug and is_name(fb_slug):
        return fb_slug
    digest = hashlib.sha256((raw or fallback).encode("utf-8")).hexdigest()[:8]
    return f"agent-{digest}"


def disambiguate_slug(slug: str, resource: str, used: Collection[str]) -> str:
    """Append a deterministic resource-derived suffix when `slug` is already in `used`."""
    if slug not in used:
        return slug
    base = slug if (".." not in slug and is_name(slug)) else slugify_agent_name(slug)
    tail = re.sub(r"[^a-z0-9]+", "", resource.rsplit("/", 1)[-1].lower())
    digest = hashlib.sha256(resource.encode("utf-8")).hexdigest()[:6]
    suffix = tail[-4:] if len(tail) >= 4 else digest
    for candidate_suffix in (suffix, digest, f"{suffix}-{digest}"):
        prefix_limit = 128 - 1 - len(candidate_suffix)
        prefix = base[:prefix_limit].rstrip("-_.") or "agent"
        candidate = f"{prefix}-{candidate_suffix}"
        if candidate not in used and ".." not in candidate and is_name(candidate):
            return candidate
    idx = 2
    while True:
        tag = f"{digest}-{idx}"
        prefix = base[: 128 - 1 - len(tag)].rstrip("-_.") or "agent"
        candidate = f"{prefix}-{tag}"
        if candidate not in used and ".." not in candidate and is_name(candidate):
            return candidate
        idx += 1


def is_deployment_id(value: str) -> bool:
    """Whether `value` may identify a deployment within `(agent, env)`."""
    return bool(DEPLOYMENT_ID.fullmatch(value))


def is_extension_target(target: object) -> bool:
    """Whether `target` names an extension's target rather than one core checks."""
    return (
        isinstance(target, str)
        and not is_core_target(target)
        and bool(EXTENSION_TARGET.fullmatch(target))
    )


def extension_targets(name: str, serves_targets: Sequence[str]) -> set[str]:
    """The catalog targets an extension may answer for: its name and `acc.serves.targets`, never a core target."""
    return {t for t in (name, *serves_targets) if is_extension_target(t)}


def valid_entry(entry: str) -> re.Match[str] | None:
    """A record's `entry` as an engine or Service name, matched strictly, or None."""
    return ENTRY.fullmatch(entry)


def service_id(name: str) -> str:
    """A registry Service id from a name: 4 to 63 lowercase letters, digits and hyphens."""
    text = re.sub(r"[^a-z0-9-]+", "-", name.lower()).strip("-")[:63].strip("-")
    if len(text) < 4:
        text = f"{text or 'agent'}-acc"[:63]
    return text


def none_service_id(agent: str, env: str) -> str:
    """The registry Service id for a `none` (no-endpoint) record of `(agent, env)`."""
    return service_id(f"none-{agent}-{env}")


def none_service_name(home: str, agent: str, env: str) -> str:
    """The global registry Service resource name for a `none` record in `home`."""
    return f"projects/{home}/locations/global/services/{none_service_id(agent, env)}"


def is_none_service(resource: str) -> bool:
    """Whether `resource` has the shape of a `none` (no-endpoint) registry Service name."""
    match = valid_entry(resource)
    return bool(
        match
        and match.group(5)
        and match.group(2) == "global"
        and match.group(6).startswith("none-")
    )


def record_problem(meta: Mapping[str, str], path: RecordPath) -> str | None:
    """Why a registry record can't stand for the agent at `path`, or None.

    Its resource must have the shape its target has, and its entry must be the
    kind of registry entry that target gets: the engine itself for Agent
    Runtime, a registry Service for the rest.
    """
    for key in CHECKED_KEYS:
        if not isinstance(meta.get(key), str) or not meta[key]:
            return f"its {key} is missing"
    if not (is_name(meta["agent"]) and is_name(meta["env"])):
        return "its agent or env is not a name"
    dep_id_raw = meta.get("deployment_id")
    dep_id: str | None = None
    if dep_id_raw is not None and dep_id_raw != "":
        if not isinstance(dep_id_raw, str) or not is_deployment_id(dep_id_raw):
            return "its deployment_id is invalid"
        dep_id = dep_id_raw
    target = meta["target"]
    if is_extension_target(target):
        return (
            f"its target {target!r} is an extension's, and an extension's fleet "
            "has no registry record"
        )
    if target not in TARGETS:
        return f"its target {target!r} is unknown"
    if (
        path.name
        != record_path(path.home, meta["agent"], meta["env"], deployment_id=dep_id).name
    ):
        return f"it is for {meta['agent']} ({meta['env']}), not at that agent's path"
    entry = valid_entry(meta["entry"])
    if entry is None:
        return "its entry is not an engine or Service name"
    resource = meta["resource"]
    if target == "agent_runtime":
        if not entry.group(3) or resource != meta["entry"]:
            return "its entry is not the engine it names as its resource"
        return None
    if not entry.group(5):
        return f"a {target} record's entry must be a registry Service"
    if target == "none":
        if entry.group(2) != "global":
            return "a none record's entry must be a registry Service in global"
        if entry.group(1) != path.home:
            return f"a none record's entry must be in its home project ({path.home})"
        expected_id = none_service_id(meta["agent"], meta["env"])
        if entry.group(6) != expected_id:
            return f"a none record's entry id must be {expected_id}"
        if resource != meta["entry"]:
            return "a none record's resource must match its entry"
        return None
    if target == "cloud_run" and not CLOUD_RUN.fullmatch(resource):
        return "its resource is not a Cloud Run service name"
    if target_supports(target, "url_resource") and not resource.startswith("https://"):
        return "its resource is not an https URL"
    return None


def local_record_problem(doc: Mapping[str, Any], filename: str) -> str | None:
    """Why a local `registry/<agent>~<env>.json` record can't be used, or None.

    Local records have no Agent Registry `entry`; their filename must match
    `agent` and `env`, and `target` must be known (a core or extension target).
    A local record may carry any target; `resource` and `url` are stored as data.
    """
    if doc.get("schema") != "acc-record/v1":
        return "it is not acc-record/v1"
    if "entry" in doc:
        return "a local record must not carry an entry"
    for key in ("agent", "env", "target", "resource"):
        if not isinstance(doc.get(key), str) or not doc[key].strip():
            return f"its {key} is missing"
    if not (is_name(doc["agent"]) and is_name(doc["env"])):
        return "its agent or env is not a name"
    dep_id_raw = doc.get("deployment_id")
    dep_id: str | None = None
    if dep_id_raw is not None:
        if not isinstance(dep_id_raw, str) or not is_deployment_id(dep_id_raw):
            return "its deployment_id is invalid"
        dep_id = dep_id_raw
    target = doc["target"]
    if target not in TARGETS and not is_extension_target(target):
        return f"its target {target!r} is unknown"
    expected = f"{entry_name(doc['agent'], doc['env'], deployment_id=dep_id)}.json"
    if filename != expected:
        return f"it is for {doc['agent']} ({doc['env']}), not at {expected}"
    return None


def record_protocols(raw: Mapping[str, Any]) -> tuple[str, ...]:
    """A record's `protocols`, keeping only the known values."""
    value = raw.get("protocols")
    if not isinstance(value, list):
        return ()
    return tuple(p for p in value if p in _PROTOCOLS)
