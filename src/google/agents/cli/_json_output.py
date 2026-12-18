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

"""Machine-readable output: `--json` and `--events jsonl`.

A command opts in with ``@json_output`` (adds ``--json``) or
``@json_output(events=True)`` (adds ``--events jsonl`` too) and reports its
result with ``emit_result()``. While either flag is set, stdout carries only
that contract:

* ``--json``: one JSON document, the result or ``{"error": {...}}``.
* ``--events jsonl``: one JSON object per line (``progress``, ``log``), ending
  with exactly one ``result`` or ``error`` line.

An error is ``{"code", "message", "exit_code"}``, plus ``step`` (the last
progress step) when one was reported. ``code`` is a snake_case string, the
same object the hub answers with (``{"error": {"code", "message"}}``).

Everything else the command prints (``click.echo``, Rich, child processes)
goes to stderr with ``--json``, and becomes ``log`` events with ``--events``.
"""

from __future__ import annotations

import contextlib
import dataclasses
import enum
import functools
import io
import json
import logging
import os
import re
import signal
import sys
import threading
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, date, datetime
from pathlib import PurePath
from types import FrameType
from typing import IO, Any, NoReturn, TextIO, TypeVar

import click

from google.agents.cli._output import emit, log_records_to

_T = TypeVar("_T")

_EVENTS_FORMAT = "jsonl"
_SIGTERM_EXIT_CODE = 128 + 15
_NO_RESULT = "The command finished without a result. This is a bug in agents-cli."
# CSI sequences (colors, cursor moves), e.g. from a Rich console created while
# stdout was still a terminal.
_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_LOG_LEVELS = {
    logging.DEBUG: "debug",
    logging.INFO: "info",
    logging.WARNING: "warning",
    logging.ERROR: "error",
    logging.CRITICAL: "error",
}


class OutputMode(enum.Enum):
    """How the running command writes its output."""

    HUMAN = "human"
    JSON = "json"
    EVENTS = "events"


class ErrorCode(enum.StrEnum):
    """Typed machine error codes emitted by `CommandError` and `--json`."""

    BAD_PARAM = "bad_param"
    INVALID_PATH = "invalid_path"
    NOT_SIGNED_IN = "not_signed_in"
    FORBIDDEN = "forbidden"
    NOT_FOUND = "not_found"
    ALREADY_EXISTS = "already_exists"
    RATE_LIMITED = "rate_limited"
    STORE_UNAVAILABLE = "store_unavailable"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERNAL = "internal"


_Code = ErrorCode


class CommandError(click.ClickException):
    """A ClickException with its own error ``code`` for --json and --events.

    For failures a caller can act on, e.g. ``CommandError("not_signed_in",
    ...)``. Any other ClickException is reported as ``failed``.
    """

    def __init__(self, code: str, message: str, *, exit_code: int = 1) -> None:
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code


def format_error_payload(
    code: str,
    message: str,
    exit_code: int,
    *,
    step: str | None = None,
) -> dict[str, Any]:
    """Single owner of the `--json` / `--events` error object shape."""
    error: dict[str, Any] = {
        "code": code,
        "message": message,
        "exit_code": exit_code,
    }
    if step is not None:
        error["step"] = step
    return error


def json_error_boundary(as_json: bool, fn: Callable[[], _T]) -> _T:
    """Emit structured `CommandError` JSON on stdout when a manual `--json` flag is set."""
    try:
        return fn()
    except CommandError as exc:
        if as_json:
            emit({"error": format_error_payload(exc.code, exc.message, exc.exit_code)})
            raise click.exceptions.Exit(exc.exit_code) from exc
        raise


class _Terminated(KeyboardInterrupt):
    """SIGTERM, raised like Ctrl+C so the command's cleanup still runs."""


class _ContractWriter:
    """The only writer to the real stdout: whole lines, flushed one by one."""

    def __init__(self, stream: TextIO) -> None:
        self._stream = stream
        self._lock = threading.Lock()
        self._closed = False

    def write(self, obj: Mapping[str, Any], *, last: bool = False) -> None:
        line = json.dumps(obj, default=_json_default) + "\n"
        with self._lock:
            # Nothing may follow the result or error line.
            if self._closed:
                return
            self._stream.write(line)
            self._stream.flush()
            self._closed = last


class _LogLineStream(io.TextIOBase):
    """A text stream that turns each line written to it into a `log` event."""

    def __init__(self, session: _Session, source: str) -> None:
        super().__init__()
        self._session = session
        self._source = source
        self._pending = ""
        self._lock = threading.Lock()

    @property
    def encoding(self) -> str:
        return "utf-8"

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        with self._lock:
            # A carriage return ends a line too: tools redraw progress with it.
            *lines, self._pending = re.split(r"\r\n|\r|\n", self._pending + text)
        for line in lines:
            self._log(line)
        return len(text)

    def flush_pending(self) -> None:
        """Log what's left of an unfinished line."""
        with self._lock:
            line, self._pending = self._pending, ""
        self._log(line)

    def _log(self, line: str) -> None:
        line = _ANSI_ESCAPE.sub("", line).rstrip()
        if line:
            self._session.write_event(
                "log", level="info", source=self._source, message=line
            )


class _Session:
    """State of one command run with --json or --events."""

    def __init__(self, mode: OutputMode, writer: _ContractWriter) -> None:
        self.mode = mode
        self._writer = writer
        self._streams: list[_LogLineStream] = []
        self.finished = False
        # The last step progress() reported, named by an error.
        self.step: str | None = None

    def log_stream(self, source: str) -> _LogLineStream:
        stream = _LogLineStream(self, source)
        self._streams.append(stream)
        return stream

    def write_event(self, event_type: str, **fields: Any) -> None:
        self._writer.write({"type": event_type, "ts": _timestamp(), **fields})

    def write_result(self, data: Mapping[str, Any]) -> None:
        if self.mode is OutputMode.JSON:
            self._finish(data)
        else:
            self._finish({"type": "result", "ts": _timestamp(), "data": data})

    def write_error(self, error: Mapping[str, Any]) -> None:
        if self.mode is OutputMode.JSON:
            self._finish({"error": error})
        else:
            self._finish({"type": "error", "ts": _timestamp(), "error": error})

    def log_record(self, record: logging.LogRecord, message: str) -> None:
        level = _LOG_LEVELS.get(record.levelno, "info")
        self.write_event("log", level=level, source="agents-cli", message=message)

    def _finish(self, obj: Mapping[str, Any]) -> None:
        # Unfinished lines belong before the last line.
        for stream in self._streams:
            stream.flush_pending()
        self._writer.write(obj, last=True)
        self.finished = True


# The command run in progress, if it uses --json or --events. One per process,
# and visible from every thread: worker threads report progress too.
_active: _Session | None = None


def json_output(func: Callable[..., Any] | None = None, *, events: bool = False) -> Any:
    """Add `--json` (and with ``events=True``, `--events jsonl`) to a command.

    Apply it below ``@click.command()``. The command reports its result with
    emit_result(); slow commands also report steps with progress(). Passing
    both flags, or either with -i/--interactive, is a usage error.
    """

    def decorate(f: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(f)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            mode = _requested_mode(
                kwargs.pop("json_output_json", False),
                kwargs.pop("json_output_events", None),
            )
            if mode is OutputMode.HUMAN:
                return f(*args, **kwargs)
            return _run_with_machine_output(mode, f, args, kwargs)

        if events:
            wrapper = click.option(
                "--events",
                "json_output_events",
                type=click.Choice([_EVENTS_FORMAT]),
                default=None,
                help="Stream progress on stdout as JSON Lines, ending with one "
                "result or error line. Other output goes to the log events.",
            )(wrapper)
        return click.option(
            "--json",
            "json_output_json",
            is_flag=True,
            default=False,
            help="Print the result on stdout as one JSON document. Other output "
            "goes to stderr.",
        )(wrapper)

    return decorate(func) if func is not None else decorate


def output_mode() -> OutputMode:
    """The output mode of the running command."""
    session = _active
    return session.mode if session else OutputMode.HUMAN


def emit_result(result: Any) -> None:
    """Report the command's result: a dataclass instance or a mapping.

    Does nothing in human mode, where the command prints for people itself.
    Call it once, when the command has done its work.
    """
    session = _active
    if session is None:
        return
    if session.finished:
        raise RuntimeError("emit_result() was called twice in one command run.")
    if dataclasses.is_dataclass(result) and not isinstance(result, type):
        data = dataclasses.asdict(result)
    elif isinstance(result, Mapping):
        data = dict(result)
    else:
        raise TypeError(f"emit_result() needs a dataclass or a mapping, not {result!r}")
    session.write_result(data)


def progress(
    step: str,
    message: str,
    *,
    current: int | None = None,
    total: int | None = None,
    data: Mapping[str, Any] | None = None,
    update_step: bool = True,
) -> None:
    """Report that ``step`` (a stable id, e.g. "build_image") started or advanced.

    Only `--events jsonl` shows it; in other modes the command's own output
    already tells people what's happening. An error names the last step unless
    `update_step` is False (used by sub-milestones inside an active step).
    """
    session = _active
    if session is None:
        return
    if update_step:
        session.step = step
    if session.mode is not OutputMode.EVENTS:
        return
    extra: dict[str, Any] = {
        name: value
        for name, value in (("current", current), ("total", total))
        if value is not None
    }
    if data:
        extra["data"] = dict(data)
    session.write_event("progress", step=step, message=message, **extra)


def event_log_stream(source: str) -> io.TextIOBase:
    """A stream whose lines become `log` events from ``source`` (a tool name).

    Only valid while the running command uses `--events jsonl`.
    """
    session = _active
    if session is None or session.mode is not OutputMode.EVENTS:
        raise RuntimeError("event_log_stream() needs a command run with --events.")
    return session.log_stream(source)


def _requested_mode(as_json: bool, events: str | None) -> OutputMode:
    if as_json and events:
        raise click.UsageError(
            "--json and --events are alternatives; pass only one. Use --json for "
            "one result document, or --events jsonl to stream progress."
        )
    if not as_json and not events:
        return OutputMode.HUMAN
    ctx = click.get_current_context()
    if ctx.params.get("interactive"):
        flag = "--json" if as_json else "--events"
        raise click.UsageError(
            f"-i/--interactive can't be combined with {flag}, which never prompts. "
            "Drop -i and pass the values as flags (or --yes to accept defaults)."
        )
    return OutputMode.JSON if as_json else OutputMode.EVENTS


def _run_with_machine_output(
    mode: OutputMode, f: Callable[..., Any], args: tuple, kwargs: dict
) -> Any:
    global _active
    with _stdout_reserved() as real_stdout:
        session = _Session(mode, _ContractWriter(real_stdout))
        _active = session
        try:
            with contextlib.ExitStack() as stack:
                if mode is OutputMode.JSON:
                    stack.enter_context(_replaced_stdout(sys.stderr))
                else:
                    stack.enter_context(_replaced_stdout(session.log_stream("stdout")))
                    stack.enter_context(log_records_to(session.log_record))
                stack.enter_context(_sigterm_interrupts())
                return _run_reporting_errors(session, f, args, kwargs)
        finally:
            _active = None


@contextlib.contextmanager
def _stdout_reserved() -> Iterator[TextIO]:
    """Yield the real stdout and keep everything else off it until the end.

    On POSIX, file descriptor 1 is pointed at stderr too, which catches output
    that bypasses sys.stdout: child processes that inherit stdout, C code.
    """
    sys.stdout.flush()
    stdout_fd = _fileno(sys.stdout)
    stderr_fd = _fileno(sys.stderr)
    if os.name == "nt" or stdout_fd is None or stderr_fd is None:
        # Windows children inherit handles, not fd 1; _runner passes the stream
        # explicitly instead.
        yield sys.stdout
        return
    saved_fd = os.dup(stdout_fd)
    try:
        os.dup2(stderr_fd, stdout_fd)
        with open(saved_fd, "w", encoding="utf-8", closefd=False) as real_stdout:
            yield real_stdout
    finally:
        sys.stdout.flush()
        os.dup2(saved_fd, stdout_fd)
        os.close(saved_fd)


def _fileno(stream: IO[str]) -> int | None:
    try:
        return stream.fileno()
    except (AttributeError, OSError, ValueError, io.UnsupportedOperation):
        return None


@contextlib.contextmanager
def _replaced_stdout(stream: TextIO | io.TextIOBase) -> Iterator[None]:
    # click.echo and Rich consoles without a file look up sys.stdout on every
    # write, so they follow the swap.
    previous = sys.stdout
    sys.stdout = stream
    try:
        yield
    finally:
        sys.stdout = previous
        if isinstance(stream, _LogLineStream):
            stream.flush_pending()


@contextlib.contextmanager
def _sigterm_interrupts() -> Iterator[None]:
    """Raise SIGTERM as _Terminated, so the error line is written before exit."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = signal.signal(signal.SIGTERM, _raise_terminated)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def _raise_terminated(_signum: int, _frame: FrameType | None) -> NoReturn:
    raise _Terminated


def _run_reporting_errors(
    session: _Session, f: Callable[..., Any], args: tuple, kwargs: dict
) -> Any:
    """Run the command; on failure, write the error unless a result was written.

    Exceptions are re-raised, so the CLI still prints the human error on
    stderr (its last line, which the hub reports) and exits with the same code
    as without the flags.
    """
    try:
        value = f(*args, **kwargs)
        if not session.finished:
            raise RuntimeError(_NO_RESULT)
        return value
    except click.exceptions.Exit as e:
        # A command can finish with a result and still exit non-zero, e.g. an
        # eval that misses its thresholds; then there is nothing to add.
        if not session.finished:
            if e.exit_code == 0:
                _write_error(session, _Code.INTERNAL, _NO_RESULT, 1)
                raise click.exceptions.Exit(1) from e
            _write_error(
                session,
                _Code.FAILED,
                f"The command exited with code {e.exit_code}.",
                e.exit_code,
            )
        raise
    except click.UsageError as e:
        _write_error(session, _Code.BAD_PARAM, e.format_message(), e.exit_code)
        raise
    except CommandError as e:
        _write_error(session, e.code, e.format_message(), e.exit_code)
        raise
    except click.ClickException as e:
        _write_error(session, _Code.FAILED, e.format_message(), e.exit_code)
        raise
    except click.Abort:
        _write_error(session, _Code.CANCELLED, "The command was aborted.", 1)
        raise
    except _Terminated as e:
        _write_error(
            session,
            _Code.CANCELLED,
            "The command was stopped (SIGTERM).",
            _SIGTERM_EXIT_CODE,
        )
        click.echo("Operation stopped (SIGTERM).", err=True)
        raise click.exceptions.Exit(_SIGTERM_EXIT_CODE) from e
    except KeyboardInterrupt:
        _write_error(session, _Code.CANCELLED, "The command was cancelled.", 130)
        raise
    except Exception as e:
        _write_error(
            session, _Code.INTERNAL, f"Internal error: {type(e).__name__}: {e}", 1
        )
        raise


def _write_error(session: _Session, code: str, message: str, exit_code: int) -> None:
    if session.finished:
        return
    session.write_error(format_error_payload(code, message, exit_code, step=session.step))


def _timestamp() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _json_default(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, PurePath):
        return value.as_posix()
    if isinstance(value, enum.Enum):
        return value.value
    raise TypeError(f"{type(value).__name__} is not JSON serializable")
