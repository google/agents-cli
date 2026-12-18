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

"""Merge local repos, catalog records, registry entries, live deployments and extension rows into `agents-list/v1` rows.

Pure: the cloud and extension reads happen in `hub/remote.py` and arrive here
as `RemoteData`.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from google.agents.cli._targets import target_supports
from google.agents.cli.deployments._live_status import (
    LiveResourceStatus,
    concise_reason,
    failed_reason_for_target,
    missing_reason_for_target,
    missing_role_for_target,
    opt_str,
    reconcile_deploy_state,
    resource_console_url,
)
from google.agents.cli.hub.governance import (
    enrich_extension_row,
    enrich_local_row,
    enrich_record_row,
    enrich_registry_row,
    enrich_unlisted_row,
)
from google.agents.cli.hub.record_check import (
    PROJECT_ID,
    disambiguate_slug,
    is_extension_target,
    slugify_agent_name,
)
from google.agents.cli.hub.row_state import (
    STATE_KINDS,
    classify_row_state,
    is_unlisted_row,
)
from google.agents.cli.hub.tiers import (
    TIERS,
    EnvSpec,
    declared_tier,
    default_tier,
    parse_order,
    stage_for_tier,
)

UNLISTED = "unlisted"
# A marked registry entry whose record is missing or untrusted: shown, never a target.
REGISTERED_NO_RECORD = "registered, no record"
# The state of a `none` row that configures eval sources and no trajectories.
EVAL_RESULTS_ONLY = "Eval results only"
_STAGES = ("Build", "Dev", "Staging", "Prod")
_PROTOCOLS = ("adk", "a2a")
_YOU_CAN = ("view", "chat", "build", "eval", "deploy", "clone")
# An extension row's `kind`: the generic group (a fleet), a person's agent or an
# agent the group shares, then the old `fleet` and `actor`, still read from hooks
# written before.
_KINDS = ("group", "agent", "team", "fleet", "actor")
# An extension row's `details`: label and value lines, shown as given.
_MAX_DETAILS = 8
_DETAIL_KEYS = {"label": 40, "value": 120}
_DETAIL_TONES = ("neutral", "positive", "warning", "error")
# Declarative extension row capabilities and CLI command hints.
_MAX_CAPABILITIES = 32
_MAX_CLI_HINTS = 32
_MAX_CLI_HINT_LEN = 500
_CAPABILITY_ID = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
# The schema's one-line rule: no C0 or C1 control, DEL, or line or paragraph separator.
_NOT_ONE_LINE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_RESOURCE_KEY = re.compile(
    r"^projects/([^/]+)/locations/([^/]+)/(services|reasoningEngines)/([^/]+)$"
)
# Labels the deploy commands put on a Cloud Run service: `agents-cli deploy` sets
# created-by=agents-cli (deploy/cloud_run.py), `adk deploy cloud_run` sets
# created-by=adk, and Agent Garden deploys set deployed-with=agent-garden.
_AGENT_LABELS = (
    ("created-by", ("agents-cli", "adk")),
    ("deployed-with", ("agent-garden",)),
)


@dataclass(frozen=True)
class RecordEntry:
    """A catalog record and the home project whose bucket held it."""

    home: str
    raw: Mapping[str, Any]
    # The object the record was read from, when known (`agents/<agent>/<env>.json`).
    name: str = ""
    # True for a local record from `user_config_root()/registry/`.
    local: bool = False


@dataclass(frozen=True)
class RemoteData:
    """What the cloud and the installed extensions said, before merging."""

    records: tuple[RecordEntry, ...] = ()
    live: tuple[Mapping[str, Any], ...] = ()
    extension_rows: tuple[Mapping[str, Any], ...] = ()
    # Agent Registry entries with no usable record, already rows.
    registry_rows: tuple[Mapping[str, Any], ...] = ()
    # Project number to id, for the records whose resource names a number.
    project_ids: Mapping[str, str] = field(default_factory=dict)
    # Each extension target an installed extension serves: its `extension` and
    # `extension_label`. A record of any other extension target gets no row.
    owners: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    # The extension hooks that failed, as `unread` entries (`hub/unread.py`).
    unread: tuple[Mapping[str, Any], ...] = ()
    # Live Cloud Run and Agent Runtime status keyed by `fleet_resource_key(resource, project)`.
    live_status: Mapping[str, LiveResourceStatus] = field(default_factory=dict)


# Called with a source's name, `ok` or `error`, what the source added, and its
# notes, as each source of a streamed listing finishes (`hub/agents_stream.py`).
PartialFn = Callable[[str, str, RemoteData, Sequence[str]], None]


def sort_rows(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rows in the order `agents-list/v1` lists them."""
    return sorted(
        rows, key=lambda r: (r["agent"], r.get("env", ""), r["target"], r["where"])
    )


def merge_rows(
    local_rows: Sequence[dict[str, Any]],
    remote: RemoteData,
    *,
    local_record_rows: Sequence[Mapping[str, Any]] = (),
    env_specs: Mapping[tuple[str, str], EnvSpec] | None = None,
) -> list[dict[str, Any]]:
    """Local rows first, then one row per record, live-only `unlisted` rows, registry rows and extension rows (already checked).

    A live deployment that a record already names is dropped, so is any row
    that repeats an earlier one. Unlisted rows never carry `attention`. Last, a
    local registry record row for each agent no other row lists. Every row with
    an `env` gets its `tier`: manifest `env_specs`, then record `tier`, then the
    default name (`dev`, `staging`, `prod`), else None. Declared `order` follows
    manifest then record.
    """
    # A target no installed extension serves means nothing here; the reader notes it.
    known = [r for r in remote.records if not is_unknown_target(r.raw, remote.owners)]
    recorded = {
        _resource_key(
            str(r.raw.get("resource", "")),
            _record_project(r.raw, remote.project_ids) or r.home,
        )
        for r in known
    }
    agents_with_records = {str(r.raw.get("agent")) for r in known}
    # Key fleets by owning extension (falling back to target) so one extension's target
    # aliases merge cleanly while a different extension's rows never stand for another's fleet.
    hook_fleets = {
        _fleet_owner_key(str(r["target"]), str(r["fleet"]), remote.owners)
        for r in remote.extension_rows
        if r.get("fleet")
    }
    fleet_env = _fleet_envs(known, remote.owners)
    rows = [enrich_local_row(_linked(row, agents_with_records)) for row in local_rows]
    unchecked: set[tuple[str, str]] = set()
    for entry in known:
        if _foreign_fleet(entry):
            # `fleets_to_ask` ignores it with a note; a row would hand its fleet to the
            # UI, which passes it back to the tabs hook.
            continue
        fleet = _fleet_of(entry)
        key = _fleet_owner_key(str(entry.raw.get("target")), fleet or "", remote.owners)
        # The extension's own rows stand for a fleet it answered for, with this
        # record's env; a fleet is one row however many records name it.
        if fleet and (key in hook_fleets or key in unchecked):
            continue
        if fleet:
            unchecked.add(key)
        rows.append(
            _unchecked_fleet_row(entry, fleet, remote.owners)
            if fleet
            else record_row(entry, remote.project_ids, remote.live_status)
        )
    for deployment in remote.live:
        key = _resource_key(
            str(deployment.get("resource", "")), str(deployment.get("project") or "")
        )
        if key in recorded:
            continue
        rows.append(unlisted_row(deployment, remote.live_status))
    rows += [
        enrich_registry_row(_with_unlisted_live_metadata(row, remote.live_status))
        for row in remote.registry_rows
    ]
    rows += [
        enrich_extension_row(_with_fleet_env(row, fleet_env, remote.owners))
        for row in remote.extension_rows
    ]

    seen: set[tuple[str, str, str, str]] = set()
    seen_unlisted_urls: set[tuple[str, str, str]] = set()
    used_in_scope: dict[tuple[str, str, str], set[str]] = {}
    merged: list[dict[str, Any]] = []
    for row in rows:
        unlisted = is_unlisted_row(row)
        can_disambiguate = unlisted or row.get("state") == REGISTERED_NO_RECORD
        url = str(row.get("url") or "")
        scope = (row.get("env", ""), row["target"], row["where"])
        if can_disambiguate and url:
            url_key = (url, row["target"], row["where"])
            if url_key in seen_unlisted_urls:
                continue
            seen_unlisted_urls.add(url_key)
        key = (row["agent"], *scope)
        if key in seen:
            if not (can_disambiguate and url):
                continue
            row = {
                **row,
                "agent": disambiguate_slug(
                    row["agent"], url, used_in_scope.get(scope, set())
                ),
            }
            key = (row["agent"], *scope)
        seen.add(key)
        used_in_scope.setdefault(scope, set()).add(row["agent"])
        if unlisted:
            row.pop("attention", None)
        merged.append(row)
    listed = {row["agent"] for row in merged}
    for local_row in local_record_rows:
        if local_row["agent"] in listed:
            continue
        key = (
            local_row["agent"],
            local_row.get("env", ""),
            local_row["target"],
            local_row["where"],
        )
        if key in seen:
            continue
        seen.add(key)
        merged.append(dict(local_row))
    return [
        {**tiered, "state_kind": classify_row_state(tiered)}
        for tiered in (
            _with_tier(row, env_specs or {}, fleet_env, remote.owners) for row in merged
        )
    ]


def _fleet_owner_key(
    target: str,
    fleet: str,
    owners: Mapping[str, Mapping[str, str]] | None,
) -> tuple[str, str]:
    owner = owners.get(target) if owners else None
    ext = owner.get("extension") if isinstance(owner, Mapping) else None
    return (ext if isinstance(ext, str) and ext else target, fleet)


def _with_tier(
    row: dict[str, Any],
    env_specs: Mapping[tuple[str, str], EnvSpec],
    fleet_envs: Mapping[tuple[str, str], tuple[str, str | None, int | None]],
    owners: Mapping[str, Mapping[str, str]] | None = None,
) -> dict[str, Any]:
    """The row with the tier and manifest order of its env, when it has one.

    Tier precedence: extension hook tier, local manifest, catalog record (or
    fleet record for extension rows), exact default name (`dev`, `staging`,
    `prod`), else None ("tier not set"). Non-`none` rows derive their deprecated
    `stage` from the resolved tier so legacy UI readers honor declared tiers.
    """
    env = row.get("env")
    if not isinstance(env, str) or not env:
        return row
    key = (str(row["agent"]), env)
    spec = env_specs.get(key)
    fleet_meta = fleet_envs.get(
        _fleet_owner_key(str(row.get("target")), str(row.get("fleet", "")), owners)
    )
    hook_override = bool(row.get("extension") and row.get("tier") in TIERS)
    if hook_override:
        tier: str | None = str(row["tier"])
        guessed = row.get("tier_guessed") is True
    else:
        declared = spec.tier if spec is not None else None
        fleet_tier = fleet_meta[1] if fleet_meta else None
        if declared is not None:
            tier, guessed = declared, False
        elif isinstance(row.get("tier"), str) and row["tier"] in TIERS:
            tier, guessed = str(row["tier"]), False
        elif fleet_tier is not None:
            tier, guessed = fleet_tier, False
        else:
            inferred = default_tier(env)
            tier, guessed = (inferred, True) if inferred is not None else (None, False)
    out = {**row, "tier": tier, "tier_guessed": guessed}
    manifest_order = spec.order if spec is not None else None
    record_order = parse_order(row.get("order"))
    fleet_order = fleet_meta[2] if fleet_meta else None
    resolved_order = (
        manifest_order
        if manifest_order is not None
        else record_order
        if record_order is not None
        else fleet_order
    )
    if resolved_order is not None:
        out["order"] = resolved_order
    else:
        out.pop("order", None)
    if row.get("target") != "none" and not hook_override:
        out["stage"] = stage_for_tier(tier)
    return out


def is_unknown_target(raw: Mapping[str, Any], owners: Mapping[str, Any]) -> bool:
    """Whether a record names an extension's target that no installed extension serves."""
    target = raw.get("target")
    return is_extension_target(target) and target not in owners


def _fleet_of(entry: RecordEntry) -> str | None:
    """The fleet a record of an extension's target names, or None."""
    fleet = entry.raw.get("fleet")
    if is_extension_target(entry.raw.get("target")) and isinstance(fleet, str) and fleet:
        return fleet
    return None


def _foreign_fleet(entry: RecordEntry) -> bool:
    """Whether a record names a fleet outside the project of the catalog that holds it."""
    fleet = _fleet_of(entry)
    return fleet is not None and fleet.split("/")[0] != entry.home


def _fleet_envs(
    records: Sequence[RecordEntry],
    owners: Mapping[str, Mapping[str, str]] | None = None,
) -> dict[tuple[str, str], tuple[str, str | None, int | None]]:
    """The env, record tier, and record order of the first record naming each fleet."""
    envs: dict[tuple[str, str], tuple[str, str | None, int | None]] = {}
    for entry in records:
        fleet = _fleet_of(entry)
        if fleet and not _foreign_fleet(entry):
            envs.setdefault(
                _fleet_owner_key(str(entry.raw["target"]), fleet, owners),
                (
                    str(entry.raw["env"]),
                    declared_tier(entry.raw),
                    parse_order(entry.raw.get("order")),
                ),
            )
    return envs


def _unchecked_fleet_row(
    entry: RecordEntry, fleet: str, owners: Mapping[str, Mapping[str, str]]
) -> dict[str, Any]:
    """A fleet the catalog names but its extension did not answer for."""
    return {
        **record_row(entry, {}),
        "state": "not checked",
        "you_can": ["view"],
        "fleet": fleet,
        "kind": "group",
        **owners.get(str(entry.raw["target"]), {}),
    }


def _with_fleet_env(
    row: Mapping[str, Any],
    envs: Mapping[tuple[str, str], tuple[str, str | None, int | None]],
    owners: Mapping[str, Mapping[str, str]] | None = None,
) -> dict[str, Any]:
    """An extension row of a recorded fleet of its target takes the record's env and its stage."""
    found = envs.get(
        _fleet_owner_key(str(row.get("target")), str(row.get("fleet", "")), owners)
    )
    if found is None:
        return dict(row)
    env, tier, _order = found
    return {
        **row,
        "env": env,
        "stage": stage_for_tier(tier) if tier else stage_for_env(env),
    }


def _has_eval_sources(raw: Mapping[str, Any]) -> bool:
    value = raw.get("eval_sources")
    if isinstance(value, Mapping):
        return bool(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return False
        try:
            parsed = json.loads(text)
        except ValueError:
            return False
        return isinstance(parsed, Mapping) and bool(parsed)
    return False


def _has_trajectories(raw: Mapping[str, Any]) -> bool:
    value = raw.get("trajectories")
    return isinstance(value, str) and bool(value.strip())


def record_row(
    entry: RecordEntry,
    project_ids: Mapping[str, str],
    live_status: Mapping[str, LiveResourceStatus] | None = None,
) -> dict[str, Any]:
    """The row for one catalog record; `project_ids` maps project numbers to ids."""
    raw = entry.raw
    target = str(raw["target"])
    resource = str(raw["resource"])
    raw_tier = declared_tier(raw)
    raw_order = parse_order(raw.get("order"))
    if target == "none":
        has_evals = _has_eval_sources(raw)
        has_traces = _has_trajectories(raw)
        where = entry.home or "local"
        row: dict[str, Any] = {
            "agent": raw["agent"],
            "env": raw["env"],
            "target": "none",
            "where": where,
            "state": (
                EVAL_RESULTS_ONLY if has_evals and not has_traces else "added by hand"
            ),
            "you_can": ["view"],
            "stage": "Build",
            "has_evals": has_evals,
            "has_traces": has_traces,
        }
        if raw_tier is not None:
            row["tier"] = raw_tier
        if raw_order is not None:
            row["order"] = raw_order
        project = _stated_project(raw) or entry.home
        if project:
            row["project"] = project
        for key in (
            "deployment_id",
            "display_name",
            "framework",
            "ref",
            "url",
            "harness",
            "protocols",
        ):
            if raw.get(key):
                row[key] = raw[key]
        if isinstance(protocols := row.get("protocols"), str):
            row["protocols"] = [p for p in protocols.split(",") if p in _PROTOCOLS]
        update_time = opt_str(raw.get("written_at"))
        if update_time:
            row["update_time"] = update_time
        return enrich_record_row(row, raw, local=entry.local)
    env = str(raw["env"])
    row = {
        "agent": raw["agent"],
        "env": env,
        "target": target,
        "where": resource,
        "state": ("added by hand" if entry.local or target == "other" else "deployed"),
        "you_can": (["view"] if entry.local or target == "other" else ["view", "chat"]),
        "stage": stage_for_tier(raw_tier) if raw_tier is not None else stage_for_env(env),
    }
    if raw_tier is not None:
        row["tier"] = raw_tier
    if raw_order is not None:
        row["order"] = raw_order
    project = _record_project(raw, project_ids)
    if project:
        row["project"] = project
    parsed = _parse_resource(resource)
    region = opt_str(raw.get("region")) or (parsed[1] if parsed else None)
    if region:
        row["region"] = region
    for key in (
        "deployment_id",
        "display_name",
        "framework",
        "ref",
        "url",
        "harness",
        "protocols",
        "deploy_state",
        "deploy_started_at",
        "deploy_error",
    ):
        if raw.get(key):
            row[key] = raw[key]
    # Custom metadata holds strings only, so a registry record lists protocols comma-separated.
    if isinstance(protocols := row.get("protocols"), str):
        row["protocols"] = [p for p in protocols.split(",") if p in _PROTOCOLS]
    if entry.local:
        update_time = opt_str(raw.get("written_at"))
        if update_time:
            row["update_time"] = update_time
        return enrich_record_row(row, raw, local=entry.local)

    live: LiveResourceStatus | None = None
    if target_supports(target, "live_status"):
        live = (
            live_status.get(_resource_key(resource, project or entry.home))
            if live_status
            else None
        )
        console_url = (live.console_url if live else None) or (
            resource_console_url(target, project, parsed[1], parsed[3])
            if project and parsed
            else None
        )
        if console_url:
            row["console_url"] = console_url
        deploy_state = opt_str(raw.get("deploy_state"))
        deploy_started_at = opt_str(raw.get("deploy_started_at"))
        deploy_error = opt_str(raw.get("deploy_error"))
        update_time = (
            (live.update_time if live else None)
            or (deploy_started_at if deploy_state == "deploying" else None)
            or opt_str(raw.get("written_at"))
        )
        if update_time:
            row["update_time"] = update_time
        if live is not None:
            if live.create_time:
                row["create_time"] = live.create_time
            if live.active_revision:
                row["active_revision"] = live.active_revision
            if not row.get("url") and live.url:
                row["url"] = live.url
        reconciled = reconcile_deploy_state(
            target=target,
            deploy_state=deploy_state,
            deploy_started_at=deploy_started_at,
            deploy_error=deploy_error,
            live=live,
            serving_state="deployed",
        )
        if reconciled is not None:
            row["state"] = reconciled.state
            row["you_can"] = list(reconciled.you_can)
            if reconciled.attention:
                row["attention"] = reconciled.attention
            if reconciled.last_deploy_status:
                row["last_deploy_status"] = reconciled.last_deploy_status
            if reconciled.deploy_state_override:
                row["deploy_state"] = reconciled.deploy_state_override
        elif live is not None:
            if live.state == "updating":
                row["state"] = "updating"
                row["you_can"] = ["view"]
            elif live.state == "failed":
                row["state"] = "failed"
                row["you_can"] = ["view"]
                row["attention"] = concise_reason(
                    live.failure_reason, fallback=failed_reason_for_target(target)
                )
            elif live.state == "missing":
                row["state"] = "missing"
                row["you_can"] = ["view"]
                row["attention"] = concise_reason(
                    live.failure_reason, fallback=missing_reason_for_target(target)
                )
            elif live.state == "no access":
                row["state"] = "no access"
                row["you_can"] = ["view"]
                row["missing_role_hint"] = (
                    live.missing_role_hint or missing_role_for_target(target)
                )
    return enrich_record_row(row, raw, live)


def looks_like_agent(deployment: Mapping[str, Any]) -> bool:
    """Whether a live deployment is an agent, from metadata the list call already returned.

    Agent Runtime engines always are. A Cloud Run service is when a label says
    agents-cli, ADK or Agent Garden deployed it. Probing a service for an A2A
    agent card would cost one authenticated HTTP call per service, so it is not done.
    """
    if deployment.get("target") == "agent_runtime":
        return True
    labels = deployment.get("labels")
    if not isinstance(labels, Mapping):
        return False
    return any(labels.get(key) in values for key, values in _AGENT_LABELS)


def unlisted_row(
    deployment: Mapping[str, Any],
    live_status: Mapping[str, LiveResourceStatus] | None = None,
) -> dict[str, Any]:
    """The row for a live deployment no record names, with the resource in `url` for the `hub add` hint."""
    resource = str(deployment["resource"])
    resource_tail = resource.rsplit("/", 1)[-1]
    raw_name = (
        str(deployment.get("display_name") or resource_tail).strip() or resource_tail
    )
    agent_slug = slugify_agent_name(raw_name, fallback=resource_tail)
    target = deployment["target"]
    parsed = _parse_resource(resource)
    region = opt_str(deployment.get("region")) or (parsed[1] if parsed else None)
    row: dict[str, Any] = {
        "agent": agent_slug,
        "target": target,
        "where": f"{deployment.get('project')} / {deployment.get('region')}",
        "state": UNLISTED,
        "you_can": [a for a in deployment.get("you_can", ["view"]) if a in _YOU_CAN],
        "stage": "Dev",
        "url": resource,
    }
    if region:
        row["region"] = region
    if raw_name != agent_slug:
        row["display_name"] = raw_name
    if deployment.get("framework"):
        row["framework"] = deployment["framework"]
    if deployment.get("other_service"):
        row["other_service"] = True
    live: LiveResourceStatus | None = None
    if target_supports(target, "live_status"):
        live = (
            live_status.get(_resource_key(resource, str(deployment.get("project") or "")))
            if live_status
            else None
        )
        for key in ("console_url", "create_time", "update_time", "active_revision"):
            val = opt_str(deployment.get(key)) or (
                getattr(live, key) if live is not None else None
            )
            if val:
                row[key] = val
    service_url = opt_str(deployment.get("service_url")) or (
        live.url if live is not None else None
    )
    if service_url:
        row["service_url"] = service_url
    return enrich_unlisted_row(row, deployment, live)


def _with_unlisted_live_metadata(
    row: Mapping[str, Any],
    live_status: Mapping[str, LiveResourceStatus],
) -> dict[str, Any]:
    """Attach live metadata to an unlisted Agent Registry row when live_status has it."""
    out = dict(row)
    if (
        is_unlisted_row(out)
        and target_supports(out.get("target"), "live_status")
        and isinstance(out.get("url"), str)
    ):
        parsed = _parse_resource(out["url"])
        if parsed and not out.get("region"):
            out["region"] = parsed[1]
        if live_status:
            project_hint = parsed[0] if parsed and not parsed[0].isdigit() else ""
            live = live_status.get(_resource_key(out["url"], project_hint))
            if live is not None:
                for key in (
                    "console_url",
                    "create_time",
                    "update_time",
                    "active_revision",
                ):
                    val = getattr(live, key)
                    if val and not out.get(key):
                        out[key] = val
    return out


def stage_for_env(env: str) -> str:
    """Deprecated: stage for a default environment name (`Dev` otherwise)."""
    return stage_for_tier(default_tier(env))


def row_problem(row: Any, targets: Collection[str]) -> str | None:
    """Why `row` is not an `agents-list/v1` row an extension that owns `targets` may return, or None."""
    if not isinstance(row, Mapping):
        return "expected an object."
    for key in ("agent", "where", "state"):
        if not isinstance(row.get(key), str) or not row[key]:
            return f"{key} must be a non-empty string."
    if row.get("target") not in targets:
        return f"target must be one of {', '.join(sorted(targets))}."
    if row.get("stage") not in _STAGES:
        return f"stage must be one of {', '.join(_STAGES)}."
    actions = row.get("you_can")
    if not isinstance(actions, list) or any(a not in _YOU_CAN for a in actions):
        return f"you_can must be a list of {', '.join(_YOU_CAN)}."
    if "kind" in row and row["kind"] not in _KINDS:
        return f"kind must be one of {', '.join(_KINDS)}."
    if "state_kind" in row and row["state_kind"] not in STATE_KINDS:
        return f"state_kind must be one of {', '.join(STATE_KINDS)}."
    waiting = row.get("approvals_waiting", 0)
    if isinstance(waiting, bool) or not isinstance(waiting, int) or waiting < 0:
        return "approvals_waiting must be a whole number, 0 or more."
    if "capabilities" in row:
        caps = row["capabilities"]
        if (
            not isinstance(caps, list)
            or len(caps) > _MAX_CAPABILITIES
            or any(
                not isinstance(c, str) or not _CAPABILITY_ID.fullmatch(c) for c in caps
            )
        ):
            return (
                f"capabilities must be a list of at most {_MAX_CAPABILITIES} "
                "capability ids."
            )
    if "cli_hints" in row:
        hints = row["cli_hints"]
        if (
            not isinstance(hints, Mapping)
            or len(hints) > _MAX_CLI_HINTS
            or any(
                not isinstance(k, str)
                or not _CAPABILITY_ID.fullmatch(k)
                or not isinstance(v, str)
                or not (0 < len(v) <= _MAX_CLI_HINT_LEN)
                or bool(_NOT_ONE_LINE.search(v))
                for k, v in hints.items()
            )
        ):
            return (
                f"cli_hints must map at most {_MAX_CLI_HINTS} ids to one-line "
                f"command templates of up to {_MAX_CLI_HINT_LEN} characters."
            )
    return None


def row_details(details: Any) -> tuple[list[dict[str, str]], str | None]:
    """The valid entries of a row's `details`, at most eight, and why any were dropped, or None."""
    if not isinstance(details, list):
        return [], "details must be a list."
    valid = [dict(d) for d in details if _is_detail(d)]
    bad, extra = len(details) - len(valid), max(0, len(valid) - _MAX_DETAILS)
    why = []
    if bad:
        why.append(
            f"{bad} of {len(details)} dropped; each needs a label of 1 to 40 "
            "characters and a value of 1 to 120 on one line, an optional tone of "
            f"{', '.join(_DETAIL_TONES)}, and nothing else"
        )
    if extra:
        why.append(f"{extra} past the first {_MAX_DETAILS} dropped")
    return valid[:_MAX_DETAILS], ("; ".join(why) + ".") if why else None


def _is_detail(entry: Any) -> bool:
    if not isinstance(entry, Mapping) or not set(_DETAIL_KEYS) <= set(entry):
        return False
    if set(entry) - {*_DETAIL_KEYS, "tone"}:
        return False
    if "tone" in entry and entry["tone"] not in _DETAIL_TONES:
        return False
    return all(
        isinstance(entry[key], str)
        and 0 < len(entry[key]) <= most
        and not _NOT_ONE_LINE.search(entry[key])
        for key, most in _DETAIL_KEYS.items()
    )


def _linked(row: dict[str, Any], agents_with_records: set[str]) -> dict[str, Any]:
    """A local repo whose agent has a record counts as linked."""
    if row["agent"] in agents_with_records and row["state"] == "not deployed":
        return {**row, "state": "linked"}
    return row


def numbers_to_look_up(records: Sequence[RecordEntry]) -> dict[str, str]:
    """Each project number `record_row` needs an id for, with a home project to bill the lookup to."""
    numbers: dict[str, str] = {}
    for entry in records:
        parsed = _parse_resource(str(entry.raw.get("resource", "")))
        if parsed and parsed[0].isdigit() and not _stated_project(entry.raw):
            numbers.setdefault(parsed[0], entry.home)
    return numbers


def record_project(raw: Mapping[str, Any], project_ids: Mapping[str, str]) -> str | None:
    """The project id the record's resource runs in, or None when it is not known.

    A record's home is not its resource's project: a prod home holds the
    staging records too, and `hub add --catalog-project` can point anywhere.
    """
    stated = _stated_project(raw)
    if stated:
        return stated
    parsed = parse_fleet_resource(str(raw["resource"]))
    if parsed is None:
        return None
    project = parsed[0]
    return project_ids.get(project) if project.isdigit() else project


_record_project = record_project


def _stated_project(raw: Mapping[str, Any]) -> str | None:
    """The `project` id a deploy wrote into the record, if it is one."""
    project = raw.get("project")
    return project if isinstance(project, str) and PROJECT_ID.fullmatch(project) else None


def parse_fleet_resource(resource: str) -> tuple[str, str, str, str] | None:
    """Project, location, kind and name of a Cloud Run or Agent Runtime resource name."""
    match = _RESOURCE_KEY.match(resource)
    if not match:
        return None
    project, location, kind, name = match.groups()
    return project, location, kind, name


_parse_resource = parse_fleet_resource


def fleet_resource_key(resource: str, project_hint: str) -> str:
    """Project, kind, location and name of a resource.

    A project number can't be turned into an id here, so a numeric project falls
    back to `project_hint`: the home project of a record, the listed project of a
    live deployment. Deployments in different projects never match.
    """
    parsed = parse_fleet_resource(resource)
    if parsed is None:
        return resource
    project, location, kind, name = parsed
    if project.isdigit():
        project = project_hint
    return f"{project}:{kind}:{location}/{name}"


_resource_key = fleet_resource_key
