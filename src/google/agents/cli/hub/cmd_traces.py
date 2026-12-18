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

"""agents-cli hub traces."""

from __future__ import annotations

import re
from typing import Any

import click

from google.agents.cli._output import emit
from google.agents.cli.deployments._served_traces import (
    OwnerAnswer,
    ask_owner,
    owner_trace_list,
    prepare_served_trace,
)

NOT_FOUND = "This agent's traces are not available to you."
REFUSED = "This agent's traces are not shown to you."
FAILED = "The traces could not be read. Try again in a moment."
_PLAIN = re.compile(r"[^\x00-\x1f\x7f/\\]{1,200}")


def _plain(message: str) -> str:
    """The hook's refusal when it is one plain sentence: no command line, path, URL or control character."""
    ok = (
        _PLAIN.fullmatch(message) and "agents-cli" not in message and "://" not in message
    )
    return message if ok else REFUSED


def _error(code: str, message: str) -> dict[str, Any]:
    return {"error": {"code": code, "message": message}}


def _answer(answer: OwnerAnswer, doc: dict[str, Any] | None) -> dict[str, Any]:
    if answer.failed:
        raise click.ClickException(FAILED)
    if answer.refused is not None:
        return _error("forbidden", _plain(answer.refused))
    return doc if doc is not None else _error("not_found", NOT_FOUND)


@click.command("traces")
@click.option("--agent", required=True, help="Agent name, as hub agents list shows it.")
@click.option(
    "--target",
    required=True,
    help="The agent's row target, as hub agents list shows it. Only the extension "
    "that owns it is asked; core's trace sources are never read.",
)
@click.option(
    "--fleet", default=None, help="The fleet the row names; passed to the hook."
)
@click.option("--trace-id", default=None, help="Print this trace, not the list.")
@click.option(
    "--atif",
    type=click.Choice(("1", "2")),
    default="2",
    show_default=True,
    help="With --trace-id: 2 (default) upgrades a 1.x document to ATIF 2.0; 1 keeps 1.x as written (a 2.0 document is always served as written).",
)
@click.option("--since", default=None, help="ISO-8601 start timestamp filter.")
@click.option("--until", default=None, help="ISO-8601 end timestamp filter.")
@click.option("--limit", type=click.IntRange(1, 200), default=50, show_default=True)
@click.option("--json", "as_json", is_flag=True, default=False, help="Output as JSON.")
def cmd_traces(
    *,
    agent: str,
    target: str,
    fleet: str | None,
    trace_id: str | None,
    atif: str,
    since: str | None,
    until: str | None,
    limit: int,
    as_json: bool,
) -> None:
    """Traces of an agent that an extension serves, never core's.

    Runs the hub.<name>.traces hook of the extension that owns the row's target.
    A stable refusal is printed as {"error": {"code": "forbidden", "message": ...}}
    (the hook's sentence when it is plain, else a fixed one); an agent the hook does
    not serve is code "not_found". Any other failure exits 1 with a fixed sentence,
    so a retry reads again and nothing the hook wrote reaches a person.
    GET /api/v1/agents/{agent}/traces[/{trace_id}] runs this for an extension's row.
    """
    if trace_id is None:
        answer = owner_trace_list(
            agent, target, fleet, since=since, until=until, limit=limit
        )
        doc = answer.doc
    else:
        answer = ask_owner(agent, target, fleet, ["--trace-id", trace_id])
        doc = (
            prepare_served_trace(answer.doc, source=answer.extension, atif=atif)
            if answer.doc is not None
            else None
        )
    result = _answer(answer, doc)
    if as_json:
        emit(result)
        return
    if "error" in result:
        raise click.ClickException(result["error"]["message"])
    if trace_id is not None:
        raw_steps = result.get("steps")
        if isinstance(raw_steps, list):
            click.echo(f"{trace_id}: {len(raw_steps)} steps")
            return
        raw_trajs = result.get("trajectories")
        if isinstance(raw_trajs, list) and raw_trajs:
            first = raw_trajs[0]
            first_steps = first.get("steps") if isinstance(first, dict) else None
            count = len(first_steps) if isinstance(first_steps, list) else 0
            click.echo(f"{trace_id}: {len(raw_trajs)} trajectory(ies), {count} steps")
            return
        click.echo(f"{trace_id}: 0 steps")
        return
    for row in result["traces"]:
        click.echo(f"{row['id']}  {row['start']}  [{row.get('status', 'unknown')}]")
