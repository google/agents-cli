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

"""Hub config for the signals feed: opinionated defaults, overridable in `hub.yaml`.

Every key is optional; a bad value is ignored with a note.

    signals:
      attention:
        kinds: [deploy.failed, ...]  # replaces the admitted kinds (glob patterns)
        add_kinds: [harbor.regression]  # loosens the rule: admitted on top
        classes: [threat]            # security classes admitted
      muted: [cloud_monitoring]      # sources never admitted for you (`eval_lifecycle` aliases `eval`)
      sources:
        cloud_monitoring: {enabled: false}
        spend_spike: {multiplier: 3, floor_usd: 25}
      store:
        backend: firestore           # or local
        project: my-home-project
        collection: acc-signal-state
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from google.agents.cli._local_repos import (
    HUB_CONFIG_FILE,
    disabled_sources_from_mapping,
    read_hub_yaml,
)

SIGNALS_KEY = "signals"
# The strict Needs attention list: a failed or missing
# deploy, a firing Cloud Monitoring alert, a run-based eval failure or
# regression, a budget breach, a spend spike, an approval waiting on you, and an
# extension's legacy row attention until it adopts the signals hook.
DEFAULT_ADMITTED_KINDS = (
    "deploy.failed",
    "deploy.missing",
    "cloud-monitoring.alert",
    "eval.regression",
    "eval.below_gate",
    "budget.breach",
    "spend.spike",
    "approvals.waiting",
    "*.attention",
)
# Security signals that need action now: an active threat, and a secret exposed
# in a deployed image (product call, 2026-11-24). Vulnerabilities stay on the
# Security incidents page unless hub.yaml's `attention.classes` adds them.
DEFAULT_ADMITTED_CLASSES = ("threat", "secret")
STORE_BACKENDS = ("local", "firestore")
DEFAULT_COLLECTION = "acc-signal-state"
# Retired source id aliases kept so existing hub.yaml `signals.muted` entries
# keep working (`eval_lifecycle` merged into `eval`).
MUTED_SOURCE_ALIASES: Mapping[str, str] = {"eval_lifecycle": "eval"}


@dataclass(frozen=True)
class StoreConfig:
    """Where shared signal state lives; None fields fall back to the host's default."""

    backend: str | None = None
    project: str | None = None
    database: str = "(default)"
    collection: str = DEFAULT_COLLECTION


@dataclass(frozen=True)
class SignalsConfig:
    """The `signals:` block of hub.yaml, with defaults for every missing key."""

    admitted_kinds: tuple[str, ...] = DEFAULT_ADMITTED_KINDS
    admitted_classes: tuple[str, ...] = DEFAULT_ADMITTED_CLASSES
    muted: frozenset[str] = frozenset()
    sources: Mapping[str, Mapping[str, object]] = field(default_factory=dict)
    store: StoreConfig = field(default_factory=StoreConfig)
    # The first of hub.yaml's projects: the home project, the team store's default.
    home_project: str | None = None
    # Source ids turned off via canonical `sources.disabled`, legacy `sources.off`,
    # or alias `signals.sources.<id>.enabled: false`.
    disabled_sources: frozenset[str] = frozenset()

    def enabled(self, source_id: str) -> bool:
        if source_id in self.disabled_sources:
            return False
        return self.sources.get(source_id, {}).get("enabled", True) is not False

    def is_muted(self, source_id: str) -> bool:
        """Whether `source_id` is muted, honoring retired aliases such as `eval_lifecycle` -> `eval`."""
        if source_id in self.muted:
            return True
        return any(MUTED_SOURCE_ALIASES.get(name) == source_id for name in self.muted)


def read_signals_config(user_config_dir: Path, notes: list[str]) -> SignalsConfig:
    """The signals config in `user_config_dir/hub.yaml`; defaults when it sets none."""
    path = user_config_dir / HUB_CONFIG_FILE
    data = read_hub_yaml(user_config_dir)
    if not data:
        return SignalsConfig()
    projects = data.get("projects")
    home = (
        projects[0]
        if isinstance(projects, list) and projects and isinstance(projects[0], str)
        else None
    )
    disabled = disabled_sources_from_mapping(data)
    block = data.get(SIGNALS_KEY)
    if block is None:
        return SignalsConfig(home_project=home, disabled_sources=disabled)
    if not isinstance(block, Mapping):
        notes.append(f"Ignored {SIGNALS_KEY}: in {path}: expected a mapping.")
        return SignalsConfig(home_project=home, disabled_sources=disabled)
    return parse_signals_config(
        block, str(path), notes, home_project=home, disabled_sources=disabled
    )


def parse_signals_config(
    block: Mapping[str, Any],
    where: str,
    notes: list[str],
    *,
    home_project: str | None = None,
    disabled_sources: frozenset[str] = frozenset(),
) -> SignalsConfig:
    """`block` (the `signals:` mapping) as a config; each bad key is ignored with a note."""
    attention = _mapping(block, "attention", where, notes)
    kinds = _strings(attention, "kinds", where, notes)
    admitted = (*(kinds if kinds is not None else DEFAULT_ADMITTED_KINDS),)
    added = _strings(attention, "add_kinds", where, notes) or ()
    classes = _strings(attention, "classes", where, notes)
    sources = {
        str(source): dict(value)
        for source, value in _mapping(block, "sources", where, notes).items()
        if _is_source_block(source, value, where, notes)
    }
    return SignalsConfig(
        admitted_kinds=(*admitted, *(k for k in added if k not in admitted)),
        admitted_classes=(
            DEFAULT_ADMITTED_CLASSES if classes is None else tuple(classes)
        ),
        muted=frozenset(_strings(block, "muted", where, notes) or ()),
        sources=sources,
        store=_store(_mapping(block, "store", where, notes), where, notes),
        home_project=home_project,
        disabled_sources=disabled_sources,
    )


def _mapping(
    block: Mapping[str, Any], key: str, where: str, notes: list[str]
) -> Mapping[str, Any]:
    value = block.get(key)
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        notes.append(f"Ignored {SIGNALS_KEY}.{key} in {where}: expected a mapping.")
        return {}
    return value


def _strings(
    block: Mapping[str, Any], key: str, where: str, notes: list[str]
) -> list[str] | None:
    value = block.get(key)
    if value is None:
        return None
    if not isinstance(value, list) or not all(
        isinstance(v, str) and v.strip() for v in value
    ):
        notes.append(f"Ignored {SIGNALS_KEY} {key} in {where}: expected a list of names.")
        return None
    return [v.strip() for v in value]


def _is_source_block(source: object, value: object, where: str, notes: list[str]) -> bool:
    if isinstance(source, str) and isinstance(value, Mapping):
        return True
    notes.append(
        f"Ignored {SIGNALS_KEY}.sources.{source} in {where}: expected a mapping."
    )
    return False


def _store(block: Mapping[str, Any], where: str, notes: list[str]) -> StoreConfig:
    backend = block.get("backend")
    if backend is not None and backend not in STORE_BACKENDS:
        notes.append(
            f"Ignored {SIGNALS_KEY}.store.backend in {where}: expected one of "
            f"{', '.join(STORE_BACKENDS)}."
        )
        backend = None
    texts: dict[str, str] = {}
    for key in ("project", "database", "collection"):
        value = block.get(key)
        if value is None:
            continue
        if isinstance(value, str) and value.strip() and "/" not in value:
            texts[key] = value.strip()
        else:
            notes.append(
                f"Ignored {SIGNALS_KEY}.store.{key} in {where}: expected a name."
            )
    return StoreConfig(
        backend=backend,
        project=texts.get("project"),
        database=texts.get("database", "(default)"),
        collection=texts.get("collection", DEFAULT_COLLECTION),
    )
