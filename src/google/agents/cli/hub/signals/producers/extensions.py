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

"""Extension signals: the `hub.<ext>.signals` hook, or legacy row attention until it adopts it.

Each user-scope extension that declares `hub.<ext>.signals`
(`signals-hook.schema.json`) is one source named after it. One that serves
fleets (its manifest's `acc.serves.targets`, or rows that carry a fleet) is
asked once per fleet its rows name, with `--fleet`, and never without one; any
other once, without a fleet. Core keeps only the signals that fit the schema,
with one note per answer counting what it drops, prefixes each id with the
extension's name (so no extension can reach another source's state) and stamps
`source`. A hook that cannot answer is `unread`.

An extension without the hook keeps working through its rows:
`attention: true | "<reason>"` on an agents-list/v1 row it returned becomes a
`<ext>.attention` signal. Core never evaluates an extension's facts.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any
from urllib.parse import quote

from google.agents.cli._contract_schema import (
    SchemaValidationError,
    clean_against_schema,
    load_contract_schema,
    resolve_pointer,
)
from google.agents.cli.extension._hub_hooks import has_hub_hook
from google.agents.cli.hub.contracts import (
    SignalLinks,
    SignalProducer,
    SignalRecord,
    SignalScope,
)
from google.agents.cli.hub.owners import MAX_ASKS, HookAsk, fan_out_hooks
from google.agents.cli.hub.signals.base import (
    MAX_REASON,
    MAX_TITLE,
    StaticProducer,
    agent_route,
    https_url,
    one_line,
)
from google.agents.cli.hub.signals.context import ProducerContext, iso, signal_id
from google.agents.cli.hub.signals.validate import (
    MAX_HOOK_SIGNALS,
    SIGNALS_HOOK_SCHEMA_FILE,
    hook_notes,
    hook_signal,
)
from google.agents.cli.hub.unread import unread_of

_KIND_PART = re.compile(r"[^a-z0-9_-]+")


class ExtensionProducer(StaticProducer):
    """One extension's signals, from its hook or, without one, its rows' attention."""

    category = "reliability"
    # An extension's signals span categories, so its source summary names none.
    summary_category = None

    def __init__(
        self,
        context: ProducerContext,
        name: str,
        label: str,
        *,
        hook: bool,
        serves_fleets: bool,
        emits_kinds: frozenset[str] | None = None,
        emits_classes: frozenset[str] | None = None,
        ttl_seconds: float | None = None,
    ) -> None:
        self._context = context
        self.source_id = name
        self._label = label
        self._hook = hook
        self._serves_fleets = serves_fleets
        self.emits_kinds = emits_kinds
        self.emits_classes = emits_classes
        self.ttl_seconds = ttl_seconds
        self.notes: list[str] = []
        self.unread: list[dict[str, Any]] = []

    def poll(self, scope: SignalScope) -> Sequence[SignalRecord]:
        rows = [
            r
            for r in self._context.rows
            if r.get("extension") == self.source_id
            and (not scope.agents or r.get("agent") in scope.agents)
        ]
        if not self._hook:
            now = iso(self._context.now)
            return [
                _legacy(row, self.source_id, self._label, now)
                for row in rows
                if _attention(row) is not None
            ]
        return self._ask(rows)

    def _ask(self, rows: Sequence[Mapping[str, Any]]) -> list[SignalRecord]:
        run_hook = self._context.run_hook
        if run_hook is None:
            return []
        fleets: list[str | None] = list(
            dict.fromkeys(
                str(r["fleet"])
                for r in rows
                if isinstance(r.get("fleet"), str) and r["fleet"]
            )
        )
        if not fleets and not self._serves_fleets:
            fleets = [None]
        asks = [
            HookAsk(
                self.source_id,
                self._label,
                fleet,
                (
                    "hub",
                    self.source_id,
                    "signals",
                    *(("--fleet", fleet) if fleet else ()),
                    "--json",
                ),
            )
            for fleet in fleets
        ]
        results = fan_out_hooks(
            asks,
            run_hook,
            self.notes,
            max_asks=MAX_ASKS,
            parallel=1,
            cap_note=lambda limit, total: (
                f"Asked extension {self.source_id} about the first {limit} of "
                f"{total} fleets for signals."
            ),
        )
        records: list[SignalRecord] = []
        for ask, printed in results:
            records += self._parse(printed, ask.fleet)
        return records

    def _parse(self, printed: Any, fleet: str | None) -> list[SignalRecord]:
        ext = self.source_id
        skipped = f"Skipped the signals of extension {ext}"
        if fleet:
            skipped += f" for {fleet}"
        if isinstance(printed, str):
            self.notes.append(f"{skipped}: {printed}")
            self.unread.append(unread_of(ext, self._label, fleet, printed or "no answer"))
            return []
        if printed == {}:
            return []
        if not isinstance(printed, Mapping) or not isinstance(
            printed.get("signals"), list
        ):
            self.notes.append(f"{skipped}: expected an object with a signals list.")
            return []
        # Validate the answer envelope via schema while keeping per-signal dropping below.
        root = load_contract_schema(SIGNALS_HOOK_SCHEMA_FILE)
        answer_schema = resolve_pointer(root, "#/$defs/answer")
        envelope = {
            **printed,
            "signals": [],
        }
        if envelope.get("notes") is None:
            envelope.pop("notes", None)
        try:
            clean_against_schema(
                envelope, answer_schema, root=root, path="answer", strip_additional=False
            )
        except SchemaValidationError as err:
            if err.keyword == "additionalProperties":
                self.notes.append(f"{skipped}: unknown field {err.unknown_keys[0]}.")
                return []
            _, problem = hook_notes(printed.get("notes"))
            self.notes.append(f"{skipped}: {problem}.")
            return []
        notes, _ = hook_notes(printed.get("notes"))
        self.notes += [f"{self._label}: {n}" for n in notes]
        raw_signals = printed["signals"]
        if len(raw_signals) > MAX_HOOK_SIGNALS:
            self.notes.append(
                f"Kept the first {MAX_HOOK_SIGNALS} of {len(raw_signals)} signals "
                f"of extension {ext}."
            )
            raw_signals = raw_signals[:MAX_HOOK_SIGNALS]
        now = iso(self._context.now)
        kept: list[SignalRecord] = []
        dropped, first = 0, None
        for raw in raw_signals:
            record, why = hook_signal(raw, ext, now)
            if record is None:
                dropped += 1
                first = first or why
                continue
            kept.append(_namespaced(record, ext))
        if dropped:
            self.notes.append(
                f"Dropped {dropped} signal{'s' if dropped != 1 else ''} of extension "
                f"{ext}; the first: {first}."
            )
        return kept


def _namespaced(record: SignalRecord, ext: str) -> SignalRecord:
    return replace(record, id=signal_id(ext, record.id))


def _attention(row: Mapping[str, Any]) -> str | None:
    """The row's legacy attention reason ("" for a bare `true`), or None without one."""
    value = row.get("attention")
    if value is True:
        return ""
    if isinstance(value, str) and value.strip():
        return value
    return None


def kind_prefix(extension: str) -> str:
    """The extension's name as the first part of a signals/v1 kind."""
    part = _KIND_PART.sub("-", extension.lower()).strip("-_")
    if not part or not part[0].isalpha():
        part = f"ext-{part}" if part else "ext"
    return part[:60]


def _legacy_fix_route(row: Mapping[str, Any], agent: str) -> str:
    if row.get("kind") in ("group", "fleet"):
        target = row.get("target")
        fleet = row.get("fleet")
        if (
            isinstance(target, str)
            and target.strip()
            and isinstance(fleet, str)
            and fleet.strip()
        ):
            return f"/groups/{quote(target, safe='')}/{quote(fleet, safe='')}"
    return agent_route(agent)


def _legacy(row: Mapping[str, Any], ext: str, label: str, now: str) -> SignalRecord:
    agent = str(row["agent"])
    raw_attention = _attention(row)
    missing_role = row.get("missing_role_hint")
    role_text = (
        f"Missing {missing_role.strip()}"
        if isinstance(missing_role, str) and missing_role.strip()
        else ""
    )
    reason = raw_attention or role_text or f"{label} flagged {agent} for attention."
    env = row.get("env")
    kind = f"{kind_prefix(ext)}.attention"
    return SignalRecord(
        id=signal_id(kind, agent, row.get("fleet") or env or row.get("where")),
        agent=agent,
        env=env if isinstance(env, str) and env else None,
        category="reliability",
        kind=kind,
        severity="medium",
        title=one_line(f"{agent} needs attention", MAX_TITLE),
        reason=one_line(reason, MAX_REASON),
        links=SignalLinks(
            fix_route=_legacy_fix_route(row, agent),
            console_url=https_url(row.get("console_url")),
        ),
        source=ext,
        first_seen=now,
        last_seen=now,
    )


def producers(context: ProducerContext) -> Sequence[SignalProducer]:
    specs = {s.name: s for s in context.extensions if s.scope == "user"}
    hooked = {name for name, spec in specs.items() if has_hub_hook(spec, ("signals",))}
    flagged = [
        str(r["extension"])
        for r in context.rows
        if isinstance(r.get("extension"), str)
        and isinstance(r.get("agent"), str)
        and _attention(r) is not None
    ]
    names = list(dict.fromkeys([*sorted(hooked), *flagged]))
    out: list[SignalProducer] = []
    for name in names:
        spec = specs.get(name)
        label = (spec.display_name or spec.name) if spec else _label_of(context, name)
        declared_kinds = spec.signals.kinds if spec else ()
        declared_classes = spec.signals.classes if spec else ()
        has_signal_filter = bool(declared_kinds or declared_classes)
        out.append(
            ExtensionProducer(
                context,
                name,
                label,
                hook=name in hooked,
                serves_fleets=bool(spec and spec.serves_targets),
                emits_kinds=frozenset(declared_kinds) if has_signal_filter else None,
                emits_classes=(
                    frozenset(declared_classes) if has_signal_filter else None
                ),
                ttl_seconds=spec.signals.ttl_seconds if spec else None,
            )
        )
    return out


def _label_of(context: ProducerContext, name: str) -> str:
    for row in context.rows:
        label = row.get("extension_label")
        if row.get("extension") == name and isinstance(label, str) and label:
            return label
    return name
