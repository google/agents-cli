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

"""What extensions declare in their manifests, as `hub-session/v1` lists it.

The nav entries and the hooks each extension declares. Read from the manifests
alone: no hook runs, so the page can draw the entries, and the stages an agent
has, the moment it loads. The pages behind an entry still come from the
extension's panels hook, when the person opens it.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from google.agents.cli.extension._hub_hooks import HUB_HOOK_SUFFIXES, has_hub_hook
from google.agents.cli.extension._spec import ExtensionSpec
from google.agents.cli.hub.owners import extension_owners


def extension_entries(specs: Sequence[ExtensionSpec]) -> list[dict[str, Any]]:
    """One item per `acc.entries` entry of each user-scope extension that `hub panels` would ask.

    That is an owner of an extension target (`extension_owners`) with the
    panels hook, as `panels._owner` asks: without a target it has no group
    rows, and without the hook an entry would open on nothing.
    """
    out: list[dict[str, Any]] = []
    owner_ids = {id(s) for s in extension_owners(specs, []).values()}
    for spec in specs:
        if (
            spec.scope != "user"
            or id(spec) not in owner_ids
            or not has_hub_hook(spec, ("panels",))
        ):
            continue
        for entry in spec.entries:
            placement = {"group": entry.group}
            if entry.after:
                placement["after"] = entry.after
            out.append(
                {
                    "extension": spec.name,
                    "label": spec.display_name or spec.name,
                    "mode": entry.mode,
                    "placement": placement,
                }
            )
    return out


_CAPABILITY_HOOKS: tuple[tuple[str, ...], ...] = (
    ("status",),
    ("bindings",),
    ("settings",),
)


def _declares_capability_hook(spec: ExtensionSpec) -> bool:
    """Whether `spec` declares toolbar status, bindings, or settings hooks."""
    return any(has_hub_hook(spec, suffix) for suffix in _CAPABILITY_HOOKS)


def extension_hooks(specs: Sequence[ExtensionSpec]) -> dict[str, list[str]]:
    """The hooks each eligible user-scope extension declares, by extension name.

    A hook is `hub.<name>.<suffix>` (`HUB_HOOK_SUFFIXES`), listed as the suffix
    (`agents.list`, `traces`, ...) in the order core asks for them. Lists every
    target owner (`extension_owners`) as well as user-scope extensions that
    declare `status`, `bindings`, or `settings` without owning a target (for
    example binding or overlay extensions).
    """
    owners = {s.name for s in extension_owners(specs, []).values()}
    return {
        spec.name: [
            ".".join(suffix) for suffix in HUB_HOOK_SUFFIXES if has_hub_hook(spec, suffix)
        ]
        for spec in specs
        if spec.scope == "user"
        and (spec.name in owners or _declares_capability_hook(spec))
    }


def extension_panels(specs: Sequence[ExtensionSpec]) -> dict[str, list[dict[str, Any]]]:
    """Static `acc.panels` metadata declared by user-scope extensions, by extension name.

    Read directly from manifests with no hook runs so ACC can render static extension
    tabs and bound-agent left-nav items on frame 1 without waiting for `/panels`.
    """
    out: dict[str, list[dict[str, Any]]] = {}
    for spec in specs:
        if (
            spec.scope != "user"
            or not spec.static_panels
            or not has_hub_hook(spec, ("panels",))
        ):
            continue
        entries: list[dict[str, Any]] = []
        for panel in spec.static_panels:
            placement: dict[str, str] = {"mode": panel.mode}
            if panel.mode == "agent" and panel.group:
                placement["group"] = panel.group
            if panel.mode == "agent" and panel.after:
                placement["after"] = panel.after
            entry: dict[str, Any] = {
                "extension": spec.name,
                "id": panel.id,
                "title": panel.title,
                "placement": placement,
            }
            if panel.overview:
                entry["overview"] = True
            if panel.icon:
                entry["icon"] = panel.icon
            entries.append(entry)
        if entries:
            out[spec.name] = entries
    return out
