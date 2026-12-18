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

"""agents-cli eval generate command — run agent inference over dataset."""

from __future__ import annotations

import contextlib
import datetime
import json
import logging
import os
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import click
import requests
from google.genai import types as genai_types

from google.agents.cli._adk_client import (
    _RUN_SSE_TIMEOUT,
    DEFAULT_WS_PATH,
    create_session,
    fetch_app_info,
    format_session_create_error,
    run_sse,
)
from google.agents.cli._agent_platform_types import types
from google.agents.cli._click import directory_option
from google.agents.cli._json_output import emit_result, json_output
from google.agents.cli._modes import MODE_ADK, MODE_ADK_LIVE
from google.agents.cli._output import Console
from google.agents.cli._project import (
    ProjectConfig,
    find_project_root,
    read_project_config,
    require_agent_directory,
    require_project_root,
)
from google.agents.cli._remote import build_remote_headers, resolve_agent_endpoints
from google.agents.cli.eval import (
    _bundle_writer,
    _config,
    _dataset_catalog,
    _datasets,
    _evalset_loader,
    _labels,
    _live,
    _local_grader,
    _paths,
)
from google.agents.cli.eval._events import (
    final_response_content_from_events,
    parse_content_event,
    rewrite_model_author_events,
    strip_thought_signatures,
    to_adk_event_payload,
)
from google.agents.cli.eval.eval_utils import load_eval_dotenv
from google.agents.cli.run._local_server import ensure_server, stop_server

_DEFAULT_LOCAL_CONCURRENCY = min(8, (os.cpu_count() or 4))
_DEFAULT_REMOTE_CONCURRENCY = min(32, (os.cpu_count() or 4))
_DEFAULT_LOCAL_RETRIES = 1
_DEFAULT_REMOTE_RETRIES = 0
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _is_local_url(url: str | None) -> bool:
    if not url:
        return True
    host = (urlparse(url).hostname or "").lower()
    return host in _LOOPBACK_HOSTS


def default_concurrency(url: str | None = None) -> int:
    """Default inference concurrency: conservative for local servers, higher for remote."""
    if _is_local_url(url):
        return _DEFAULT_LOCAL_CONCURRENCY
    return _DEFAULT_REMOTE_CONCURRENCY


def default_retries(url: str | None = None) -> int:
    """Default read-timeout retries: 1 for local servers, 0 for remote --url."""
    if _is_local_url(url):
        return _DEFAULT_LOCAL_RETRIES
    return _DEFAULT_REMOTE_RETRIES


# Default agent app name in the local ADK URL path (/apps/<app-name>/...).
_DEFAULT_APP_NAME = _bundle_writer.DEFAULT_APP_NAME

# Fallback root-agent name for the rewrite_model_author_events rewrite
# when /app-info is unavailable.
_FALLBACK_ROOT_AGENT_NAME = "root_agent"

EVAL_GENERATE_SCHEMA = "eval-generate/v1"


def _called_from_eval_run() -> bool:
    ctx = click.get_current_context(silent=True)
    return ctx is not None and ctx.info_name == "run"


def split_case_history(
    case: types.EvalCase,
) -> tuple[list[types.evals.AgentEvent], genai_types.Content]:
    """Split a case into prior events and user message to send.

    A state delta on the trailing event is kept as a content-less prior event,
    since the message itself is forwarded as bare content.

    Raises ValueError if the case has both `prompt` and non-empty
    `agent_data.turns` (ambiguous), or neither, or if the last
    message in `turns` is not a valid user message.
    """
    turns = (case.agent_data.turns if case.agent_data else None) or []
    if case.prompt and turns:
        raise ValueError(
            "Case has both top-level 'prompt' and agent_data.turns; ambiguous."
        )

    if case.prompt:
        return [], case.prompt

    prior_events: list[types.evals.AgentEvent] = []
    for turn in turns:
        prior_events.extend(turn.events or [])
    if not prior_events or prior_events[-1].author != "user":
        raise ValueError(
            "Case has no user message to send (missing prompt and no trailing "
            "user event in agent_data.turns)."
        )

    last = prior_events.pop()
    if last.content is None:
        raise ValueError("Trailing user event has no content to send to /run_sse.")
    if last.state_delta:
        prior_events.append(last.model_copy(update={"content": None}))
    return prior_events, last.content


def merge_events_into_case(
    case: types.EvalCase,
    new_events: list[types.evals.AgentEvent],
    *,
    agents_map: dict[str, types.evals.AgentConfig],
) -> types.EvalCase:
    """Merge new_events (from /run_sse) into case and return a new case.

    new_events must be non-empty.

    Does not mutate case. For multi-turn cases the merged case's last turn
    already carries the seeded user event that produced this response, so
    we extend it with the new agent events; single-turn cases start with
    no turns and get a fresh turn_0.

    Populates `responses` with the final agent text (wrapped in a
    ResponseCandidate) when the agent produced any text.

    Sets agent_data.agents from agents_map when non-empty.
    """
    assert new_events, "merge_events_into_case requires at least one event"

    merged = case.model_copy(deep=True)

    if merged.agent_data is None:
        merged = merged.model_copy(update={"agent_data": types.evals.AgentData(turns=[])})
    agent_data = merged.agent_data
    assert agent_data is not None

    if agents_map:
        agent_data.agents = agents_map

    turns: list[types.evals.ConversationTurn] = agent_data.turns or []
    if turns:
        turns[-1].events = list((turns[-1].events or []) + list(new_events))
    else:
        turns.append(
            types.evals.ConversationTurn(
                turn_index=0, turn_id="turn_0", events=list(new_events)
            )
        )
    agent_data.turns = turns

    final_response = final_response_content_from_events(new_events)
    if final_response is not None:
        if merged.responses is None:
            merged = merged.model_copy(update={"responses": []})
        assert merged.responses is not None
        merged.responses.append(types.ResponseCandidate(response=final_response))

    return merged


def run_case(
    *,
    case: types.EvalCase,
    base_url: str,
    app_name: str,
    headers: dict,
    root_agent_name: str,
    agents_map: dict[str, types.evals.AgentConfig],
    user_id: str = "eval-cli-user",
    live: bool,
    turn_timeout: float | None = None,
) -> tuple[types.EvalCase, str | None]:
    """Run one eval case against a running ADK server.

    Returns (merged_case, None) on success, (original_case, error_msg)
    on any failure. Callers record failures without aborting the whole run.
    """
    rewrite_model_author_events(case, root_agent_name)

    if live:
        return _live.run_case_live(
            case=case,
            base_url=base_url,
            app_name=app_name,
            headers=headers,
            root_agent_name=root_agent_name,
            agents_map=agents_map,
            user_id=user_id,
        )

    # ---- Default transport: POST /run_sse ----
    try:
        prior_events, user_message = split_case_history(case)
        session_cfg = _dataset_catalog.normalize_case_session(
            case.model_extra or {},
            case_id=case.eval_case_id or "<unnamed>",
        )
    except Exception as exc:
        return case, str(exc)

    pinned_user_id = (
        str(session_cfg["user_id"])
        if session_cfg and session_cfg.get("user_id")
        else None
    )
    requested_session_id = session_cfg.get("session_id") if session_cfg else None
    initial_state = (
        dict(session_cfg["state"])
        if session_cfg and session_cfg.get("state") is not None
        else None
    )
    if pinned_user_id is not None:
        effective_user_id = pinned_user_id
    elif requested_session_id is not None:
        effective_user_id = f"{user_id}-{uuid.uuid4().hex[:8]}"
    else:
        effective_user_id = user_id

    try:
        session_kwargs: dict[str, Any] = {
            "headers": headers,
            "prior_events": [to_adk_event_payload(e) for e in prior_events] or None,
        }
        if initial_state is not None:
            session_kwargs["state"] = initial_state
        if requested_session_id is not None:
            session_kwargs["session_id"] = requested_session_id
        session = create_session(
            base_url,
            app_name,
            effective_user_id,
            **session_kwargs,
        )
        session_id = (
            session.get("id") or requested_session_id
            if requested_session_id is not None
            else session["id"]
        )
    except Exception as exc:
        return case, format_session_create_error(
            exc,
            base_url=base_url,
            user_id=effective_user_id,
            session_id=requested_session_id,
        )
    # Some servers answer 200 and drop the seeded events. Only an empty list
    # counts as dropped: a response without one can't be checked, and a
    # content-less state delta may be applied without being listed.
    n_seeded_messages = sum(1 for e in prior_events if e.content)
    if n_seeded_messages and session.get("events") == []:
        return case, (
            f"The server stored none of the {n_seeded_messages} seeded messages, "
            "so the agent would answer without the earlier turns. Some ADK "
            "servers ignore seeded events. Use single-turn cases (a `prompt`, "
            "no earlier `agent_data.turns`) with this agent."
        )

    raw_events: list[dict] = []
    effective_timeout = (
        float(_RUN_SSE_TIMEOUT) if turn_timeout is None else float(turn_timeout)
    )
    try:
        for event in run_sse(
            base_url,
            app_name,
            session_id,
            user_message=user_message.model_dump(
                exclude_none=True, by_alias=True, mode="json"
            ),
            headers=headers,
            user_id=effective_user_id,
            timeout=effective_timeout,
        ):
            raw_events.append(event)
    except requests.exceptions.ReadTimeout:
        return case, (
            f"/run_sse read timed out after {effective_timeout:g}s. "
            "Retry with a higher --timeout or lower --concurrency."
        )
    except Exception as exc:
        return case, f"/run_sse failed: {type(exc).__name__}: {exc}"

    if not raw_events:
        return case, ("Inference returned no agent events.")

    try:
        new_events = [
            event for event in map(parse_content_event, raw_events) if event is not None
        ]
    except Exception as exc:
        return case, str(exc)
    strip_thought_signatures(new_events)
    return merge_events_into_case(case, new_events, agents_map=agents_map), None


def _resolve_agents_metadata(url: str, app_name: str, headers: dict) -> tuple[str, dict]:
    """Fetch agents metadata from /app-info; warn and use fallbacks if unavailable.

    Returns (root_agent_name, agents_map). On failure both fall back to
    safe defaults (_FALLBACK_ROOT_AGENT_NAME and an empty map).
    """
    try:
        root_agent_name, raw_agents = fetch_app_info(
            base_url=url, app_name=app_name, headers=headers
        )
    except Exception as exc:
        logging.warning(
            "Could not fetch /app-info (%s: %s); traces will omit "
            "agent_data.agents -- grading will degrade.",
            type(exc).__name__,
            exc,
        )
        return _FALLBACK_ROOT_AGENT_NAME, {}

    if not root_agent_name:
        logging.warning(
            "/app-info response missing rootAgentName; falling back to %r.",
            _FALLBACK_ROOT_AGENT_NAME,
        )
        root_agent_name = _FALLBACK_ROOT_AGENT_NAME

    # ADK's /app-info only recurses into LlmAgent sub-agents, so every entry
    # is guaranteed to be an LlmAgent.
    agents_map = {
        agent_id: types.evals.AgentConfig(
            agent_id=agent_id,
            agent_type="LlmAgent",
            description=info.get("description"),
            instruction=info.get("instruction"),
            tools=info.get("tools"),
            # Accept both snake_case and camelCase keys for cross language compatibility.
            sub_agents=info.get("sub_agents", info.get("subAgents")),
        )
        for agent_id, info in raw_agents.items()
    }

    return root_agent_name, agents_map


def _dispatch_cases(
    *,
    eval_cases: list[types.EvalCase],
    base_url: str,
    app_name: str,
    headers: dict,
    root_agent_name: str,
    agents_map: dict[str, types.evals.AgentConfig],
    concurrency: int,
    live: bool,
    turn_timeout: float | None = None,
) -> tuple[list[types.EvalCase], list[tuple[int, str]]]:
    """Run all eval_cases in parallel over the selected transport.

    Returns (merged_successes, failures) where merged_successes preserves
    input ordering (blanks removed) and failures is a list of
    (case_index, err_msg) tuples. Per-case errors are recorded -- one
    failing case does not abort the run.
    """
    merged: list[types.EvalCase | None] = [None] * len(eval_cases)
    failures: list[tuple[int, str]] = []

    def _submit(
        index: int, case: types.EvalCase
    ) -> tuple[int, types.EvalCase, str | None]:
        merged_case, err = run_case(
            case=case,
            base_url=base_url,
            app_name=app_name,
            headers=headers,
            root_agent_name=root_agent_name,
            agents_map=agents_map,
            live=live,
            turn_timeout=turn_timeout,
        )
        return index, merged_case, err

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = [pool.submit(_submit, i, case) for i, case in enumerate(eval_cases)]
        for fut in as_completed(futures):
            try:
                index, merged_case, err = fut.result()
            except Exception as exc:
                # run_case swallows per-case errors, but if a worker itself crashes
                # (e.g. OOM) we log and continue.
                failures.append((-1, f"Worker crashed: {type(exc).__name__}: {exc}"))
                continue
            if err is not None:
                failures.append((index, err))
                print(
                    f"[generate] case[{index}] FAILED: {err}",
                    file=sys.stderr,
                    flush=True,
                )
            else:
                merged[index] = merged_case
                print(f"[generate] case[{index}] done", flush=True)

    return [c for c in merged if c is not None], failures


def _run_cases(
    *,
    console: Console,
    base_url: str,
    app_name: str,
    eval_cases: list[dict],
    output_path: Path,
    concurrency: int,
    custom_headers: tuple[str, ...],
    live: bool,
    turn_timeout: float | None = None,
) -> None:
    """Run inference against a running ADK server.

    Failure contract:
      * all cases succeed -> write artifact, exit 0.
      * some cases succeed -> write artifact with only the successes,
        print a partial-success summary to stderr, exit 0.
      * zero cases succeed -> do not write any artifact, print a failure
        summary to stderr, exit 1.
    """
    headers = build_remote_headers(custom_headers, base_url)
    root_agent_name, agents_map = _resolve_agents_metadata(base_url, app_name, headers)
    console.print(f"[dim]Discovered root_agent_name={root_agent_name}[/dim]")
    if live:
        console.print(
            f"[dim]Transport: Live WebSocket "
            f"({resolve_agent_endpoints(base_url).ws_base}{DEFAULT_WS_PATH}, "
            f"text in, audio + transcript out)[/dim]"
        )

    try:
        typed_cases = [types.EvalCase.model_validate(c) for c in eval_cases]
    except Exception as exc:
        raise click.ClickException(
            f"Dataset contains a malformed eval case: {type(exc).__name__}: {exc}"
        ) from exc

    # Once for the dataset: run_case_live runs per case, on worker threads.
    if live and any(_live.has_authored_agent_turns(c) for c in typed_cases):
        logging.warning(
            "Live eval ignores pre-authored agent replies: the agent generates "
            "every turn over the live session, and they are not seeded as "
            "history. Author user-only turns for live datasets "
            "(see references/adk-eval.md in /google-agents-cli-adk-code)."
        )

    successes, failures = _dispatch_cases(
        eval_cases=typed_cases,
        base_url=base_url,
        app_name=app_name,
        headers=headers,
        root_agent_name=root_agent_name,
        agents_map=agents_map,
        concurrency=concurrency,
        live=live,
        turn_timeout=turn_timeout,
    )

    n_cases = len(eval_cases)
    n_succeeded = len(successes)

    if n_succeeded == 0:
        _print_failure_summary(failures, n_cases, n_succeeded)
        click.echo(
            f"No artifact written: 0 of {n_cases} cases produced output.",
            err=True,
        )
        raise click.ClickException(f"Inference failed: 0 of {n_cases} cases succeeded.")

    result = types.EvaluationDataset(eval_cases=successes)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        result.model_dump_json(indent=2, exclude_none=True),
        encoding="utf-8",
    )
    console.print(f"Traces saved to [green]{output_path}[/green]")

    if failures:
        _print_failure_summary(failures, n_cases, n_succeeded)
        logging.warning(
            "Artifact contains only the %d successful case(s); %d failed case(s) "
            "were dropped.",
            n_succeeded,
            len(failures),
        )


def _print_failure_summary(
    failures: list[tuple[int, str]], n_cases: int, n_succeeded: int
) -> None:
    """Print a human-readable per-case failure summary to stderr."""
    click.echo("", err=True)
    click.echo(
        f"Inference summary: {n_succeeded}/{n_cases} succeeded, {len(failures)} failed.",
        err=True,
    )
    click.echo("Failed cases:", err=True)
    for case_index, err in failures:
        label = f"case[{case_index}]" if case_index >= 0 else "worker"
        click.echo(f"  - {label}: {err}", err=True)


# ---------------------------------------------------------------------------
# Click command
# ---------------------------------------------------------------------------


@click.command("generate")
@json_output
@directory_option(help="Agent project directory.")
@click.option(
    "-d",
    "--dataset",
    "datasets",
    multiple=True,
    help=(
        "Path to an ADK `*.evalset.json` or legacy JSON dataset file of eval cases "
        "ready for inference. Repeatable in Run Bundle mode (emits one Run Bundle "
        "per dataset sharing a batch_id). Defaults to "
        f"'{' or '.join(_paths.DEFAULT_INPUT_DATASETS)}' "
        "(the file scaffolded by `agents-cli scaffold create`)."
    ),
)
@click.option(
    "--output",
    "-o",
    default=None,
    help=(
        "Output path. For Run Bundles, root directory under which `<run_id>/` is "
        "written (defaults to `artifacts/runs/`). For legacy traces, output file "
        "or directory (defaults to `artifacts/traces/traces_<ts>.json`)."
    ),
)
@click.option(
    "--url",
    default=None,
    help=(
        "URL of a running ADK agent to run inference against, e.g. a "
        "deployed Cloud Run / GKE URL or a locally-running server. When "
        "omitted, agents-cli runs the agent in a local server. Eval "
        "cases run in parallel."
    ),
)
@click.option(
    "--mode",
    type=click.Choice([MODE_ADK, MODE_ADK_LIVE], case_sensitive=False),
    default=MODE_ADK,
    show_default=True,
    help=(
        "Protocol used to run each case: 'adk' or 'adk_live'. "
        "Works locally and with --url."
    ),
)
@click.option(
    "--app-name",
    default=_DEFAULT_APP_NAME,
    help=(
        "Agent app name to use in the ADK URL path "
        "(/apps/<app-name>/users/...). Only used when --url is set; "
        "when omitted, auto-resolved from the evalset, local agent directory, "
        "or the server's /list-apps (fallback: 'app')."
    ),
)
@click.option(
    "--concurrency",
    type=click.IntRange(min=1),
    default=None,
    help=(
        "Number of eval cases dispatched in parallel. Each case runs in its "
        f"own session. Defaults to {_DEFAULT_LOCAL_CONCURRENCY} for a local "
        "server or min(32, CPU cores) for a remote --url."
    ),
)
@click.option(
    "--timeout",
    "turn_timeout",
    type=click.FloatRange(min=1.0),
    default=None,
    help=(
        f"Seconds to wait for each /run_sse event before timing out "
        f"(default: {_RUN_SSE_TIMEOUT}s)."
    ),
)
@click.option(
    "--retries",
    type=click.IntRange(min=0),
    default=None,
    help=(
        "Number of times to retry a trial in a fresh session on /run_sse read "
        f"timeout (default: {_DEFAULT_LOCAL_RETRIES} for a local server, "
        f"{_DEFAULT_REMOTE_RETRIES} for a remote --url; pass --retries 0 to disable)."
    ),
)
@click.option(
    "--case",
    "case_filters",
    multiple=True,
    metavar="ID_OR_GLOB",
    help="Select only cases whose eval ID matches ID_OR_GLOB. Repeatable.",
)
@click.option(
    "--trials",
    type=click.IntRange(min=1),
    default=None,
    help="Number of trials to run per case (writes an RFC-1226 Run Bundle).",
)
@click.option(
    "--samples",
    type=click.IntRange(min=1),
    default=None,
    hidden=True,
    help="Deprecated alias of --trials.",
)
@click.option(
    "--replay",
    "replay",
    type=click.Choice(["history", "turns"], case_sensitive=False),
    default=None,
    help=(
        "Multi-turn replay strategy for Run Bundles: 'turns' replays each user "
        "turn sequentially; 'history' seeds prior conversation events into the "
        "session and sends only the trailing user turn."
    ),
)
@click.option(
    "--tag",
    "tags",
    multiple=True,
    metavar="KEY=VALUE",
    help="Attach a custom tag to the Run Bundle (format: 'KEY=VALUE'). Repeatable.",
)
@click.option(
    "--label",
    "labels",
    multiple=True,
    metavar="KEY=VALUE",
    hidden=True,
    help="Deprecated alias for --tag.",
)
@click.option(
    "--link",
    "links",
    multiple=True,
    metavar="NAME=URL",
    help="Attach an HTTPS hyperlink to the Run Bundle (format: 'NAME=URL'). Repeatable.",
)
@click.option(
    "--format",
    "output_format",
    type=click.Choice(["atif", "agentdata", "bundle", "legacy"], case_sensitive=False),
    default=None,
    help=(
        "Trajectory/artifact format: 'atif' (or alias 'bundle') writes an "
        "RFC-1226 Run Bundle with ATIF trajectories; 'agentdata' writes a Run "
        "Bundle with AgentData trajectories; 'legacy' writes "
        "`artifacts/traces/*.json`. Auto-detected by default."
    ),
)
@click.option(
    "--header",
    "-H",
    "custom_headers",
    multiple=True,
    help=(
        "Custom HTTP header (format: 'Key: Value'). Repeatable. Overrides auto-detected auth."
    ),
)
@_config.log_level_option
def cmd_generate(
    *,
    directory: Path | None = None,
    datasets: tuple[str, ...] = (),
    dataset: str | None = None,
    output: str | None = None,
    url: str | None = None,
    mode: str = MODE_ADK,
    app_name: str = _DEFAULT_APP_NAME,
    concurrency: int | None = None,
    turn_timeout: float | None = None,
    retries: int | None = None,
    case_filters: tuple[str, ...] = (),
    trials: int | None = None,
    samples: int | None = None,
    replay: str | None = None,
    tags: tuple[str, ...] = (),
    labels: tuple[str, ...] = (),
    links: tuple[str, ...] = (),
    output_format: str | None = None,
    custom_headers: tuple[str, ...] = (),
    log_level: str | None = None,
):
    """Generate agent traces by running inference over eval cases.

    Reads an evaluation dataset and runs the ADK agent over each case,
    writing populated traces (agent responses + tool calls) ready for
    downstream scoring with `agents-cli eval grade`. Eval cases run in parallel.

    Each eval case must provide one of:
      * a top-level ``prompt`` field (single user message), or
      * ``agent_data`` whose turns end with a user message — for continued
        conversations where the next agent response should be appended
        (the "N+1" pattern).

    By default, tries to run the agent in a local HTTP server (project's `fast_api_app.py` if it exists, or `adk api_server`).
    Pass `--url` to run against an already-running or deployed agent instead.

    For Live (bidi) agents, pass `--mode adk_live` to run each case over ADK's
    `/run_live` WebSocket. Author user-only turns: the agent generates every
    reply. See `references/adk-eval.md` in `/google-agents-cli-adk-code` for details.

    \b
    Example:
      agents-cli eval generate --dataset eval_cases.json --output artifacts/traces/
      agents-cli eval generate -d suite_a.evalset.json -d suite_b.evalset.json --format atif --json
      agents-cli eval generate --url https://my-agent.run.app --app-name app
      agents-cli eval generate --mode adk_live --url https://my-live-agent.run.app --app-name app
    """
    _config.apply_log_level(log_level)
    console = Console()
    live = mode == MODE_ADK_LIVE
    effective_concurrency = (
        concurrency if concurrency is not None else default_concurrency(url)
    )
    effective_retries = retries if retries is not None else default_retries(url)
    if trials is not None and samples is not None and trials != samples:
        raise click.UsageError("Pass either --trials or --samples, not both.")
    effective_trials = trials if trials is not None else samples
    if labels:
        logging.warning("`--label` is deprecated; use `--tag` instead.")

    all_datasets = tuple(datasets) + ((dataset,) if dataset else ())
    project_root = (
        find_project_root(directory) if directory is not None else find_project_root()
    )
    fmt = (output_format or "").lower() or None
    normalized_replay: _bundle_writer.ReplayMode | None = (
        "history"
        if (replay or "").lower() == "history"
        else ("turns" if (replay or "").lower() == "turns" else None)
    )

    if fmt == "legacy":
        if len(all_datasets) > 1:
            raise click.UsageError(
                "Multiple --dataset flags require Run Bundle mode "
                "(remove --format legacy)."
            )
        if normalized_replay == "turns":
            raise click.UsageError(
                "--replay turns requires Run Bundle mode (remove --format legacy)."
            )

    probe_paths = [
        _paths.resolve_relative_dataset_path(
            raw_ds, directory=directory, project_root=project_root
        )
        for raw_ds in all_datasets
    ]

    cwd_is_bare_adk = project_root is None and _bundle_writer.is_bare_adk_agent_dir(
        Path.cwd()
    )
    wants_bundle = fmt in ("bundle", "atif", "agentdata") or (
        fmt != "legacy"
        and (
            directory is not None
            or cwd_is_bare_adk
            or bool(case_filters)
            or effective_trials is not None
            or bool(tags)
            or bool(labels)
            or bool(links)
            or len(all_datasets) > 1
            or normalized_replay is not None
            or any(_dataset_catalog.peek_is_adk_evalset(p) for p in probe_paths)
        )
    )

    if wants_bundle:
        if live:
            raise click.UsageError(
                "Run Bundle generation over --mode adk_live is not supported yet; "
                "pass --format legacy for live traces."
            )
        trajectory_format: _bundle_writer.TrajectoryFormat = (
            "agentdata" if fmt == "agentdata" else "atif"
        )
        effective_replay: _bundle_writer.ReplayMode = normalized_replay or "turns"
        bundle_result = _run_bundle_generate(
            console=console,
            project_root=project_root,
            directory=directory,
            datasets=all_datasets,
            output=output,
            url=url,
            app_name=app_name,
            concurrency=effective_concurrency,
            turn_timeout=turn_timeout,
            retries=effective_retries,
            case_filters=case_filters,
            trials=effective_trials or 1,
            replay=effective_replay,
            trajectory_format=trajectory_format,
            labels=_labels.parse_label_options(labels, links, tags=tags),
            custom_headers=custom_headers,
        )
        if bundle_result is not None and not _called_from_eval_run():
            generated_runs, batch_id = bundle_result
            emit_result(
                _build_generate_json_result(
                    generated_runs=generated_runs,
                    batch_id=batch_id,
                    trajectory_format=trajectory_format,
                    replay=effective_replay,
                )
            )
        return

    if not project_root:
        project_root = require_project_root()
    cfg = read_project_config(str(project_root))
    require_agent_directory(cfg, project_root)

    single_dataset = all_datasets[0] if all_datasets else None
    resolved_dataset = _paths.resolve_input_dataset(project_root, single_dataset)
    if resolved_dataset is not None:
        resolved_dataset = str(
            _paths.resolve_relative_dataset_path(
                resolved_dataset, directory=directory, project_root=project_root
            )
        )
    if not resolved_dataset:
        raise click.ClickException(
            "No --dataset specified and default "
            f"({' or '.join(_paths.DEFAULT_INPUT_DATASETS)}) not found. "
            "Specify --dataset PATH."
        )

    resolved_dataset = str(Path(resolved_dataset).resolve())

    with open(resolved_dataset, encoding="utf-8") as f:
        try:
            data = json.load(f)
        except json.JSONDecodeError as exc:
            raise click.ClickException(f"Dataset file is not valid JSON: {exc}") from exc

    eval_cases = data.get("eval_cases")
    if not eval_cases:
        raise click.ClickException(
            "Dataset must contain a non-empty 'eval_cases' list.\n"
            "  Each eval_case must have either a 'prompt' field or "
            "'agent_data' whose turns end with a user message."
        )

    for i, case in enumerate(eval_cases):
        has_prompt = bool(case.get("prompt"))
        has_agent_data = bool(case.get("agent_data"))
        if not has_prompt and not has_agent_data:
            raise click.ClickException(
                f"eval_cases[{i}] is missing both 'prompt' and 'agent_data'.\n"
                "  Each eval_case must have either:\n"
                "    * a 'prompt' field (single user message), or\n"
                "    * 'agent_data' whose turns end with a user message "
                "(continued conversation)."
            )

    output_path = _paths.resolve_output_path(
        project_root,
        output,
        default_dir=project_root / _paths.ARTIFACTS_DIR / _paths.TRACES_SUBDIR,
        prefix=_paths.TRACES_FILE_PREFIX,
    )

    if url:
        resolved_app_name = _bundle_writer.resolve_remote_app_name(
            base_url=url,
            explicit_app_name=_bundle_writer.explicit_cli_app_name(app_name),
            eval_cases=eval_cases,
            agent_directory=cfg.app_name,
            workspace_root=project_root,
            custom_headers=custom_headers,
        )
        _run_against_remote_server(
            console=console,
            eval_cases=eval_cases,
            dataset=resolved_dataset,
            url=url,
            app_name=resolved_app_name,
            output_path=output_path,
            concurrency=effective_concurrency,
            custom_headers=custom_headers,
            live=live,
            turn_timeout=turn_timeout,
        )
    else:
        _run_against_local_server(
            console=console,
            project_root=project_root,
            cfg=cfg,
            dataset=resolved_dataset,
            eval_cases=eval_cases,
            output_path=output_path,
            concurrency=effective_concurrency,
            custom_headers=custom_headers,
            live=live,
            turn_timeout=turn_timeout,
        )

    if not _called_from_eval_run():
        emit_result(
            {
                "schema": EVAL_GENERATE_SCHEMA,
                "format": "legacy",
                "replay": normalized_replay or "history",
                "batch_id": None,
                "runs": [],
                "traces_path": str(output_path),
            }
        )


def _build_generate_json_result(
    *,
    generated_runs: list[_bundle_writer.GeneratedRunBundle],
    batch_id: str | None,
    trajectory_format: _bundle_writer.TrajectoryFormat,
    replay: _bundle_writer.ReplayMode,
) -> dict[str, Any]:
    return {
        "schema": EVAL_GENERATE_SCHEMA,
        "format": trajectory_format,
        "replay": replay,
        "batch_id": batch_id,
        "runs": [
            {
                "run_id": gen.run_id,
                "bundle_dir": str(gen.run_dir),
                "dataset_id": gen.dataset.dataset_id,
                "dataset_path": str(gen.dataset.path),
                "trajectory_format": gen.trajectory_format,
                "replay": gen.replay,
                "total_trials": gen.total_trials,
                "ok_trials": gen.ok_trials,
                "agent_errors": gen.agent_errors,
            }
            for gen in generated_runs
        ],
        "traces_path": None,
    }


def _run_bundle_generate(
    *,
    console: Console,
    project_root: Path | None,
    directory: Path | None,
    datasets: tuple[str, ...] = (),
    dataset: str | None = None,
    output: str | None,
    url: str | None,
    app_name: str,
    concurrency: int,
    turn_timeout: float | None = None,
    retries: int = _DEFAULT_LOCAL_RETRIES,
    case_filters: tuple[str, ...],
    trials: int,
    replay: _bundle_writer.ReplayMode = "turns",
    trajectory_format: _bundle_writer.TrajectoryFormat = "atif",
    labels: dict[str, str],
    custom_headers: tuple[str, ...],
) -> tuple[list[_bundle_writer.GeneratedRunBundle], str | None]:
    """Run HTTP replay over one or more datasets and write RFC-1226 Run Bundle(s)."""
    input_base = directory.resolve() if directory else Path.cwd()
    workspace_root = _datasets.resolve_eval_workspace_root(project_root, input_base)
    cfg: ProjectConfig | None = None
    if project_root is not None:
        cfg = read_project_config(str(project_root))

    raw_datasets = list(datasets)
    if dataset:
        raw_datasets.append(dataset)
    if not raw_datasets:
        default_ds = _paths.resolve_default_bundle_dataset(workspace_root)
        if default_ds:
            raw_datasets = [default_ds]
    if not raw_datasets:
        raise click.UsageError(
            "No --dataset specified and default "
            f"({' or '.join(_paths.DEFAULT_INPUT_DATASETS)}) not found. "
            "Specify --dataset PATH."
        )

    repo_catalog = _dataset_catalog.DatasetCatalog.for_repo(workspace_root, cfg=cfg)
    loaded_datasets: list[_evalset_loader.LoadedDataset] = []
    for raw_ds in raw_datasets:
        ds_path = _evalset_loader.resolve_dataset_ref(
            raw_ds, directory=directory, catalog=repo_catalog
        )
        loaded_datasets.append(
            _evalset_loader.load_dataset(
                ds_path, case_filters=case_filters, catalog=repo_catalog
            )
        )

    has_scenario_cases = any(
        getattr(case, "user_scenario", None) is not None
        for ds in loaded_datasets
        for case in ds.cases
    )
    discovered_sim_cfg: dict[str, Any] | None = None
    if has_scenario_cases:
        load_eval_dotenv(workspace_root)
        cfg_path = _config.discover_eval_config(
            [ds.path for ds in loaded_datasets],
            workspace_root,
        )
        if cfg_path is not None:
            loaded_cfg = _config.load_eval_config_file(cfg_path, reject_deferred=False)
            discovered_sim_cfg = loaded_cfg.user_simulator_config

    batch_id: str | None = None
    if len(loaded_datasets) > 1:
        from google.agent_eval import ids as eval_ids

        now_utc = datetime.datetime.now(datetime.UTC)
        seed = "|".join(ds.dataset_id for ds in loaded_datasets)
        batch_id = eval_ids.new_batch_id(now_utc, seed)

    runs_root = (
        Path(output).resolve()
        if output
        else (workspace_root / _paths.ARTIFACTS_DIR / _local_grader.RUNS_SUBDIR)
    )

    generated_runs: list[_bundle_writer.GeneratedRunBundle] = []
    explicit_app_name = _bundle_writer.explicit_cli_app_name(app_name)

    with contextlib.ExitStack() as stack:
        target_url = url
        local_app_name = app_name
        remote_server_apps: list[str] | None = None

        if target_url:
            if explicit_app_name is None:
                remote_server_apps = _bundle_writer.fetch_remote_apps(
                    target_url, custom_headers=custom_headers
                )
        elif project_root is None and _bundle_writer.is_bare_adk_agent_dir(
            workspace_root
        ):
            bare = _bundle_writer.resolve_bare_adk_agent(workspace_root)
            if bare is not None:
                _config.reject_python_reset_data_hook(bare[0] / bare[1])
            console.print(
                f"[bold]Booting local ADK server (bare agent={workspace_root.name})[/bold]"
            )
            target_url, local_app_name = stack.enter_context(
                _bundle_writer.temporary_adk_api_server(workspace_root)
            )
            console.print(f"[dim]Server ready at {target_url}[/dim]")
        else:
            if project_root is None or cfg is None:
                raise click.ClickException(
                    "Could not find project root (no manifest or pyproject.toml found) "
                    "or a standalone ADK agent (agent.py). Pass -C <agent_dir> or --url."
                )
            require_agent_directory(cfg, project_root)
            if (cfg.language or "python") == "python":
                _config.reject_python_reset_data_hook(project_root / cfg.agent_directory)
            local_app_name = cfg.app_name
            console.print(
                f"[bold]Booting local ADK server (app_name={local_app_name})[/bold]"
            )
            server_info = ensure_server(
                project_root,
                cfg.agent_directory,
                language=cfg.language,
                use_in_memory_session=False,
            )
            target_url = f"http://127.0.0.1:{server_info.port}"
            if server_info.started:
                stack.callback(stop_server, project_root, pid=server_info.pid)
            console.print(f"[dim]Server ready at {target_url}[/dim]")

        for loaded in loaded_datasets:
            if url:
                resolved_app_name = _bundle_writer.resolve_remote_app_name(
                    base_url=url,
                    explicit_app_name=explicit_app_name,
                    dataset=loaded,
                    agent_directory=cfg.app_name if cfg else None,
                    workspace_root=workspace_root,
                    custom_headers=custom_headers,
                    server_apps=remote_server_apps,
                )
                console.print(
                    f"[bold]Target:[/bold] [cyan]{url}[/cyan] "
                    f"(app_name={resolved_app_name})"
                )
            else:
                resolved_app_name = local_app_name

            source_dir, source_label = _bundle_writer.resolve_agent_source_dir(
                project_root=project_root,
                agent_directory=cfg.agent_directory if cfg else None,
                workspace_root=workspace_root,
                url=url,
                app_name=resolved_app_name,
            )
            console.print(
                f"[bold]Running inference on dataset:[/bold] [cyan]{loaded.path}[/cyan]"
            )
            assert target_url is not None
            generated = _bundle_writer.run_bundle_inference(
                dataset=loaded,
                runs_root=runs_root,
                base_url=target_url,
                app_name=resolved_app_name,
                trials=trials,
                concurrency=concurrency,
                turn_timeout=turn_timeout,
                timeout_retries=retries,
                replay=replay,
                trajectory_format=trajectory_format,
                custom_headers=custom_headers,
                agent_name=(
                    cfg.project_name if cfg and cfg.project_name else resolved_app_name
                ),
                framework=(cfg.framework or "adk") if cfg else "adk",
                language=(cfg.language or "python") if cfg else "python",
                agent_source_dir=source_dir,
                agent_source_label=source_label,
                batch_id=batch_id,
                labels=labels or None,
                user_simulator_config=discovered_sim_cfg,
            )
            console.print(
                f"Run Bundle saved to [green]{generated.run_dir}[/green] "
                f"(ok={generated.ok_trials}/{generated.total_trials}, "
                f"agent_errors={generated.agent_errors})"
            )
            generated_runs.append(generated)

    if batch_id is not None:
        console.print(
            f"[dim]Batch {batch_id}: wrote {len(generated_runs)} Run Bundle(s).[/dim]"
        )
    return generated_runs, batch_id


def _run_against_remote_server(
    *,
    console: Console,
    eval_cases: list[dict],
    dataset: str,
    url: str,
    app_name: str,
    output_path: Path,
    concurrency: int,
    custom_headers: tuple[str, ...],
    live: bool,
    turn_timeout: float | None = None,
) -> None:
    console.print(f"[bold]Target:[/bold] [cyan]{url}[/cyan]")
    console.print(f"[bold]Running inference on dataset:[/bold] [cyan]{dataset}[/cyan]")
    _run_cases(
        console=console,
        base_url=resolve_agent_endpoints(url).http_base,
        app_name=app_name,
        eval_cases=eval_cases,
        output_path=output_path,
        concurrency=concurrency,
        custom_headers=custom_headers,
        live=live,
        turn_timeout=turn_timeout,
    )


def _run_against_local_server(
    *,
    console: Console,
    project_root: Path,
    cfg: ProjectConfig,
    dataset: str,
    eval_cases: list[dict],
    output_path: Path,
    concurrency: int,
    custom_headers: tuple[str, ...],
    live: bool,
    turn_timeout: float | None = None,
) -> None:
    """Run inference against a local ADK server booted for this command."""
    local_app_name = cfg.app_name
    console.print(f"[bold]Booting local ADK server (app_name={local_app_name})[/bold]")
    console.print(f"[bold]Running inference on dataset:[/bold] [cyan]{dataset}[/cyan]")
    server_info = ensure_server(
        project_root,
        cfg.agent_directory,
        language=cfg.language,
        use_in_memory_session=False,
    )
    local_url = f"http://127.0.0.1:{server_info.port}"
    try:
        console.print(f"[dim]Server ready at {local_url}[/dim]")
        _run_cases(
            console=console,
            base_url=resolve_agent_endpoints(local_url).http_base,
            app_name=local_app_name,
            eval_cases=eval_cases,
            output_path=output_path,
            concurrency=concurrency,
            custom_headers=custom_headers,
            live=live,
            turn_timeout=turn_timeout,
        )
    finally:
        if server_info.started:
            stop_server(project_root, pid=server_info.pid)
