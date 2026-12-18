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

"""Run agents-cli commands for `/api/v1` routes.

Routes are a thin adapter: a route checks its parameters with
the `*_param` helpers, runs one `agents-cli <command> --json` through
`ApiRequest.run_cli`, and returns its output. The child gets an argv list,
never a shell, no stdin, and a timeout. Values that could pass as a flag or
carry control characters are refused before they reach the argv, and paths
must stay inside the workspace.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import os
import re
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from google.agents.cli._credentials import (
    ACCESS_EMAIL_ENV,
    ACCESS_TOKEN_ENV,
    ID_TOKEN_ENV,
    current_person,
)
from google.agents.cli._remote import CLOUD_RUN_SERVICE_PATTERN, REGION_PATTERN
from google.agents.cli._runner import (
    INSTALLED_EXTENSIONS_ONLY_ENV,
    USER_EXTENSIONS_ONLY_ENV,
    agents_cli_argv,
    popen_resolved,
    run_resolved,
)
from google.agents.cli._skills_check import NO_UPDATE_CHECK_ENV
from google.agents.cli._telemetry import TELEMETRY_ENV
from google.agents.cli._text import CONTROL_CHARS, FREE_TEXT_CONTROL_CHARS
from google.agents.cli.deployments._trace_quota import HUB_PROCESS_ENV
from google.agents.cli.extension._hook_dispatch import (
    HOST_ENV as _HOST_ENV,
)
from google.agents.cli.extension._hook_dispatch import (
    id_token_extensions,
)
from google.agents.cli.hub import timing
from google.agents.cli.hub.fleet_snapshot import fleet_snapshot_file
from google.agents.cli.hub.forkserver import ForkServer
from google.agents.cli.hub.jobs import event_line
from google.agents.cli.hub.record_check import (
    PROJECT_ID,
    PROJECT_ID_OR_NUMBER_PATTERN,
)

if TYPE_CHECKING:
    from subprocess import Popen

logger = logging.getLogger(__name__)

CLI_TIMEOUT_SECONDS = 120
_MAX_PARAM_LENGTH = 1024
# Manifest project names, environment ids, app and job ids.
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
# Ids commands print, such as `traces~2026~abc` or `case-1a2b3c`.
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:~@+=-]{0,255}$")
# Canonical Cloud Run service or Agent Runtime engine resource path.
_RESOURCE = re.compile(
    rf"^projects/{PROJECT_ID_OR_NUMBER_PATTERN}/locations/({REGION_PATTERN})/"
    rf"(?:reasoningEngines/[0-9]+|services/{CLOUD_RUN_SERVICE_PATTERN})\Z"
)
# The commands that run the user-scope hooks for fleet rows, tabs, traces, panels,
# metrics, actions, status, bindings, settings, signals and eval runs: the only children
# that get the person's ID token, on the team instance.
_ID_TOKEN_COMMANDS = (
    ("hub", "agents", "list"),
    ("hub", "tabs"),
    ("hub", "panels"),
    ("hub", "traces"),
    ("hub", "metrics"),
    ("hub", "actions"),
    ("hub", "status"),
    ("hub", "bindings"),
    ("hub", "settings"),
    ("hub", "signals"),
    ("deployments", "traces"),
    ("deployments", "trace"),
    ("deployments", "trace-series"),
    ("eval", "runs"),
)


class ParamError(ValueError):
    """A route parameter the hub refuses to pass to a command (400 `bad_param`)."""


def name_param(value: str, field: str) -> str:
    """A name: letters, digits, `_`, `.` and `-`, starting with a letter or digit."""
    if not _NAME.fullmatch(value):
        raise ParamError(
            f"{field} must be 1 to 128 letters, digits, '_', '.' or '-', "
            "starting with a letter or digit."
        )
    return value


def id_param(value: str, field: str) -> str:
    """An opaque id a command printed (trace, run, dataset): no `/`, no `..`."""
    if not _ID.fullmatch(value) or ".." in value:
        raise ParamError(
            f"{field} must be 1 to 256 letters, digits or '_.:~@+=-', starting "
            "with a letter or digit, with no '/' or '..'."
        )
    return value


def text_param(value: str, field: str) -> str:
    """Free text for one argv value: not empty, not flag-like, no control characters."""
    if not value:
        raise ParamError(f"{field} must not be empty.")
    if len(value) > _MAX_PARAM_LENGTH:
        raise ParamError(f"{field} must be at most {_MAX_PARAM_LENGTH} characters.")
    if value.startswith("-"):
        raise ParamError(f"{field} must not start with '-'.")
    if FREE_TEXT_CONTROL_CHARS.search(value):
        raise ParamError(f"{field} must not contain control characters.")
    return value


def resource_param(value: str, field: str) -> str:
    """A canonical Cloud Run service or Agent Runtime engine resource path."""
    if not _RESOURCE.fullmatch(value):
        raise ParamError(
            f"{field} must be a canonical Cloud Run service or Agent Runtime "
            "reasoning engine resource path."
        )
    return value


def path_param(value: str, root: Path, field: str) -> str:
    """A path inside `root`, relative to it or absolute, as an absolute path."""
    text_param(value, field)
    base = root.resolve()
    target = (base / value).resolve()
    if not target.is_relative_to(base):
        raise ParamError(f"{field} must be a path inside {base}.")
    return str(target)


@dataclass(frozen=True)
class CliResult:
    """What one agents-cli run printed: parsed `--json` output, or why it failed."""

    returncode: int
    payload: Any = None
    # The last line of stderr (or a reason the hub adds) when the run failed.
    error: str = ""
    # Machine error code from `--json` `{"error": {"code": ...}}` (or hub-internal).
    error_code: str = ""
    timed_out: bool = False
    # Bytes the command printed; 0 when not counted.
    size: int = 0


class ExtensionScope(StrEnum):
    """Which extensions a hub-run command loads."""

    # User scope only: a row with no local checkout, or any row on the team instance.
    USER = "user"
    # User scope plus the cwd repo's own project scope, as from a terminal. A repo
    # the hub lists is one the person put there (`hub link`, or starting
    # the hub in it).
    REPO = "repo"


@dataclass(frozen=True)
class RunPlan:
    """Where a hub-run command runs and which extensions it may load."""

    cwd: Path
    scope: ExtensionScope


class CommandRunner(Protocol):
    def __call__(self, args: Sequence[str], plan: RunPlan, /) -> CliResult: ...


class CommandStreamer(Protocol):
    """Starts `agents-cli <args>` now and yields its `--events jsonl` lines as they come."""

    def __call__(self, args: Sequence[str], plan: RunPlan) -> Iterator[str]: ...


def scoped_env(plan: RunPlan) -> dict[str, str]:
    """This process's env, set to load the extensions `plan` allows.

    It also sets AGENTS_CLI_NO_UPDATE_CHECK, so a child skips the startup checks,
    and drops the person's ID token, which only `build_hook_env` hands on. A job
    (eval run, deploy) runs with this env; a read runs with `read_env`.
    """
    env = dict(os.environ)
    env.pop(ID_TOKEN_ENV, None)
    # Nobody reads a hub child's stderr, so it skips the update and skills checks.
    env[NO_UPDATE_CHECK_ENV] = "1"
    # Mark hub-spawned CLI children so Cloud Trace quota grants the hub's headroom without mutating os.environ.
    env[HUB_PROCESS_ENV] = "1"
    for name in (INSTALLED_EXTENSIONS_ONLY_ENV, USER_EXTENSIONS_ONLY_ENV):
        env.pop(name, None)
    if plan.scope is ExtensionScope.USER:
        env[INSTALLED_EXTENSIONS_ONLY_ENV] = "1"
        env[USER_EXTENSIONS_ONLY_ENV] = "1"
    # -P drops the cwd from sys.path but not an empty or relative PYTHONPATH entry,
    # which resolves against the cwd, a repo folder.
    if "PYTHONPATH" in env:
        absolute = [p for p in env["PYTHONPATH"].split(os.pathsep) if os.path.isabs(p)]
        if absolute:
            env["PYTHONPATH"] = os.pathsep.join(absolute)
        else:
            del env["PYTHONPATH"]
    return env


def read_env(plan: RunPlan) -> dict[str, str]:
    """`scoped_env` for a hub read: no activity record and no telemetry worker.

    A read is not a CLI run, and a worker per read costs about 0.4 s of CPU.
    `hub/usage.py` records reads instead, once per page request, whether they run
    in process or in a child, so a child sending its own signal would count twice.
    """
    return {**scoped_env(plan), "AGENTS_CLI_ACC": "0", TELEMETRY_ENV: "0"}


def _check_argv(args: Sequence[str]) -> None:
    """Reject control characters in child argv (strict on flag tokens, free-text-safe on values)."""
    for arg in args:
        pattern = CONTROL_CHARS if arg.startswith("-") else FREE_TEXT_CONTROL_CHARS
        if pattern.search(arg):
            raise ParamError("Command arguments must not contain control characters.")


def run_agents_cli(
    args: Sequence[str],
    plan: RunPlan,
    *,
    fork_server: ForkServer | None = None,
) -> CliResult:
    """Run `agents-cli <args>` with this interpreter and parse its JSON stdout.

    `plan` decides the folder and which extensions load. The command runs in a
    child forked from `fork_server` when supplied, else in a new process; either
    way it is its own process with its own env.
    """
    _check_argv(args)
    with (
        timing.child_timing_file() as (timing_env, read_timing),
        fleet_snapshot_file() as snapshot_env,
    ):
        started_at, started = time.time(), time.monotonic()
        env = {**_child_env(args, plan), **timing_env, **snapshot_env}
        try:
            proc = None
            if fork_server is not None:
                proc = fork_server.run(
                    args, cwd=str(plan.cwd), env=env, timeout=CLI_TIMEOUT_SECONDS
                )
            if proc is None:
                proc = run_resolved(
                    agents_cli_argv(args),
                    resolve_executable=False,
                    cwd=str(plan.cwd),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=CLI_TIMEOUT_SECONDS,
                )
        except subprocess.TimeoutExpired:
            logger.warning("agents-cli %s timed out", " ".join(without_values(args)))
            return CliResult(
                -1, error=f"Timed out after {CLI_TIMEOUT_SECONDS}s.", timed_out=True
            )
        finally:
            _note_child(started_at, started, read_timing)
    if proc.returncode != 0:
        payload = _try_parse_json(proc.stdout)
        err_msg = json_error_message(payload) or _last_line(proc.stderr)
        return CliResult(
            proc.returncode,
            payload=payload,
            error=err_msg,
            error_code=json_error_code(payload),
        )
    try:
        return CliResult(
            0, payload=json.loads(proc.stdout), size=len(proc.stdout.encode("utf-8"))
        )
    except ValueError:
        return CliResult(1, error="The command did not print JSON.")


def stream_agents_cli(args: Sequence[str], plan: RunPlan) -> Iterator[str]:
    """Start `agents-cli <args>` (an `--events jsonl` command) and yield its lines.

    The child starts before this returns, so it takes this request's env (the
    person's token and project ids). Each stdout line passes through as
    `jobs.event_line` makes it: an event as printed, other text as a `log`
    event. A child that fails or times out without printing a `result` or
    `error` line ends with an `error` line. Closing the iterator stops the child.
    """
    _check_argv(args)
    process = popen_resolved(
        agents_cli_argv(args),
        resolve_executable=False,
        cwd=str(plan.cwd),
        env=_child_env(args, plan),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return _child_lines(process, args)


def _child_lines(process: Popen[str], args: Sequence[str]) -> Iterator[str]:
    stderr: list[str] = []
    timer = threading.Timer(CLI_TIMEOUT_SECONDS, process.kill)
    reader = threading.Thread(
        target=lambda: stderr.extend(process.stderr or ()), daemon=True
    )
    timer.start()
    reader.start()
    ended = False
    try:
        for raw in process.stdout or ():
            line = event_line(raw.rstrip("\r\n"), "log")
            ended = ended or _is_last_event(line)
            yield line
        returncode = process.wait()
        reader.join()
        if not ended and returncode != 0:
            timed_out = not timer.is_alive()
            if timed_out:
                logger.warning("agents-cli %s timed out", " ".join(without_values(args)))
            message = (
                f"Timed out after {CLI_TIMEOUT_SECONDS}s."
                if timed_out
                else _last_line("".join(stderr))
            )
            yield json.dumps({"type": "error", "message": message})
    finally:
        timer.cancel()
        if process.poll() is None:
            process.kill()
            process.wait()


def _is_last_event(line: str) -> bool:
    try:
        value = json.loads(line)
    except ValueError:
        return False
    return isinstance(value, dict) and value.get("type") in ("result", "error")


def _note_child(
    started_at: float, started: float, read_timing: Callable[[], str]
) -> None:
    """Add the child's wall time and its own timing lines to this request's timing."""
    request = timing.current()
    if request is None:
        return
    try:
        request.add_child((time.monotonic() - started) * 1000, started_at, read_timing())
    except Exception:
        logger.debug("Could not read child timing", exc_info=True)


def without_values(args: Sequence[str]) -> list[str]:
    """`args` for a log line: an action's `--param NAME=VALUE` keeps only its name."""
    shown: list[str] = []
    for arg in args:
        if shown and shown[-1] == "--param":
            arg = arg.partition("=")[0] + "=..."
        elif arg.startswith("--param="):
            arg = "--param=" + arg.removeprefix("--param=").partition("=")[0] + "=..."
        shown.append(arg)
    return shown


def _child_env(args: Sequence[str], plan: RunPlan) -> dict[str, str]:
    """The child's environment: `plan`'s extensions, plus the signed-in person's token on the team instance.

    A child that runs the user-scope hooks for fleet rows, tabs, traces or
    actions also gets the person's ID token while it is good (see `_credentials`).
    NO_GCE_CHECK stops google-auth from falling back to the instance's service
    account if a command ever asks for Application Default Credentials.
    """
    # A hub read writes no activity record, starts no hub and sends no telemetry.
    base = read_env(plan)
    person = current_person()
    if person is None:
        return base
    # Only the team instance serves a person; its checks in the child key off this.
    env = {**base, "NO_GCE_CHECK": "true", _HOST_ENV: "remote"}
    env.pop(ACCESS_TOKEN_ENV, None)
    if person.token is not None:
        env[ACCESS_TOKEN_ENV] = person.token
        env[ACCESS_EMAIL_ENV] = person.email
    known = seeded_project_ids()
    if known:
        env[PROJECT_IDS_ENV] = format_project_ids(known)
    id_token = person.cloud_run_token()
    if (
        id_token
        and id_token_extensions()
        and plan.scope is ExtensionScope.USER
        and _runs_id_token_hooks(args)
    ):
        env[ID_TOKEN_ENV] = id_token
    return env


def _runs_id_token_hooks(args: Sequence[str]) -> bool:
    """Whether `args` runs one of `_ID_TOKEN_COMMANDS` (not `hub tabs start`)."""
    words = tuple(args[:3])
    return words != ("hub", "tabs", "start") and any(
        words[: len(command)] == command for command in _ID_TOKEN_COMMANDS
    )


# Project number to id answers the team instance hands a fleet read's child, as
# `NUMBER=ID,...`; the child skips those Resource Manager lookups.
PROJECT_IDS_ENV = "ACC_PROJECT_IDS"
# Pairs one child gets at most.
MAX_KNOWN_PROJECT_IDS = 200
_PROJECT_NUMBER = re.compile(r"[0-9]{1,20}")
_seeded_project_ids: contextvars.ContextVar[Mapping[str, str] | None] = (
    contextvars.ContextVar("seeded_project_ids", default=None)
)


def format_project_ids(pairs: Mapping[str, str]) -> str:
    return ",".join(f"{number}={project}" for number, project in pairs.items())


def parse_project_ids(text: str) -> dict[str, str]:
    """`NUMBER=ID,...` as a dict, keeping only well-formed pairs, at most `MAX_KNOWN_PROJECT_IDS`."""
    found: dict[str, str] = {}
    for pair in text.split(","):
        number, _, project = pair.partition("=")
        if _PROJECT_NUMBER.fullmatch(number) and PROJECT_ID.fullmatch(project):
            found[number] = project
        if len(found) == MAX_KNOWN_PROJECT_IDS:
            break
    return found


@contextlib.contextmanager
def seeding_project_ids(pairs: Mapping[str, str]) -> Iterator[None]:
    """Hand `pairs` to the children started inside, as `PROJECT_IDS_ENV` (signed-in person only)."""
    reset = _seeded_project_ids.set(pairs)
    try:
        yield
    finally:
        _seeded_project_ids.reset(reset)


def seeded_project_ids() -> Mapping[str, str]:
    return _seeded_project_ids.get() or {}


class PersonProjectIds:
    """The team instance's project number to id answers, per person, for `ttl_seconds`.

    A child reports the lookups it made as `project_ids` in its JSON; the next
    child for the same person gets them through `PROJECT_IDS_ENV`. Never shared
    between people: who may read a project differs. At most `max_entries`
    answers are kept; the oldest go first.
    """

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        ttl_seconds: float = 600,
        max_entries: int = 4096,
        max_per_person: int = MAX_KNOWN_PROJECT_IDS,
    ) -> None:
        self._clock = clock
        self._ttl = ttl_seconds
        self._max_entries = max_entries
        self._max_per_person = max_per_person
        self._lock = threading.Lock()
        # (email, number) -> (expires at, project id)
        self._entries: dict[tuple[str, str], tuple[float, str]] = {}

    def known(self, email: str) -> dict[str, str]:
        now = self._clock()
        with self._lock:
            found = {
                number: project
                for (who, number), (until, project) in self._entries.items()
                if who == email and until > now
            }
        return dict(list(found.items())[:MAX_KNOWN_PROJECT_IDS])

    def learn(self, email: str, payload: Any) -> None:
        """Keep the `project_ids` a child's JSON reported; anything malformed is ignored."""
        reported = payload.get("project_ids") if isinstance(payload, Mapping) else None
        if not isinstance(reported, Mapping):
            return
        now = self._clock()
        with self._lock:
            for number, project in reported.items():
                # Each pair on its own: nothing a value holds can become another pair.
                if not (
                    isinstance(number, str)
                    and isinstance(project, str)
                    and _PROJECT_NUMBER.fullmatch(number)
                    and PROJECT_ID.fullmatch(project)
                ):
                    continue
                kept = self._entries.get((email, number))
                # The same answer again keeps its first expiry, so a cached read cannot renew it.
                if kept is None or kept[0] <= now or kept[1] != project:
                    self._entries[email, number] = (now + self._ttl, project)
                self._forget(email, number, now)

    def _forget(self, email: str, newest: str, now: float) -> None:
        """Drop expired answers, then the oldest past the caps (per person first), never `newest`. Hold the lock."""
        for key in [k for k, e in self._entries.items() if e[0] <= now]:
            del self._entries[key]
        newest_key = (email, newest)
        for mine_only, cap in ((True, self._max_per_person), (False, self._max_entries)):
            others = sorted(
                (
                    k
                    for k in self._entries
                    if k != newest_key and (not mine_only or k[0] == email)
                ),
                key=lambda k: self._entries[k][0],
            )
            for key in others[: max(len(others) - (cap - 1), 0)]:
                del self._entries[key]


_NO_STDERR_MESSAGE = "The command failed without a message."


def _try_parse_json(text: str) -> Any:
    if not text or not text.strip():
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def json_error_message(payload: Any) -> str | None:
    """Human error message from a `--json` `{"error": {"message": ...}}` payload, or None."""
    if not isinstance(payload, Mapping):
        return None
    err = payload.get("error")
    if isinstance(err, Mapping) and isinstance(err.get("message"), str):
        return err["message"]
    return None


def json_error_code(payload: Any) -> str:
    """Machine error code from a `--json` `{"error": {"code": ...}}` payload, or empty."""
    if not isinstance(payload, Mapping):
        return ""
    err = payload.get("error")
    if isinstance(err, Mapping) and isinstance(err.get("code"), str):
        return err["code"].strip()
    return ""


def _last_line(stderr: str) -> str:
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    return lines[-1] if lines else _NO_STDERR_MESSAGE
