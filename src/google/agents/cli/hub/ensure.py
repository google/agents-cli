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

"""The CLI side of the local hub: find it, start it in the background, stop it (#913).

`hub start/stop/restart/status` (#894), `ui` (#914) and the auto-start hook
(#896) call these. The warm path (record, pid, health) must stay fast, so this
module imports nothing heavy: no psutil (`stop_hub` loads it), no `http.client`
(the health probe is one raw request), and the hub's own modules load only to spawn.
"""

from __future__ import annotations

import contextlib
import itertools
import json
import os
import signal
import socket
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

import click

from google.agents.cli import __version__
from google.agents.cli._activity import JOB_ID_ENV
from google.agents.cli._coding_agent import AGENT_ENV_VARS
from google.agents.cli._telemetry import TELEMETRY_PROJECT_ENV
from google.agents.cli.hub.instance import hub_dir, instance_path, record_lock

# The same values as `cmd_serve.DEFAULT_PORT` and `api.API_PREFIX`, which are too
# heavy to import on every command (a test keeps them in step).
DEFAULT_PORT: int = 8090
ENV_PORT = "ACC_PORT"
HEALTH_PATH = "/api/v1/health"

LOG_FILE = "hub.log"
BACKOFF_FILE = "start-failed"
# Written at each spawn (pid and time), removed by the hub once it writes `instance.json`:
# a later command sees a cold start in progress, or one that died after the caller stopped waiting.
STARTING_FILE = "starting"
# A live pid this old is a hung or reused one: it no longer holds back a new spawn.
STARTING_MAX_SECONDS = 120.0
# Long enough that a broken hub costs one 3 s wait a minute, short enough that a fix is picked up soon.
BACKOFF_SECONDS = 60.0
PROBE_TIMEOUT = 0.5
START_WAIT_SECONDS = 3.0
# After the child we spawned exits (it lost the port race, or crashed), how long a winner's record may lag.
EXITED_GRACE_SECONDS = 0.5
# `hub start` and `ui` have nothing else to do, so they wait out a cold start.
COLD_START_SECONDS = 15.0
STOP_WAIT_SECONDS = 5.0

# AGENTS_CLI_ACC and AGENTS_CLI_JOB_ID are not in the spec's list: scrubbed so neither
# the person's setting nor a parent job's id leaks into a spawned hub's children.
_SCRUBBED_ENV = frozenset(
    {
        "GOOGLE_CLOUD_PROJECT",
        "CLOUDSDK_CORE_PROJECT",
        "VIRTUAL_ENV",
        "AGENTS_CLI_CALLER",
        "AGENTS_CLI_ACC",
        JOB_ID_ENV,
        *AGENT_ENV_VARS,
    }
)

# What `ensure_hub` found. "running" and "started" mean a hub answers.
RUNNING = "running"
STARTED = "started"  # the hub is the child this call spawned
STARTING = "starting"  # the child is alive but did not answer in time; with --open it opens the browser itself
UNRECORDED = "unrecorded"  # an ACC hub holds the port without a record
PORT_BUSY = "port_busy"  # something else holds the port
BACKOFF = "backoff"  # a recent start failed; none tried
FAILED = "failed"
NONE = "none"


@dataclass(frozen=True)
class Hub:
    state: str
    url: str | None = None
    version: str | None = None
    pid: int | None = None
    # Version skew: the health route's one-time text, for the caller to print on stderr.
    notice: str | None = None
    message: str | None = None
    # `starting` only: this call spawned the child, so it opens the page it was given.
    spawned: bool = False

    @property
    def running(self) -> bool:
        return self.state in (RUNNING, STARTED)


@dataclass(frozen=True)
class StopResult:
    ok: bool
    message: str
    pid: int | None = None


# Starts a hub and returns its process (anything with `pid` and `poll()`), or None.
Spawner = Callable[[], Any]


def env_port() -> int | None:
    """Custom hub port from `ACC_PORT`, or None when unset."""
    raw = os.environ.get(ENV_PORT, "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError as e:
        raise click.UsageError(
            f"{ENV_PORT} must be between 1 and 65535, not {raw!r}."
        ) from e
    if not 0 < value < 65536:
        raise click.UsageError(f"{ENV_PORT} must be between 1 and 65535, not {raw!r}.")
    return value


def _read_record() -> dict | None:
    try:
        record = json.loads(instance_path().read_text(encoding="utf-8"))
        if type(record["pid"]) is int and type(record["port"]) is int:
            return record
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _record_matches(port: int | None) -> bool:
    if port is None:
        return False
    record = _read_record()
    return record is not None and record["port"] == port and _pid_alive(record["pid"])


def record_is_live(record: Mapping[str, Any]) -> bool:
    """Whether an instance record points to a live ACC hub."""
    pid = record.get("pid")
    port = record.get("port")
    if type(pid) is not int or type(port) is not int:
        return False
    if not _pid_alive(pid):
        return False
    try:
        body = _probe(port)
    except TimeoutError:
        # A busy hub is still live and must keep its record.
        return True
    return body is not None and body.get("pid") == pid


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        # os.kill(pid, 0) would terminate the process on Windows.
        import psutil

        return psutil.pid_exists(pid)
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _probe(
    port: int, *, report_cli: bool = False, timeout: float = PROBE_TIMEOUT
) -> dict | None:
    """L1's body when an ACC hub answers, None when nothing does; raises TimeoutError when it hangs.

    Only `ensure_hub` sends `?cli=`, which spends the version-skew notice.
    """
    path = f"{HEALTH_PATH}?cli={__version__}" if report_cli else HEALTH_PATH
    request = f"GET {path} HTTP/1.0\r\nHost: localhost:{port}\r\n\r\n".encode()
    # One deadline for the whole request: a hub that trickles bytes must not stretch it.
    deadline = time.monotonic() + timeout
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as conn:
            conn.sendall(request)
            data = b""
            while len(data) < 65536:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                conn.settimeout(remaining)
                if not (chunk := conn.recv(8192)):
                    break
                data += chunk
        head, _, payload = data.partition(b"\r\n\r\n")
        body = json.loads(payload)
        if (
            head.split(b" ", 2)[1] == b"200"
            and body.get("status") == "ok"
            and type(body.get("pid")) is int
        ):
            return body
    except TimeoutError:
        raise
    except (OSError, ValueError, IndexError, AttributeError):
        pass
    return None


def _probe_quiet(port: int, **kwargs: Any) -> dict | None:
    try:
        return _probe(port, **kwargs)
    except TimeoutError:
        return None


def _port_taken(port: int) -> bool:
    # `localhost` may resolve to either loopback address, so both count.
    for host in ("127.0.0.1", "::1"):
        try:
            with socket.create_connection((host, port), timeout=PROBE_TIMEOUT):
                return True
        except OSError:
            pass
    return False


def _running(port: int, body: Mapping, state: str = RUNNING) -> Hub:
    return Hub(
        state,
        url=f"http://localhost:{port}",
        version=str(body.get("version")),
        pid=int(body["pid"]),
        notice=body.get("notice") or None,
    )


def _find_on(port: int, report_cli: bool) -> Hub:
    """A hub on `port`: check a matching live record, then its health route."""
    record = _read_record()
    if record is not None and record["port"] == port and _pid_alive(record["pid"]):
        try:
            body = _probe(port, report_cli=report_cli)
        except TimeoutError:
            return Hub(
                RUNNING,
                url=f"http://localhost:{port}",
                version=record.get("version"),
                pid=record["pid"],
            )
        if body is not None:
            return _running(port, body)
    try:
        body = _probe(port, report_cli=report_cli)
    except TimeoutError:
        body, busy = None, True
    else:
        busy = body is None and _port_taken(port)
    if body is not None:
        return _running(port, body)
    if busy:
        return Hub(
            PORT_BUSY, message=f"A process that is not an ACC hub holds port {port}."
        )
    return Hub(NONE)


def _find(report_cli: bool) -> Hub:
    configured = env_port()
    if configured is not None:
        return _find_on(configured, report_cli)
    record = _read_record()
    if record is not None and _pid_alive(record["pid"]):
        try:
            body = _probe(record["port"], report_cli=report_cli)
        except TimeoutError:
            # A busy hub is never replaced.
            return Hub(
                RUNNING,
                url=f"http://localhost:{record['port']}",
                version=record.get("version"),
                pid=record["pid"],
            )
        if body is not None:
            return _running(record["port"], body)
        # A live pid that refuses the port is a reused pid or a hub still binding;
        # the port is the lock, so going on cannot make a second hub.
    try:
        body = _probe(DEFAULT_PORT, report_cli=report_cli)
        busy = body is None and _port_taken(DEFAULT_PORT)
    except TimeoutError:
        body, busy = None, True
    if busy:
        return Hub(
            PORT_BUSY,
            message=f"A process that is not an ACC hub holds port {DEFAULT_PORT}.",
        )
    if body is not None:
        pid = int(body["pid"])
        return Hub(
            UNRECORDED,
            url=f"http://localhost:{DEFAULT_PORT}",
            version=str(body.get("version")),
            pid=pid,
            message=f"An ACC hub (pid {pid}) holds port {DEFAULT_PORT} without a record; stop it, then rerun.",
        )
    return Hub(NONE)


def find_hub() -> Hub:
    """Steps 1 to 4 of `ensure_hub`: what runs now. Starts nothing, and takes no skew notice."""
    return _find(False)


def hub_log_path() -> Path:
    return hub_dir() / LOG_FILE


def scrubbed_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """The CLI's env without what would tie the hub to this folder's project or venv, or to a coding agent."""
    source = os.environ if env is None else env
    out = {k: v for k, v in source.items() if k not in _SCRUBBED_ENV}
    # Keep the caller's project as a telemetry-only fallback so hub usage still
    # delivers when ADC has no quota project, without pinning fleet reads.
    if (project := (source.get("GOOGLE_CLOUD_PROJECT") or "").strip()) and not out.get(
        TELEMETRY_PROJECT_ENV
    ):
        out[TELEMETRY_PROJECT_ENV] = project
    if "PYTHONPATH" in out:
        kept = [
            p for p in out["PYTHONPATH"].split(os.pathsep) if p and Path(p).is_absolute()
        ]
        if kept:
            out["PYTHONPATH"] = os.pathsep.join(kept)
        else:
            del out["PYTHONPATH"]
    return out


def _open_log() -> IO[bytes]:
    # No O_TRUNC: the hub that wins port 8090 truncates it (`cmd_serve`), so a loser never wipes the winner's lines.
    fd = os.open(hub_log_path(), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    if os.name != "nt":
        os.fchmod(fd, 0o600)
    return os.fdopen(fd, "wb")


def _spawn_hub(
    command: Sequence[str] | None = None,
    port: int | None = None,
    open_path: str | None = None,
) -> Any:
    # Deferred so importing ensure stays light on CLI startup.
    from google.agents.cli._runner import agents_cli_argv, popen_resolved_detached

    folder = hub_dir()
    folder.mkdir(parents=True, exist_ok=True)
    extra = ["--port", str(port)] if port is not None and port != DEFAULT_PORT else []
    if open_path:
        extra += ["--open", open_path]
    argv = (
        list(command)
        if command is not None
        else agents_cli_argv(["hub", "serve", *extra])
    )
    with _open_log() as log:
        return popen_resolved_detached(
            argv,
            resolve_executable=False,
            cwd=str(folder),
            env=scrubbed_env(),
            stdout=log,
            stderr=log,
        )


def _backoff_file() -> Path:
    return hub_dir() / BACKOFF_FILE


def starting_path() -> Path:
    return hub_dir() / STARTING_FILE


def _note_spawn(popen: Any, now: float) -> None:
    pid = getattr(popen, "pid", None)
    if type(pid) is not int:
        return
    try:
        hub_dir().mkdir(parents=True, exist_ok=True)
        fd = os.open(starting_path(), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"pid": pid, "time": now}, f)
    except OSError:
        pass


def _read_starting(now: float) -> int | None:
    """The pid of a spawned hub that has not written its record, or None when no start is pending or it is stale."""
    try:
        note = json.loads(starting_path().read_text(encoding="utf-8"))
        if type(note["pid"]) is int and now - float(note["time"]) < STARTING_MAX_SECONDS:
            return note["pid"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _forget_starting() -> None:
    starting_path().unlink(missing_ok=True)


def _write_backoff(now: float) -> None:
    try:
        hub_dir().mkdir(parents=True, exist_ok=True)
        _backoff_file().write_text(str(now), encoding="utf-8")
    except OSError:
        pass


def _in_backoff(now: float) -> bool:
    try:
        failed = float(_backoff_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return 0 <= now - failed < BACKOFF_SECONDS


def _wait_for_hub(
    popen: Any, port: int | None, wait: float, sleep: Callable[[float], None]
) -> Hub | None:
    deadline = time.monotonic() + wait
    exited = False
    while True:
        if port is not None and port != DEFAULT_PORT:
            body, answered = _probe_quiet(port), port
        else:
            record = _read_record()
            ok = record is not None and _pid_alive(record["pid"])
            answered = record["port"] if record is not None and ok else None
            body = _probe_quiet(answered) if answered is not None else None
        if body is not None and answered is not None:
            return _running(answered, body)
        if not exited and popen is not None and popen.poll() is not None:
            # It lost the port race or crashed: a winner's record may lag a moment, a crash will not come back.
            exited = True
            deadline = time.monotonic() + EXITED_GRACE_SECONDS
        if time.monotonic() >= deadline:
            if popen is not None and not exited:
                # Alive and silent: a cold start can take longer than the wait.
                return Hub(STARTING, pid=popen.pid)
            return None
        sleep(0.05)


def ensure_hub(
    *,
    port: int | None = None,
    backoff: bool = True,
    spawn: Spawner | None = None,
    wait: float = START_WAIT_SECONDS,
    open_path: str | Callable[[], str | None] | None = None,
    now: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
) -> Hub:
    """Reuse the running hub, or start one in the background and wait up to `wait` for it.

    Check: record, pid, health. Start: a detached `hub serve` (port 8090 is the
    lock, so concurrent starts end with one hub; only the call whose child won
    reports `started`). A child still alive when `wait` ends reports `starting`, never a
    failure. `open_path` (a same-hub path, or a function building it, called only when a
    spawn happens) makes the child open it in the browser once it listens. The spawn leaves a
    `starting` note: while its pid lives and no record exists, later calls wait for that
    child instead of spawning another; once it died without a record, they report `failed`.
    After a failed start no start is tried for
    BACKOFF_SECONDS, unless `backoff=False` (`hub start` and `ui` are explicit).
    `port` applies only to the start: a hub that runs
    (the record, then port 8090) is reused whatever `port` says. `ACC_PORT`
    (when `port` is unset) targets that port directly instead of the record or
    default port. A custom-port hub claims `instance.json` if no live recorded
    hub exists; if it holds no record, the returned hub says so.
    """
    if port is not None and not 0 < port < 65536:
        raise click.UsageError(f"--port must be between 1 and 65535, not {port}.")
    configured = env_port() if port is None else None
    if configured is not None:
        target_port: int | None = configured
        custom = configured != DEFAULT_PORT
        found = _find_on(configured, True)
    else:
        target_port = port
        custom = port is not None and port != DEFAULT_PORT
        found = _find(True)
        if found.running and custom:
            found = _with_message(
                found,
                f"A hub already runs at {found.url}; --port applies only when starting one.",
            )
        if found.state == NONE and custom:
            assert port is not None
            found = _find_on(port, True)
            if found.running and not _record_matches(port):
                found = _with_message(found, _NO_RECORD.format(port=port))
    if found.state != NONE:
        if found.running and not custom:
            _forget_starting()
        return found
    pending_pid: int | None = None
    popen = None
    try:
        with contextlib.nullcontext() if custom else record_lock(starting_path()):
            if not custom:
                found = _find(True)
                if found.state != NONE:
                    if found.running:
                        _forget_starting()
                    return found
                pending_hub, pending_pid = _check_pending_start(now())
                if pending_hub is not None:
                    return pending_hub
            if backoff and pending_pid is None and _in_backoff(now()):
                return Hub(
                    BACKOFF, message=f"A recent hub start failed; see {hub_log_path()}."
                )
            if pending_pid is None:
                path = (
                    open_path
                    if isinstance(open_path, str) or open_path is None
                    else open_path()
                )
                popen = (
                    spawn()
                    if spawn is not None
                    else _spawn_hub(
                        port=target_port, **({"open_path": path} if path else {})
                    )
                )
                if not custom:
                    _note_spawn(popen, now())
    except (
        Exception
    ) as e:  # a missing tool or a full disk must not break the caller's command
        started = None
        reason = f"Could not start the hub: {e}"
    else:
        if pending_pid is not None:
            return _finish_pending_start(pending_pid, wait, sleep, target_port)
        started = _wait_for_hub(popen, target_port, wait, sleep)
        reason = f"The hub did not answer within {wait:g} s; see {hub_log_path()}."
    if started is not None and started.state == STARTING:
        shown = target_port if custom and target_port is not None else DEFAULT_PORT
        return Hub(
            STARTING,
            url=f"http://localhost:{shown}",
            pid=started.pid,
            message=f"The hub is still starting; see {hub_log_path()}.",
            spawned=True,
        )
    if started is not None:
        # On Windows a console-script launcher can be a wrapper whose pid is not the hub's,
        # so a start this call won may report `running`.
        mine = popen is not None and started.pid == popen.pid
        hub = Hub(
            STARTED if mine else RUNNING,
            url=started.url,
            version=started.version,
            pid=started.pid,
            notice=started.notice,
        )
        if custom:
            if configured is None and not _record_matches(target_port):
                return _with_message(hub, _NO_RECORD.format(port=target_port))
            return hub
        _backoff_file().unlink(missing_ok=True)
        _forget_starting()
        return hub
    # The file is shared and says the default hub cannot start; a busy custom port says nothing about it.
    if not custom:
        _write_backoff(now())
        _forget_starting()
    return Hub(FAILED, message=reason)


def _check_pending_start(now: float) -> tuple[Hub | None, int | None]:
    """Inspect `starting` without waiting: `(failed_hub, None)`, `(None, live_pid)`, or `(None, None)`."""
    pid = _read_starting(now)
    if pid is None:
        _forget_starting()  # stale or unreadable
        return None, None
    if _read_record() is not None:
        _forget_starting()
        return None, None
    if _pid_alive(pid):
        return None, pid
    _write_backoff(now)
    _forget_starting()
    return (
        Hub(FAILED, message=f"The hub exited while starting; see {hub_log_path()}."),
        None,
    )


def _finish_pending_start(
    pid: int, wait: float, sleep: Callable[[float], None], port: int | None
) -> Hub:
    """Wait outside the spawn lock for an already-spawned hub `pid` to answer."""
    up = _wait_for_hub(None, port, wait, sleep)
    if up is not None:
        _forget_starting()
        return up
    return Hub(
        STARTING,
        url=f"http://localhost:{DEFAULT_PORT}",
        pid=pid,
        message=f"The hub is still starting; see {hub_log_path()}.",
    )


def _pending_start(
    now: float, wait: float, sleep: Callable[[float], None], port: int | None
) -> Hub | None:
    """What an earlier spawn left: `starting` while its child lives, `failed` once it died, else None."""
    failed, pid = _check_pending_start(now)
    if failed is not None:
        return failed
    if pid is None:
        return None
    return _finish_pending_start(pid, wait, sleep, port)


_NO_RECORD = "This hub listens on port {port} and has no instance record, so hub stop cannot find it."


def _with_message(hub: Hub, message: str) -> Hub:
    return Hub(hub.state, hub.url, hub.version, hub.pid, hub.notice, message)


def _runs_hub_serve(argv: Sequence[str]) -> bool:
    ours = any("agents-cli" in a or "google.agents.cli" in a for a in argv)
    return ours and any(a == "hub" and b == "serve" for a, b in itertools.pairwise(argv))


def _same_user(proc: Any) -> bool:
    if hasattr(os, "getuid"):
        return proc.uids().real == os.getuid()
    import psutil

    return proc.username() == psutil.Process().username()


def _gone(proc: Any) -> bool:
    import psutil

    try:
        return (
            proc.status() == psutil.STATUS_ZOMBIE
        )  # a child nobody reaped yet has exited
    except psutil.NoSuchProcess:
        return True


def stop_hub(*, wait: float = STOP_WAIT_SECONDS) -> StopResult:
    """SIGTERM the hub, then wait for it to go.

    The pid is the one `find_hub` reports: the health route's when a hub
    answers (so a reused pid in a stale record cannot block), else the live
    pid of a record whose hub hangs. Signals only a process of the same user
    whose command line runs `agents-cli hub serve`; otherwise it names the pid
    and signals nothing.
    """
    if os.name == "nt":
        return StopResult(False, "hub stop is not supported on Windows yet (#900).")
    import psutil

    found = find_hub()
    if found.state == PORT_BUSY:
        return StopResult(False, f"{found.message} Not signalling it.")
    if found.pid is None:
        configured = env_port()
        record = _read_record()
        if configured is None or (record is not None and record["port"] == configured):
            instance_path().unlink(missing_ok=True)  # a stale record
        return StopResult(True, "No hub is running.")
    pid = found.pid
    try:
        proc = psutil.Process(pid)
        allowed = _same_user(proc) and _runs_hub_serve(proc.cmdline())
    except psutil.NoSuchProcess:
        return StopResult(True, "No hub is running.")
    except psutil.Error:
        allowed = False
    if not allowed:
        return StopResult(
            False,
            f"Process {pid} answers as the hub but is not this user's `agents-cli hub serve`; not signalling it.",
            pid,
        )
    record = _read_record()
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    except OSError as e:
        return StopResult(False, f"Could not signal the hub (pid {pid}): {e}", pid)
    deadline = time.monotonic() + wait
    while not _gone(proc):
        if time.monotonic() >= deadline:
            return StopResult(
                False, f"The hub (pid {pid}) is still running after {wait:g} s.", pid
            )
        time.sleep(0.05)
    # A hub that died without its `finally` leaves the record behind; only remove a record for this hub.
    if (
        record is not None
        and (
            record.get("pid") == pid
            or f"http://localhost:{record.get('port')}" == found.url
        )
        and _read_record() == record
    ):
        instance_path().unlink(missing_ok=True)
    detail = ", which had no instance record" if found.state == UNRECORDED else ""
    return StopResult(True, f"Stopped the hub (pid {pid}){detail}.", pid)
