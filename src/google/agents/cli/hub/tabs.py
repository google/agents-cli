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

"""An agent's extension tabs, merged and resolved, as `agent-tabs/v1`.

An extension offers tabs by contributing the command `hub.<name>.tabs`, which
prints a list of tab entries (`tabs-hook.schema.json`) for `--agent A --json`.
A fleet-backed row also passes `--fleet`, as the agents-list hook gets it, so the
hook never guesses which fleet a name belongs to.
`agents-cli hub tabs --agent A --json` runs every such hook (for an extension
target, only its owner's: `owners.extension_owners`), keeps the entries that are
well formed, and resolves `replaces`:

- Only `playground` can be replaced; every other ACC tab is protected.
- Only the extension that serves the agent may replace it: the owner of the
  agent's extension target, else the one whose `acc.serves.drivers` holds its
  driver. A core target has no serving extension by target. With none, ACC's own
  ADK views serve the agent and nothing is replaced.
- Project scope beats user scope. Two claims at the same scope keep ACC's tab.
- A rejected claim never hides the tab: it is added under its own title with a
  note. A bad entry or a failed hook is a note, never an error.

The tab that replaces `playground` may name one of the extension's actions
instead of a `url`: ACC runs that action as the person (route 18) and opens the
link it returns. Such a tab has no page of its own, so a rejected claim leaves it
out with a note.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from google.agents.cli._contract_schema import (
    SchemaValidationError,
    clean_against_schema,
    load_contract_schema,
    resolve_pointer,
)
from google.agents.cli.extension._hook_dispatch import HookRunner
from google.agents.cli.extension._spec import ExtensionSpec
from google.agents.cli.hub import owners
from google.agents.cli.hub.record_check import is_extension_target

AGENT_TABS_SCHEMA = "agent-tabs/v1"
_TABS_HOOK_SCHEMA_FILE = "tabs-hook.schema.json"
TAB_GROUPS = ("build", "evaluate", "ship", "operate")
REPLACEABLE_TABS = ("playground",)
_SCOPE_RANK = {"project": 0, "user": 1}

__all__ = [
    "AGENT_TABS_SCHEMA",
    "REPLACEABLE_TABS",
    "TAB_GROUPS",
    "AgentTabs",
    "HookRunner",
    "TabEntry",
    "hook_extensions",
    "resolve_agent_tabs",
    "serving_extension",
    "try_fast_path",
]


@dataclass(frozen=True)
class TabEntry:
    extension: str
    scope: str
    id: str
    title: str
    group: str
    # None when the tab names an action instead.
    url: str | None
    embed: bool = False
    icon: str | None = None
    start: str | None = None
    replaces: str | None = None
    action: str | None = None

    def wire(self) -> dict[str, Any]:
        body: dict[str, Any] = {
            "extension": self.extension,
            "scope": self.scope,
            "id": self.id,
            "title": self.title,
            "group": self.group,
            **({"url": self.url} if self.url is not None else {}),
            **({"action": self.action} if self.action is not None else {}),
            "embed": self.embed,
            "startable": self.start is not None,
        }
        if self.icon:
            body["icon"] = self.icon
        if self.replaces:
            body["replaces"] = self.replaces
        return body


def hook_extensions(specs: Iterable[ExtensionSpec]) -> list[ExtensionSpec]:
    """The extensions that contribute a `hub.<name>.tabs` hook, once each."""
    return owners.hook_extensions(specs, ("tabs",))


def try_fast_path(
    agent: str,
    specs: Sequence[ExtensionSpec],
    *,
    target: str | None,
    driver: str | None,
) -> dict[str, Any] | None:
    """`agent-tabs/v1` answered without running a hook, else None."""
    if owners.applicable_tabs_hooks(specs, target, driver):
        return None
    serving = serving_extension(specs, target, driver)
    return AgentTabs(agent, serving, (), (), ()).document()


def serving_extension(
    specs: Sequence[ExtensionSpec], target: str | None, driver: str | None
) -> str | None:
    """The extension that serves an agent with this target and driver, or None."""
    if is_extension_target(target):
        owner = owners.extension_owners(specs, []).get(str(target))
        return owner.name if owner else None
    ranked = sorted(specs, key=lambda s: _SCOPE_RANK.get(s.scope, 2))
    if driver:
        for spec in ranked:
            if driver in spec.serves_drivers:
                return spec.name
    return None


@dataclass(frozen=True)
class AgentTabs:
    """An agent's tabs after `replaces` is resolved."""

    agent: str
    serving: str | None
    tabs: tuple[TabEntry, ...]
    replaced: tuple[str, ...]
    notes: tuple[str, ...]

    def document(self) -> dict[str, Any]:
        """As `agent-tabs/v1`."""
        return {
            "schema": AGENT_TABS_SCHEMA,
            "agent": self.agent,
            "serving": self.serving,
            "replaced": list(self.replaced),
            "tabs": [t.wire() for t in self.tabs],
            "notes": list(self.notes),
        }

    def find(self, extension: str, tab_id: str) -> TabEntry | None:
        """The tab `<extension>/<tab_id>`, if the agent has it."""
        return next(
            (t for t in self.tabs if t.extension == extension and t.id == tab_id), None
        )


def resolve_agent_tabs(
    agent: str,
    specs: Sequence[ExtensionSpec],
    target: str | None,
    driver: str | None,
    run_hook: HookRunner,
    *,
    fleet: str | None = None,
) -> AgentTabs:
    """Run every tabs hook for `agent` and resolve `replaces`."""
    notes: list[str] = []
    entries: list[TabEntry] = []
    for spec in owners.applicable_tabs_hooks(specs, target, driver):
        args = [
            "hub",
            spec.name,
            "tabs",
            "--agent",
            agent,
            *(["--fleet", fleet] if fleet else []),
            "--json",
        ]
        printed = run_hook(args)
        if isinstance(printed, str):
            notes.append(f"Skipped the tabs of extension {spec.name}: {printed}")
            continue
        entries += _parse_entries(spec, printed, notes)
    serving = serving_extension(specs, target, driver)
    tabs, replaced = _resolve(entries, serving, notes)
    return AgentTabs(agent, serving, tuple(tabs), tuple(replaced), tuple(notes))


def _parse_entries(spec: ExtensionSpec, printed: Any, notes: list[str]) -> list[TabEntry]:
    if not isinstance(printed, list):
        notes.append(
            f"Skipped the tabs of extension {spec.name}: expected a list of tabs."
        )
        return []
    root = load_contract_schema(_TABS_HOOK_SCHEMA_FILE)
    item_schema = resolve_pointer(root, "#/items")
    entries: list[TabEntry] = []
    seen: set[str] = set()
    for index, raw in enumerate(printed):
        cleaned, problem = _validate_entry(raw, item_schema, root, seen)
        if problem or cleaned is None:
            notes.append(f"Skipped tab {index} of extension {spec.name}: {problem}")
            continue
        seen.add(cleaned["id"])
        entries.append(
            TabEntry(
                extension=spec.name,
                scope=spec.scope,
                id=cleaned["id"],
                title=cleaned["title"],
                group=cleaned["group"],
                url=cleaned.get("url"),
                embed=bool(cleaned.get("embed", False)),
                icon=cleaned.get("icon"),
                start=cleaned.get("start"),
                replaces=cleaned.get("replaces"),
                action=cleaned.get("action"),
            )
        )
    return entries


def _validate_entry(
    raw: Any, item_schema: Mapping[str, Any], root: Mapping[str, Any], seen: set[str]
) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(raw, Mapping):
        return None, "expected an object."
    # Optional fields explicitly sent as null are treated as absent.
    candidate: dict[str, Any] = {
        k: v
        for k, v in raw.items()
        if not (k in ("embed", "icon", "start", "replaces") and v is None)
    }
    # A URL tab with an unsupported `replaces` passes to `_resolve` so it is added next to it with a note.
    deferred_replaces: str | None = None
    if (
        "action" not in candidate
        and isinstance(candidate.get("replaces"), str)
        and candidate["replaces"] not in REPLACEABLE_TABS
    ):
        deferred_replaces = candidate.pop("replaces")
    try:
        cleaned = clean_against_schema(
            candidate, item_schema, root=root, path="tab", strip_additional=True
        )
    except SchemaValidationError as err:
        return None, _format_tab_error(raw, err)
    if cleaned["id"] in seen:
        return None, f"id {cleaned['id']} is used twice."
    if deferred_replaces is not None:
        cleaned["replaces"] = deferred_replaces
    return cleaned, None


def _format_tab_error(raw: Mapping[str, Any], err: SchemaValidationError) -> str:
    field = err.path.removeprefix("tab.")
    if field == "id":
        if err.keyword == "pattern":
            return "id must be kebab-case (lowercase letters, digits and single hyphens)."
        return "id must be a non-empty string."
    if field == "group":
        return f"group must be one of {', '.join(TAB_GROUPS)}."
    if field == "url":
        if err.keyword == "pattern":
            return "url must be an http or https URL."
        return "url must be a non-empty string."
    if field == "action":
        return "action must be the kebab-case id of one of the extension's actions."
    if field == "embed":
        return "embed must be true or false."
    if field == "replaces" and "action" in raw:
        return "only a tab that replaces playground can name an action."
    if err.keyword == "oneOf":
        if "action" in raw:
            if "url" in raw:
                return "set url or action, not both."
            if raw.get("replaces") not in REPLACEABLE_TABS:
                return "only a tab that replaces playground can name an action."
            if raw.get("embed") or raw.get("start") is not None:
                return "a tab that names an action has no embed or start."
        return "url must be a non-empty string."
    return f"{field} must be a non-empty string."


def _resolve(
    entries: Sequence[TabEntry], serving: str | None, notes: list[str]
) -> tuple[list[TabEntry], list[str]]:
    """Entries in hook order, with each valid `replaces` kept and the rest dropped."""
    claims: dict[str, list[TabEntry]] = {}
    kept: list[TabEntry] = []
    for entry in entries:
        target = entry.replaces
        if target is None:
            kept.append(entry)
        elif target not in REPLACEABLE_TABS:
            notes.append(
                f"Tab {entry.title} of extension {entry.extension} cannot replace "
                f"{target}: only {', '.join(REPLACEABLE_TABS)} can be replaced. "
                "It is added next to it."
            )
            kept.append(replace(entry, replaces=None))
        elif entry.extension != serving:
            served_by = serving or "ACC's own ADK views"
            where = (
                "It is left out: it names an action, not a page."
                if entry.action
                else "It is added next to it."
            )
            notes.append(
                f"Tab {entry.title} of extension {entry.extension} cannot replace "
                f"{target}: this agent is served by {served_by}. {where}"
            )
            if not entry.action:
                kept.append(replace(entry, replaces=None))
        else:
            claims.setdefault(target, []).append(entry)
            kept.append(entry)

    replaced: list[str] = []
    for target, claimed in claims.items():
        best = min(_SCOPE_RANK.get(e.scope, 2) for e in claimed)
        winners = [e for e in claimed if _SCOPE_RANK.get(e.scope, 2) == best]
        losers = [e for e in claimed if e not in winners]
        if len(winners) > 1:
            notes.append(
                f"Tabs {winners[0].title} and {winners[1].title} both replace {target} "
                f"at {winners[0].scope} scope, so ACC keeps its own {target}."
            )
            losers += winners
        else:
            replaced.append(target)
        # A losing action tab has no page to show instead.
        kept = [
            replace(e, replaces=None) if e in losers else e
            for e in kept
            if not (e in losers and e.action)
        ]
    return kept, sorted(replaced)
