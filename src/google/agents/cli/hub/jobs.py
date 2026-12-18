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

"""Jobs: long agents-cli commands with a file-backed, replayable event log.

The hub starts the command, appends each line it prints to
`<jobs root>/<job_id>/events.jsonl` (the jobs root is the repo's
`artifacts/jobs` unless the manager has a fixed root), and ends the log with its own
`{"type": "job_end", "state": ..., "exit_code": ...}` line. A reader can replay
the log from any line and follow it until that line, so a dropped connection
loses nothing. One job runs per (agent, operation); a second start raises
`JobRunningError` with the running job's id. Cancel signals the process group:
SIGINT, then SIGTERM, then SIGKILL.

This is transport: the hub keeps job files and
signals processes, and never reads meaning into the command's events.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any

from google.agents.cli._activity import JOB_ID_ENV
from google.agents.cli._runner import (
    agents_cli_argv as _agents_cli_argv,
)
from google.agents.cli._runner import (
    popen_resolved,
)

if TYPE_CHECKING:
    from subprocess import Popen

logger = logging.getLogger(__name__)

EVENTS_FILE = "events.jsonl"
STATE_FILE = "job.json"
JOB_END = "job_end"
# How long each cancel signal gets before the next, stronger one.
CANCEL_GRACE_SECONDS = 5.0
# How often a reader following a running job looks for new lines.
FOLLOW_POLL_SECONDS = 0.2
# How long an unknown job id is remembered as unknown, so one request scans the repos once.
MISS_SECONDS = 5.0

# Builds the argv for `agents-cli <args>`; tests swap in another program.
Launcher = Callable[[Sequence[str]], list[str]]


class JobRunningError(RuntimeError):
    """A job for the same agent and operation is still running (409)."""

    def __init__(self, job_id: str) -> None:
        super().__init__(f"Job {job_id} is still running.")
        self.job_id = job_id


class JobNotFoundError(LookupError):
    """No job with that id under this hub (404)."""


@dataclass
class _Job:
    job_id: str
    agent: str
    operation: str
    folder: Path
    process: Popen[str]
    started: str
    cwd: Path
    cancelled: bool = False
    write_lock: threading.Lock = field(default_factory=threading.Lock)
    pumps: list[threading.Thread] = field(default_factory=list)


class JobManager:
    """The jobs one hub started. Thread-safe; every route request shares it."""

    def __init__(
        self,
        root: Path | None,
        launcher: Launcher = _agents_cli_argv,
        on_job_end: Callable[[str, str], None] | None = None,
        on_job_progress: Callable[[str, str, str], None] | None = None,
        repos: Callable[[], Iterable[Path]] = lambda: (),
    ) -> None:
        # None: each job lives under its own repo; `repos` lists where to look for old ones.
        self._root = root
        self._repos = repos
        self._launcher = launcher
        # Called when any job ends, before its job_end line is written.
        self._on_job_end = on_job_end
        self._on_job_progress = on_job_progress
        self._lock = threading.Lock()
        self._running: dict[tuple[str, str, Path], _Job] = {}
        # Folders of jobs an earlier hub started, so a second lookup skips the scan.
        self._found: dict[str, Path] = {}
        # Ids that no repo had, with when: a request looks a job up twice.
        self._missed: dict[str, float] = {}
        self._jobs: dict[str, _Job] = {}

    def start(
        self,
        agent: str,
        operation: str,
        args: Sequence[str],
        cwd: Path,
        env: Mapping[str, str] | None = None,
    ) -> str:
        """Start `agents-cli <args>` in `cwd` as a job and return its id.

        `env` is the child's whole environment; None inherits this process's.
        """
        with self._lock:
            running = self._running.get((agent, operation, cwd))
            if running is not None:
                raise JobRunningError(running.job_id)
            job_id = f"{operation}-{int(time.time())}-{secrets.token_hex(4)}"
            folder = (self._root or cwd / "artifacts" / "jobs") / job_id
            folder.mkdir(parents=True)
            (folder / EVENTS_FILE).touch()
            # Jobs (eval run, deploy) run as if typed in the repo; `env` says which
            # extensions that includes. They write activity records as the hub's
            # (#898): caller `acc`, and no inherited opt-out.
            child = dict(os.environ if env is None else env)
            child.pop("AGENTS_CLI_ACC", None)
            child["AGENTS_CLI_CALLER"] = "acc"
            child[JOB_ID_ENV] = job_id
            process = popen_resolved(
                self._launcher(args),
                resolve_executable=False,
                cwd=str(cwd),
                env=child,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                **_new_process_group(),
            )
            job = _Job(job_id, agent, operation, folder, process, _now(), cwd)
            self._running[agent, operation, cwd] = job
            self._jobs[job_id] = job
            self._write_state(job, "running", None)
        for stream, kind in ((process.stdout, "output"), (process.stderr, "stderr")):
            pump = threading.Thread(
                target=self._pump, args=(job, stream, kind), daemon=True
            )
            job.pumps.append(pump)
            pump.start()
        threading.Thread(target=self._wait, args=(job,), daemon=True).start()
        return job_id

    def running(self) -> bool:
        """Whether any job is running."""
        with self._lock:
            return bool(self._running)

    def owns(self, job_id: str | None, *, operation: str) -> bool:
        """Whether this hub started `job_id` for `operation`."""
        if not job_id:
            return False
        with self._lock:
            job = self._jobs.get(job_id)
            return job is not None and job.operation == operation

    def state(self, job_id: str) -> dict[str, Any]:
        """The job's state file: id, agent, operation, state, started, exit_code."""
        path = self._folder(job_id) / STATE_FILE
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise JobNotFoundError(job_id) from e

    def events(self, job_id: str, offset: int = 0) -> Iterator[tuple[int, str]]:
        """(line number, line) from `offset`, following until the `job_end` line."""
        path = self._folder(job_id) / EVENTS_FILE
        if not path.is_file():
            raise JobNotFoundError(job_id)
        line_no = 0
        with path.open("rb") as log:
            while True:
                start = log.tell()
                line = log.readline()
                if not line.endswith(b"\n"):
                    if job_id not in self._jobs:
                        # Started by an earlier hub process: nothing will append.
                        return
                    # Nothing complete yet: go back to the line's start and wait.
                    log.seek(start)
                    time.sleep(FOLLOW_POLL_SECONDS)
                    continue
                text = line.decode("utf-8", errors="replace").rstrip("\n")
                if line_no >= offset:
                    yield line_no, text
                line_no += 1
                if _is_job_end(text):
                    return

    def cancel(self, job_id: str) -> dict[str, Any]:
        """Signal the job's process group to stop; returns its current state."""
        job = self._jobs.get(job_id)
        if job is None:
            return self.state(job_id)
        if job.process.poll() is None:
            job.cancelled = True
            threading.Thread(target=self._escalate, args=(job,), daemon=True).start()
        return self.state(job_id)

    def _folder(self, job_id: str) -> Path:
        job = self._jobs.get(job_id)
        if job is not None:
            return job.folder
        if job_id in self._found:
            return self._found[job_id]
        if time.monotonic() - self._missed.get(job_id, -MISS_SECONDS) < MISS_SECONDS:
            raise JobNotFoundError(job_id)
        roots = (
            [self._root]
            if self._root
            else [r / "artifacts" / "jobs" for r in self._repos()]
        )
        for root in roots:
            folder = (root / job_id).resolve()
            if folder.is_relative_to(root.resolve()) and folder.is_dir():
                self._found[job_id] = folder
                return folder
        if len(self._missed) >= 256:
            self._missed.clear()
        self._missed[job_id] = time.monotonic()
        raise JobNotFoundError(job_id)

    def _pump(self, job: _Job, stream: IO[str] | None, kind: str) -> None:
        if stream is None:
            return
        for raw in stream:
            line = event_line(raw.rstrip("\r\n"), kind)
            self._append(job, line)
            if self._on_job_progress is not None:
                step = _progress_step(line)
                if step is not None:
                    self._on_job_progress(job.operation, job.agent, step)

    def _wait(self, job: _Job) -> None:
        exit_code = job.process.wait()
        # Every line the process printed is in the log before job_end. A child
        # that outlives it and keeps the pipes open only delays this so long.
        for pump in job.pumps:
            pump.join(timeout=CANCEL_GRACE_SECONDS)
        if job.cancelled:
            state = "cancelled"
        else:
            state = "succeeded" if exit_code == 0 else "failed"
        if self._on_job_end is not None:
            self._on_job_end(job.operation, job.agent)
        self._append(
            job, json.dumps({"type": JOB_END, "state": state, "exit_code": exit_code})
        )
        with self._lock:
            self._write_state(job, state, exit_code)
            if self._running.get((job.agent, job.operation, job.cwd)) is job:
                del self._running[job.agent, job.operation, job.cwd]

    def _escalate(self, job: _Job) -> None:
        for sig in _cancel_signals():
            if job.process.poll() is not None:
                return
            _signal_group(job.process, sig)
            try:
                job.process.wait(timeout=CANCEL_GRACE_SECONDS)
                return
            except subprocess.TimeoutExpired:
                continue
        _signal_group(job.process, _KILL)

    def _append(self, job: _Job, line: str) -> None:
        with (
            job.write_lock,
            (job.folder / EVENTS_FILE).open("a", encoding="utf-8") as log,
        ):
            log.write(line + "\n")

    def _write_state(self, job: _Job, state: str, exit_code: int | None) -> None:
        body = {
            "job_id": job.job_id,
            "agent": job.agent,
            "operation": job.operation,
            "state": state,
            "started": job.started,
            "exit_code": exit_code,
        }
        # Write then rename, so a reader never sees a half-written file.
        staged = job.folder / f"{STATE_FILE}.tmp"
        staged.write_text(json.dumps(body), encoding="utf-8")
        os.replace(staged, job.folder / STATE_FILE)


def event_line(text: str, kind: str) -> str:
    """A command's `--events jsonl` line as is; any other text wrapped as an event."""
    try:
        value = json.loads(text)
    except ValueError:
        value = None
    if isinstance(value, dict) and isinstance(value.get("type"), str):
        if value["type"] != JOB_END:
            return text
    return json.dumps({"type": kind, "text": text})


def _is_job_end(text: str) -> bool:
    try:
        value = json.loads(text)
    except ValueError:
        return False
    return isinstance(value, dict) and value.get("type") == JOB_END


def _progress_step(text: str) -> str | None:
    try:
        value = json.loads(text)
    except ValueError:
        return None
    if isinstance(value, dict) and value.get("type") == "progress":
        step = value.get("step")
        return step if isinstance(step, str) and step else None
    return None


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# SIGKILL does not exist on Windows; there the last step is Popen.kill().
_KILL = getattr(signal, "SIGKILL", -1)


def _new_process_group() -> dict[str, Any]:
    # A process group lets cancel reach the command's own children too.
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
    return {"start_new_session": True}


def _cancel_signals() -> tuple[int, ...]:
    if os.name == "nt":
        return (getattr(signal, "CTRL_BREAK_EVENT", signal.SIGTERM), signal.SIGTERM)
    return (signal.SIGINT, signal.SIGTERM)


def _signal_group(process: Popen[str], sig: int) -> None:
    try:
        if sig == _KILL and os.name == "nt":
            process.kill()
        elif os.name == "nt":
            process.send_signal(sig)
        else:
            os.killpg(process.pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        logger.warning("Could not signal job process %s", process.pid, exc_info=True)
