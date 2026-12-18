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

"""Background local server management for the ``run`` command."""

from __future__ import annotations

import json
import logging
import os
import random
import socket
import sys
from collections.abc import Callable, Collection
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

import click
import psutil

from google.agents.cli._local_build import (
    GRADLE_LANGUAGES,
    gradle_install_dist,
    gradle_start_script,
    normalize_java_vertex_env,
    npm_build,
)
from google.agents.cli._project import (
    agent_package_name,
    agents_root,
    read_nearest_dotenv,
)
from google.agents.cli._runner import popen_resolved_detached, redact_cmd
from google.agents.cli._server_process import (
    DEFAULT_STARTUP_TIMEOUT,
    GO_WRITE_TIMEOUT,
    SERVER_STATE_DIR,
    terminate_tree,
    wait_until_serving,
)
from google.agents.cli._uv_index import uv_index_env
from google.agents.cli.scaffold.utils.language import (
    dispatch_language,
    get_language_config,
)

# Holds the one file the agent's child process puts on its path (see its docstring).
_AGENT_EVENTS_CHILD_DIR = (
    Path(__file__).parents[1] / "hub" / "runtime" / "local" / "child"
)
_PID_FILENAME = "run_server.json"
_LOG_FILENAME = "run_server.log"
# Project-relative path to the server log, for pointing users at a traceback.
SERVER_LOG_PATH = f"{SERVER_STATE_DIR}/{_LOG_FILENAME}"
_BASE_PORT = 18080
_MAX_PORT_ATTEMPTS = 10
_MAX_BIND_RETRIES = 3
_DEFAULT_IDLE_TIMEOUT = 1800  # 30 minutes


class ServerInfo(NamedTuple):
    """A running local server's port, PID, and whether *this* call started it.

    ``started`` is ``True`` only when ``ensure_server`` launched a new
    process; it is ``False`` when an already-running server was reused.
    Callers use it to avoid tearing down a server someone else is keeping
    alive (e.g. one started with ``--start-server``).
    """

    port: int
    started: bool
    pid: int


def ensure_server(
    project_root: Path,
    agent_dir: str,
    *,
    language: str,
    idle_timeout: int = _DEFAULT_IDLE_TIMEOUT,
    otel_to_cloud: bool = False,
    use_in_memory_session: bool = True,
    before_start: Callable[[], None] | None = None,
) -> ServerInfo:
    """Return a running local server's port, starting one if needed.

    If an existing server has been idle longer than *idle_timeout* seconds
    (based on the ``last_activity`` timestamp in the PID file), it is
    stopped and a fresh one is started.

    Args:
        project_root: The project root directory (cwd when running).
        agent_dir: The agent directory name (e.g. ``"investment_agent"``).
        language: The project language. Selects the server launcher and, for
            compiled languages, the build that runs first. Only takes effect
            when a new server is started.
        idle_timeout: Seconds of inactivity before the server is considered
            stale and replaced.  Defaults to 30 minutes.
        otel_to_cloud: When ``True``, export traces to Cloud Trace.
            Only takes effect when a new server is started.  Reusing a server
            started without it warns.  Legacy PID files record this as
            ``trace_to_cloud``, which is still honoured.
        use_in_memory_session: Sets ``USE_IN_MEMORY_SESSION`` in the
            server's env to ``true`` (default) or ``false``. Only takes
            effect when a new server is started.  When reusing an existing
            server, this value is compared against the mode recorded in the
            PID file; a mismatch raises a :class:`click.ClickException`
            without terminating the existing server.  Legacy PID files that
            pre-date this field are treated as ``True``.
        before_start: Called just before a new server is started, not when a
            running one is reused.

    Returns:
        A :class:`ServerInfo` with the port, PID, and whether this call
        started the server.
    """
    info = _read_pid_file(project_root)

    if info:
        if _is_server_alive(info["pid"], info["port"]):
            # Validate session mode before reuse or cleanup.  Legacy PID files that
            # pre-date this field are treated as use_in_memory_session=True
            # (the historical default).  A mismatch is a hard error; the
            # existing server is NOT terminated so the user can decide.
            existing_mode = info.get("use_in_memory_session", True)
            if existing_mode != use_in_memory_session:
                existing_str = "in-memory" if existing_mode else "persistent"
                requested_str = "in-memory" if use_in_memory_session else "persistent"
                raise click.ClickException(
                    f"Cannot reuse the existing server: it uses "
                    f"{existing_str} sessions, but {requested_str} "
                    f"sessions were requested.\n"
                    "  Run 'agents-cli run --stop-server' first, "
                    "then retry."
                )

            # Check idle timeout — stop the server if it's been idle too long.
            if _is_idle(info, idle_timeout):
                _cleanup(project_root, info)
            else:
                # Fall back to the legacy key for servers started before the rename.
                # Safe to drop once no pre-rename servers can still be running.
                otel_to_cloud_from_pid_file = info.get("otel_to_cloud") or info.get(
                    "trace_to_cloud"
                )
                if otel_to_cloud and not otel_to_cloud_from_pid_file:
                    logging.warning(
                        "Reusing existing server that was started without "
                        "--otel-to-cloud. Run 'agents-cli run --stop-server' "
                        "first to restart with tracing enabled."
                    )
                _update_activity(project_root)
                return ServerInfo(port=info["port"], started=False, pid=info["pid"])
        else:
            # Stale PID file — clean up before starting fresh.
            _cleanup(project_root, info)

    if before_start is not None:
        before_start()
    build = _BUILD_STEPS.get(language)
    if build is not None:
        build(project_root)
    tried_ports: set[int] = set()
    port = 0
    pid = 0
    for attempt in range(_MAX_BIND_RETRIES):
        port = _find_free_port(exclude=tried_ports, randomize=True)
        log_path = _server_log_path(project_root)
        log_offset = log_path.stat().st_size if log_path.exists() else 0
        pid = _start_server(
            project_root=project_root,
            agent_dir=agent_dir,
            port=port,
            language=language,
            otel_to_cloud=otel_to_cloud,
            use_in_memory_session=use_in_memory_session,
        )
        try:
            _wait_for_port(project_root, port, pid=pid, log_offset=log_offset)
            break
        except click.ClickException as exc:
            terminate_tree(pid)
            if (
                attempt + 1 < _MAX_BIND_RETRIES
                and "did not start within" not in exc.message
                and _is_bind_conflict_error(exc.message)
            ):
                tried_ports.add(port)
                continue
            raise
        except BaseException:
            terminate_tree(pid)
            raise
    _write_pid_file(
        project_root,
        pid=pid,
        port=port,
        otel_to_cloud=otel_to_cloud,
        use_in_memory_session=use_in_memory_session,
    )
    return ServerInfo(port, started=True, pid=pid)


def stop_server(project_root: Path, pid: int | None = None) -> bool:
    """Stop the background server.

    If `pid` is provided, the server is only stopped if the PID in the
    metadata matches. This prevents a race where an invocation's teardown
    stops a newly-started replacement server.

    Returns:
        ``True`` if a server was found and stopped.
    """
    info = _read_pid_file(project_root)
    if not info:
        return False
    if pid is not None and info.get("pid") != pid:
        return False
    _cleanup(project_root, info)
    click.secho("Local server stopped.", dim=True)
    return True


def get_server_port(project_root: Path) -> int | None:
    """Return the port of the running local server, or ``None`` if absent.

    Returns ``None`` when no server has been started for *project_root*,
    or when the recorded process is no longer alive.
    """
    info = _read_pid_file(project_root)
    if not info:
        return None
    if not _is_server_alive(info["pid"], info["port"]):
        return None
    return info["port"]


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _is_bind_conflict_error(message: str) -> bool:
    lowered = message.lower()
    return (
        "already in use" in lowered
        or "eaddrinuse" in lowered
        or "error while attempting to bind" in lowered
        or "winerror 10048" in lowered
    )


def _find_free_port(
    base: int = _BASE_PORT,
    max_attempts: int = _MAX_PORT_ATTEMPTS,
    *,
    exclude: Collection[int] = (),
    randomize: bool = False,
) -> int:
    """Find a free local port starting from *base*."""
    excluded = set(exclude)
    offsets = list(range(max_attempts))
    if randomize and max_attempts > 1:
        start = random.randrange(max_attempts)
        offsets = offsets[start:] + offsets[:start]
    for offset in offsets:
        port = base + offset
        if port in excluded:
            continue
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", port))
                return port
        except OSError:
            continue
    raise click.ClickException(
        f"No free port found in range {base}–{base + max_attempts - 1}.\n"
        "  Stop other servers or use --url to query a remote agent."
    )


def _has_fast_api_app(project_root: Path, agent_dir: str) -> bool:
    return (project_root / agent_dir / "fast_api_app.py").is_file()


def _build_serve_command(
    *,
    project_root: Path,
    agent_dir: str,
    port: int,
    language: str,
    otel_to_cloud: bool = False,
) -> list[str]:
    """Return the command list for booting the local server for ``language``.

    Dispatches to the per-language builder in ``LANGUAGE_HANDLERS`` and
    raises a clear error for a language with no launcher.
    """
    builder = dispatch_language("run", LANGUAGE_HANDLERS, language)
    return builder(
        project_root=project_root,
        agent_dir=agent_dir,
        port=port,
        otel_to_cloud=otel_to_cloud,
    )


def _python_serve_command(
    *,
    project_root: Path,
    agent_dir: str,
    port: int,
    otel_to_cloud: bool = False,
) -> list[str]:
    """Booting command for a Python agent.

    Prefers running this project's `fast_api_app.py` under uvicorn when the
    file exists, otherwise falls back to `adk api_server`.
    """
    root = agents_root(agent_dir)
    if _has_fast_api_app(project_root, agent_dir):
        if otel_to_cloud:
            logging.warning(
                "--otel-to-cloud is ignored when booting %s/fast_api_app.py; "
                "your fast_api_app.py controls telemetry via its own setup. "
                "Remove fast_api_app.py to fall back to `adk api_server` with "
                "the flag applied.",
                agent_dir,
            )
        uv_project = os.environ.get("ACC_UV_PROJECT", "").strip()
        prefix = (
            ["uv", "run", "--project", uv_project, "--no-sync"]
            if uv_project
            else ["uv", "run"]
        )
        cmd = [
            *prefix,
            "uvicorn",
            f"{agent_package_name(agent_dir)}.fast_api_app:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ]
        # A nested package (src/my_agent) imports from its parent folder.
        return [*cmd, "--app-dir", root] if root != "." else cmd

    cmd = [
        "uv",
        "run",
        "adk",
        "api_server",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--reload_agents",
        "--no-reload",
    ]
    if otel_to_cloud:
        cmd.append("--otel_to_cloud")
    if os.environ.get("ACC_AGENT_EVENTS_DIR") != "":
        cmd.extend(["--extra_plugins", "_acc_agent_events.plugin"])
    cmd.append(root)
    return cmd


def _go_serve_command(
    *,
    port: int,
    otel_to_cloud: bool = False,
    **_,
) -> list[str]:
    """Booting command for a Go agent: `go run . web ... api -path_prefix / a2a`.

    Mirrors the template Makefile's local-backend target. ADK Go serves the
    ADK REST API at the root (-path_prefix /) and A2A under /a2a on this port.
    """
    cmd = [
        "go",
        "run",
        ".",
        "web",
        "--port",
        str(port),
        "--write-timeout",
        GO_WRITE_TIMEOUT,
    ]
    if otel_to_cloud:
        cmd.append("--otel_to_cloud")
    return [*cmd, "api", "-path_prefix", "/", "a2a", "appinfo"]


def _java_serve_command(
    *,
    project_root: Path,
    port: int,
    otel_to_cloud: bool = False,
    **_,
) -> list[str]:
    """Booting command for a Java agent: the start script from ``gradle installDist``.

    Passes the arguments the template Makefile's local-backend target gives
    ``gradle run``. ``AdkWebServer`` (Spring Boot) takes ``--server.*``
    arguments and serves the ADK REST API at the root and A2A under /a2a/remote.
    """
    _warn_otel_to_cloud_unsupported("Java", otel_to_cloud)
    return [
        str(gradle_start_script(project_root)),
        f"--server.port={port}",
        "--server.address=127.0.0.1",
        "--logging.level.root=WARN",
        "--logging.level.com.google.adk=INFO",
    ]


def _kotlin_serve_command(
    *,
    project_root: Path,
    otel_to_cloud: bool = False,
    **_,
) -> list[str]:
    """Booting command for a Kotlin agent: the start script from ``gradle installDist``.

    The template's Main.kt binds HOST:PORT from the environment (see ``_start_server``).
    """
    _warn_otel_to_cloud_unsupported("Kotlin", otel_to_cloud)
    return [str(gradle_start_script(project_root))]


def _typescript_serve_command(
    *,
    project_root: Path,
    port: int,
    otel_to_cloud: bool = False,
    **_,
) -> list[str]:
    """Booting command for a TypeScript agent, as the template Makefile's local-backend runs it.

    Projects whose package.json has a ``start`` script run it: the template's
    server.ts, which adds the app-info endpoint ``eval`` reads and binds
    HOST:PORT (see ``_start_server``). Projects scaffolded before it run
    ``adk-devtools api_server`` on dist/.
    """
    # The template doesn't install the exporter packages --otel_to_cloud needs.
    _warn_otel_to_cloud_unsupported("TypeScript", otel_to_cloud)
    if _has_npm_start_script(project_root):
        return ["npm", "start"]
    return [
        "npx",
        "@google/adk-devtools",
        "api_server",
        "dist",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        # Serves the A2A card and JSON-RPC under /a2a/{app}, for `run --mode a2a`.
        "--a2a",
    ]


def _has_npm_start_script(project_root: Path) -> bool:
    try:
        package = json.loads((project_root / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        # The npm build before this has already failed on an unreadable package.json.
        return False
    scripts = package.get("scripts") if isinstance(package, dict) else None
    return isinstance(scripts, dict) and "start" in scripts


def _warn_otel_to_cloud_unsupported(language: str, otel_to_cloud: bool) -> None:
    if otel_to_cloud:
        logging.warning(
            "--otel-to-cloud is not supported for %s agents; ignoring it.", language
        )


# `None` = not supported yet; dispatch_language raises a clear error.
LANGUAGE_HANDLERS = {
    "python": _python_serve_command,
    "go": _go_serve_command,
    "java": _java_serve_command,
    "typescript": _typescript_serve_command,
    "kotlin": _kotlin_serve_command,
}

# Builds that run before a new server starts, so the build doesn't count against
# the startup timeout and the port is picked only once it's done. `None` = no
# separate build: Python has none, and `go run` compiles as it starts.
_BUILD_STEPS: dict[str, Callable[[Path], object] | None] = {
    "python": None,
    "go": None,
    "java": gradle_install_dist,
    "typescript": npm_build,
    "kotlin": gradle_install_dist,
}


def api_base_path(language: str) -> str:
    """Return the URL sub-path the local ADK API is served under for ``language``."""
    return get_language_config(language).get("api_base_path", "")


def _start_server(
    *,
    project_root: Path,
    agent_dir: str,
    port: int,
    language: str,
    otel_to_cloud: bool = False,
    use_in_memory_session: bool = True,
) -> int:
    """Start the local server as a detached background process.

    Returns the PID.

    `use_in_memory_session` sets `USE_IN_MEMORY_SESSION` to `true` or `false`
    in the child's env. `true` lets the server start without cloud dependencies
    (e.g. the Agent Runtime session type); `false` makes it use the agent's real
    session service.
    """
    adk_dir = project_root / SERVER_STATE_DIR
    adk_dir.mkdir(exist_ok=True)
    log_path = adk_dir / _LOG_FILENAME

    cmd = _build_serve_command(
        project_root=project_root,
        agent_dir=agent_dir,
        port=port,
        language=language,
        otel_to_cloud=otel_to_cloud,
    )

    env = os.environ.copy()
    # A harness runtime that sees this token rejects every request without it,
    # and run/eval send none.
    env.pop("ACC_RUNTIME_TOKEN", None)
    for key in ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT", "UV_ACTIVE"):
        env.pop(key, None)
    env["USE_IN_MEMORY_SESSION"] = "true" if use_in_memory_session else "false"
    # The A2A agent card advertises APP_URL, so it must name this server, not an
    # inherited value or the template's port-8000 fallback.
    env["APP_URL"] = f"http://127.0.0.1:{port}"
    env.setdefault("PYTHONUNBUFFERED", "1")
    if language in GRADLE_LANGUAGES:
        # JVMs don't read .env; the shell wins, as with ADK's load_dotenv_for_agent.
        env = {**read_nearest_dotenv(project_root), **env}
        if language == "java":
            normalize_java_vertex_env(env, inherited_env=env)
        # Kotlin's Main.kt binds HOST:PORT; Java's application.properties reads PORT.
        env["HOST"] = "127.0.0.1"
        env["PORT"] = str(port)
    if language == "typescript":
        # The template's server.ts binds HOST:PORT; `adk-devtools api_server` takes
        # flags instead.
        env["HOST"] = "127.0.0.1"
        env["PORT"] = str(port)
    if language == "python":
        # Keep `uv run` from re-locking against a machine-wide mirror.
        env.update(uv_index_env(project_root) or {})
        # The adk path loads the plugin by name from PYTHONPATH; a fast_api_app.py's template
        # agent.py reads the dir instead (both would register the plugin twice).
        if _has_fast_api_app(project_root, agent_dir):
            env.setdefault(
                "ACC_AGENT_EVENTS_DIR", str(project_root / "artifacts" / "agent_events")
            )
        env["PYTHONPATH"] = os.pathsep.join(
            filter(None, [str(_AGENT_EVENTS_CHILD_DIR), env.get("PYTHONPATH")])
        )

    log_file = open(log_path, "a", encoding="utf-8")
    stderr_file = None
    try:
        log_file.write(f"=== Starting server at {datetime.now(UTC).isoformat()} ===\n")
        log_file.write(f"Command: {redact_cmd(cmd)}\n")
        log_file.write(f"CWD: {project_root}\n")
        log_file.flush()

        if sys.platform == "win32":
            stderr_path = adk_dir / "run_server.stderr.log"
            stderr_file = open(stderr_path, "a", encoding="utf-8")
            stderr_file.write(
                f"=== Starting server stderr at {datetime.now(UTC).isoformat()} ===\n"
            )
            stderr_file.write(f"Command: {redact_cmd(cmd)}\n")
            stderr_file.flush()
            child_stdout = log_file
            child_stderr = stderr_file
        else:
            child_stdout = log_file
            child_stderr = log_file

        proc = popen_resolved_detached(
            cmd,
            cwd=str(project_root),
            stdout=child_stdout,
            stderr=child_stderr,
            env=env,
        )
        log_file.write(f"=== Started server process {proc.pid} ===\n")
        log_file.flush()
    finally:
        # Close the parent's copy of the fd — the child inherits its own.
        log_file.close()
        if stderr_file:
            stderr_file.close()
    return proc.pid


def _server_log_path(project_root: Path) -> Path:
    if sys.platform == "win32":
        return project_root / SERVER_STATE_DIR / "run_server.stderr.log"
    return project_root / SERVER_STATE_DIR / _LOG_FILENAME


def _wait_for_port(
    project_root: Path,
    port: int,
    timeout: int = DEFAULT_STARTUP_TIMEOUT,
    pid: int | None = None,
    log_offset: int = 0,
) -> None:
    """Wait until the local server on ``port`` is ready to handle HTTP requests."""
    log_path = _server_log_path(project_root)
    wait_until_serving(
        port,
        pid=pid,
        name="Local server",
        log_path=log_path,
        log_hint=SERVER_LOG_PATH,
        timeout=timeout,
        log_offset=log_offset,
    )


# --- PID file helpers ---


def _pid_file_path(project_root: Path) -> Path:
    return project_root / SERVER_STATE_DIR / _PID_FILENAME


def _read_pid_file(project_root: Path) -> dict | None:
    path = _pid_file_path(project_root)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return None


def _write_pid_file(
    project_root: Path,
    *,
    pid: int,
    port: int,
    otel_to_cloud: bool = False,
    use_in_memory_session: bool = True,
) -> None:
    now = datetime.now(UTC).isoformat()
    data = {
        "pid": pid,
        "port": port,
        "started_at": now,
        "last_activity": now,
        "otel_to_cloud": otel_to_cloud,
        "use_in_memory_session": use_in_memory_session,
    }
    path = _pid_file_path(project_root)
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n")


def _update_activity(project_root: Path) -> None:
    """Stamp ``last_activity`` so idle detection resets."""
    path = _pid_file_path(project_root)
    try:
        data = json.loads(path.read_text())
        data["last_activity"] = datetime.now(UTC).isoformat()
        path.write_text(json.dumps(data, indent=2) + "\n")
    except (json.JSONDecodeError, OSError):
        pass


def _is_idle(info: dict, idle_timeout: int) -> bool:
    """Return ``True`` if the server has been idle longer than *idle_timeout*."""
    try:
        last = datetime.fromisoformat(info["last_activity"])
        idle = (datetime.now(UTC) - last).total_seconds()
        return idle > idle_timeout
    except (KeyError, ValueError):
        # Treat missing or unparseable timestamps as stale.
        return True


def _is_server_alive(pid: int, port: int) -> bool:
    """Return ``True`` if the process exists AND the port is open."""
    # os.kill(pid, 0) is unreliable on Windows, so use psutil.pid_exists.
    if not psutil.pid_exists(pid):
        return False
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def _cleanup(project_root: Path, info: dict) -> None:
    """Terminate the server process and remove the PID file."""
    pid = info.get("pid")
    if pid and not terminate_tree(pid):
        logging.warning(
            "Local server process with PID %d not found, skipping termination.", pid
        )
    path = _pid_file_path(project_root)
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        logging.warning("Failed to remove PID file %s: %s", path, exc)
