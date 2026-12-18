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

"""An agent's extension panels, as `agent-panels/v1`.

A panel is an extension's own read page that ACC has no view for (a budget, an
activity log). The extension sends data through `hub.<name>.panels`
(`panels-hook.schema.json`) and ACC draws it with its own components: the body
is a list of blocks from a fixed set (`kv`, `table`, `timeline`, `meter`,
`notice`, `scorecards`, `connections`), plain text only, with https links only in a `link` field and a
table row's link only to one of ACC's own pages of an agent or to a panel (and an
optional item of it) of the extension that printed the table. Anything
ACC already shows (traces, eval runs) has its own contract, so a panel with one
of ACC's page ids is dropped.

Only the extension that owns the row's extension target (`owners.py`) and any
user-scope extension that declares both `hub.<name>.bindings` and
`hub.<name>.panels` and binds the agent are asked, in user scope, as for rows
and traces. Binding extensions contribute `agent`-placement panels on core and
extension rows alike without creating duplicate agent rows. A bad panel or
block is a note, never an error, and a list past its cap is cut with a note.
"""

from __future__ import annotations

import contextvars
import datetime
import functools
import json
import math
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from google.agents.cli._text import MAX_MATERIAL_SYMBOL, is_material_symbol
from google.agents.cli.extension._hook_dispatch import HookRunner
from google.agents.cli.extension._hub_hooks import has_hub_hook
from google.agents.cli.extension._spec import ExtensionSpec
from google.agents.cli.hub.bindings import (
    bindings_hook_args,
    parse_extension_bindings,
)
from google.agents.cli.hub.brand import resolve_content_icon
from google.agents.cli.hub.owners import extension_owners, user_hook_extension
from google.agents.cli.hub.record_check import is_extension_target
from google.agents.cli.hub.runner import ParamError, id_param
from google.agents.cli.hub.unread import unread_entry

BindingsReader = Callable[[ExtensionSpec], Mapping[str, Any] | None]

AGENT_PANELS_SCHEMA = "agent-panels/v1"
# Where ACC puts a page (03-hooks.md 3.1.2): in the extension's entry of a mode, or on an
# agent. The manifest places the entries (`acc.entries`); an agent page names its group,
# which core checks for shape only, and ACC falls back to its Extensions group for one
# it doesn't know.
PLACEMENT_MODES = ("builder", "manager", "agent")
# ACC's own page ids (03-hooks.md 3.4): those pages read their own contracts.
ACC_PAGE_IDS = (
    "overview",
    "playground",
    "eval-runs",
    "datasets",
    "deployments",
    "sessions",
    "traces",
    "logs",
    "monitoring",
)
TONES = ("neutral", "positive", "warning", "error")
SCORECARD_SEGMENT_TONES = ("positive", "accent", "neutral", "warning", "error")
CONNECTION_STATES = ("connected", "available", "warning", "error")
MAX_PANELS = 12
MAX_BLOCKS = 20
MAX_KV_ITEMS = 24
MAX_SCORECARD_ITEMS = 4
MAX_SCORECARD_SEGMENTS = 4
MAX_SPARKLINE_POINTS = 48
MAX_CONNECTION_SOURCES = 12
MAX_CONNECTION_TARGETS = 12
MAX_CONNECTION_EDGES = 72
MAX_TABLE_COLUMNS = 8
MAX_TABLE_ROWS = 50
MAX_TABLE_CHILD_ROWS = 50
MAX_TIMELINE_ITEMS = 100
MAX_HOOK_NOTES = 5
MAX_SHORT = 80
# The title of one item's page (one insight's label) may be a sentence;
# a panel's own title stays MAX_SHORT.
MAX_ITEM_TITLE = 200
MAX_LONG = 500
MAX_PANEL_ID = 40
MAX_UNIT = 12
MAX_TIME = 40
MAX_URL = 2048
MAX_ROW_KEY = 256
# A body past this is dropped: the route keeps reads of this size in its cache.
MAX_BODY_BYTES = 128 * 1024
PANEL_ID = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
# An action id (`actions.py`) and one of its param names, for a table's row action.
_ACTION_ID = PANEL_ID
_PARAM_NAME = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_URL_UNSAFE = re.compile(r"[\s\x00-\x1f\x7f]")


@dataclass(frozen=True)
class Placement:
    """Where a page belongs: its mode, and for an agent page the group and core entry it follows.

    A builder or manager page has the mode only: the extension's manifest
    (`acc.entries`) places its entry.
    """

    mode: str
    group: str | None = None
    after: str | None = None

    def wire(self) -> dict[str, str]:
        return {
            "mode": self.mode,
            **({"group": self.group} if self.group else {}),
            **({"after": self.after} if self.after else {}),
        }


@dataclass(frozen=True)
class PanelEntry:
    extension: str
    id: str
    title: str
    placement: Placement
    # The hook asks ACC's agent Overview to read this panel's body.
    overview: bool = False
    # Material Symbols name for the panel's navigation row; None draws the extension's icon.
    icon: str | None = None

    def wire(self) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "extension": self.extension,
            "id": self.id,
            "title": self.title,
            "placement": self.placement.wire(),
        }
        if self.overview:
            entry["overview"] = True
        if self.icon:
            entry["icon"] = self.icon
        return entry


@dataclass(frozen=True)
class AgentPanels:
    """An agent's panels, or one panel's body, after core's checks."""

    agent: str
    extension: str | None
    panels: tuple[PanelEntry, ...] = ()
    panel: dict[str, Any] | None = None
    notes: tuple[str, ...] = ()
    # The owner's hook failed: no panels or body means "couldn't read", not "none".
    unread: tuple[dict[str, Any], ...] = ()

    def document(self) -> dict[str, Any]:
        """As `agent-panels/v1`."""
        return {
            "schema": AGENT_PANELS_SCHEMA,
            "agent": self.agent,
            "extension": self.extension,
            "panels": [p.wire() for p in self.panels],
            "panel": self.panel,
            "notes": list(self.notes),
            **({"unread": list(self.unread)} if self.unread else {}),
        }


def binding_panel_extensions(
    specs: Iterable[ExtensionSpec], *, exclude: str | None = None
) -> list[ExtensionSpec]:
    """User-scope extensions declaring both `bindings` and `panels` hooks."""
    found: dict[str, ExtensionSpec] = {}
    for spec in specs:
        if spec.scope != "user" or spec.name == exclude:
            continue
        if has_hub_hook(spec, ("bindings",)) and has_hub_hook(spec, ("panels",)):
            found.setdefault(spec.name, spec)
    return list(found.values())


def try_fast_path(
    agent: str,
    specs: Sequence[ExtensionSpec],
    target: str | None,
    panel_id: str | None,
    item: str | None = None,
) -> dict[str, Any] | None:
    """`agent-panels/v1` answered without running a hook, else None."""
    owner, decorators = _askable(specs, target)
    early = _early_panels(agent, owner, decorators, panel_id, item or None)
    if early is not None:
        return early.document()
    if panel_id is None and owner is not None and owner.static_panels and not decorators:
        return AgentPanels(agent, owner.name, _static_panel_entries(owner)).document()
    return None


def list_agent_panels(
    agent: str,
    specs: Sequence[ExtensionSpec],
    run_hook: HookRunner,
    *,
    target: str | None,
    fleet: str | None,
    read_bindings: BindingsReader | None = None,
) -> AgentPanels:
    """The panels the target owner and binding extensions list for `agent`."""
    owner, decorators = _askable(specs, target)
    if (early := _early_panels(agent, owner, decorators)) is not None:
        return early
    notes: list[str] = []
    unread: list[dict[str, Any]] = []
    panels: list[PanelEntry] = []
    seen_ids: dict[str, str] = {}

    owner_needs_hook = owner is not None and not owner.static_panels
    if owner is not None and owner.static_panels:
        for entry in _static_panel_entries(owner):
            seen_ids[entry.id] = owner.name
            panels.append(entry)

    tasks = (1 if owner_needs_hook else 0) + len(decorators)
    if tasks <= 1:
        if owner_needs_hook and owner is not None:
            printed = run_hook(_hook_args(owner.name, agent, fleet))
            unread.extend(_unread(owner, fleet, printed))
            for entry in _parse_list(owner.name, printed, notes):
                seen_ids[entry.id] = owner.name
                panels.append(entry)
        else:
            for spec in decorators:
                dec_panels, dec_notes, dec_unread = _decorated_panels(
                    spec, agent, run_hook, seen_ids, read_bindings=read_bindings
                )
                notes.extend(dec_notes)
                unread.extend(dec_unread)
                for entry in dec_panels:
                    seen_ids[entry.id] = spec.name
                    panels.append(entry)
    else:
        with ThreadPoolExecutor(max_workers=min(4, tasks)) as pool:
            owner_future = (
                pool.submit(
                    contextvars.copy_context().run,
                    run_hook,
                    _hook_args(owner.name, agent, fleet),
                )
                if owner_needs_hook and owner is not None
                else None
            )
            dec_futures = [
                pool.submit(
                    contextvars.copy_context().run,
                    functools.partial(
                        _decorated_panels,
                        spec,
                        agent,
                        run_hook,
                        dict(seen_ids),
                        read_bindings=read_bindings,
                    ),
                )
                for spec in decorators
            ]
        if owner_needs_hook and owner is not None and owner_future is not None:
            printed = owner_future.result()
            unread.extend(_unread(owner, fleet, printed))
            for entry in _parse_list(owner.name, printed, notes):
                seen_ids[entry.id] = owner.name
                panels.append(entry)
        for spec, dec_future in zip(decorators, dec_futures, strict=True):
            dec_panels, dec_notes, dec_unread = cast(
                tuple[list[PanelEntry], list[str], list[dict[str, Any]]],
                dec_future.result(),
            )
            notes.extend(dec_notes)
            unread.extend(dec_unread)
            noted_conflicts: set[str] = set()
            for entry in dec_panels:
                existing = seen_ids.get(entry.id)
                if existing is not None:
                    if entry.id not in noted_conflicts:
                        noted_conflicts.add(entry.id)
                        notes.append(
                            f"Skipped panel {entry.id} of extension {spec.name}: "
                            f"extension {existing} already offers it."
                        )
                    continue
                seen_ids[entry.id] = spec.name
                panels.append(entry)

    return AgentPanels(
        agent,
        owner.name if owner is not None else None,
        tuple(panels),
        None,
        tuple(notes),
        tuple(unread),
    )


def read_agent_panel(
    agent: str,
    panel_id: str,
    specs: Sequence[ExtensionSpec],
    run_hook: HookRunner,
    *,
    target: str | None,
    fleet: str | None,
    item: str | None = None,
    read_bindings: BindingsReader | None = None,
) -> AgentPanels:
    """One panel's body from the target owner or a binding extension, or None with a note.

    `item` asks for the page of one item of the panel (one insight); the hook
    prints a body whose blocks and title describe that item, or `{}`.
    """
    item = item or None  # an empty key names no item
    owner, decorators = _askable(specs, target)
    if (early := _early_panels(agent, owner, decorators, panel_id, item)) is not None:
        return early
    owner_name = owner.name if owner is not None else None
    owner, decorators = _narrow_panel_askable(owner, decorators, panel_id, item)
    notes: list[str] = []
    unread: list[dict[str, Any]] = []
    owner_missing = False

    if owner is not None:
        printed = run_hook(_hook_args(owner.name, agent, fleet, panel_id, item))
        if printed is None or printed == {}:
            owner_missing = True
        else:
            body = _parse_body(
                owner.name,
                agent,
                panel_id,
                printed,
                notes,
                ext_root=owner.root,
                item=item,
            )
            if body is not None or not decorators:
                return AgentPanels(
                    agent,
                    owner.name,
                    (),
                    body,
                    tuple(notes),
                    _unread(owner, fleet, printed),
                )
            if isinstance(printed, str):
                unread.append(unread_entry(owner, fleet, printed))

    bound_any = False
    missing_decorators: list[str] = []
    for spec in decorators:
        fleets, b_notes, b_unread = _bound_fleets(
            spec, agent, run_hook, read_bindings=read_bindings
        )
        notes.extend(b_notes)
        unread.extend(b_unread)
        if not fleets:
            continue
        bound_any = True
        saw_missing = False
        for b_fleet in fleets:
            p_printed = run_hook(_hook_args(spec.name, agent, b_fleet, panel_id, item))
            if p_printed is None or p_printed == {}:
                saw_missing = True
                continue
            if isinstance(p_printed, str):
                notes.append(
                    f"Skipped panel {panel_id} of extension {spec.name}: {p_printed}"
                )
                unread.append(unread_entry(spec, b_fleet, p_printed))
                continue
            body = _parse_body(
                spec.name,
                agent,
                panel_id,
                p_printed,
                notes,
                ext_root=spec.root,
                item=item,
            )
            if body is not None:
                return AgentPanels(
                    agent, owner_name, (), body, tuple(notes), tuple(unread)
                )
        if saw_missing:
            missing_decorators.append(spec.name)

    what = f"panel {panel_id}" if item is None else f"item {item} of panel {panel_id}"
    if owner_missing and (not bound_any or missing_decorators or not unread):
        notes.insert(0, f"Extension {owner_name} has no {what} for {agent}.")
    for ext_name in missing_decorators:
        notes.append(f"Extension {ext_name} has no {what} for {agent}.")
    return AgentPanels(agent, owner_name, (), None, tuple(notes), tuple(unread))


EXTENSION_PANELS_SCHEMA = "extension-panels/v1"


@dataclass(frozen=True)
class ExtensionPanels:
    """An extension's own pages (no agent or fleet behind them), or one page's body."""

    extension: str
    panels: tuple[PanelEntry, ...] = ()
    panel: dict[str, Any] | None = None
    notes: tuple[str, ...] = ()
    unread: tuple[dict[str, Any], ...] = ()

    def document(self) -> dict[str, Any]:
        """As `extension-panels/v1`."""
        return {
            "schema": EXTENSION_PANELS_SCHEMA,
            "extension": self.extension,
            "panels": [p.wire() for p in self.panels],
            "panel": self.panel,
            "notes": list(self.notes),
            **({"unread": list(self.unread)} if self.unread else {}),
        }


def list_extension_panels(
    extension: str, specs: Sequence[ExtensionSpec], run_hook: HookRunner
) -> ExtensionPanels:
    """The pages a user-scope extension lists for itself (`--scope extension`), for its page in ACC.

    Only `builder` and `manager` pages count: an `agent` page needs an agent. An
    extension without a panels hook, or one that lists none, has no pages.
    """
    user_spec = _user_extension(specs, extension)
    if user_spec is not None and user_spec.static_panels:
        return ExtensionPanels(
            extension,
            _static_panel_entries(user_spec, include_modes=_EXTENSION_PAGE_MODES),
        )
    spec = _user_panels_spec(specs, extension)
    if spec is None:
        return ExtensionPanels(extension)
    printed = run_hook(_extension_hook_args(extension))
    notes: list[str] = []
    entries = [
        e for e in _parse_list(extension, printed, notes) if e.placement.mode != "agent"
    ]
    return ExtensionPanels(
        extension, tuple(entries), None, tuple(notes), _unread(spec, None, printed)
    )


def read_extension_panel(
    extension: str,
    panel_id: str,
    specs: Sequence[ExtensionSpec],
    run_hook: HookRunner,
) -> ExtensionPanels:
    """One of an extension's own pages, checked as an agent panel's body is."""
    spec = _user_panels_spec(specs, extension)
    if spec is None:
        return ExtensionPanels(
            extension, notes=(f"Extension {extension} has no pages of its own.",)
        )
    printed = run_hook(_extension_hook_args(extension, panel_id))
    notes: list[str] = []
    body = _parse_body(extension, extension, panel_id, printed, notes, ext_root=spec.root)
    return ExtensionPanels(
        extension, (), body, tuple(notes), _unread(spec, None, printed)
    )


def try_extension_fast_path(
    extension: str,
    specs: Sequence[ExtensionSpec],
    panel_id: str | None = None,
) -> dict[str, Any] | None:
    """`extension-panels/v1` answered without running a hook when static metadata or no panels hook applies."""
    if panel_id is None:
        user_spec = _user_extension(specs, extension)
        if user_spec is not None and user_spec.static_panels:
            return ExtensionPanels(
                extension,
                _static_panel_entries(user_spec, include_modes=_EXTENSION_PAGE_MODES),
            ).document()
    if _user_panels_spec(specs, extension) is not None:
        return None
    if panel_id is not None:
        return ExtensionPanels(
            extension, notes=(f"Extension {extension} has no pages of its own.",)
        ).document()
    return ExtensionPanels(extension).document()


_EXTENSION_PAGE_MODES = frozenset({"builder", "manager"})


def _user_extension(
    specs: Sequence[ExtensionSpec], extension: str
) -> ExtensionSpec | None:
    return next((s for s in specs if s.scope == "user" and s.name == extension), None)


def _static_panel_entries(
    spec: ExtensionSpec,
    *,
    include_modes: frozenset[str] | None = None,
) -> tuple[PanelEntry, ...]:
    entries: list[PanelEntry] = []
    for panel in spec.static_panels:
        if include_modes is not None and panel.mode not in include_modes:
            continue
        placement = (
            Placement("agent", panel.group, panel.after)
            if panel.mode == "agent"
            else Placement(panel.mode)
        )
        entries.append(
            PanelEntry(
                extension=spec.name,
                id=panel.id,
                title=panel.title,
                placement=placement,
                overview=panel.overview,
                icon=panel.icon,
            )
        )
    return tuple(entries)


def _user_panels_spec(
    specs: Sequence[ExtensionSpec], extension: str
) -> ExtensionSpec | None:
    return user_hook_extension(extension, specs, ("panels",))


def _extension_hook_args(extension: str, panel_id: str | None = None) -> list[str]:
    return [
        "hub",
        extension,
        "panels",
        "--scope",
        "extension",
        *(["--panel", panel_id] if panel_id else []),
        "--json",
    ]


def _askable(
    specs: Sequence[ExtensionSpec], target: str | None
) -> tuple[ExtensionSpec | None, list[ExtensionSpec]]:
    """The target's owner and the binding extensions: everyone a panels read may ask."""
    owner = _owner(specs, target)
    return owner, binding_panel_extensions(specs, exclude=owner.name if owner else None)


def _narrow_panel_askable(
    owner: ExtensionSpec | None,
    decorators: list[ExtensionSpec],
    panel_id: str,
    item: str | None,
) -> tuple[ExtensionSpec | None, list[ExtensionSpec]]:
    """When reading an item, target only the static `acc.panels` owner when known."""
    if item is None:
        return owner, decorators
    if owner is not None and owner.static_panels:
        if any(p.id == panel_id for p in owner.static_panels):
            return owner, []
        owner = None
    for spec in decorators:
        if any(p.id == panel_id and p.mode == "agent" for p in spec.static_panels):
            return owner, [spec]
    kept = [
        spec
        for spec in decorators
        if not any(p.mode == "agent" for p in spec.static_panels)
    ]
    return owner, kept


def _early_panels(
    agent: str,
    owner: ExtensionSpec | None,
    decorators: Sequence[ExtensionSpec],
    panel_id: str | None = None,
    item: str | None = None,
) -> AgentPanels | None:
    """The answer that needs no hook: nobody to ask, or an id no panel or item may have."""
    if owner is None and not decorators:
        return AgentPanels(agent, None)
    if panel_id is not None and _id_problem(panel_id):
        return AgentPanels(
            agent,
            owner.name if owner is not None else None,
            notes=(f"Asked for panel {panel_id!r}: no panel may have that id.",),
        )
    if item is not None and _item_problem(item):
        return AgentPanels(
            agent,
            owner.name if owner is not None else None,
            notes=(f"Asked for item {item!r}: no item may have that key.",),
        )
    return None


def _bound_fleets(
    spec: ExtensionSpec,
    agent: str,
    run_hook: HookRunner,
    *,
    read_bindings: BindingsReader | None = None,
) -> tuple[list[str | None], tuple[str, ...], tuple[dict[str, Any], ...]]:
    """Distinct fleets for which `spec` binds `agent`, plus any notes and unread entries."""
    if read_bindings is not None:
        doc = read_bindings(spec)
        if (
            isinstance(doc, Mapping)
            and isinstance(doc.get("bindings"), list)
            and not doc.get("unread")
        ):
            fleets = list(
                dict.fromkeys(
                    b.get("fleet")
                    for b in doc["bindings"]
                    if isinstance(b, Mapping)
                    and b.get("agent") == agent
                    and (b.get("fleet") is None or isinstance(b.get("fleet"), str))
                )
            )
            notes = tuple(str(n) for n in (doc.get("notes") or ()))
            return fleets, notes, ()
    printed = run_hook(bindings_hook_args(spec.name, agent=agent))
    parsed = parse_extension_bindings(spec, printed, agent_filter=agent)
    fleets = list(dict.fromkeys(b.fleet for b in parsed.bindings))
    return fleets, parsed.notes, parsed.unread


def _decorated_panels(
    spec: ExtensionSpec,
    agent: str,
    run_hook: HookRunner,
    seen_ids: Mapping[str, str],
    *,
    read_bindings: BindingsReader | None = None,
) -> tuple[list[PanelEntry], list[str], list[dict[str, Any]]]:
    """`agent`-placement panels contributed by binding extension `spec`."""
    fleets, b_notes, b_unread = _bound_fleets(
        spec, agent, run_hook, read_bindings=read_bindings
    )
    notes = list(b_notes)
    unread = list(b_unread)
    if not fleets:
        return [], notes, unread
    kept: list[PanelEntry] = []
    local_ids = set(seen_ids)
    noted_conflicts: set[str] = set()

    def _keep(entry: PanelEntry) -> None:
        if entry.placement.mode != "agent":
            return
        existing = seen_ids.get(entry.id)
        if existing is not None:
            if entry.id not in noted_conflicts:
                noted_conflicts.add(entry.id)
                notes.append(
                    f"Skipped panel {entry.id} of extension {spec.name}: "
                    f"extension {existing} already offers it."
                )
            return
        if entry.id in local_ids:
            return
        local_ids.add(entry.id)
        kept.append(entry)

    static_entries = _static_panel_entries(spec, include_modes=frozenset({"agent"}))
    if static_entries:
        for entry in static_entries:
            _keep(entry)
        return kept, notes, unread

    for b_fleet in fleets:
        printed = run_hook(_hook_args(spec.name, agent, b_fleet))
        if isinstance(printed, str):
            unread.append(unread_entry(spec, b_fleet, printed))
        for entry in _parse_list(spec.name, printed, notes):
            _keep(entry)
    return kept, notes, unread


def _unread(
    owner: ExtensionSpec, fleet: str | None, printed: Any
) -> tuple[dict[str, Any], ...]:
    """The owner, when its hook printed no answer (a failure, timeout or refusal sentence)."""
    return (unread_entry(owner, fleet, printed),) if isinstance(printed, str) else ()


def _owner(specs: Sequence[ExtensionSpec], target: str | None) -> ExtensionSpec | None:
    """The extension that owns `target`, when it declares panels (static or hook)."""
    if not is_extension_target(target):
        return None
    owner = extension_owners(specs, []).get(str(target))
    if owner is None or (
        not has_hub_hook(owner, ("panels",)) and not owner.static_panels
    ):
        return None
    return owner


def _hook_args(
    extension: str,
    agent: str,
    fleet: str | None,
    panel_id: str | None = None,
    item: str | None = None,
) -> list[str]:
    return [
        "hub",
        extension,
        "panels",
        "--agent",
        agent,
        *(["--fleet", fleet] if fleet else []),
        *(["--panel", panel_id] if panel_id else []),
        *(["--item", item] if item else []),
        "--json",
    ]


def panel_id_param(value: str) -> str:
    """Validate a route `{panel_id}` path segment as kebab-case, else raise `ParamError`."""
    if len(value) > MAX_PANEL_ID or not PANEL_ID.fullmatch(value):
        raise ParamError(
            "panel_id must be kebab-case: lowercase letters, digits and single "
            f"hyphens, at most {MAX_PANEL_ID} characters."
        )
    return value


def _item_problem(item: str) -> str | None:
    """Why `item` is no item key (the rule of a row link's trace), else None."""
    try:
        id_param(item, "item")
    except ParamError as err:
        return str(err)
    return None


def _id_problem(panel_id: Any) -> str | None:
    if not isinstance(panel_id, str) or not panel_id:
        return "id must be a non-empty string."
    if len(panel_id) > MAX_PANEL_ID or not PANEL_ID.fullmatch(panel_id):
        return (
            f"id must be kebab-case (lowercase letters, digits and single hyphens), "
            f"at most {MAX_PANEL_ID} characters."
        )
    if panel_id in ACC_PAGE_IDS:
        return (
            f"id {panel_id} is ACC's own page; its data goes through that page's "
            "contract, not a panel."
        )
    return None


def _parse_list(extension: str, printed: Any, notes: list[str]) -> list[PanelEntry]:
    if isinstance(printed, str):
        notes.append(f"Skipped the panels of extension {extension}: {printed}")
        return []
    if not isinstance(printed, list):
        notes.append(
            f"Skipped the panels of extension {extension}: expected a list of panels."
        )
        return []
    entries: list[PanelEntry] = []
    seen: set[str] = set()
    ignored = False
    for index, raw in enumerate(printed):
        problem = _entry_problem(raw, seen)
        if problem:
            notes.append(f"Skipped panel {index} of extension {extension}: {problem}")
            continue
        entry = cast(dict[str, Any], raw)
        seen.add(entry["id"])
        icon: str | None = None
        if "icon" in entry:
            raw_icon = entry["icon"]
            if icon_problem := _panel_icon_problem(raw_icon):
                notes.append(
                    f"Ignored the icon of panel {index} of extension {extension}: {icon_problem}"
                )
            else:
                icon = raw_icon
        where = entry["placement"]
        if where["mode"] == "agent":
            placement = Placement("agent", where["group"], where.get("after"))
        else:
            ignored = ignored or "group" in where or "after" in where
            placement = Placement(where["mode"])
        entries.append(
            PanelEntry(
                extension,
                entry["id"],
                entry["title"],
                placement,
                entry.get("overview") is True,
                icon,
            )
        )
    if ignored:
        notes.append(
            f"Extension {extension} sends a group or after for a builder or manager "
            "page: ignored, the manifest's acc.entries places those entries."
        )
    if len(entries) > MAX_PANELS:
        notes.append(
            f"Extension {extension} lists more panels than ACC shows: the first "
            f"{MAX_PANELS} of {len(entries)}."
        )
    return entries[:MAX_PANELS]


def _entry_problem(raw: Any, seen: set[str]) -> str | None:
    if not isinstance(raw, dict):
        return "expected an object."
    problem = _id_problem(raw.get("id"))
    if problem:
        return problem
    if raw["id"] in seen:
        return f"id {raw['id']} is used twice."
    try:
        _text(raw.get("title"), "title", MAX_SHORT)
    except _Bad as bad:
        return str(bad)
    unknown = sorted(set(raw) - {"id", "title", "placement", "overview", "icon"})
    if unknown:
        return f"a panel has no field {', '.join(unknown)}."
    if not isinstance(raw.get("overview", False), bool):
        return "overview must be true or false."
    return _placement_problem(raw.get("placement"))


def _panel_icon_problem(icon: Any) -> str | None:
    if not is_material_symbol(icon):
        return (
            "icon must be a Material Symbols name in lowercase letters, digits "
            f"and single underscores, at most {MAX_MATERIAL_SYMBOL} characters."
        )
    return None


def _placement_problem(raw: Any) -> str | None:
    if not isinstance(raw, dict):
        return "placement must be an object with a mode, and a group for an agent page."
    unknown = sorted(set(raw) - {"mode", "group", "after"})
    if unknown:
        return f"placement has no field {', '.join(unknown)}."
    if raw.get("mode") not in PLACEMENT_MODES:
        return f"placement mode must be one of {', '.join(PLACEMENT_MODES)}."
    if raw["mode"] != "agent":
        # An older hook's group and after, of any value: ignored, not a reason to drop the page.
        return None
    for key in ("group", "after"):
        if key == "after" and key not in raw:
            continue
        value = raw.get(key)
        if (
            not isinstance(value, str)
            or len(value) > MAX_PANEL_ID
            or not PANEL_ID.fullmatch(value)
        ):
            return (
                f"placement {key} must be a kebab-case id of at most "
                f"{MAX_PANEL_ID} characters."
            )
    return None


_IconResolver = Callable[[Any, str], str | None]


def _default_icon(value: Any, context: str) -> str | None:
    return None


def _parse_body(
    extension: str,
    agent: str,
    panel_id: str,
    printed: Any,
    notes: list[str],
    *,
    ext_root: Path | None = None,
    item: str | None = None,
) -> dict[str, Any] | None:
    """One panel's printed body, checked, or None with a note on why it is skipped.

    Args:
        extension: The extension that printed the body.
        agent: The agent the read is for, named in the notes.
        panel_id: The panel the read asked for; the body's `id` must match.
        printed: What the hook printed.
        notes: Collects the notes about what was skipped or cut.
        ext_root: Extension directory root used to validate relative SVG icon paths.
        item: The item the read asked for; its body's title may be MAX_ITEM_TITLE long, else MAX_SHORT.
    """
    skipped = f"Skipped panel {panel_id} of extension {extension}:"
    if isinstance(printed, str):
        notes.append(f"{skipped} {printed}")
        return None
    if printed is None or printed == {}:
        notes.append(f"Extension {extension} has no panel {panel_id} for {agent}.")
        return None
    if not isinstance(printed, dict):
        notes.append(f"{skipped} expected one panel as an object.")
        return None
    if printed.get("id") != panel_id:
        notes.append(
            f"{skipped} it answered for panel {printed.get('id')}, not {panel_id}."
        )
        return None
    try:
        title = _text(
            printed.get("title"), "title", MAX_ITEM_TITLE if item else MAX_SHORT
        )
        updated = printed.get("updated")
        if updated is not None:
            _time(updated, "updated")
        raw_blocks = printed.get("blocks")
        if not isinstance(raw_blocks, list):
            raise _Bad("blocks must be a list.")
        if len(raw_blocks) > MAX_BLOCKS:
            raise _Bad(f"a panel has at most {MAX_BLOCKS} blocks, not {len(raw_blocks)}.")
    except _Bad as bad:
        notes.append(f"{skipped} {bad}")
        return None
    blocks: list[dict[str, Any]] = []
    panel_ctx = f"Panel {panel_id} of extension {extension}"

    def _resolve_icon(value: Any, context: str) -> str | None:
        return _icon(value, extension, ext_root, notes, context)

    for index, raw in enumerate(raw_blocks):
        try:
            block, cut = _block(raw, _resolve_icon, panel_ctx)
        except _Bad as bad:
            notes.append(
                f"Skipped block {index} of panel {panel_id} of extension {extension}: {bad}"
            )
            continue
        if cut:
            notes.append(
                f"Panel {panel_id} of extension {extension}: block {index} shows {cut}."
            )
        blocks.append(block)
    hook_notes = printed.get("notes")
    if isinstance(hook_notes, list) and all(isinstance(n, str) and n for n in hook_notes):
        notes.extend(f"{extension}: {n[:MAX_LONG]}" for n in hook_notes[:MAX_HOOK_NOTES])
    elif hook_notes is not None:
        notes.append(
            f"Ignored the notes of panel {panel_id} of extension {extension}: "
            "notes must be a list of non-empty strings."
        )
    body: dict[str, Any] = {"extension": extension, "id": panel_id, "title": title}
    if updated is not None:
        body["updated"] = updated
    if "reorderable" in printed:
        if isinstance(printed["reorderable"], bool):
            if printed["reorderable"]:
                body["reorderable"] = True
        else:
            notes.append(
                f"Ignored reorderable of panel {panel_id} of extension {extension}: "
                "reorderable must be true or false."
            )
    if "ranges" in printed and printed["ranges"] is not None:
        try:
            ranges = _panel_ranges(printed["ranges"])
            body["ranges"] = ranges
            if "default_range" in printed and printed["default_range"] is not None:
                default_range = _panel_id_value(printed["default_range"], "default_range")
                if any(r["id"] == default_range for r in ranges):
                    body["default_range"] = default_range
                else:
                    raise _Bad("default_range must match one of ranges[*].id.")
        except _Bad as bad:
            notes.append(
                f"Ignored ranges of panel {panel_id} of extension {extension}: {bad}"
            )
        if "range_style" in printed and printed["range_style"] is not None:
            range_style = printed["range_style"]
            if range_style in PANEL_RANGE_STYLES:
                body["range_style"] = range_style
            else:
                notes.append(
                    f"Ignored range_style of panel {panel_id} of extension {extension}: "
                    f"range_style must be one of {', '.join(PANEL_RANGE_STYLES)}."
                )
        if "range_placement" in printed and printed["range_placement"] is not None:
            range_placement = printed["range_placement"]
            if range_placement in PANEL_RANGE_PLACEMENTS:
                body["range_placement"] = range_placement
            else:
                notes.append(
                    f"Ignored range_placement of panel {panel_id} of extension {extension}: "
                    f"range_placement must be one of {', '.join(PANEL_RANGE_PLACEMENTS)}."
                )
    body["blocks"] = blocks
    if "identity" in printed:
        try:
            body["identity"] = _identity_data(printed["identity"])
        except _Bad as bad:
            notes.append(
                f"Ignored identity of panel {panel_id} of extension {extension}: {bad}"
            )
    if "new_agent" in printed:
        try:
            body["new_agent"] = _new_agent_data(printed["new_agent"])
        except _Bad as bad:
            notes.append(
                f"Ignored new_agent of panel {panel_id} of extension {extension}: {bad}"
            )
    size = len(json.dumps(body, ensure_ascii=False).encode("utf-8"))
    if size > MAX_BODY_BYTES:
        notes.append(f"{skipped} its body is larger than {MAX_BODY_BYTES} bytes.")
        return None
    return body


class _Bad(ValueError):
    """Why a value breaks panels-hook.schema.json; the message is the note."""


def _block(
    raw: Any,
    resolve_icon: _IconResolver | None = None,
    panel_ctx: str = "Panel",
) -> tuple[dict[str, Any], str]:
    """The block as core passes it on, and what was cut from it ("" for nothing)."""
    if not isinstance(raw, dict):
        raise _Bad("expected an object.")
    kind = raw.get("type")
    check = _BLOCKS.get(kind) if isinstance(kind, str) else None
    if check is None:
        raise _Bad(f"type must be one of {', '.join(_BLOCKS)}.")
    allowed, build = check
    unknown = sorted(set(raw) - {"type", "title", *allowed})
    if unknown:
        raise _Bad(f"a {kind} block has no field {', '.join(unknown)}.")
    block: dict[str, Any] = {"type": kind}
    if "title" in raw:
        block["title"] = _text(raw["title"], "title", MAX_SHORT)
    resolver = resolve_icon or _default_icon
    if kind == "table":
        fields, cut = _table(raw, resolver, panel_ctx)
    elif kind == "timeline":
        fields, cut = _timeline(raw, resolver, panel_ctx)
    elif kind == "connections":
        fields, cut = _connections(raw, resolver, panel_ctx)
    else:
        fields, cut = build(raw)
    return {**block, **fields}, cut


def _kv(raw: Mapping[str, Any]) -> tuple[dict[str, Any], str]:
    items = _list(raw.get("items"), "items", minimum=1)
    clean = []
    for item in items[:MAX_KV_ITEMS]:
        _only(item, {"label", "value", "link", "action"}, "each item")
        entry: dict[str, Any] = {
            "label": _text(item.get("label"), "label", MAX_SHORT),
            "value": _cell(item.get("value"), "value"),
        }
        if "link" in item:
            entry["link"] = _link(item["link"])
        if "action" in item:
            entry["action"] = _action_ref(item["action"])
        clean.append(entry)
    return {"items": clean}, _cut(len(items), MAX_KV_ITEMS, "items")


def _table_child_row(
    raw: Any,
    col_count: int,
    field: str,
    resolve_icon: _IconResolver,
    panel_ctx: str,
) -> dict[str, Any]:
    _only(raw, {"cells", "tone", "icon", "depth"}, field)
    raw_cells = raw.get("cells")
    if not isinstance(raw_cells, list) or len(raw_cells) != col_count:
        raise _Bad(f"{field}.cells must be a list of {col_count} cells, one per column.")
    child: dict[str, Any] = {
        "cells": [_cell(cell, f"{field}.cells") for cell in raw_cells]
    }
    if "tone" in raw:
        child["tone"] = _tone(raw["tone"])
    if "icon" in raw and raw["icon"] is not None:
        resolved_icon = resolve_icon(raw["icon"], f"{panel_ctx} {field}")
        if resolved_icon is not None:
            child["icon"] = resolved_icon
    if "depth" in raw:
        depth = raw["depth"]
        if (
            isinstance(depth, bool)
            or not isinstance(depth, int)
            or depth < 1
            or depth > 4
        ):
            raise _Bad(f"{field}.depth must be an integer between 1 and 4.")
        child["depth"] = depth
    return child


def _table_rows(
    raw: Mapping[str, Any],
    col_count: int,
    *,
    prefix: str = "",
    resolve_icon: _IconResolver = _default_icon,
    panel_ctx: str = "Panel",
) -> tuple[dict[str, Any], str]:
    rows = _list(raw.get("rows"), f"{prefix}rows")
    clean = []
    for index, row in enumerate(rows[:MAX_TABLE_ROWS]):
        if not isinstance(row, list) or len(row) != col_count:
            raise _Bad(
                f"{prefix}row {index} must be a list of {col_count} cells, one per column."
            )
        clean.append([_cell(cell, f"{prefix}row {index}") for cell in row])
    out: dict[str, Any] = {"rows": clean}
    if "row_keys" in raw:
        keys = _per_row(raw["row_keys"], f"{prefix}row_keys", len(rows))
        out["row_keys"] = [_text(k, "each row key", MAX_ROW_KEY) for k in keys]
    if "row_links" in raw:
        links = _per_row(raw["row_links"], f"{prefix}row_links", len(rows))
        out["row_links"] = [None if v is None else _row_link(v) for v in links]
    if "row_icons" in raw:
        icons = _per_row(raw["row_icons"], f"{prefix}row_icons", len(rows))
        out["row_icons"] = [
            None
            if v is None
            else resolve_icon(v, f"{panel_ctx} {prefix}row_icons[{idx}]")
            for idx, v in enumerate(icons)
        ]
    if "row_tones" in raw:
        tones = _per_row(raw["row_tones"], f"{prefix}row_tones", len(rows))
        out["row_tones"] = [None if v is None else _tone(v) for v in tones]
    if "row_badges" in raw:
        badges = _per_row(raw["row_badges"], f"{prefix}row_badges", len(rows))
        out["row_badges"] = [
            None if v is None else _text(v, "each row badge", MAX_SHORT) for v in badges
        ]
    if "row_children" in raw:
        children_col = _per_row(raw["row_children"], f"{prefix}row_children", len(rows))
        clean_children: list[list[dict[str, Any]] | None] = []
        for idx, entry in enumerate(children_col):
            if entry is None:
                clean_children.append(None)
                continue
            child_list = _list(entry, f"{prefix}row_children[{idx}]")
            clean_children.append(
                [
                    _table_child_row(
                        c,
                        col_count,
                        f"{prefix}row_children[{idx}][{c_idx}]",
                        resolve_icon,
                        panel_ctx,
                    )
                    for c_idx, c in enumerate(child_list[:MAX_TABLE_CHILD_ROWS])
                ]
            )
        out["row_children"] = clean_children
    return out, _cut(len(rows), MAX_TABLE_ROWS, f"{prefix}rows")


def _table(
    raw: Mapping[str, Any],
    resolve_icon: _IconResolver = _default_icon,
    panel_ctx: str = "Panel",
) -> tuple[dict[str, Any], str]:
    action = _row_action(raw["action"]) if "action" in raw else None
    columns = _list(raw.get("columns"), "columns", minimum=1)
    if len(columns) > MAX_TABLE_COLUMNS:
        raise _Bad(f"columns holds at most {MAX_TABLE_COLUMNS}, not {len(columns)}.")
    names = [_text(c, "each column", MAX_SHORT) for c in columns]
    row_fields, cut = _table_rows(
        raw, len(names), resolve_icon=resolve_icon, panel_ctx=panel_ctx
    )
    table: dict[str, Any] = {"columns": names, **row_fields}
    if action:
        table["action"] = action
    if "sortable" in raw:
        sortable = raw["sortable"]
        if not isinstance(sortable, bool):
            raise _Bad("sortable must be true or false.")
        if sortable:
            table["sortable"] = True
    if "page_size" in raw:
        page_size = raw["page_size"]
        if (
            not isinstance(page_size, int)
            or isinstance(page_size, bool)
            or page_size < 1
            or page_size > MAX_TABLE_ROWS
        ):
            raise _Bad(f"page_size must be an integer between 1 and {MAX_TABLE_ROWS}.")
        table["page_size"] = page_size
    if "default_view" in raw:
        table["default_view"] = _text(raw["default_view"], "default_view", MAX_SHORT)
    if "views" in raw:
        raw_views = _list(raw["views"], "views", minimum=1)
        if len(raw_views) > 8:
            raise _Bad(f"views holds at most 8 entries, not {len(raw_views)}.")
        clean_views: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for v_idx, raw_view in enumerate(raw_views):
            _only(
                raw_view,
                {
                    "id",
                    "label",
                    "rows",
                    "row_keys",
                    "row_links",
                    "row_icons",
                    "row_tones",
                },
                f"view {v_idx}",
            )
            vid = _text(raw_view.get("id"), f"view {v_idx} id", MAX_SHORT)
            if vid in seen_ids:
                raise _Bad(f"duplicate table view id {vid!r}.")
            seen_ids.add(vid)
            vlabel = _text(raw_view.get("label"), f"view {v_idx} label", MAX_SHORT)
            v_rows, _ = _table_rows(
                raw_view,
                len(names),
                prefix=f"view {vid} ",
                resolve_icon=resolve_icon,
                panel_ctx=panel_ctx,
            )
            clean_views.append({"id": vid, "label": vlabel, **v_rows})
        table["views"] = clean_views
    return table, cut


def _per_row(value: Any, field: str, count: int) -> list[Any]:
    """A list with one entry per row, cut to the rows core keeps."""
    if not isinstance(value, list) or len(value) != count:
        raise _Bad(f"{field} must be a list with one entry per row.")
    return value[:MAX_TABLE_ROWS]


def _row_link(value: Any) -> dict[str, str]:
    """A row's link: one of ACC's own pages of an agent, or a panel of the printing extension.

    Never a URL, so it can't leave ACC. `item` names one item of the panel.
    """
    keys = ("agent", "page", "trace", "panel", "item")
    _only(value, set(keys), "each row link")
    link = {k: value[k] for k in keys if k in value}
    if not all(isinstance(v, str) for v in link.values()):
        raise _Bad("a row link's agent, page, trace, panel and item must be strings.")
    try:
        id_param(link.get("agent", ""), "row link agent")
        if "trace" in link:
            id_param(link["trace"], "row link trace")
        if "item" in link:
            id_param(link["item"], "row link item")
    except ParamError as err:
        raise _Bad(str(err)) from err
    if "panel" in link:
        if "page" in link or "trace" in link:
            raise _Bad('a row link with "panel" has no "page" or "trace".')
        if problem := _id_problem(link["panel"]):
            raise _Bad(f"row link panel: {problem}")
        return link
    if "item" in link:
        raise _Bad('a row link names an item only with "panel".')
    if link.get("page", "overview") not in ACC_PAGE_IDS:
        raise _Bad(f"row link page must be one of {', '.join(ACC_PAGE_IDS)}.")
    if "trace" in link and link.get("page") != "traces":
        raise _Bad('a row link names a trace only with "page": "traces".')
    return link


def _row_action(value: Any) -> dict[str, str]:
    """A table's row action: one of the row's actions, run with `param` set to the row's key or first cell."""
    if not isinstance(value, dict):
        raise _Bad("action must be an object with an action id and a param name.")
    _only(value, {"id", "param"}, "action")
    if not isinstance(value.get("id"), str) or not _ACTION_ID.fullmatch(value["id"]):
        raise _Bad("action id must be kebab-case, as the row's action's id.")
    if not isinstance(value.get("param"), str) or not _PARAM_NAME.fullmatch(
        value["param"]
    ):
        raise _Bad("action param must be one of the action's param names.")
    return {"id": value["id"], "param": value["param"]}


MAX_NOTICE_ITEMS = 10
MAX_ACTION_PARAMS = 8
ACTION_VARIANTS = ("primary", "secondary")


def _action_ref(value: Any) -> dict[str, Any]:
    """An action offered as a button on a notice or kv item."""
    if not isinstance(value, dict):
        raise _Bad("action must be an object with an action id.")
    _only(value, {"id", "label", "params", "variant"}, "action")
    if not isinstance(value.get("id"), str) or not _ACTION_ID.fullmatch(value["id"]):
        raise _Bad("action id must be kebab-case, as the action's id.")
    out: dict[str, Any] = {"id": value["id"]}
    if "label" in value and value["label"] is not None:
        out["label"] = _text(value["label"], "action label", MAX_SHORT)
    if "variant" in value and value["variant"] is not None:
        variant = value["variant"]
        if variant not in ACTION_VARIANTS:
            raise _Bad(f"action variant must be one of {', '.join(ACTION_VARIANTS)}.")
        out["variant"] = variant
    if "params" in value and value["params"] is not None:
        raw_params = value["params"]
        if not isinstance(raw_params, dict):
            raise _Bad("action params must be an object of string values.")
        if len(raw_params) > MAX_ACTION_PARAMS:
            raise _Bad(f"action params holds at most {MAX_ACTION_PARAMS} entries.")
        clean_params: dict[str, str] = {}
        for k, v in raw_params.items():
            if not isinstance(k, str) or not _PARAM_NAME.fullmatch(k):
                raise _Bad(f"action param name {k!r} is not valid.")
            if not isinstance(v, str) or len(v) > MAX_LONG:
                raise _Bad(
                    f"action param {k!r} must be a string of at most {MAX_LONG} characters."
                )
            clean_params[k] = v
        if clean_params:
            out["params"] = clean_params
    return out


def _timeline(
    raw: Mapping[str, Any],
    resolve_icon: _IconResolver = _default_icon,
    panel_ctx: str = "Panel",
) -> tuple[dict[str, Any], str]:
    items = _list(raw.get("items"), "items")
    clean = []
    for idx, item in enumerate(items[:MAX_TIMELINE_ITEMS]):
        _only(item, {"time", "title", "detail", "tone", "icon", "link"}, "each item")
        entry: dict[str, Any] = {
            "time": _time(item.get("time"), "time"),
            "title": _text(item.get("title"), "title", MAX_SHORT),
        }
        if "detail" in item:
            entry["detail"] = _text(item["detail"], "detail", MAX_LONG)
        if "tone" in item:
            entry["tone"] = _tone(item["tone"])
        if "icon" in item and item["icon"] is not None:
            resolved_icon = resolve_icon(item["icon"], f"{panel_ctx} timeline item {idx}")
            if resolved_icon is not None:
                entry["icon"] = resolved_icon
        if "link" in item:
            entry["link"] = _link(item["link"])
        clean.append(entry)
    return {"items": clean}, _cut(len(items), MAX_TIMELINE_ITEMS, "items")


def _meter(raw: Mapping[str, Any]) -> tuple[dict[str, Any], str]:
    value, top = raw.get("value"), raw.get("max")
    if not _is_number(value) or cast(float, value) < 0:
        raise _Bad("value must be a number of 0 or more.")
    if not _is_number(top) or cast(float, top) <= 0:
        raise _Bad("max must be a number above 0.")
    block: dict[str, Any] = {
        "label": _text(raw.get("label"), "label", MAX_SHORT),
        "value": value,
        "max": top,
    }
    if "unit" in raw:
        block["unit"] = _text(raw["unit"], "unit", MAX_UNIT)
    if "tone" in raw:
        block["tone"] = _tone(raw["tone"])
    if "detail" in raw:
        block["detail"] = _text(raw["detail"], "detail", MAX_LONG)
    if "tab" in raw:
        block["tab"] = _tab(raw["tab"])
    if "layout" in raw:
        layout = raw["layout"]
        if layout not in ("tile", "row"):
            raise _Bad("layout must be one of tile, row.")
        block["layout"] = layout
    if "section_title" in raw:
        block["section_title"] = _text(raw["section_title"], "section_title", MAX_SHORT)
    return block, ""


def _notice(raw: Mapping[str, Any]) -> tuple[dict[str, Any], str]:
    block: dict[str, Any] = {
        "tone": _tone(raw.get("tone")),
        "text": _text(raw.get("text"), "text", MAX_LONG),
    }
    if "link" in raw:
        block["link"] = _link(raw["link"])
    if "action" in raw:
        block["action"] = _action_ref(raw["action"])
    cut = ""
    if "items" in raw and raw["items"] is not None:
        raw_items = _list(raw["items"], "items")
        clean_items: list[dict[str, Any]] = []
        for item in raw_items[:MAX_NOTICE_ITEMS]:
            _only(item, {"title", "detail", "action"}, "each notice item")
            entry: dict[str, Any] = {
                "title": _text(item.get("title"), "notice item title", MAX_SHORT),
            }
            if "detail" in item and item["detail"] is not None:
                entry["detail"] = _text(item["detail"], "notice item detail", MAX_LONG)
            if "action" in item and item["action"] is not None:
                entry["action"] = _action_ref(item["action"])
            clean_items.append(entry)
        if clean_items:
            block["items"] = clean_items
        cut = _cut(len(raw_items), MAX_NOTICE_ITEMS, "items")
    return block, cut


def _scorecards(raw: Mapping[str, Any]) -> tuple[dict[str, Any], str]:
    items = _list(raw.get("items"), "items", minimum=1)
    clean = []
    for item in items[:MAX_SCORECARD_ITEMS]:
        _only(
            item,
            {
                "label",
                "value",
                "unit",
                "detail",
                "tone",
                "sparkline",
                "points",
                "tab",
                "segments",
                "comparison",
            },
            "each scorecard",
        )
        entry: dict[str, Any] = {
            "label": _text(item.get("label"), "label", MAX_SHORT),
            "value": _cell(item.get("value"), "value"),
        }
        if "unit" in item:
            entry["unit"] = _text(item["unit"], "unit", MAX_SHORT)
        if "detail" in item:
            entry["detail"] = _text(item["detail"], "detail", MAX_LONG)
        if "tone" in item:
            entry["tone"] = _tone(item["tone"])
        if "tab" in item:
            entry["tab"] = _tab(item["tab"])
        if "sparkline" in item:
            series = _list(item["sparkline"], "sparkline", minimum=2)
            if len(series) > MAX_SPARKLINE_POINTS or not all(
                _is_number(v) for v in series
            ):
                raise _Bad(
                    f"sparkline must be 2 to {MAX_SPARKLINE_POINTS} finite numbers."
                )
            entry["sparkline"] = series
        if "points" in item:
            if "sparkline" not in entry:
                raise _Bad("points requires sparkline.")
            points = _list(item["points"], "points", minimum=2)
            if len(points) != len(entry["sparkline"]):
                raise _Bad("points must have one label per sparkline value.")
            entry["points"] = [_text(p, "each point", MAX_SHORT) for p in points]
        if "segments" in item:
            raw_segs = _list(item["segments"], "segments", minimum=1)
            if len(raw_segs) > MAX_SCORECARD_SEGMENTS:
                raise _Bad(
                    f"segments holds at most {MAX_SCORECARD_SEGMENTS}, not {len(raw_segs)}."
                )
            clean_segs: list[dict[str, Any]] = []
            for seg in raw_segs:
                _only(seg, {"label", "value", "detail", "tone"}, "each segment")
                val = seg.get("value")
                if not _is_number(val) or cast(float, val) < 0:
                    raise _Bad("each segment value must be a number of 0 or more.")
                s_entry: dict[str, Any] = {
                    "label": _text(seg.get("label"), "segment label", MAX_SHORT),
                    "value": val,
                }
                if "detail" in seg:
                    s_entry["detail"] = _text(seg["detail"], "segment detail", MAX_SHORT)
                if "tone" in seg:
                    seg_tone = seg["tone"]
                    if seg_tone not in SCORECARD_SEGMENT_TONES:
                        raise _Bad(
                            f"segment tone must be one of {', '.join(SCORECARD_SEGMENT_TONES)}."
                        )
                    s_entry["tone"] = seg_tone
                clean_segs.append(s_entry)
            entry["segments"] = clean_segs
        if "comparison" in item and item["comparison"] is not None:
            comp = item["comparison"]
            _only(comp, {"label", "value", "reference", "detail"}, "comparison")
            c_val = comp.get("value")
            c_ref = comp.get("reference")
            if not _is_number(c_val) or cast(float, c_val) < 0:
                raise _Bad("comparison value must be a number of 0 or more.")
            if not _is_number(c_ref) or cast(float, c_ref) < 0:
                raise _Bad("comparison reference must be a number of 0 or more.")
            clean_comp: dict[str, Any] = {
                "label": _text(comp.get("label"), "comparison label", MAX_SHORT),
                "value": c_val,
                "reference": c_ref,
            }
            if "detail" in comp and comp["detail"] is not None:
                clean_comp["detail"] = _text(
                    comp["detail"], "comparison detail", MAX_SHORT
                )
            entry["comparison"] = clean_comp
        clean.append(entry)
    return {"items": clean}, _cut(len(items), MAX_SCORECARD_ITEMS, "items")


def _connection_node(
    raw: Any,
    what: str,
    resolve_icon: _IconResolver = _default_icon,
    panel_ctx: str = "Panel",
) -> dict[str, Any]:
    _only(
        raw,
        {"label", "detail", "icon", "state", "metric", "link", "action"},
        what,
    )
    node: dict[str, Any] = {"label": _text(raw.get("label"), f"{what} label", MAX_SHORT)}
    if "detail" in raw:
        node["detail"] = _text(raw["detail"], f"{what} detail", MAX_SHORT)
    if "icon" in raw and raw["icon"] is not None:
        resolved_icon = resolve_icon(raw["icon"], f"{panel_ctx} {what}")
        if resolved_icon is not None:
            node["icon"] = resolved_icon
    if "state" in raw:
        state = raw["state"]
        if state not in CONNECTION_STATES:
            raise _Bad(f"state must be one of {', '.join(CONNECTION_STATES)}.")
        node["state"] = state
    if "metric" in raw:
        node["metric"] = _text(raw["metric"], f"{what} metric", MAX_SHORT)
    if "link" in raw:
        node["link"] = _link(raw["link"])
    if "action" in raw:
        node["action"] = _action_ref(raw["action"])
    return node


def _connection_edge(
    raw: Any, source_count: int, target_count: int
) -> dict[str, Any] | None:
    _only(raw, {"source", "target", "state"}, "each edge")
    src = raw.get("source")
    tgt = raw.get("target")
    if isinstance(src, bool) or not isinstance(src, int) or src < 0:
        raise _Bad("each edge source must be a non-negative integer.")
    if isinstance(tgt, bool) or not isinstance(tgt, int) or tgt < 0:
        raise _Bad("each edge target must be a non-negative integer.")
    if src >= source_count or tgt >= target_count:
        return None
    edge: dict[str, Any] = {"source": src, "target": tgt}
    if "state" in raw:
        state = raw["state"]
        if state not in CONNECTION_STATES:
            raise _Bad(f"state must be one of {', '.join(CONNECTION_STATES)}.")
        edge["state"] = state
    return edge


def _connections(
    raw: Mapping[str, Any],
    resolve_icon: _IconResolver = _default_icon,
    panel_ctx: str = "Panel",
) -> tuple[dict[str, Any], str]:
    sources = _list(raw.get("sources"), "sources", minimum=1)
    targets = _list(raw.get("targets"), "targets", minimum=1)
    clean_sources = [
        _connection_node(node, "each source", resolve_icon, panel_ctx)
        for node in sources[:MAX_CONNECTION_SOURCES]
    ]
    clean_targets = [
        _connection_node(node, "each target", resolve_icon, panel_ctx)
        for node in targets[:MAX_CONNECTION_TARGETS]
    ]
    block: dict[str, Any] = {"sources": clean_sources, "targets": clean_targets}
    if "via" in raw:
        block["via"] = _connection_node(raw["via"], "via", resolve_icon, panel_ctx)
    edge_cut = ""
    if "edges" in raw:
        raw_edges = _list(raw.get("edges"), "edges", minimum=0)
        seen: set[tuple[int, int]] = set()
        clean_edges: list[dict[str, Any]] = []
        for item in raw_edges[:MAX_CONNECTION_EDGES]:
            edge = _connection_edge(item, len(clean_sources), len(clean_targets))
            if edge is None:
                continue
            pair = (edge["source"], edge["target"])
            if pair in seen:
                continue
            seen.add(pair)
            clean_edges.append(edge)
        block["edges"] = clean_edges
        edge_cut = _cut(len(raw_edges), MAX_CONNECTION_EDGES, "edges")
    cuts = [
        c
        for c in (
            _cut(len(sources), MAX_CONNECTION_SOURCES, "sources"),
            _cut(len(targets), MAX_CONNECTION_TARGETS, "targets"),
            edge_cut,
        )
        if c
    ]
    return block, " and ".join(cuts)


MAX_CHART_SERIES = 6
MAX_CHART_POINTS = 100
MAX_CHART_VIEWS = 8
MAX_PANEL_RANGES = 8
CHART_KINDS = ("line",)
CHART_BUCKETS = ("hour", "day")
PANEL_RANGE_STYLES = ("dropdown", "pills")
PANEL_RANGE_PLACEMENTS = ("right", "left")
CHART_ID = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,63}$")


def _panel_id_value(value: Any, field: str) -> str:
    if problem := _id_problem(value):
        raise _Bad(f"{field} {problem.removeprefix('id ')}")
    return cast(str, value)


def _chart_id_value(value: Any, field: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 64
        or not CHART_ID.fullmatch(value)
    ):
        raise _Bad(
            f"{field} must be 1-64 lowercase letters, digits, hyphens, underscores, dots, or colons."
        )
    return value


def _panel_ranges(raw: Any) -> list[dict[str, str]]:
    items = _list(raw, "ranges")
    if len(items) < 2:
        raise _Bad("ranges must have at least 2 entries.")
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for entry in items[:MAX_PANEL_RANGES]:
        if not isinstance(entry, Mapping):
            raise _Bad("each range must be an object.")
        _only(entry, {"id", "label", "timeframe"}, "each range")
        rid = _panel_id_value(entry.get("id"), "range id")
        if rid in seen:
            raise _Bad(f"duplicate range id {rid!r}.")
        seen.add(rid)
        item: dict[str, str] = {
            "id": rid,
            "label": _text(entry.get("label"), "range label", MAX_SHORT),
        }
        if "timeframe" in entry and entry["timeframe"] is not None:
            item["timeframe"] = _text(
                entry.get("timeframe"), "range timeframe", MAX_SHORT
            )
        out.append(item)
    return out


def _chart_series_list(raw: Any, field: str = "series") -> list[dict[str, Any]]:
    items = _list(raw, field)
    if not items:
        raise _Bad(f"{field} must have at least 1 series.")
    out: list[dict[str, Any]] = []
    for entry in items[:MAX_CHART_SERIES]:
        if not isinstance(entry, Mapping):
            raise _Bad("each chart series must be an object.")
        _only(entry, {"name", "tone", "points"}, "each chart series")
        name = _text(entry.get("name"), "each chart series name", MAX_SHORT)
        raw_points = _list(entry.get("points"), "each chart series points")
        points: list[dict[str, Any]] = []
        for pt in raw_points[:MAX_CHART_POINTS]:
            if not isinstance(pt, Mapping):
                raise _Bad("each chart point must be an object.")
            _only(pt, {"t", "label", "v"}, "each chart point")
            val = pt.get("v")
            if (
                isinstance(val, bool)
                or not isinstance(val, (int, float))
                or not math.isfinite(val)
            ):
                raise _Bad("each chart point v must be a finite number.")
            clean_pt: dict[str, Any] = {
                "label": _text(pt.get("label"), "each chart point label", MAX_SHORT),
                "v": val,
            }
            if "t" in pt and pt["t"] is not None:
                clean_pt["t"] = _text(pt["t"], "each chart point t", MAX_SHORT)
            points.append(clean_pt)
        series_item: dict[str, Any] = {"name": name, "points": points}
        if "tone" in entry and entry["tone"] is not None:
            tone = entry["tone"]
            if tone not in SCORECARD_SEGMENT_TONES:
                raise _Bad(
                    f"chart series tone must be one of {', '.join(SCORECARD_SEGMENT_TONES)}."
                )
            series_item["tone"] = tone
        out.append(series_item)
    return out


def _chart(raw: Mapping[str, Any]) -> tuple[dict[str, Any], str]:
    kind = raw.get("kind", "line")
    if kind not in CHART_KINDS:
        raise _Bad(f"chart kind must be one of {', '.join(CHART_KINDS)}.")
    has_series = "series" in raw and raw["series"] is not None
    has_views = "views" in raw and raw["views"] is not None
    if not has_series and not has_views:
        raise _Bad("chart requires series or views.")
    block: dict[str, Any] = {"kind": kind}
    if "id" in raw and raw["id"] is not None:
        block["id"] = _chart_id_value(raw["id"], "chart id")
    if "section_title" in raw and raw["section_title"] is not None:
        block["section_title"] = _text(raw["section_title"], "section_title", MAX_SHORT)
    if "customizable" in raw:
        customizable = raw["customizable"]
        if not isinstance(customizable, bool):
            raise _Bad("customizable must be true or false.")
        if customizable:
            block["customizable"] = True
    if "unit" in raw and raw["unit"] is not None:
        block["unit"] = _text(raw["unit"], "unit", MAX_SHORT)
    if "summary" in raw and raw["summary"] is not None:
        block["summary"] = _text(raw["summary"], "summary", MAX_LONG)
    if has_series:
        block["series"] = _chart_series_list(raw["series"])
    if has_views:
        raw_views = _list(raw["views"], "views")
        if not raw_views:
            raise _Bad("views must have at least 1 view.")
        views: list[dict[str, Any]] = []
        seen_views: set[str] = set()
        for v_entry in raw_views[:MAX_CHART_VIEWS]:
            if not isinstance(v_entry, Mapping):
                raise _Bad("each chart view must be an object.")
            _only(
                v_entry,
                {"id", "label", "bucket", "summary", "series"},
                "each chart view",
            )
            vid = _panel_id_value(v_entry.get("id"), "chart view id")
            if vid in seen_views:
                raise _Bad(f"duplicate chart view id {vid!r}.")
            seen_views.add(vid)
            clean_view: dict[str, Any] = {
                "id": vid,
                "label": _text(v_entry.get("label"), "chart view label", MAX_SHORT),
                "series": _chart_series_list(
                    v_entry.get("series"), f"chart view {vid} series"
                ),
            }
            if "bucket" in v_entry and v_entry["bucket"] is not None:
                bucket = v_entry["bucket"]
                if bucket not in CHART_BUCKETS:
                    raise _Bad(
                        f"chart view bucket must be one of {', '.join(CHART_BUCKETS)}."
                    )
                clean_view["bucket"] = bucket
            if "summary" in v_entry and v_entry["summary"] is not None:
                clean_view["summary"] = _text(
                    v_entry["summary"], "chart view summary", MAX_LONG
                )
            views.append(clean_view)
        block["views"] = views
        if "default_view" in raw and raw["default_view"] is not None:
            dv = _panel_id_value(raw["default_view"], "default_view")
            if dv not in seen_views:
                raise _Bad("default_view must match one of views[*].id.")
            block["default_view"] = dv
    return block, ""


_BLOCKS: dict[str, tuple[set[str], Callable[[Mapping[str, Any]], tuple[dict, str]]]] = {
    "kv": ({"items"}, _kv),
    "table": (
        {
            "columns",
            "rows",
            "row_keys",
            "row_links",
            "row_icons",
            "row_tones",
            "row_badges",
            "row_children",
            "sortable",
            "action",
            "page_size",
            "default_view",
            "views",
        },
        _table,
    ),
    "timeline": ({"items"}, _timeline),
    "meter": (
        {
            "label",
            "value",
            "max",
            "unit",
            "tone",
            "detail",
            "tab",
            "layout",
            "section_title",
        },
        _meter,
    ),
    "notice": ({"tone", "text", "link", "action", "items"}, _notice),
    "scorecards": ({"items"}, _scorecards),
    "connections": ({"sources", "via", "targets", "edges"}, _connections),
    "chart": (
        {
            "id",
            "section_title",
            "customizable",
            "kind",
            "unit",
            "summary",
            "series",
            "default_view",
            "views",
        },
        _chart,
    ),
}


def _tab(value: Any) -> str:
    if problem := _id_problem(value):
        raise _Bad(f"tab {problem.removeprefix('id ')}")
    return cast(str, value)


def _icon(
    value: Any,
    extension: str,
    ext_root: Path | None,
    notes: list[str],
    context: str,
) -> str | None:
    return resolve_content_icon(value, extension, ext_root, notes, context)


def _text(value: Any, field: str, limit: int) -> str:
    if not isinstance(value, str) or not value:
        raise _Bad(f"{field} must be a non-empty string.")
    if len(value) > limit:
        raise _Bad(f"{field} must be at most {limit} characters.")
    return value


def _cell(value: Any, field: str) -> str | int | float:
    if _is_number(value):
        return value
    if isinstance(value, str) and len(value) <= MAX_LONG:
        return value
    raise _Bad(f"{field} must be a number or a string of at most {MAX_LONG} characters.")


def _tone(value: Any) -> str:
    if value not in TONES:
        raise _Bad(f"tone must be one of {', '.join(TONES)}.")
    return value


def _time(value: Any, field: str) -> str:
    if not isinstance(value, str) or len(value) > MAX_TIME:
        raise _Bad(f"{field} must be an ISO-8601 time.")
    try:
        when = datetime.datetime.fromisoformat(value)
    except ValueError as err:
        raise _Bad(f"{field} must be an ISO-8601 time, not {value!r}.") from err
    if when.tzinfo is None:
        raise _Bad(f"{field} must have a zone, such as Z.")
    return value


def _link(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        raise _Bad("link must be an object with a label and an https url.")
    _only(value, {"label", "url"}, "link")
    url = value.get("url")
    if (
        not isinstance(url, str)
        or not url.startswith("https://")
        or len(url) > MAX_URL
        or _URL_UNSAFE.search(url)
        or not url.split("://", 1)[1]
    ):
        raise _Bad("link url must be an https URL.")
    return {"label": _text(value.get("label"), "link label", MAX_SHORT), "url": url}


def _list(value: Any, field: str, minimum: int = 0) -> list[Any]:
    if not isinstance(value, list) or len(value) < minimum:
        raise _Bad(
            f"{field} must be a list" + (f" of at least {minimum}." if minimum else ".")
        )
    return value


def _only(value: Any, allowed: set[str], what: str) -> None:
    if not isinstance(value, dict):
        raise _Bad(f"{what} must be an object.")
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise _Bad(f"{what} has no field {', '.join(unknown)}.")


def _cut(count: int, cap: int, what: str) -> str:
    return f"the first {cap} of {count} {what}" if count > cap else ""


def _is_number(value: Any) -> bool:
    # JSON true is an int to Python; it is not a number here.
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _opt_str(value: Any, field: str, limit: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > limit:
        raise _Bad(f"{field} must be a string of at most {limit} characters or null.")
    return value


def _opt_num(value: Any, field: str) -> float | int | None:
    if value is None:
        return None
    if not _is_number(value):
        raise _Bad(f"{field} must be a finite number or null.")
    return value


def _opt_int(value: Any, field: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise _Bad(f"{field} must be a non-negative integer or null.")
    return value


def _str_list(value: Any, field: str, cap: int, limit: int) -> list[str]:
    items = _list(value, field)
    if len(items) > cap:
        raise _Bad(f"{field} holds at most {cap} items.")
    return [_text(item, f"{field} item", limit) for item in items]


def _identity_grant(raw: Any) -> dict[str, Any]:
    _only(
        raw,
        {
            "configured",
            "granted",
            "email",
            "granted_at",
            "presets",
            "scopes",
            "broken_reason",
            "broken_at",
            "not_configured_reason",
            "unreadable_reason",
        },
        "grant",
    )
    configured = raw.get("configured")
    granted = raw.get("granted")
    if not isinstance(configured, bool) or not isinstance(granted, bool):
        raise _Bad("grant configured and granted must be booleans.")
    out: dict[str, Any] = {
        "configured": configured,
        "granted": granted,
        "email": _opt_str(raw.get("email"), "grant.email", 254),
        "granted_at": _opt_num(raw.get("granted_at"), "grant.granted_at"),
        "presets": _str_list(raw.get("presets"), "grant.presets", 16, MAX_SHORT),
        "scopes": _str_list(raw.get("scopes"), "grant.scopes", 32, MAX_LONG),
        "broken_reason": _opt_str(
            raw.get("broken_reason"), "grant.broken_reason", MAX_LONG
        ),
        "broken_at": _opt_num(raw.get("broken_at"), "grant.broken_at"),
    }
    if "not_configured_reason" in raw:
        out["not_configured_reason"] = _opt_str(
            raw.get("not_configured_reason"), "grant.not_configured_reason", MAX_LONG
        )
    if "unreadable_reason" in raw:
        out["unreadable_reason"] = _opt_str(
            raw.get("unreadable_reason"), "grant.unreadable_reason", MAX_LONG
        )
    return out


def _preset_map(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict) or len(raw) > 16:
        raise _Bad("preset_map must be an object of at most 16 presets.")
    out: dict[str, Any] = {}
    for key, val in raw.items():
        name = _text(key, "preset_map key", MAX_SHORT)
        _only(val, {"scope", "hosts", "label"}, f"preset_map.{name}")
        out[name] = {
            "scope": _text(val.get("scope"), f"preset_map.{name}.scope", MAX_LONG),
            "hosts": _str_list(
                val.get("hosts"), f"preset_map.{name}.hosts", 16, MAX_LONG
            ),
            "label": _text(val.get("label"), f"preset_map.{name}.label", MAX_SHORT),
        }
    return out


def _identity_data(raw: Any) -> dict[str, Any]:
    _only(
        raw,
        {
            "kind",
            "runs_as",
            "presets",
            "buckets",
            "scopes",
            "hosts",
            "who",
            "is_owner",
            "blocked",
            "grant",
            "preset_map",
            "token_events",
        },
        "identity",
    )
    kind = raw.get("kind")
    if kind not in ("personal", "team", "task"):
        raise _Bad("identity kind must be personal, team or task.")
    runs_as = raw.get("runs_as")
    _only(runs_as, {"mode", "email", "label"}, "identity.runs_as")
    mode = runs_as.get("mode")
    if mode not in ("none", "person", "team"):
        raise _Bad("identity.runs_as.mode must be none, person or team.")
    is_owner = raw.get("is_owner")
    if not isinstance(is_owner, bool):
        raise _Bad("identity.is_owner must be a boolean.")
    blocked = raw.get("blocked")
    if blocked is not None:
        _only(blocked, {"code", "reason"}, "identity.blocked")
        blocked = {
            "code": _text(blocked.get("code"), "identity.blocked.code", MAX_SHORT),
            "reason": _text(blocked.get("reason"), "identity.blocked.reason", MAX_LONG),
        }
    grant = raw.get("grant")
    if grant is not None:
        grant = _identity_grant(grant)
    events = _list(raw.get("token_events"), "identity.token_events")
    if len(events) > 50:
        raise _Bad("identity.token_events holds at most 50 items.")
    clean_events = []
    for ev in events:
        _only(ev, {"time", "kind", "title", "detail", "tone"}, "token event")
        ev_kind = ev.get("kind")
        if ev_kind not in ("google_token_minted", "google_token_refused"):
            raise _Bad(
                "token event kind must be google_token_minted or google_token_refused."
            )
        detail = ev.get("detail")
        if not isinstance(detail, str) or len(detail) > MAX_LONG:
            raise _Bad(
                f"token event detail must be a string of at most {MAX_LONG} characters."
            )
        clean_events.append(
            {
                "time": _time(ev.get("time"), "token event time"),
                "kind": ev_kind,
                "title": _text(ev.get("title"), "token event title", MAX_SHORT),
                "detail": detail,
                "tone": _tone(ev.get("tone")),
            }
        )
    out = {
        "kind": kind,
        "runs_as": {
            "mode": mode,
            "email": _opt_str(runs_as.get("email"), "identity.runs_as.email", 254),
            "label": _text(runs_as.get("label"), "identity.runs_as.label", MAX_LONG),
        },
        "presets": _str_list(raw.get("presets"), "identity.presets", 16, MAX_SHORT),
        "buckets": _str_list(raw.get("buckets"), "identity.buckets", 10, MAX_LONG),
        "scopes": _str_list(raw.get("scopes"), "identity.scopes", 32, MAX_LONG),
        "hosts": _str_list(raw.get("hosts"), "identity.hosts", 32, MAX_LONG),
        "who": _text(raw.get("who"), "identity.who", MAX_LONG),
        "is_owner": is_owner,
        "blocked": blocked,
        "grant": grant,
        "token_events": clean_events,
    }
    if "preset_map" in raw:
        out["preset_map"] = _preset_map(raw["preset_map"])
    return out


def _new_agent_data(raw: Any) -> dict[str, Any]:
    _only(
        raw,
        {
            "fleet",
            "email",
            "default_name",
            "owned",
            "max_agents",
            "budget_usd",
            "templates",
            "runtimes",
            "taken_names",
            "grant",
            "preset_map",
        },
        "new_agent",
    )
    budget = _opt_num(raw.get("budget_usd"), "new_agent.budget_usd")
    if budget is not None and budget < 0:
        raise _Bad("new_agent.budget_usd must be non-negative.")
    templates = _list(raw.get("templates"), "new_agent.templates")
    if len(templates) > 50:
        raise _Bad("new_agent.templates holds at most 50 items.")
    clean_templates = []
    for t in templates:
        _only(
            t,
            {
                "name",
                "label",
                "sandboxes",
                "workspace",
                "volume_size",
                "volume_sizes",
            },
            "template",
        )
        entry: dict[str, Any] = {
            "name": _text(t.get("name"), "template.name", MAX_SHORT),
            "label": _text(t.get("label"), "template.label", MAX_LONG),
            "sandboxes": _str_list(
                t.get("sandboxes"), "template.sandboxes", 16, MAX_SHORT
            ),
        }
        if "workspace" in t:
            workspace = t["workspace"]
            if workspace not in ("optional", "volume"):
                raise _Bad("template.workspace must be optional or volume.")
            entry["workspace"] = workspace
        if "volume_size" in t:
            entry["volume_size"] = _text(
                t["volume_size"], "template.volume_size", MAX_SHORT
            )
        if "volume_sizes" in t:
            sizes = _str_list(t["volume_sizes"], "template.volume_sizes", 8, MAX_SHORT)
            if not sizes:
                raise _Bad("template.volume_sizes must not be empty.")
            entry["volume_sizes"] = sizes
        clean_templates.append(entry)
    runtimes = _list(raw.get("runtimes"), "new_agent.runtimes")
    if len(runtimes) > 16:
        raise _Bad("new_agent.runtimes holds at most 16 items.")
    clean_runtimes = []
    for r in runtimes:
        _only(r, {"id", "label"}, "runtime")
        clean_runtimes.append(
            {
                "id": _text(r.get("id"), "runtime.id", MAX_SHORT),
                "label": _text(r.get("label"), "runtime.label", MAX_SHORT),
            }
        )
    out = {
        "fleet": _text(raw.get("fleet"), "new_agent.fleet", MAX_SHORT),
        "email": _opt_str(raw.get("email"), "new_agent.email", 254),
        "default_name": _opt_str(
            raw.get("default_name"), "new_agent.default_name", MAX_SHORT
        ),
        "owned": _opt_int(raw.get("owned"), "new_agent.owned"),
        "max_agents": _opt_int(raw.get("max_agents"), "new_agent.max_agents"),
        "budget_usd": budget,
        "templates": clean_templates,
        "runtimes": clean_runtimes,
        "taken_names": _str_list(
            raw.get("taken_names"), "new_agent.taken_names", 500, MAX_SHORT
        ),
        "grant": _identity_grant(raw.get("grant")),
    }
    if "preset_map" in raw:
        out["preset_map"] = _preset_map(raw["preset_map"])
    return out
