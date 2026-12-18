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

"""A warm `agents-cli` that forks one child per hub command (#585).

Starting `agents-cli` costs about 0.4 s before a command does any work (Python
start, imports, extension discovery). `hub serve` and the team instance start one
zygote process at launch: it imports the CLI and the hub's read commands, then
waits. For each command the hub sends it the argv, env and cwd, plus the child's
stdout, stderr and a status socket; the zygote forks, and the child takes on that
env and cwd and runs the command as `python -m google.agents.cli.main` would.

Each command is still its own process: the person's token lives only in their
child's env, the hub can kill the child at its timeout, and nothing a command
does reaches the next one. Extensions are discovered in each child, for its
own cwd and scope, so an install or update shows on the next command.

The zygote never starts a thread or opens a network client, and it refuses to
fork if a thread appears. Anything that goes wrong before the child has
started the command (no zygote, it died, it refused, the platform has no
`fork`) returns None and the hub spawns `agents-cli` as before. The child says
it started by writing its pid first; if that write fails, it exits without
running the command, so no command runs twice.
"""

from __future__ import annotations

import atexit
import contextlib
import json
import logging
import os
import selectors
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from google.agents.cli._runner import popen_resolved

if TYPE_CHECKING:
    from subprocess import Popen

logger = logging.getLogger(__name__)

# What a child runs, as `python -m` would.
CLI_MODULE = "google.agents.cli.main"
# Set to 0 to make the hub spawn every command, as before #585.
FORKSERVER_ENV = "AGENTS_CLI_HUB_FORKSERVER"
# Modules the zygote imports before it waits: the CLI's entry point and the
# commands the hub runs on every page. A module that fails to import is skipped.
PRELOAD = (
    # Not `google.agents.cli.main` itself: each child runs it as `__main__`, as
    # `python -m` does, so a kept copy would make two root groups.
    "click",
    "requests",
    "google.auth.transport.requests",
    "google.agents.cli._activity",
    "google.agents.cli._telemetry",
    "google.agents.cli._click",
    "google.agents.cli._project",
    "google.agents.cli._runner",
    "google.agents.cli._output",
    "google.agents.cli._uv_index",
    "google.agents.cli.extension._loader",
    "google.agents.cli.hub.api",
    "google.agents.cli.hub.runtime",
    "google.agents.cli.hub.cmd_hub_group",
    "google.agents.cli.hub.cmd_agents_group",
    "google.agents.cli.hub.cmd_agents_list",
    "google.agents.cli.hub.cmd_fleet_metrics",
    "google.agents.cli.hub.cmd_signals",
    "google.agents.cli.hub.sources.cmd_sources",
    "google.agents.cli.hub.cmd_tabs",
    "google.agents.cli.hub.cmd_panels",
    "google.agents.cli.hub.cmd_traces",
    "google.agents.cli.hub.cmd_metrics",
    "google.agents.cli.hub.cmd_actions",
    "google.agents.cli.hub.cmd_status",
    "google.agents.cli.hub.cmd_session",
    "google.agents.cli.eval.cmd_eval_group",
    "google.agents.cli.eval.cmd_runs",
    "google.agents.cli.eval.cmd_dataset",
    "google.agents.cli.eval.cmd_experiment",
    "google.agents.cli.eval.cmd_metric",
    "google.agents.cli.eval.cmd_labels",
    "google.agents.cli.deployments.cmd_deployments_group",
    "google.agents.cli.deployments.cmd_metrics",
    "google.agents.cli.deployments.cmd_trace_series",
    "google.agents.cli.deployments.cmd_traces",
    "google.agents.cli.deployments.cmd_revisions",
    "google.agents.cli.deployments.cmd_logs",
    "google.agents.cli.info.cmd_info",
    "google.agents.cli.extension.cmd_extension_group",
    "google.agents.cli.extension.cmd_extension_list",
)
# How long the zygote may take to import PRELOAD and say it is ready.
_START_TIMEOUT_SECONDS = 30.0
# Consecutive startup timeouts before giving up for the rest of the process lifetime.
# Idle Cloud Run instances throttle CPU until traffic arrives, so the initial background
# start can time out while an on-demand retry during a real request succeeds quickly.
_MAX_START_TIMEOUTS = 3
# How long a child may take to say it started before the hub spawns instead.
_STARTED_TIMEOUT_SECONDS = 10.0
# A request (argv, env, cwd as JSON) larger than this is spawned instead.
_MAX_REQUEST_BYTES = 256 * 1024
_READY = b"ready\n"
_BOOTSTRAP = (
    "import runpy, sys; sys.path.append(sys.argv.pop(1)); "
    "from google.agents.cli.hub import forkserver; "
    "forkserver.serve(int(sys.argv[1]))"
)
_SOURCE_ROOT = Path(__file__).resolve().parents[4]


def supported() -> bool:
    """Whether this platform can fork a warm child (Linux and macOS)."""
    return hasattr(os, "fork") and hasattr(socket, "send_fds") and sys.platform != "win32"


class ForkServer:
    """The hub's side: starts the zygote once, then asks it for one child per command."""

    def __init__(
        self, env: Mapping[str, str], cwd: Path, module: str = CLI_MODULE
    ) -> None:
        self._env = dict(env)
        self._cwd = cwd
        # What each child runs as `__main__`; tests point it at a probe.
        self._module = module
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._proc: Popen[bytes] | None = None
        self._broken = False
        self._start_timeouts = 0

    @property
    def broken(self) -> bool:
        """True once the fork server hit a permanent start failure and will not retry."""
        return self._broken

    def start(self) -> bool:
        """Start the zygote if it is not running; False if it cannot run here."""
        with self._lock:
            return self._ensure_started()

    def _ensure_started(self) -> bool:
        if self._broken or not supported():
            return False
        if (
            self._sock is not None
            and self._proc is not None
            and self._proc.poll() is None
        ):
            return True
        self._stop_locked()
        hub_end, zygote_end = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        try:
            self._proc = popen_resolved(
                [
                    sys.executable,
                    "-P",
                    "-c",
                    _BOOTSTRAP,
                    str(_SOURCE_ROOT),
                    str(zygote_end.fileno()),
                ],
                cwd=str(self._cwd),
                env=self._env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                resolve_executable=False,
                pass_fds=(zygote_end.fileno(),),
                close_fds=True,
            )
        except OSError:
            logger.warning("Could not start the agents-cli fork server", exc_info=True)
            hub_end.close()
            self._broken = True
            return False
        finally:
            zygote_end.close()
        hub_end.settimeout(_START_TIMEOUT_SECONDS)
        timed_out = False
        try:
            ready = hub_end.recv(64)
        except TimeoutError:
            timed_out = True
            ready = b""
        except OSError:
            ready = b""
        if ready != _READY:
            hub_end.close()
            exit_code = self._stop_process()
            if timed_out:
                self._start_timeouts += 1
                if self._start_timeouts >= _MAX_START_TIMEOUTS:
                    self._broken = True
                    logger.warning(
                        "The agents-cli fork server timed out starting %d times; "
                        "spawning instead",
                        self._start_timeouts,
                    )
                else:
                    logger.warning(
                        "The agents-cli fork server did not become ready within %.0fs; "
                        "spawning instead and will retry on next command",
                        _START_TIMEOUT_SECONDS,
                    )
            else:
                if exit_code is not None:
                    logger.warning(
                        "The agents-cli fork server did not start (exit %s); "
                        "spawning instead",
                        exit_code,
                    )
                else:
                    logger.warning(
                        "The agents-cli fork server did not start; spawning instead"
                    )
                self._broken = True
            return False
        hub_end.settimeout(None)
        self._start_timeouts = 0
        self._sock = hub_end
        return True

    def run(
        self,
        args: Sequence[str],
        *,
        cwd: str,
        env: Mapping[str, str],
        timeout: float,
    ) -> subprocess.CompletedProcess[str] | None:
        """Run `agents-cli <args>` in a forked child; None if the child never started.

        Raises `subprocess.TimeoutExpired` after killing the child at `timeout`,
        as the spawned run does.
        """
        request = json.dumps(
            {"module": self._module, "args": list(args), "cwd": cwd, "env": dict(env)}
        ).encode()
        if len(request) > _MAX_REQUEST_BYTES:
            return None
        out_r, out_w = os.pipe()
        err_r, err_w = os.pipe()
        status, child_status = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        sent = False
        try:
            with self._lock:
                if not self._ensure_started() or self._sock is None:
                    return None
                try:
                    socket.send_fds(
                        self._sock, [request], [out_w, err_w, child_status.fileno()]
                    )
                    sent = True
                except OSError:
                    logger.warning("The agents-cli fork server is gone; spawning instead")
                    self._stop_locked()
        finally:
            os.close(out_w)
            os.close(err_w)
            child_status.close()
            if not sent:
                os.close(out_r)
                os.close(err_r)
                status.close()
        if not sent:
            return None
        return _collect(args, status, out_r, err_r, timeout)

    def close(self) -> None:
        with self._lock:
            self._stop_locked()

    def _stop_locked(self) -> None:
        if self._sock is not None:
            # The zygote exits when its end of the socket closes.
            self._sock.close()
            self._sock = None
        self._stop_process()

    def _stop_process(self) -> int | None:
        proc, self._proc = self._proc, None
        if proc is None:
            return None
        with contextlib.suppress(OSError):
            proc.terminate()
        try:
            return proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            return proc.wait()


def _collect(
    args: Sequence[str], status: socket.socket, out_r: int, err_r: int, timeout: float
) -> subprocess.CompletedProcess[str] | None:
    """Read the child's pid, output and exit code; kill it at `timeout`."""
    deadline = time.monotonic() + timeout
    status_fd = status.fileno()
    buffers: dict[int, list[bytes]] = {out_r: [], err_r: [], status_fd: []}
    pid = 0
    with selectors.DefaultSelector() as selector:
        for fd in buffers:
            selector.register(fd, selectors.EVENT_READ)
        open_fds = set(buffers)
        try:
            while open_fds:
                limit = (
                    deadline
                    if pid
                    else min(deadline, time.monotonic() + _STARTED_TIMEOUT_SECONDS)
                )
                remaining = limit - time.monotonic()
                if remaining <= 0:
                    if not pid:
                        # Never started: the child exits on its own when its pid write fails.
                        return None
                    _kill(pid)
                    raise subprocess.TimeoutExpired(list(args), timeout)
                for key, _ in selector.select(remaining):
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        selector.unregister(key.fd)
                        open_fds.discard(key.fd)
                        continue
                    buffers[key.fd].append(chunk)
                    if key.fd == status_fd and not pid:
                        pid = _pid_of(b"".join(buffers[key.fd]))
                if not pid and status_fd not in open_fds:
                    return None
        finally:
            status.close()
            os.close(out_r)
            os.close(err_r)
    lines = b"".join(buffers[status_fd]).decode("ascii", "replace").splitlines()
    exits = [line for line in lines if line.startswith("exit ")]
    if not pid and not exits:
        return None
    returncode = int(exits[-1].split()[1]) if exits else -signal.SIGKILL
    return subprocess.CompletedProcess(
        list(args),
        returncode,
        b"".join(buffers[out_r]).decode("utf-8", "replace"),
        b"".join(buffers[err_r]).decode("utf-8", "replace"),
    )


def _pid_of(data: bytes) -> int:
    first, newline, _ = data.partition(b"\n")
    if not newline or not first.startswith(b"pid "):
        return 0
    try:
        return int(first.split()[1])
    except ValueError:
        return 0


def _kill(pid: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.kill(pid, signal.SIGKILL)


# The zygote: everything below runs in the process `ForkServer` starts.


def serve(fd: int) -> None:
    """Import the CLI, say ready on `fd`, then fork one child per request until the hub goes."""
    ctl = socket.socket(fileno=fd)
    # Children are reaped by the kernel; each child restores the default.
    signal.signal(signal.SIGCHLD, signal.SIG_IGN)
    # Ctrl-C reaches the whole terminal group: the hub handles it and closes `ctl`.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    for name in PRELOAD:
        try:
            __import__(name)
        except Exception:  # A module that cannot import is left to the child.
            continue
    if threading.active_count() != 1:
        os._exit(3)
    ctl.sendall(_READY)
    while True:
        try:
            message, fds, _, _ = socket.recv_fds(ctl, _MAX_REQUEST_BYTES, 3)
        except InterruptedError:
            continue
        except OSError:
            os._exit(0)
        if not message:
            os._exit(0)
        if len(fds) != 3 or threading.active_count() != 1:
            # The hub sees the status socket close without a pid and spawns instead.
            for f in fds:
                os.close(f)
            continue
        pid = os.fork()
        if pid == 0:
            ctl.close()
            _child(message, fds)
        for f in fds:
            os.close(f)


def _child(message: bytes, fds: list[int]) -> None:
    """Become the requested `agents-cli` run; never returns."""
    code = 1
    status = None
    try:
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)
        signal.signal(signal.SIGINT, signal.default_int_handler)
        out, err, status_fd = fds
        status = socket.socket(fileno=status_fd)
        request = json.loads(message)
        # The first thing the hub hears: until then it may still spawn instead.
        status.sendall(f"pid {os.getpid()}\n".encode())
    except Exception:
        os._exit(1)
    try:
        null = os.open(os.devnull, os.O_RDONLY)
        os.dup2(null, 0)
        os.dup2(out, 1)
        os.dup2(err, 2)
        for f in (null, out, err):
            os.close(f)
        _fresh_stdio()
        os.chdir(request["cwd"])
        os.environ.clear()
        os.environ.update(request["env"])
        code = _run_main(request["module"], request["args"])
    except BaseException:  # Anything that escapes the command is its failure.
        with contextlib.suppress(Exception):
            import traceback

            traceback.print_exc()
        code = 1
    finally:
        with contextlib.suppress(Exception):
            atexit._run_exitfuncs()
        for stream in (sys.stdout, sys.stderr):
            with contextlib.suppress(Exception):
                stream.flush()
        with contextlib.suppress(Exception):
            status.sendall(f"exit {code}\n".encode())
        os._exit(code)


def _fresh_stdio() -> None:
    """New `sys` streams over fds 0 to 2: the zygote's knew /dev/null (seekable), not pipes."""
    sys.stdin = sys.__stdin__ = open(0, encoding="utf-8", closefd=False)
    sys.stdout = sys.__stdout__ = open(
        1, "w", encoding="utf-8", errors="replace", closefd=False
    )
    sys.stderr = sys.__stderr__ = open(
        2, "w", buffering=1, encoding="utf-8", errors="backslashreplace", closefd=False
    )


def _run_main(module: str, args: Sequence[str]) -> int:
    """`python -m <module> <args>`: the exit code it would end with."""
    import runpy

    sys.argv = [sys.argv[0], *args]
    try:
        runpy.run_module(module, run_name="__main__", alter_sys=True)
    except SystemExit as e:
        if e.code is None:
            return 0
        if isinstance(e.code, int):
            return e.code & 0xFF
        print(e.code, file=sys.stderr)
        return 1
    return 0
