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

"""Registry and evaluator for `SourceDeclaration`s (`source-status/v1`)."""

from __future__ import annotations

import contextvars
import re
from collections.abc import Collection, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from google.agents.cli.hub.contracts.sources import (
    SourceDeclaration,
    SourceRequirement,
    SourceScope,
    SourceStatus,
    SourceStatusEntry,
)
from google.agents.cli.hub.sources._probe import ProbeClient
from google.agents.cli.hub.sources.builtins import builtin_sources

if TYPE_CHECKING:
    from google.agents.cli.extension._spec import ExtensionSpec

SOURCE_STATUS_SCHEMA = "source-status/v1"
_SOURCE_ID_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
_MAX_NOTE_LEN = 500
_MAX_WORKERS = 6


@runtime_checkable
class _StatusAwareSource(Protocol):
    def check_with_status(
        self, scope: SourceScope
    ) -> tuple[Sequence[SourceRequirement], SourceStatus | None, str | None]: ...


class SourceRegistry:
    """Ordered registry of `SourceDeclaration` instances."""

    def __init__(self, sources: Iterable[SourceDeclaration] = ()) -> None:
        self._sources: dict[str, SourceDeclaration] = {}
        for source in sources:
            self.register(source)

    def register(self, source: SourceDeclaration, *, replace: bool = False) -> None:
        """Register `source` under `source.source_id`."""
        source_id = source.source_id
        if not _SOURCE_ID_RE.fullmatch(source_id):
            raise ValueError(
                f"Invalid source_id {source_id!r}; must match {_SOURCE_ID_RE.pattern}."
            )
        if source_id in self._sources and not replace:
            raise ValueError(f"Source {source_id!r} is already registered.")
        self._sources[source_id] = source

    def get(self, source_id: str) -> SourceDeclaration | None:
        return self._sources.get(source_id)

    def sources(self) -> tuple[SourceDeclaration, ...]:
        return tuple(self._sources.values())

    def ids(self) -> tuple[str, ...]:
        return tuple(self._sources.keys())


def default_registry(
    probe: ProbeClient | None = None,
    *,
    extensions: Sequence[ExtensionSpec] = (),
) -> SourceRegistry:
    """Return a `SourceRegistry` pre-populated with core built-in and extension sources."""
    sources: list[SourceDeclaration] = list(builtin_sources(probe))
    if extensions:
        from google.agents.cli.hub.sources.extensions import (
            extension_source_declarations,
        )

        sources.extend(extension_source_declarations(extensions))
    return SourceRegistry(sources)


def evaluate_source(
    source: SourceDeclaration,
    scope: SourceScope,
    *,
    off_sources: Collection[str] = (),
) -> SourceStatusEntry:
    """Check one `SourceDeclaration` under `scope` and build its `SourceStatusEntry`."""
    kind = getattr(source, "kind", None)
    dynamic_catalog = getattr(source, "dynamic_catalog", None)
    raw_measures = getattr(source, "measures", None)
    measures = tuple(raw_measures) if raw_measures is not None else None

    if source.source_id in off_sources:
        return SourceStatusEntry(
            id=source.source_id,
            label=source.label,
            category=source.category,
            status="off",
            feeds=tuple(source.feeds),
            requirements=(),
            note="Disabled in hub configuration.",
            kind=kind,
            dynamic_catalog=dynamic_catalog,
            measures=measures,
        )

    forced: SourceStatus | None = None
    note: str | None = None
    try:
        if isinstance(source, _StatusAwareSource):
            raw_reqs, forced, note = source.check_with_status(scope)
        else:
            raw_reqs = source.check_requirements(scope)
    except Exception as exc:  # External SourceDeclarations may raise on probe failures.
        return SourceStatusEntry(
            id=source.source_id,
            label=source.label,
            category=source.category,
            status="unavailable",
            feeds=tuple(source.feeds),
            requirements=(),
            note=_bound_note(f"{type(exc).__name__}: {exc}"),
            kind=kind,
            dynamic_catalog=dynamic_catalog,
            measures=measures,
        )
    reqs = tuple(raw_reqs)

    status = _resolve_status(reqs, forced)
    bounded_note = _bound_note(note)
    return SourceStatusEntry(
        id=source.source_id,
        label=source.label,
        category=source.category,
        status=status,
        feeds=tuple(source.feeds),
        requirements=reqs,
        note=bounded_note,
        kind=kind,
        dynamic_catalog=dynamic_catalog,
        measures=measures,
    )


def collect_source_status(
    scope: SourceScope,
    *,
    registry: SourceRegistry | None = None,
    off_sources: Collection[str] = (),
    probe: ProbeClient | None = None,
    notes: Sequence[str] = (),
    extensions: Sequence[ExtensionSpec] = (),
) -> dict[str, Any]:
    """Evaluate every source in `registry` and return a `source-status/v1` document."""
    active_probe = probe or ProbeClient()
    active_registry = registry or default_registry(active_probe, extensions=extensions)
    sources_list = active_registry.sources()

    out_notes = list(notes)
    signed_in, sign_in_note = active_probe.check_signed_in()
    if not signed_in and sign_in_note and sign_in_note not in out_notes:
        out_notes.append(sign_in_note)

    if len(sources_list) <= 1:
        entries = [
            evaluate_source(src, scope, off_sources=off_sources) for src in sources_list
        ]
    else:
        with ThreadPoolExecutor(max_workers=min(_MAX_WORKERS, len(sources_list))) as pool:
            eval_futures = [
                pool.submit(
                    lambda ctx, s: ctx.run(
                        evaluate_source, s, scope, off_sources=off_sources
                    ),
                    contextvars.copy_context(),
                    src,
                )
                for src in sources_list
            ]
            entries = [f.result() for f in eval_futures]

    project = scope.project or (
        scope.catalog_projects[0] if scope.catalog_projects else None
    )
    return {
        "schema": SOURCE_STATUS_SCHEMA,
        "project": project,
        "sources": [entry.to_dict() for entry in entries],
        "notes": out_notes,
    }


def _resolve_status(
    reqs: tuple[SourceRequirement, ...], forced: SourceStatus | None
) -> SourceStatus:
    if forced is not None:
        return forced
    if all(r.satisfied for r in reqs):
        return "ready"
    unsatisfied = [r for r in reqs if not r.satisfied]
    if all(r.kind == "iam_role" for r in unsatisfied):
        return "no_access"
    return "needs_setup"


def _bound_note(note: str | None) -> str | None:
    if not note:
        return None
    cleaned = " ".join(note.split())
    if len(cleaned) <= _MAX_NOTE_LEN:
        return cleaned
    return f"{cleaned[: _MAX_NOTE_LEN - 1]}\u2026"
