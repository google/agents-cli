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

"""Traces of an agent that an extension serves, through its `hub.<name>.traces` hook.

`deployments traces` and `deployments trace` ask these hooks only for an agent no
flag or local repo resolves and core does not serve: a record of an extension's
target is never read by core. Only the extension that owns a record's target
(`hub/owners.py`) is asked, never one named after a core trace source, and with
no such record in the catalog no extension is asked. The hook runs
`agents-cli hub <name> traces --agent A [--trace-id ID] --fleet F --json` and prints:

- `{}` when the extension does not serve the agent: the next owner is asked.
- `trace-list/v1` for the list, or one ATIF document with `--trace-id`.
- an exit code other than 0 and a reason on stderr when it serves the agent but will
  not show it to this person. The reason becomes a note, so the agent is hidden.

The hook gets `--fleet` for each fleet its target's records name, as `hub agents
list` does. When a record names this agent, only its fleet is asked; otherwise
every fleet of the target is. Core keeps only the list's known keys: `source` is
always the extension's name and each run's `source` is `deployed`, so a hook can't
pass its runs off as core's telemetry. The hook keeps its own short cache, so a
name nobody serves does not open a connection per fleet each time. The extension
decides who may read, so core holds no client code for any of them.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import click

from google.agents.cli._contract_schema import (
    SchemaValidationError,
    clean_against_schema,
    load_contract_schema,
    resolve_pointer,
)
from google.agents.cli._credentials import ID_TOKEN_ENV
from google.agents.cli._gcp_client import GcpClient
from google.agents.cli.deployments._gcp import (
    ExtensionDeployment,
    configured_catalog_projects,
)
from google.agents.cli.deployments.pricing import Prices, price_of
from google.agents.cli.extension._hook_dispatch import HOST_ENV
from google.agents.cli.extension._hub_hooks import has_hub_hook
from google.agents.cli.extension._paths import user_config_root
from google.agents.cli.extension._spec import ExtensionSpec

TRACE_LIST_SCHEMA = "trace-list/v1"
_TRACE_LIST_SCHEMA_FILE = "trace-list-v1.schema.json"
# The `source` values core's own trace reads use; no extension named so is asked.
_CORE_SOURCES = ("cloud_trace", "bigquery", "gcs", "file", "local")


@dataclass(frozen=True)
class ServedTraces:
    """What the trace hooks answered: the document, or why nobody served it."""

    doc: dict[str, Any] | None = None
    notes: tuple[str, ...] = ()
    # The extension that answered, for the label of what it served.
    extension: str = ""


@dataclass(frozen=True)
class OwnerAnswer:
    """What the owner of an extension target said."""

    doc: dict[str, Any] | None = None
    # A stable refusal the hook printed as `{"error": {"code": "forbidden", "message": ...}}`.
    refused: str | None = None
    # The hook did not answer (timed out, could not start, exited non-zero, printed nonsense).
    failed: bool = False
    extension: str = ""


@dataclass(frozen=True)
class _HookOutcome:
    """Parsed answer from one `hub <ext> traces` hook call."""

    doc: dict[str, Any] | None = None
    refused: str | None = None
    failed: bool = False
    error_text: str | None = None
    extension: str = ""


def served_trace_list(
    client: GcpClient,
    agent: str,
    *,
    catalog_project: str | None,
    project: str | None,
    since: str | None,
    until: str | None,
    limit: int,
    extension_deployment: ExtensionDeployment | None = None,
) -> ServedTraces:
    """`trace-list/v1` for `agent` from the first extension that serves it."""
    flags = _list_flags(since=since, until=until, limit=limit)
    found = _ask(
        client,
        agent,
        flags,
        catalog_project,
        project,
        extension_deployment=extension_deployment,
    )
    doc = found.doc
    if doc is None:
        return found
    if doc.get("schema") != TRACE_LIST_SCHEMA or not isinstance(doc.get("traces"), list):
        return ServedTraces(
            notes=(*found.notes, "A trace hook did not print trace-list/v1.")
        )
    try:
        cleaned = _clean_list(doc, agent, found.extension)
    except SchemaValidationError:
        return ServedTraces(
            notes=(*found.notes, "A trace hook did not print trace-list/v1.")
        )
    return ServedTraces(cleaned, found.notes, found.extension)


def served_trace(
    client: GcpClient,
    agent: str,
    trace_id: str,
    *,
    catalog_project: str | None,
    project: str | None,
    extension_deployment: ExtensionDeployment | None = None,
) -> ServedTraces:
    """One ATIF document for `agent` from the first extension that serves it."""
    return _ask(
        client,
        agent,
        ["--trace-id", trace_id],
        catalog_project,
        project,
        extension_deployment=extension_deployment,
    )


def ask_owner(
    agent: str, target: str, fleet: str | None, flags: Sequence[str]
) -> OwnerAnswer:
    """Ask only the owner of `target`, never core or another extension.

    The caller names the row, and the hub does not check it against the person's list:
    the extension decides who may read, and answers the same for a hidden agent and a
    missing one. An empty answer is "not served" (no document, no refusal). Only the
    hook's stable refusal comes back as `refused`; any other failure is `failed`, and
    its text is dropped so a command line or path never reaches a person.
    """
    spec = _eligible_trace_owners().get(target)
    if spec is None:
        return OwnerAnswer()
    # As panels: a row with no fleet gets no ID token.
    outcome = _invoke_traces_hook(spec, agent, fleet, flags, id_token=bool(fleet))
    return OwnerAnswer(
        doc=outcome.doc,
        refused=outcome.refused,
        failed=outcome.failed,
        extension=outcome.extension,
    )


def owner_trace_list(
    agent: str,
    target: str,
    fleet: str | None,
    *,
    since: str | None,
    until: str | None,
    limit: int,
) -> OwnerAnswer:
    """`trace-list/v1` from the owner of `target`, cleaned as `served_trace_list` does."""
    flags = _list_flags(since=since, until=until, limit=limit)
    answer = ask_owner(agent, target, fleet, flags)
    doc = answer.doc
    if doc is None:
        return answer
    if doc.get("schema") != TRACE_LIST_SCHEMA or not isinstance(doc.get("traces"), list):
        return OwnerAnswer(failed=True, extension=answer.extension)
    try:
        cleaned = _clean_list(doc, agent, answer.extension)
    except SchemaValidationError:
        return OwnerAnswer(failed=True, extension=answer.extension)
    return OwnerAnswer(cleaned, extension=answer.extension)


def prepare_served_trace(
    doc: Mapping[str, Any],
    *,
    source: str,
    atif: str = "2",
    prices: Prices | None = price_of,
) -> dict[str, Any]:
    """Reprice non-reported/billed estimates and validate/normalize a served ATIF trace."""
    # Deferred: keeps `_served_traces` importable without pulling Pydantic ATIF models.
    from google.agents.cli.deployments._atif import (
        InvalidTrajectoryError,
        TrajectoryDocument,
    )

    try:
        return TrajectoryDocument.load(
            doc,
            source=source,
            bigquery_provisioned=False,
            target_version=atif,
            prices=prices,
            reprice=prices is not None,
        ).as_dict()
    except InvalidTrajectoryError as exc:
        raise click.ClickException(str(exc)) from exc


def _list_flags(*, since: str | None, until: str | None, limit: int) -> list[str]:
    flags = ["--limit", str(limit)]
    for flag, value in (("--since", since), ("--until", until)):
        if value:
            flags += [flag, value]
    return flags


def _clean_list(doc: Mapping[str, Any], agent: str, extension: str) -> dict[str, Any]:
    """Validate against `trace-list-v1.schema.json`, stripping extra keys and bad rows."""
    # Imported here: `hub` imports this package.
    from google.agents.cli.hub.runner import ParamError, id_param

    list_schema = load_contract_schema(_TRACE_LIST_SCHEMA_FILE)
    row_schema = resolve_pointer(list_schema, "#/$defs/trace")

    rows: list[dict[str, Any]] = []
    dropped = 0
    for row in doc["traces"]:
        if not isinstance(row, Mapping):
            dropped += 1
            continue
        try:
            # Core sets `source` so a hook can't label a run as anything else.
            cleaned_row = clean_against_schema(
                {**row, "source": "deployed"},
                row_schema,
                root=list_schema,
                path="trace",
            )
            id_param(cleaned_row["id"], "id")
        except (SchemaValidationError, ParamError):
            dropped += 1
            continue
        rows.append(cleaned_row)
    raw_notes = doc.get("notes")
    notes = (
        [n for n in raw_notes if isinstance(n, str)]
        if isinstance(raw_notes, list)
        else []
    )
    if dropped:
        notes.append(
            f"Dropped {dropped} trace(s) from extension {extension}: "
            "they do not match trace-list/v1 or cannot be opened by a trace route."
        )
    # Core sets `agent` and `source` to who answered, whatever the hook claims.
    # Pass an empty `traces` list so already-cleaned rows are not validated twice.
    candidate = {
        **doc,
        "schema": TRACE_LIST_SCHEMA,
        "agent": agent,
        "source": extension,
        "traces": [],
        "notes": notes,
    }
    cleaned = clean_against_schema(candidate, list_schema, path="trace_list")
    cleaned["traces"] = rows
    return cleaned


def _ask(
    client: GcpClient,
    agent: str,
    flags: Sequence[str],
    catalog_project: str | None,
    project: str | None,
    *,
    extension_deployment: ExtensionDeployment | None = None,
) -> ServedTraces:
    # Imported here: `hub` imports this package, and only this path needs the hooks.
    from google.agents.cli.hub.fleet import RecordEntry
    from google.agents.cli.hub.owners import fleets_to_ask
    from google.agents.cli.hub.records import CatalogStore

    owners = _eligible_trace_owners()
    if not owners:
        return ServedTraces()
    specs = list(dict.fromkeys(owners.values()))
    notes: list[str] = []
    records: tuple[RecordEntry, ...] = ()
    if extension_deployment is not None:
        owner = owners.get(extension_deployment.target)
        if owner is None:
            return ServedTraces()
        specs = [owner]
        records = (
            RecordEntry(
                extension_deployment.home_project or "", extension_deployment.raw
            ),
        )
    else:
        homes = configured_catalog_projects(
            explicit_catalog_project=catalog_project,
            target_project=project,
            user_config_dir=user_config_root(),
            notes=notes,
        )
        if homes:
            try:
                found = CatalogStore(client).read_records(homes, notes)
                records = tuple(RecordEntry(r.home_project, r.raw) for r in found)
            except click.ClickException as e:
                notes.append(
                    f"Did not read the catalog of {', '.join(homes)}: {e.message}"
                )
    for spec in specs:
        owned = {t for t, owner in owners.items() if owner is spec}
        mine = [e for e in records if e.raw.get("target") in owned]
        for fleet in fleets_to_ask(spec, mine, notes, agent=agent):
            outcome = _invoke_traces_hook(spec, agent, fleet, flags)
            if outcome.doc is not None:
                return ServedTraces(outcome.doc, tuple(notes), outcome.extension)
            if outcome.error_text is not None:
                notes.append(
                    f"Extension {spec.name} did not show the traces: {outcome.error_text}"
                )
            elif outcome.refused is not None or outcome.failed:
                notes.append(f"Extension {spec.name} did not show the traces.")
    return ServedTraces(notes=tuple(notes))


def _eligible_trace_owners() -> dict[str, ExtensionSpec]:
    """Extension target -> owning spec eligible to answer `hub.<name>.traces`.

    Returns empty on a remote hub without the person's ID token, and excludes
    any extension named after a core trace source or lacking a traces hook.
    """
    # Imported here: `hub` imports this package.
    from google.agents.cli.hub._tab_target import load_specs
    from google.agents.cli.hub.owners import extension_owners
    from google.agents.cli.hub.record_check import is_extension_target

    # On the team instance a hook reads as the person only with their ID token.
    if os.environ.get(HOST_ENV) == "remote" and not os.environ.get(ID_TOKEN_ENV):
        return {}
    owners = extension_owners(load_specs().extensions, [])
    return {
        target: spec
        for target, spec in owners.items()
        if is_extension_target(target)
        and is_extension_target(spec.name)
        and spec.name not in _CORE_SOURCES
        and has_hub_hook(spec, ("traces",))
    }


def _invoke_traces_hook(
    spec: ExtensionSpec,
    agent: str,
    fleet: str | None,
    flags: Sequence[str],
    *,
    id_token: bool | None = None,
) -> _HookOutcome:
    """Run `hub <ext> traces` in user scope and parse its JSON/error envelope."""
    # Imported here: `hub` imports this package.
    from google.agents.cli.extension._hook_dispatch import dispatch_extension_hook

    hook = ["hub", spec.name, "traces", "--agent", agent, *flags, "--json"]
    if fleet:
        hook = [*hook, "--fleet", fleet]
    printed: Any = dispatch_extension_hook(
        hook,
        user_scope=True,
        id_token=True if id_token is None else id_token,
    )
    if isinstance(printed, str):
        return _HookOutcome(failed=True, error_text=printed, extension=spec.name)
    if not isinstance(printed, Mapping):
        return _HookOutcome(failed=True, extension=spec.name)
    if not printed:
        return _HookOutcome(extension=spec.name)
    payload = dict(printed)
    if "error" in payload and "schema" not in payload and "steps" not in payload:
        error = payload["error"]
        if isinstance(error, Mapping) and error.get("code") == "forbidden":
            message = error.get("message")
            return _HookOutcome(
                refused=message if isinstance(message, str) else "",
                extension=spec.name,
            )
        return _HookOutcome(failed=True, extension=spec.name)
    return _HookOutcome(doc=payload, extension=spec.name)
