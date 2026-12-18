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

"""Which installed extension answers for each extension target.

Rows, tabs, actions and traces of an extension target go to that one extension
only, so a second extension can't answer for another's fleet, see its fleet
address or get the person's ID token for it.
"""

from __future__ import annotations

import contextvars
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from google.agents.cli._targets import is_core_target
from google.agents.cli.extension._hook_dispatch import HookRunner
from google.agents.cli.extension._hub_hooks import has_hub_hook
from google.agents.cli.extension._shared_sets import extension_set
from google.agents.cli.extension._spec import ExtensionSpec
from google.agents.cli.hub.freshness import Freshness, extension_freshness
from google.agents.cli.hub.record_check import (
    TARGETS,
    extension_targets,
    is_extension_target,
)

if TYPE_CHECKING:
    from google.agents.cli.hub.fleet import RecordEntry

# Hooks run at once per read; the route caps reads at once per instance.
PARALLEL = 4
# Fleets asked at most per read. With PARALLEL hooks of 20 s each, a full read
# takes three rounds (60 s) plus the catalog listing, inside the child's 120 s.
MAX_ASKS = 12


@dataclass(frozen=True)
class HookAsk:
    """One hook invocation target for fleet fan-out."""

    extension: str
    label: str
    fleet: str | None
    args: tuple[str, ...]


def extension_owners(
    specs: Sequence[ExtensionSpec], notes: list[str]
) -> dict[str, ExtensionSpec]:
    """The one extension that answers for each extension target.

    Only user-scope extensions with a `hub.<name>` command answer, as only they
    return rows. A target named after such an extension is that extension's. An
    `acc.serves.targets` alias claims only a target no such extension is named
    after (one that can't own a target never blocks it); when two aliases claim
    one, the first in load order wins.
    """
    candidates: list[ExtensionSpec] = []
    for spec in specs:
        if spec.scope != "user" or not _has_hub_command(spec):
            continue
        if not is_extension_target(spec.name):
            notes.append(
                f"Skipped extension {spec.name}: its name must be a lowercase "
                f"target name that is not one of local, {', '.join(TARGETS)}."
            )
            continue
        candidates.append(spec)
    owners = {spec.name: spec for spec in candidates}
    # Only a name that could own a target takes it from an alias.
    named = set(owners)
    for spec in candidates:
        for target in spec.serves_targets:
            if not is_extension_target(target) or target == spec.name:
                continue
            if target in named:
                notes.append(
                    f"Extension {spec.name} serves target {target}, which extension "
                    f"{target} is named after; extension {target} answers for it."
                )
                continue
            first = owners.setdefault(target, spec)
            if first is not spec:
                notes.append(
                    f"Extension {spec.name} also serves target {target}; "
                    f"extension {first.name} answers for it."
                )
    return owners


def has_evals_hook(spec: ExtensionSpec) -> bool:
    """Whether `spec` declares its own `hub.<name>.evals` hook."""
    return has_hub_hook(spec, ("evals",))


def evals_contributor(
    owners: Mapping[str, ExtensionSpec], extension: str
) -> ExtensionSpec | None:
    """The extension `hub.yaml` names as an agent's eval source, when it may answer.

    Only a user-scope extension whose own `hub.<name>` is installed (one that
    `extension_owners` keeps under its own name) and that declares the evals hook.
    """
    spec = owners.get(extension)
    if spec is None or spec.name != extension or not has_evals_hook(spec):
        return None
    return spec


def _has_hub_command(spec: ExtensionSpec) -> bool:
    return any(c.name == f"hub.{spec.name}" for c in spec.commands)


def hook_extensions(
    specs: Iterable[ExtensionSpec], suffix: tuple[str, ...]
) -> list[ExtensionSpec]:
    """The extensions that contribute `hub.<name>` and `hub.<name>.<suffix>`, once each."""
    found: dict[str, ExtensionSpec] = {}
    for spec in specs:
        if has_hub_hook(spec, suffix):
            found.setdefault(spec.name, spec)
    return list(found.values())


def user_hook_extension(
    extension: str, specs: Sequence[ExtensionSpec], suffix: tuple[str, ...]
) -> ExtensionSpec | None:
    """The user-scope extension `extension` when it declares `hub.<ext>.<suffix>`."""
    for spec in specs:
        if spec.scope == "user" and spec.name == extension and has_hub_hook(spec, suffix):
            return spec
    return None


def fleets_to_ask(
    spec: ExtensionSpec,
    records: Sequence[RecordEntry],
    notes: list[str],
    agent: str | None = None,
) -> list[str | None]:
    """One call per record whose target the extension owns, each with its fleet.

    With `agent`, a record that names it narrows the calls to its own fleets; with no
    such record every fleet is asked, as the agent may not be in the catalog.
    """
    owned = extension_targets(spec.name, spec.serves_targets)
    mine = [e for e in records if e.raw.get("target") in owned]
    named = [e for e in mine if e.raw.get("agent") == agent]
    asked: list[str | None] = []
    for entry in named if agent and named else mine:
        fleet = entry.raw.get("fleet")
        fleet = fleet if isinstance(fleet, str) and fleet else None
        # A record may only name a fleet in its own project; anything else is ignored.
        if fleet and fleet.split("/")[0] != entry.home:
            notes.append(
                f"Ignored fleet {fleet} of {entry.raw.get('agent')}: it is not in "
                f"project {entry.home}, the project of the catalog that names it."
            )
            continue
        if fleet not in asked:
            asked.append(fleet)
    return asked


def fleet_hook_asks(
    specs: Sequence[ExtensionSpec],
    suffix: tuple[str, ...],
    records: Sequence[RecordEntry],
    notes: list[str],
    build_args: Callable[[str, str | None], Sequence[str]],
) -> list[HookAsk]:
    """Build one `HookAsk` per fleet for fleet extensions, or one without a fleet for others."""
    owners = extension_owners(specs, [])
    asks: list[HookAsk] = []
    for spec in specs:
        if spec.scope != "user" or not has_hub_hook(spec, suffix):
            continue
        label = spec.display_name or spec.name
        owned = {t for t, owner in owners.items() if owner is spec}
        mine = [e for e in records if e.raw.get("target") in owned]
        # It serves fleets when its manifest names targets or the catalog has a
        # record of one of its targets; otherwise it applies to core's agents.
        if not spec.serves_targets and not mine:
            asks.append(
                HookAsk(spec.name, label, None, tuple(build_args(spec.name, None)))
            )
            continue
        # A fleet extension's rows land only on its own fleets' rows, so it is never
        # asked without one: no record, or only fleets it may not read, means no call.
        asks.extend(
            HookAsk(spec.name, label, fleet, tuple(build_args(spec.name, fleet)))
            for fleet in fleets_to_ask(spec, mine, notes)
            if fleet
        )
    return asks


def fan_out_hooks(
    asks: Sequence[HookAsk],
    run_hook: HookRunner,
    notes: list[str],
    *,
    max_asks: int = MAX_ASKS,
    parallel: int = PARALLEL,
    cap_note: Callable[[int, int], str] | None = None,
) -> list[tuple[HookAsk, Any]]:
    """Run up to `max_asks` hook calls (in parallel when `parallel > 1`), preserving order."""
    selected = list(asks)
    if len(selected) > max_asks:
        if cap_note is not None:
            notes.append(cap_note(max_asks, len(selected)))
        selected = selected[:max_asks]
    if not selected:
        return []
    if parallel <= 1 or len(selected) == 1:
        return [(ask, run_hook(ask.args)) for ask in selected]
    with ThreadPoolExecutor(max_workers=min(parallel, len(selected))) as pool:
        # Each worker gets the caller's context, so the hooks share its extension set.
        futures = [
            pool.submit(contextvars.copy_context().run, run_hook, ask.args)
            for ask in selected
        ]
        return [
            (ask, future.result()) for ask, future in zip(selected, futures, strict=True)
        ]


def applicable_actions_hooks(
    specs: Sequence[ExtensionSpec], target: str | None
) -> list[ExtensionSpec]:
    """The extensions whose `hub.<name>.actions` hook applies to a row of `target`.

    An extension target asks only its owner (`extension_owners`). A core target
    skips target-scoped extensions (those declaring `acc.serves.targets` or
    `hub.<name>.agents.list`). With no target every extension with the hook is
    asked, as from a terminal.
    """
    hooked = hook_extensions(specs, ("actions",))
    if not _is_core_target(target):
        return _owner_or_all(hooked, specs, target)
    return [spec for spec in hooked if not _is_target_scoped(spec)]


def applicable_tabs_hooks(
    specs: Sequence[ExtensionSpec], target: str | None, driver: str | None
) -> list[ExtensionSpec]:
    """The extensions whose `hub.<name>.tabs` hook applies to a row of `target` and `driver`.

    As `applicable_actions_hooks`, except that on a core target an extension that
    declares `acc.serves.drivers` is asked only for a matching driver.
    """
    hooked = hook_extensions(specs, ("tabs",))
    if not _is_core_target(target):
        return _owner_or_all(hooked, specs, target)
    return [
        spec
        for spec in hooked
        if (
            bool(driver and driver in spec.serves_drivers)
            if spec.serves_drivers
            else not _is_target_scoped(spec)
        )
    ]


def _is_core_target(target: str | None) -> bool:
    return is_core_target(target)


def _owner_or_all(
    hooked: list[ExtensionSpec], specs: Sequence[ExtensionSpec], target: str | None
) -> list[ExtensionSpec]:
    """An extension target's owner alone; with no target, every extension with the hook."""
    if not is_extension_target(target):
        return hooked
    owner = extension_owners(specs, []).get(str(target))
    return [spec for spec in hooked if spec is owner]


def _is_target_scoped(spec: ExtensionSpec) -> bool:
    return bool(spec.serves_targets) or has_hub_hook(spec, ("agents", "list"))


def route_extension_freshness(
    base: Freshness,
    user_config_dir: Path | None,
    *,
    hook: str,
    extension: str | None = None,
    target: str | None = None,
) -> Freshness:
    """Resolve `base` freshness with an extension's `acc.cache_max_age.<hook>` hint."""
    specs = extension_set(None, user_config_dir).extensions
    ext_name = extension
    if ext_name is None and is_extension_target(target):
        owner = extension_owners(specs, []).get(str(target))
        ext_name = owner.name if owner is not None else None
    if ext_name is not None:
        return extension_freshness(base, specs, ext_name, hook)
    if base.ttl_seconds <= 0:
        return base
    # Core targets decorated by binding extensions (e.g. agent-channels) inherit the
    # shortest declared `acc.cache_max_age.<hook>` across applicable decorators.
    candidates: list[ExtensionSpec] = []
    if hook == "panels":
        candidates = [
            s
            for s in specs
            if s.scope == "user"
            and has_hub_hook(s, ("bindings",))
            and has_hub_hook(s, ("panels",))
        ]
    elif hook == "actions":
        candidates = applicable_actions_hooks(specs, target)
    overrides = [
        ttl for spec in candidates if (ttl := spec.cache_max_age.get(hook)) is not None
    ]
    if not overrides:
        return base
    return base.lasting(max(5, min(300, min(overrides))))
