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

"""Extension agent bindings and shapes, as `extension-bindings/v1`.

An extension declares `hub.<name>.bindings` to report its shape (`owns`,
`binds`, `overlays`, or `all`) and the agents it binds or decorates without
creating duplicate rows (`--agent A`, `--fleet F`, `--json`). Runs in user scope
only; invalid entries and hook failures become notes, never errors.
"""

from __future__ import annotations

import functools
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from google.agents.cli._contract_schema import (
    SchemaValidationError,
    clean_against_schema,
    load_contract_schema,
    resolve_pointer,
)
from google.agents.cli.extension._hook_dispatch import (
    HookRunner,
    dispatch_extension_hook,
)
from google.agents.cli.extension._spec import ExtensionSpec
from google.agents.cli.hub.action_text import CONTROL_CHARS
from google.agents.cli.hub.brand import resolve_content_icon
from google.agents.cli.hub.owners import user_hook_extension
from google.agents.cli.hub.unread import unread_entry

EXTENSION_BINDINGS_SCHEMA = "extension-bindings/v1"
_BINDINGS_SCHEMA_FILE = "extension-bindings-v1.schema.json"
APPLIES_TO_SHAPES = ("owns", "binds", "overlays", "all")
MAX_SUMMARY = 240
MAX_STATUS = 80
MAX_LONG = 500
MAX_HOOK_NOTES = 5
MAX_SHORT_TEXT = 40
MAX_COMMAND = 240
MAX_LABEL = 80
MAX_ITEMS = 8
MAX_COLUMN_ORDER = 16
MAX_BIND_TARGETS = 16
MAX_METRIC_COLUMNS = 6
MAX_METRICS = 12
MAX_PANEL_ID = 40
_BINDING_MAX_LENGTHS = {
    "summary": MAX_SUMMARY,
    "status": MAX_STATUS,
    "label": MAX_LABEL,
    "panel": MAX_PANEL_ID,
}
_BINDING_TEXT_FIELDS = ("agent", "summary", "target", "fleet", "status", "label")

# Compatibility alias for `hub/routes/extension_bindings.py` (owned by #2117).
run_user_scope_extension_hook = functools.partial(
    dispatch_extension_hook, user_scope=True, id_token=True
)


@dataclass(frozen=True)
class MetricColumn:
    """One extension-specific metric column on a binding extension's Agents tab."""

    key: str
    label: str
    numeric: bool | None = None

    def wire(self) -> dict[str, Any]:
        doc: dict[str, Any] = {"key": self.key, "label": self.label}
        if self.numeric is not None:
            doc["numeric"] = self.numeric
        return doc


@dataclass(frozen=True)
class BindingItem:
    """One self-describing item (with optional id and resolved icon) in a binding cell."""

    label: str
    id: str | None = None
    icon: str | None = None

    def wire(self) -> dict[str, str]:
        doc: dict[str, str] = {"label": self.label}
        if self.id is not None:
            doc["id"] = self.id
        if self.icon is not None:
            doc["icon"] = self.icon
        return doc


@dataclass(frozen=True)
class BindingEntry:
    """One agent bound or decorated by an extension."""

    agent: str
    summary: str
    target: str | None = None
    fleet: str | None = None
    status: str | None = None
    panel: str | None = None
    items: tuple[BindingItem, ...] = ()
    label: str | None = None
    # Optional per-agent metric values keyed by `metric_columns[].key`.
    metrics: tuple[tuple[str, int | float | str | None], ...] = ()

    def wire(self) -> dict[str, Any]:
        entry: dict[str, Any] = {"agent": self.agent, "summary": self.summary}
        if self.target is not None:
            entry["target"] = self.target
        if self.fleet is not None:
            entry["fleet"] = self.fleet
        if self.status is not None:
            entry["status"] = self.status
        if self.panel is not None:
            entry["panel"] = self.panel
        if self.items:
            entry["items"] = [i.wire() for i in self.items]
        if self.label is not None:
            entry["label"] = self.label
        if self.metrics:
            entry["metrics"] = dict(self.metrics)
        return entry


@dataclass(frozen=True)
class BindWords:
    """How a `binds` extension names binding an agent ("Publish an agent", "Ready to publish")."""

    title: str
    ready: str
    bound: str | None = None
    command: str | None = None
    targets: tuple[str, ...] = ()
    pick_label: str | None = None

    def wire(self) -> dict[str, Any]:
        doc: dict[str, Any] = {"title": self.title, "ready": self.ready}
        if self.bound is not None:
            doc["bound"] = self.bound
        if self.command is not None:
            doc["command"] = self.command
        if self.targets:
            doc["targets"] = list(self.targets)
        if self.pick_label is not None:
            doc["pick_label"] = self.pick_label
        return doc


@dataclass(frozen=True)
class ExtensionBindings:
    """An extension's shape and agent bindings after core's checks."""

    extension: str
    applies_to: str = "all"
    bindings: tuple[BindingEntry, ...] = ()
    # The title of the one column the extension asks for in agent tables, if any.
    column: str | None = None
    column_order: tuple[str, ...] = ()
    # A `binds` extension's words for binding an agent: its action and its unbound agents' section.
    bind: BindWords | None = None
    notes: tuple[str, ...] = ()
    unread: tuple[dict[str, Any], ...] = ()
    metric_columns: tuple[MetricColumn, ...] = ()

    def document(self) -> dict[str, Any]:
        """As `extension-bindings/v1`."""
        col_doc: dict[str, Any] | None = None
        if self.column:
            col_doc = {"title": self.column}
            if self.column_order:
                col_doc["order"] = list(self.column_order)
        return {
            "schema": EXTENSION_BINDINGS_SCHEMA,
            "extension": self.extension,
            "applies_to": self.applies_to,
            **({"column": col_doc} if col_doc else {}),
            **({"bind": self.bind.wire()} if self.bind else {}),
            **(
                {"metric_columns": [c.wire() for c in self.metric_columns]}
                if self.metric_columns
                else {}
            ),
            "bindings": [b.wire() for b in self.bindings],
            "notes": list(self.notes),
            **({"unread": list(self.unread)} if self.unread else {}),
        }


def bindings_hook_args(
    extension: str, *, agent: str | None = None, fleet: str | None = None
) -> list[str]:
    """Argv after `agents-cli` for `hub <extension> bindings`."""
    return [
        "hub",
        extension,
        "bindings",
        *(["--agent", agent] if agent else []),
        *(["--fleet", fleet] if fleet else []),
        "--json",
    ]


def read_extension_bindings(
    extension: str,
    specs: Sequence[ExtensionSpec],
    run_hook: HookRunner,
    *,
    agent: str | None = None,
    fleet: str | None = None,
) -> ExtensionBindings:
    """Run `extension`'s bindings hook when declared at user scope and validate the output."""
    spec = user_hook_extension(extension, specs, ("bindings",))
    if spec is None:
        return ExtensionBindings(extension)
    printed = run_hook(bindings_hook_args(extension, agent=agent, fleet=fleet))
    return parse_extension_bindings(spec, printed, fleet=fleet, agent_filter=agent)


def parse_extension_bindings(
    spec: ExtensionSpec,
    printed: Any,
    *,
    fleet: str | None = None,
    agent_filter: str | None = None,
) -> ExtensionBindings:
    """Validate one `hub.<ext>.bindings` answer into `ExtensionBindings`."""
    extension = spec.name
    if isinstance(printed, str):
        return ExtensionBindings(
            extension,
            notes=(f"Skipped the bindings of extension {extension}: {printed}",),
            unread=(unread_entry(spec, fleet, printed),),
        )
    if not isinstance(printed, Mapping):
        return ExtensionBindings(
            extension,
            notes=(
                f"Skipped the bindings of extension {extension}: expected an object.",
            ),
        )
    if "schema" in printed and printed["schema"] != EXTENSION_BINDINGS_SCHEMA:
        return ExtensionBindings(
            extension,
            notes=(
                f"Skipped the bindings of extension {extension}: "
                f"expected {EXTENSION_BINDINGS_SCHEMA}.",
            ),
        )
    root = load_contract_schema(_BINDINGS_SCHEMA_FILE)
    notes: list[str] = []
    try:
        applies_to = str(
            clean_against_schema(
                printed.get("applies_to"),
                resolve_pointer(root, "#/properties/applies_to"),
                root=root,
                path="applies_to",
            )
        )
    except SchemaValidationError:
        applies_to = "all"
        notes.append(
            f"Extension {extension}: applies_to must be one of "
            f"{', '.join(APPLIES_TO_SHAPES)}."
        )

    binding_schema = resolve_pointer(root, "#/$defs/binding")
    entries: list[BindingEntry] = []
    raw_bindings = printed.get("bindings")
    if not isinstance(raw_bindings, list):
        notes.append(
            f"Skipped the bindings of extension {extension}: bindings must be a list."
        )
    else:
        for index, raw in enumerate(raw_bindings):
            entry, problem = _parse_binding(raw, binding_schema, root, spec, notes)
            if entry is None:
                notes.append(
                    f"Skipped binding {index} of extension {extension}: {problem}"
                )
                continue
            if agent_filter is not None and entry.agent != agent_filter:
                continue
            entries.append(entry)

    column, column_order = _column(extension, printed.get("column"), root, notes)
    bind = _bind(extension, printed.get("bind"), root, notes)
    metric_columns = _metric_columns(
        extension, printed.get("metric_columns"), root, notes
    )
    _append_hook_notes(extension, printed.get("notes"), notes)
    return ExtensionBindings(
        extension,
        applies_to,
        tuple(entries),
        column,
        column_order,
        bind,
        tuple(notes),
        metric_columns=metric_columns,
    )


def _parse_binding(
    raw: Any,
    binding_schema: Mapping[str, Any],
    root: Mapping[str, Any],
    spec: ExtensionSpec,
    notes: list[str],
) -> tuple[BindingEntry | None, str]:
    try:
        cleaned = clean_against_schema(
            raw, binding_schema, root=root, path="binding", strip_additional=False
        )
    except SchemaValidationError as err:
        return None, _format_binding_error(err)
    for field in _BINDING_TEXT_FIELDS:
        if field in cleaned and CONTROL_CHARS.search(cleaned[field]):
            return None, f"{field} must not contain control characters."
    for key, value in cleaned.get("metrics", {}).items():
        if isinstance(value, str) and CONTROL_CHARS.search(value):
            return None, f"metric {key} must not contain control characters."
    items: list[BindingItem] = []
    for item_idx, raw_item in enumerate(cleaned.get("items", ())):
        label = raw_item["label"]
        item_id = raw_item.get("id")
        if CONTROL_CHARS.search(label):
            return None, f"items[{item_idx}].label must not contain control characters."
        if item_id is not None and CONTROL_CHARS.search(item_id):
            return None, f"items[{item_idx}].id must not contain control characters."
        raw_icon = raw_item.get("icon")
        resolved_icon = (
            resolve_content_icon(
                raw_icon,
                spec.name,
                spec.root,
                notes,
                f"Extension {spec.name} binding {cleaned['agent']} item {item_idx}",
            )
            if raw_icon is not None
            else None
        )
        items.append(BindingItem(label=label, id=item_id, icon=resolved_icon))
    return (
        BindingEntry(
            cleaned["agent"],
            cleaned["summary"],
            cleaned.get("target"),
            cleaned.get("fleet"),
            cleaned.get("status"),
            cleaned.get("panel"),
            tuple(items),
            cleaned.get("label"),
            tuple(cleaned.get("metrics", {}).items()),
        ),
        "",
    )


def _metric_columns(
    extension: str, raw: Any, root: Mapping[str, Any], notes: list[str]
) -> tuple[MetricColumn, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or len(raw) > MAX_METRIC_COLUMNS:
        notes.append(
            f"Ignored the metric columns of extension {extension}: "
            f"metric_columns must be a list of at most {MAX_METRIC_COLUMNS}."
        )
        return ()
    column_schema = resolve_pointer(root, "#/$defs/metricColumn")
    cols: list[MetricColumn] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        try:
            cleaned = clean_against_schema(
                item,
                column_schema,
                root=root,
                path="metric_column",
                strip_additional=False,
            )
        except SchemaValidationError as err:
            notes.append(
                f"Ignored metric column {index} of extension {extension}: "
                f"{_format_metric_column_error(err)}"
            )
            continue
        if CONTROL_CHARS.search(cleaned["label"]):
            notes.append(
                f"Ignored metric column {index} of extension {extension}: "
                "metric column label must not contain control characters."
            )
            continue
        if cleaned["key"] in seen:
            continue
        seen.add(cleaned["key"])
        cols.append(
            MetricColumn(cleaned["key"], cleaned["label"], cleaned.get("numeric"))
        )
    return tuple(cols)


def _format_metric_column_error(err: SchemaValidationError) -> str:
    if err.path == "metric_column" and err.keyword == "type":
        return "expected an object."
    if err.keyword == "additionalProperties":
        return f"unknown field {', '.join(err.unknown_keys)}."
    field = err.path.removeprefix("metric_column.")
    if field == "key":
        return "metric key must match ^[a-z0-9][a-z0-9_-]{0,39}$."
    if field == "numeric":
        return "metric column numeric must be a boolean."
    if err.keyword == "maxLength":
        return f"metric column label must be at most {MAX_SHORT_TEXT} characters."
    return "metric column label must be a non-empty string."


def _format_binding_error(err: SchemaValidationError) -> str:
    if err.path == "binding" and err.keyword == "type":
        return "expected an object."
    if err.keyword == "additionalProperties":
        return f"a binding has no field {', '.join(err.unknown_keys)}."
    field = err.path.removeprefix("binding.").split("[", 1)[0]
    if field == "items":
        if err.keyword in ("type", "maxItems") and err.path == "binding.items":
            return f"items must be a list of at most {MAX_ITEMS}."
        return "each item in items must be an object with label and optional id and icon."
    if field.split(".", 1)[0] == "metrics":
        if err.keyword in ("type", "maxProperties") and err.path == "binding.metrics":
            return f"metrics must be an object with at most {MAX_METRICS} entries."
        if err.keyword == "pattern":
            return "metric key must match ^[a-z0-9][a-z0-9_-]{0,39}$."
        if err.keyword == "maxLength":
            return f"metric values must be at most {MAX_LABEL} characters."
        return "metric values must be a number, string, or null."
    if field == "panel":
        if err.keyword == "pattern":
            return "panel must be kebab-case."
        if err.keyword == "maxLength":
            return f"panel must be at most {MAX_PANEL_ID} characters."
        return "panel must be a non-empty string."
    if err.keyword == "maxLength" and field in _BINDING_MAX_LENGTHS:
        return f"{field} must be at most {_BINDING_MAX_LENGTHS[field]} characters."
    return f"{field} must be a non-empty string."


_BIND_MAX_LENGTHS = {
    "title": MAX_SHORT_TEXT,
    "ready": MAX_SHORT_TEXT,
    "bound": MAX_SHORT_TEXT,
    "command": MAX_COMMAND,
    "pick_label": MAX_SHORT_TEXT,
}


def _format_bind_error(err: SchemaValidationError) -> str:
    field = (
        "title" if err.path == "bind" else err.path.removeprefix("bind.").split("[", 1)[0]
    )
    if field == "targets":
        if err.keyword in ("type", "maxItems") and err.path == "bind.targets":
            return f"bind targets must be a list of at most {MAX_BIND_TARGETS}."
        return (
            f"each bind target must be a string of at most {MAX_SHORT_TEXT} characters."
        )
    if err.keyword == "maxLength" and field in _BIND_MAX_LENGTHS:
        return f"bind {field} must be at most {_BIND_MAX_LENGTHS[field]} characters."
    return f"bind {field} must be a non-empty string."


def _bind(
    extension: str, raw: Any, root: Mapping[str, Any], notes: list[str]
) -> BindWords | None:
    if raw is None:
        return None
    try:
        cleaned = clean_against_schema(
            raw,
            resolve_pointer(root, "#/properties/bind"),
            root=root,
            path="bind",
            strip_additional=True,
        )
    except SchemaValidationError as err:
        notes.append(
            f"Ignored the bind words of extension {extension}: {_format_bind_error(err)}"
        )
        return None
    for key in ("title", "ready", "bound", "command", "pick_label"):
        if key in cleaned and CONTROL_CHARS.search(cleaned[key]):
            notes.append(
                f"Ignored the bind words of extension {extension}: "
                f"bind {key} must not contain control characters."
            )
            return None
    for target in cleaned.get("targets", ()):
        if CONTROL_CHARS.search(target):
            notes.append(
                f"Ignored the bind words of extension {extension}: "
                "bind targets must not contain control characters."
            )
            return None
    return BindWords(
        cleaned["title"],
        cleaned["ready"],
        cleaned.get("bound"),
        cleaned.get("command"),
        targets=tuple(dict.fromkeys(cleaned.get("targets", ()))),
        pick_label=cleaned.get("pick_label"),
    )


def _column(
    extension: str, raw: Any, root: Mapping[str, Any], notes: list[str]
) -> tuple[str | None, tuple[str, ...]]:
    if raw is None:
        return None, ()
    try:
        cleaned = clean_against_schema(
            raw,
            resolve_pointer(root, "#/properties/column"),
            root=root,
            path="column",
            strip_additional=True,
        )
    except SchemaValidationError as err:
        field = err.path.removeprefix("column.").split("[", 1)[0]
        if field == "order":
            problem = (
                f"column order must be at most {MAX_COLUMN_ORDER} non-empty strings."
            )
        elif err.keyword == "maxLength":
            problem = f"column title must be at most {MAX_SHORT_TEXT} characters."
        else:
            problem = "column title must be a non-empty string."
        notes.append(f"Ignored the column of extension {extension}: {problem}")
        return None, ()
    if CONTROL_CHARS.search(cleaned["title"]):
        notes.append(
            f"Ignored the column of extension {extension}: "
            "column title must not contain control characters."
        )
        return None, ()
    order = tuple(dict.fromkeys(cleaned.get("order", ())))
    for entry in order:
        if CONTROL_CHARS.search(entry):
            notes.append(
                f"Ignored the column order of extension {extension}: "
                "column order entries must not contain control characters."
            )
            return str(cleaned["title"]), ()
    return str(cleaned["title"]), order


def _append_hook_notes(extension: str, hook_notes: Any, notes: list[str]) -> None:
    if isinstance(hook_notes, list) and all(isinstance(n, str) and n for n in hook_notes):
        notes.extend(f"{extension}: {n[:MAX_LONG]}" for n in hook_notes[:MAX_HOOK_NOTES])
    elif hook_notes is not None:
        notes.append(
            f"Ignored the notes of bindings of extension {extension}: "
            "notes must be a list of non-empty strings."
        )
