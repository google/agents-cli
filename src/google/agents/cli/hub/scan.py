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

"""Choosing which unlisted deployments `hub add --scan` imports. Pure: no I/O."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

import click

from google.agents.cli.hub import marker, records
from google.agents.cli.hub.fleet import UNLISTED, looks_like_agent
from google.agents.cli.hub.record_check import is_none_service, slugify_agent_name

EXCLUDED = "excluded"
INVALID_NAME = "not a valid agent name"
SHARED_NAME = "more than one deployment has this name"
_RENAMEABLE = (INVALID_NAME, SHARED_NAME)


@dataclass(frozen=True)
class ScanCandidate:
    """One deployment to import and the record it becomes."""

    agent: str
    target: str
    region: str
    resource: str
    path: str
    display_name: str | None = None


@dataclass(frozen=True)
class ScanSkip:
    """A deployment left alone, and why."""

    agent: str
    resource: str
    reason: str
    # The command that adds it under a name of the person's choice, if one would help.
    command: str | None = None


@dataclass(frozen=True)
class ScanPlan:
    candidates: tuple[ScanCandidate, ...]
    skipped: tuple[ScanSkip, ...]


def plan_scan(
    deployments: Iterable[Mapping[str, Any]],
    *,
    home: str,
    env: str,
    existing: Mapping[str, str],
    exclude: Collection[str] = (),
) -> ScanPlan:
    """The agents to import and the ones skipped.

    `existing` maps the agent names that already have a record for `env` in the
    home catalog to the resource each names. A name is never renamed or
    overwritten: a taken, clashing, excluded or invalid name is skipped with the reason.
    """
    agents = [
        d for d in deployments if d.get("state") == UNLISTED and looks_like_agent(d)
    ]
    by_name: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for deployment in agents:
        by_name[_agent_name(deployment)].append(deployment)

    candidates: list[ScanCandidate] = []
    skipped: list[ScanSkip] = []
    for name, group in by_name.items():
        reason = _skip_reason(name, group, existing, exclude)
        for deployment in group:
            resource = str(deployment["resource"])
            if reason:
                skipped.append(
                    ScanSkip(
                        name,
                        resource,
                        reason,
                        _add_command(resource, home, env)
                        if reason in _RENAMEABLE
                        else None,
                    )
                )
                continue
            path = marker.record_path(home, name, env).url
            raw_name, _ = _raw_name_and_tail(deployment)
            candidates.append(
                ScanCandidate(
                    agent=name,
                    target=str(deployment["target"]),
                    region=str(deployment.get("region") or ""),
                    resource=resource,
                    path=path,
                    display_name=raw_name if raw_name != name else None,
                )
            )
    return ScanPlan(
        tuple(sorted(candidates, key=lambda c: (c.agent, c.resource))),
        tuple(sorted(skipped, key=lambda s: (s.agent, s.resource))),
    )


def _raw_name_and_tail(deployment: Mapping[str, Any]) -> tuple[str, str]:
    resource = str(deployment["resource"])
    resource_tail = resource.rsplit("/", 1)[-1]
    raw_name = (
        str(deployment.get("display_name") or resource_tail).strip() or resource_tail
    )
    return raw_name, resource_tail


def _agent_name(deployment: Mapping[str, Any]) -> str:
    """The canonical record name for an unlisted deployment, matching the hub list."""
    raw_name, resource_tail = _raw_name_and_tail(deployment)
    return slugify_agent_name(raw_name, fallback=resource_tail)


def _skip_reason(
    name: str,
    group: list[Mapping[str, Any]],
    existing: Mapping[str, str],
    exclude: Collection[str],
) -> str | None:
    if name in exclude:
        return EXCLUDED
    try:
        records.check_name(name, "agent")
    except click.ClickException:
        return INVALID_NAME
    if name in existing:
        if any(str(d["resource"]) == existing[name] for d in group):
            return "already has a record"
        if is_none_service(existing[name]):
            return "the name is taken by a no-endpoint entry (for eval results or traces)"
        return f"the name is taken by a record for {existing[name]}"
    if len(group) > 1:
        return SHARED_NAME
    return None


def _add_command(resource: str, home: str, env: str) -> str:
    return (
        f"agents-cli hub add {resource} --agent <name> "
        f"--catalog-project {home} --environment {env}"
    )
