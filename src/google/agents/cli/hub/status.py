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

"""An extension's toolbar popup status, as `extension-status/v1`.

An extension offers toolbar status by contributing `hub.<name>.status` next to
`hub.<name>`, which prints `items[]` and `notes[]` for `[--fleet F] --json`
(`extension-status-v1.schema.json`). Unlike `agents.list` or `panels`, any
installed user-scope extension (whether it owns catalog targets, binds core
agents, or overlays) may declare `hub.<name>.status`.

Core validates every item and note into `extension-status/v1`: a malformed item
or failed hook becomes a note (and `unread` when the hook produced no answer),
never an error that breaks ACC.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from google.agents.cli._contract_schema import (
    SchemaValidationError,
    clean_against_schema,
    load_contract_schema,
    resolve_pointer,
)
from google.agents.cli.extension._hook_dispatch import HookRunner
from google.agents.cli.extension._spec import ExtensionSpec
from google.agents.cli.hub.action_text import CONTROL_CHARS
from google.agents.cli.hub.owners import user_hook_extension
from google.agents.cli.hub.unread import unread_entry

EXTENSION_STATUS_SCHEMA = "extension-status/v1"
_STATUS_SCHEMA_FILE = "extension-status-v1.schema.json"
STATUS_LEVELS = ("ok", "warn", "error", "off")
MAX_ITEMS = 50
MAX_HOOK_NOTES = 5
MAX_ITEM_ID = 128
MAX_LABEL = 80
MAX_HEADLINE = 240
MAX_BADGE = 40
MAX_PANEL_ID = 40
MAX_FLEET = 512
MAX_NOTE = 500
_TEXT_LIMITS = {
    "id": MAX_ITEM_ID,
    "label": MAX_LABEL,
    "headline": MAX_HEADLINE,
    "fleet": MAX_FLEET,
    "badge": MAX_BADGE,
}


@dataclass(frozen=True)
class StatusItem:
    """One item or fleet status entry in `extension-status/v1`."""

    id: str
    label: str
    level: str
    headline: str
    fleet: str | None = None
    badge: str | None = None
    panel: str | None = None

    def wire(self) -> dict[str, Any]:
        """Serialize as a `statusItem` matching `extension-status-v1.schema.json`."""
        item: dict[str, Any] = {
            "id": self.id,
            "label": self.label,
            "level": self.level,
            "headline": self.headline,
        }
        if self.fleet is not None:
            item["fleet"] = self.fleet
        if self.badge is not None:
            item["badge"] = self.badge
        if self.panel is not None:
            item["panel"] = self.panel
        return item


@dataclass(frozen=True)
class ExtensionStatus:
    """Validated `extension-status/v1` response for one extension."""

    extension: str
    items: tuple[StatusItem, ...] = ()
    notes: tuple[str, ...] = ()
    unread: tuple[dict[str, Any], ...] = ()

    def document(self) -> dict[str, Any]:
        """Return the document as `extension-status/v1`."""
        return {
            "schema": EXTENSION_STATUS_SCHEMA,
            "extension": self.extension,
            "items": [item.wire() for item in self.items],
            "notes": list(self.notes),
            **({"unread": list(self.unread)} if self.unread else {}),
        }


def read_extension_status(
    extension: str,
    specs: Sequence[ExtensionSpec],
    run_hook: HookRunner,
    *,
    fleet: str | None = None,
) -> ExtensionStatus:
    """Run `hub.<extension>.status` if installed in user scope and validate `extension-status/v1`."""
    spec = user_hook_extension(extension, specs, ("status",))
    if spec is None:
        return ExtensionStatus(extension)
    args = ["hub", extension, "status", *(["--fleet", fleet] if fleet else []), "--json"]
    printed = run_hook(args)
    if isinstance(printed, str):
        return ExtensionStatus(
            extension,
            notes=(f"Skipped the status of extension {extension}: {printed}",),
            unread=(unread_entry(spec, fleet, printed),),
        )
    notes: list[str] = []
    items = _parse_items(extension, printed, notes, asked_fleet=fleet)
    return ExtensionStatus(extension, tuple(items), tuple(notes))


def _parse_items(
    extension: str,
    printed: Any,
    notes: list[str],
    *,
    asked_fleet: str | None,
) -> list[StatusItem]:
    if printed == {}:
        return []
    skipped = f"Skipped the status of extension {extension}:"
    if not isinstance(printed, dict):
        notes.append(f"{skipped} expected an object with items.")
        return []
    if "schema" in printed and printed["schema"] != EXTENSION_STATUS_SCHEMA:
        notes.append(f"{skipped} expected {EXTENSION_STATUS_SCHEMA}.")
        return []
    raw_items = printed.get("items")
    if not isinstance(raw_items, list):
        notes.append(f"{skipped} items must be a list.")
        return []

    root = load_contract_schema(_STATUS_SCHEMA_FILE)
    item_schema = resolve_pointer(root, "#/$defs/statusItem")

    items: list[StatusItem] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_items):
        entry, problem = _validate_item(
            raw, item_schema, root, seen, asked_fleet=asked_fleet
        )
        if problem or entry is None:
            notes.append(f"Skipped item {index} of extension {extension}: {problem}")
            continue
        seen.add(entry["id"])
        items.append(
            StatusItem(
                id=entry["id"],
                label=entry["label"],
                level=entry["level"],
                headline=entry["headline"],
                fleet=entry.get("fleet"),
                badge=entry.get("badge"),
                panel=entry.get("panel"),
            )
        )
    if len(items) > MAX_ITEMS:
        notes.append(
            f"Extension {extension} lists more status items than ACC shows: "
            f"the first {MAX_ITEMS} of {len(items)}."
        )
        items = items[:MAX_ITEMS]

    hook_notes = printed.get("notes")
    if hook_notes is not None:
        if not isinstance(hook_notes, list):
            notes.append(
                f"Ignored the notes of extension {extension}: "
                "notes must be a list of strings."
            )
        else:
            valid_notes = [n for n in hook_notes if _is_text(n, MAX_NOTE)]
            notes.extend(f"{extension}: {n}" for n in valid_notes[:MAX_HOOK_NOTES])
    return items


def _validate_item(
    raw: Any,
    item_schema: Any,
    root: Any,
    seen: set[str],
    *,
    asked_fleet: str | None,
) -> tuple[dict[str, Any] | None, str | None]:
    candidate = raw
    if isinstance(raw, dict):
        # Optional fields explicitly sent as null are treated as absent.
        candidate = {
            k: v
            for k, v in raw.items()
            if not (k in ("fleet", "badge", "panel") and v is None)
        }
    try:
        entry = clean_against_schema(
            candidate, item_schema, root=root, path="item", strip_additional=False
        )
    except SchemaValidationError as err:
        return None, _format_item_error(err)
    for field, limit in _TEXT_LIMITS.items():
        if field in entry and not _is_text(entry[field], limit):
            return (
                None,
                f"{field} must be plain text on one line of at most {limit} characters.",
            )
    item_id = entry["id"]
    if item_id in seen:
        return None, f"id {item_id} is used twice."
    fleet = entry.get("fleet")
    if fleet is not None and asked_fleet is not None and fleet != asked_fleet:
        return None, f"its fleet must be {asked_fleet}, the fleet it was asked about."
    return entry, None


def _format_item_error(err: SchemaValidationError) -> str:
    if err.path == "item" and err.keyword == "type":
        return "expected an object."
    if err.keyword == "additionalProperties":
        return f"a status item has no field {', '.join(err.unknown_keys)}."
    field = err.path.removeprefix("item.")
    if field == "level":
        return f"level must be one of {', '.join(STATUS_LEVELS)}."
    if field == "panel":
        return (
            "panel must be kebab-case (lowercase letters, digits and single hyphens), "
            f"at most {MAX_PANEL_ID} characters."
        )
    limit = _TEXT_LIMITS.get(field)
    if limit is not None:
        return f"{field} must be plain text on one line of at most {limit} characters."
    return f"invalid {field}."


def _is_text(value: Any, limit: int) -> bool:
    """Plain text on one line: no control, bidi or zero-width characters, at most `limit` code points."""
    return (
        isinstance(value, str)
        and 0 < len(value) <= limit
        and not CONTROL_CHARS.search(value)
    )
