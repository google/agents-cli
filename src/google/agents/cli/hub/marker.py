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

"""The ACC marker: `<acc>gs://<home>-agents-cli/registry/<agent>~<env>[~<deployment_id>].json</acc>`.

An agent is in ACC when its Agent Registry description holds the marker, on
its own last line after the human text. Pure and light, so `publish gemini`
can strip it without loading the cloud clients.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass

import click

from google.agents.cli._gcp_client import catalog_bucket_name
from google.agents.cli._text import PROJECT_ID_PATTERN

RECORD_PREFIX = "registry/"
MARKER_OPEN = "<acc>"
MARKER_CLOSE = "</acc>"
# A Service description holds at most 2048 characters (services resource reference).
MAX_DESCRIPTION = 2048
_MARKER = re.compile(r"<acc>(.*?)</acc>", re.IGNORECASE | re.DOTALL)
_MARKER_LINE = re.compile(r"\s*<acc>.*?</acc>\s*", re.IGNORECASE | re.DOTALL)
_RECORD_URL = re.compile(
    rf"gs://({PROJECT_ID_PATTERN})-agents-cli/registry/([A-Za-z0-9][A-Za-z0-9_.~-]{{0,256}})\.json"
)
_RESOURCE_PARTS = re.compile(
    r"^projects/([^/]+)/locations/([^/]+)/(services|reasoningEngines)/([^/]+)$"
)


class MarkerError(ValueError):
    """A marker this person's ACC must not follow."""


@dataclass(frozen=True)
class RecordPath:
    """Where a marked entry's record lives."""

    home: str
    name: str

    @property
    def url(self) -> str:
        return f"gs://{catalog_bucket_name(self.home)}/{self.name}"


def deployment_id_for_resource(target: str, resource: str, project: str = "") -> str:
    """Deterministic 12-hex id for a deployment within `(agent, env)`."""
    match = _RESOURCE_PARTS.fullmatch(resource)
    if match:
        res_project, location, collection, name = match.groups()
        if target == "agent_runtime" and collection == "reasoningEngines":
            canonical = f"agent_runtime:{location}:{name}"
        elif target == "cloud_run" and collection == "services":
            proj = project or res_project
            canonical = f"cloud_run:{proj}:{location}:{name}"
        else:
            canonical = f"{target}:{resource}"
    else:
        canonical = f"{target}:{resource}"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


def entry_name(agent: str, env: str, deployment_id: str | None = None) -> str:
    """The record's file name: `~` is in no agent, env or deployment_id, so pairs never collide."""
    if deployment_id:
        return f"{agent}~{env}~{deployment_id}"
    return f"{agent}~{env}"


def parse_entry_name(stem: str) -> tuple[str, str, str | None] | None:
    """Split `<agent>~<env>[~<deployment_id>]` (or full `registry/...json`) into components."""
    clean = stem.removeprefix(RECORD_PREFIX).removesuffix(".json")
    parts = clean.split("~")
    if len(parts) == 2 and all(parts):
        return parts[0], parts[1], None
    if len(parts) == 3 and all(parts):
        return parts[0], parts[1], parts[2]
    return None


def record_path(
    home: str, agent: str, env: str, deployment_id: str | None = None
) -> RecordPath:
    return RecordPath(
        home, f"{RECORD_PREFIX}{entry_name(agent, env, deployment_id=deployment_id)}.json"
    )


def tag(path: RecordPath) -> str:
    return f"{MARKER_OPEN}{path.url}{MARKER_CLOSE}"


def parse_marker(description: str | None) -> str | None:
    """The text inside the last marker, or None."""
    found = _MARKER.findall(description or "")
    return found[-1].strip() if found else None


def check_record_url(url: str, homes: Iterable[str]) -> RecordPath:
    """The record a marker names, or MarkerError when it is not in one of `homes`.

    Anyone who can edit an entry can write a marker, so only a `registry/`
    object in a home bucket of this person is ever read.
    """
    match = _RECORD_URL.fullmatch(url)
    if not match:
        raise MarkerError(
            f"{url!r} is not gs://<project>-agents-cli/registry/<name>.json"
        )
    home, name = match.groups()
    if ".." in name:
        raise MarkerError(f"{url!r} has '..' in its name")
    if home not in set(homes):
        raise MarkerError(f"{url!r} is in project {home}, not one of your home projects")
    return RecordPath(home, f"{RECORD_PREFIX}{name}.json")


def strip_marker(description: str | None) -> str:
    """The description without any marker, as people and other tools should see it."""
    return _MARKER_LINE.sub("\n", description or "").strip()


def other_record(description: str | None, path: RecordPath) -> str | None:
    """The first record, other than `path`'s, that a marker in `description` names; None if none."""
    return next(
        (u.strip() for u in _MARKER.findall(description or "") if u.strip() != path.url),
        None,
    )


def with_marker(description: str | None, path: RecordPath) -> str:
    """The human text first, then the marker on its own last line.

    A description whose marker names another record belongs to that agent, so
    it is refused rather than taken over.
    """
    other = other_record(description, path)
    if other is not None:
        raise click.ClickException(
            f"This registry entry already belongs to the agent recorded at {other}. "
            "Remove that agent from ACC first (`agents-cli hub remove`), or pick "
            "another deployment."
        )
    text = strip_marker(description)
    line = tag(path)
    marked = f"{text}\n{line}" if text else line
    if len(marked) > MAX_DESCRIPTION:
        raise click.ClickException(
            f"The description is too long to add the ACC marker ({len(marked)} of "
            f"{MAX_DESCRIPTION} characters). Shorten it and run the command again."
        )
    return marked


def without_marker(description: str | None, path: RecordPath) -> str:
    """The description without `path`'s marker; markers naming other records stay."""
    own = re.compile(rf"\s*<acc>\s*{re.escape(path.url)}\s*</acc>\s*", re.IGNORECASE)
    return own.sub("\n", description or "").strip()
