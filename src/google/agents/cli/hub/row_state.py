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

"""Single hub owner of `agents-list/v1` row `state_kind` classification.

Every row returned by the hub carries `state_kind` from the closed `STATE_KINDS`
enum. Core hub consumers (`fleet_metrics`, `lifecycle`, `signals`) and ACC UI
surfaces read `state_kind` instead of maintaining separate raw-string state sets.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal, cast, get_args

from google.agents.cli._targets import NON_ENDPOINT_TARGETS

StateKind = Literal[
    "serving",
    "updating",
    "failed",
    "missing",
    "inactive",
    "not-deployed",
    "local",
    "unlisted",
    "unknown",
]

STATE_KINDS: tuple[StateKind, ...] = get_args(StateKind)
_STATE_KIND_SET: frozenset[str] = frozenset(STATE_KINDS)

_SERVING_STATES = frozenset(
    {
        "serving",
        "ready",
        "deployed",
        "awake",
        "running",
        "active",
        "live",
        "added by hand",
    }
)
_UPDATING_STATES = frozenset(
    {
        "updating",
        "deploying",
        "starting",
        "waking",
        "creating",
        "rolling out",
        "rolling-out",
    }
)
_FAILED_STATES = frozenset(
    {
        "failed",
        "not ready",
        "not_ready",
        "error",
        "crashed",
        "degraded",
        "unreachable",
        "unhealthy",
        "down",
    }
)
_INACTIVE_STATES = frozenset(
    {
        "stopped",
        "asleep",
        "suspended",
        "paused",
        "inactive",
        "deleted",
        "deleting",
        "not active",
        "sleeping",
        "stopping",
    }
)
_NOT_DEPLOYED_STATES = frozenset(
    {
        "not deployed",
        "not-deployed",
        "eval results only",
    }
)

DEPLOYED_KINDS: frozenset[StateKind] = frozenset(
    {"serving", "updating", "failed", "inactive"}
)
SERVING_KINDS: frozenset[StateKind] = frozenset({"serving", "updating"})
FAILING_KINDS: frozenset[StateKind] = frozenset({"failed", "missing"})


def classify_row_state(row: Mapping[str, Any]) -> StateKind:
    """Closed semantic state kind for an `agents-list/v1` row.

    Structural invariants (`unlisted`, `target == "local"`, `target == "none"`)
    always win. A valid explicit `state_kind` on an extension row is preserved;
    otherwise the raw `state` string maps to a closed kind, with unrecognized
    or unprobed values (`no access`, `not checked`, etc.) mapped to `unknown`.
    """
    raw_state = str(row.get("state") or "").strip().lower()
    if raw_state == "unlisted":
        return "unlisted"
    target = row.get("target")
    if target == "local":
        return "local"
    if target == "none":
        return "not-deployed"
    raw_kind = row.get("state_kind")
    if isinstance(raw_kind, str) and raw_kind in _STATE_KIND_SET:
        return cast(StateKind, raw_kind)
    if raw_state == "missing":
        return "missing"
    if raw_state in _NOT_DEPLOYED_STATES:
        return "not-deployed"
    if raw_state in _FAILED_STATES:
        return "failed"
    if raw_state in _UPDATING_STATES:
        return "updating"
    if raw_state in _INACTIVE_STATES:
        return "inactive"
    if raw_state in _SERVING_STATES:
        return "serving"
    return "unknown"


_GROUP_KINDS = frozenset({"group", "fleet"})


def _has_deployment_record(row: Mapping[str, Any]) -> bool:
    return (isinstance(row.get("env"), str) and bool(row.get("env"))) or any(
        a in ("deploy", "chat") for a in (row.get("you_can") or ())
    )


def is_deployed_row(row: Mapping[str, Any]) -> bool:
    """True when a row represents a deployed endpoint (serving, updating, failed, inactive, or unknown with a record).

    Matches UI `isDeployedRow`: excludes `missing` (cloud resource is gone), `local`, `not-deployed`, `unlisted`,
    non-endpoint targets, and fleet summary rows. An `unknown` row carrying an endpoint record (`env` or deploy/chat
    action, e.g. `no access`) counts as deployed but not serving and not failing.
    """
    if row.get("kind") in _GROUP_KINDS:
        return False
    if row.get("target") in NON_ENDPOINT_TARGETS:
        return False
    if not _has_deployment_record(row):
        return False
    kind = classify_row_state(row)
    return kind in DEPLOYED_KINDS or kind == "unknown"


def is_serving_row(row: Mapping[str, Any]) -> bool:
    """True when a row is actively serving or rolling out (`serving` or `updating`)."""
    return classify_row_state(row) in SERVING_KINDS


def is_unlisted_row(row: Mapping[str, Any]) -> bool:
    """True when a row is an unlisted cloud resource (`unlisted`)."""
    return classify_row_state(row) == "unlisted"
