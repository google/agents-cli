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

"""The views over the feed: every ACC list of signals is a filter, never its own source.

| View | Keeps |
|---|---|
| `attention` | Needs attention: what the admission rule admitted |
| `issues` | Active issues: active reliability, quality and deploy signals |
| `alerts` | Alerts: active `*.alert` signals (Cloud Monitoring incidents) |
| `limits` | Limit breaches: active cost signals (budgets, spend spikes) |
| `security` | Vulnerable agents and Security incidents: active security signals |
| `all` | Everything, in every state |

Active means open or acknowledged. `state` replaces the view's state rule, and
`agent` and `category` narrow any view.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Any

from google.agents.cli.hub.contracts import SignalProducer, SignalRecord
from google.agents.cli.hub.signals.config import SignalsConfig

VIEWS = ("attention", "issues", "alerts", "limits", "security", "all")
ACTIVE_STATES = frozenset({"open", "acknowledged"})
_ISSUE_CATEGORIES = frozenset({"reliability", "quality", "deploy"})

_VIEW_RULES: dict[str, Callable[[SignalRecord], bool]] = {
    "attention": lambda s: s.admitted_to_attention,
    "issues": lambda s: s.category in _ISSUE_CATEGORIES,
    "alerts": lambda s: s.kind.endswith(".alert"),
    "limits": lambda s: s.category == "cost",
    "security": lambda s: s.category == "security",
    "all": lambda s: True,
}
# Views whose rule already says which states belong; the rest keep active signals.
_STATE_FREE_VIEWS = frozenset({"attention", "all"})


@dataclass(frozen=True)
class ViewFilter:
    """One read's view and narrowing filters."""

    view: str = "all"
    agents: tuple[str, ...] = ()
    categories: tuple[str, ...] = ()
    states: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.view not in VIEWS:
            raise ValueError(f"view must be one of {', '.join(VIEWS)}.")

    def apply(self, signals: Sequence[SignalRecord]) -> list[SignalRecord]:
        rule = _VIEW_RULES[self.view]
        return [s for s in signals if rule(s) and self._narrowed(s)]

    def apply_dicts(self, signals: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """Apply this view filter to already-serialized `signals/v1` signal dicts."""
        return [dict(s) for s in signals if self._matches_dict(s)]

    def _matches_dict(self, signal: Mapping[str, Any]) -> bool:
        if self.view == "attention" and not signal.get("admitted_to_attention"):
            return False
        if self.view == "issues" and signal.get("category") not in _ISSUE_CATEGORIES:
            return False
        if self.view == "alerts" and not str(signal.get("kind") or "").endswith(".alert"):
            return False
        if self.view == "limits" and signal.get("category") != "cost":
            return False
        if self.view == "security" and signal.get("category") != "security":
            return False
        if self.agents and signal.get("agent") not in self.agents:
            return False
        if self.categories and signal.get("category") not in self.categories:
            return False
        state = signal.get("state")
        if self.states:
            return state in self.states
        return self.view in _STATE_FREE_VIEWS or state in ACTIVE_STATES

    def _narrowed(self, signal: SignalRecord) -> bool:
        if self.agents and signal.agent not in self.agents:
            return False
        if self.categories and signal.category not in self.categories:
            return False
        if self.states:
            return signal.state in self.states
        return self.view in _STATE_FREE_VIEWS or signal.state in ACTIVE_STATES


def producer_matches_view(
    producer: SignalProducer,
    view: str | ViewFilter,
    config: SignalsConfig,
) -> bool:
    """Whether `producer` can emit signals visible in `view` under `config`."""
    vf = view if isinstance(view, ViewFilter) else ViewFilter(view)
    emits_kinds: frozenset[str] | None = getattr(producer, "emits_kinds", None)
    emits_classes: frozenset[str] | None = getattr(producer, "emits_classes", None)
    if emits_kinds is None and emits_classes is None:
        return True

    summary_cat: str | None = getattr(
        producer, "summary_category", getattr(producer, "category", None)
    )
    if vf.categories and summary_cat is not None and summary_cat not in vf.categories:
        return False

    if vf.view == "all":
        return True
    if vf.view == "attention":
        class_match = bool(emits_classes) and any(
            sec_class in config.admitted_classes for sec_class in emits_classes
        )
        kind_match = bool(emits_kinds) and any(
            fnmatchcase(kind, pattern)
            for kind in emits_kinds
            for pattern in config.admitted_kinds
        )
        return class_match or kind_match
    if vf.view == "alerts":
        if emits_kinds is None:
            return True
        return any(kind.endswith(".alert") for kind in emits_kinds)
    if summary_cat is None:
        return True
    if vf.view == "issues":
        return summary_cat in _ISSUE_CATEGORIES
    if vf.view == "limits":
        return summary_cat == "cost"
    if vf.view == "security":
        return summary_cat == "security"
    return True
