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

"""HTTP probing, process-tree cleanup, and `hub-info/v1` runtime payload helpers."""

from __future__ import annotations

import contextlib
import http.client
import json
from collections.abc import Iterable
from pathlib import Path
from subprocess import Popen
from typing import Any

import psutil

from google.agents.cli import _internal_loader
from google.agents.cli._server_process import terminate_process_group

LOOPBACK_HOST = "127.0.0.1"
RUNTIME_TOKEN_HEADER = "X-ACC-Runtime-Token"
_ALLOWED_OPENAPI_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
_A2A_CARD_SUFFIXES = ("/.well-known/agent-card.json", "/.well-known/agent.json")
ADK_CHAT_REQUIRED_ROUTES = (
    "GET /list-apps",
    "POST /apps/{app}/users/{user}/sessions",
    "POST /run_sse",
)


def tail_log(
    log_path: Path,
    max_lines: int = 12,
    max_chars: int = 800,
    *,
    min_offset: int = 0,
    max_bytes: int = 16 * 1024,
) -> str:
    """Return the last non-empty lines of a runtime log, capped to `max_chars`.

    Seeks near the end of the file so large append-only logs are never read in
    full; when `min_offset > 0`, bytes written before that offset are excluded.
    """
    try:
        with log_path.open("rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            start = max(min_offset, size - max_bytes)
            if start >= size:
                return ""
            fh.seek(start)
            raw = fh.read(size - start)
    except OSError:
        return ""
    lines = raw.decode("utf-8", errors="replace").splitlines()
    snippet = "\n".join(line for line in lines[-max_lines:] if line.strip())
    return snippet[-max_chars:] if snippet else ""


def terminate_process_tree(proc: Popen[Any]) -> None:
    """Stop `proc`, its descendants, and its detached process group."""
    _terminate_live_tree(proc)
    # The runtime runs in its own session (`popen_resolved_detached`), so its
    # group still holds a server whose parent (`uv run`, `go run`, `npm`) already
    # exited, which the tree walk above can no longer see.
    terminate_process_group(proc.pid)


def _terminate_live_tree(proc: Popen[Any]) -> None:
    if proc.poll() is not None:
        return
    targets: list[psutil.Process] = []
    with contextlib.suppress(psutil.Error):
        parent = psutil.Process(proc.pid)
        targets = [*parent.children(recursive=True), parent]
    if not targets:
        with contextlib.suppress(OSError):
            proc.terminate()
            proc.wait(timeout=2.0)
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.kill()
                proc.wait(timeout=1.0)
        return

    for p in targets:
        with contextlib.suppress(psutil.Error):
            p.terminate()
    _, alive = psutil.wait_procs(targets, timeout=3.0)
    for p in alive:
        with contextlib.suppress(psutil.Error):
            p.kill()
    psutil.wait_procs(alive, timeout=1.0)
    with contextlib.suppress(Exception):
        proc.wait(timeout=0.5)


def http_get_json(
    port: int, path: str, token: str, timeout: float = 3.0
) -> tuple[int, Any]:
    """Send a loopback GET request and return `(status, parsed_json_or_none)`."""
    conn = http.client.HTTPConnection(LOOPBACK_HOST, port, timeout=timeout)
    try:
        headers = {"Host": f"{LOOPBACK_HOST}:{port}", "Accept": "application/json"}
        if token:
            headers[RUNTIME_TOKEN_HEADER] = token
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        status = resp.status
    finally:
        conn.close()
    if not raw:
        return status, None
    try:
        return status, json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return status, None


def unreachable_info(
    agent: str,
    *,
    env: str | None = None,
    repo: str | None = None,
    language: str | None = None,
    local_runtime_supported: bool | None = None,
) -> dict[str, Any]:
    """Build a `hub-info/v1` `runtimes[]` entry for an unstarted or unreachable runtime."""
    info: dict[str, Any] = {
        "agent": agent,
        "reachable": False,
        "routes": [],
        "harness": False,
        "debug_trace": False,
    }
    if env:
        info["env"] = env
    if repo:
        info["repo"] = repo
    if language:
        info["language"] = language
    if local_runtime_supported is not None:
        info["local_runtime_supported"] = bool(local_runtime_supported)
    return info


def build_runtime_info_entry(
    agent: str,
    *,
    openapi: dict[str, Any] | None,
    version_payload: Any = None,
    env: str | None = None,
    allow_debug_trace: bool = True,
    repo: str | None = None,
    reachable_without_openapi: bool = False,
    local_traces: bool | None = None,
    language: str | None = None,
    local_runtime_supported: bool | None = None,
) -> dict[str, Any]:
    """Convert `/openapi.json` + `/version` into a `hub-info/v1` `runtimes[]` item."""
    if not isinstance(openapi, dict):
        info = unreachable_info(
            agent,
            env=env,
            repo=repo,
            language=language,
            local_runtime_supported=local_runtime_supported,
        )
        if reachable_without_openapi:
            info["reachable"] = True
        if local_traces is not None:
            info["local_traces"] = bool(local_traces)
        return info

    routes: list[str] = []
    paths_obj = openapi.get("paths")
    if isinstance(paths_obj, dict):
        for raw_path, operations in paths_obj.items():
            if not isinstance(raw_path, str) or not raw_path.startswith("/"):
                continue
            if raw_path == "/dev" or raw_path.startswith("/dev/"):
                continue
            if not allow_debug_trace and (
                raw_path == "/debug/trace" or raw_path.startswith("/debug/trace/")
            ):
                continue
            if not isinstance(operations, dict):
                continue
            path_parts = tuple(p for p in raw_path.split("/")[1:] if p)
            is_session_tree = (
                len(path_parts) >= 5
                and path_parts[0] == "apps"
                and path_parts[2] == "users"
                and path_parts[4] == "sessions"
            )
            for method_key in operations:
                upper = str(method_key).upper()
                if env and is_session_tree:
                    if upper != "POST" or len(path_parts) not in (5, 6):
                        continue
                if upper in _ALLOWED_OPENAPI_METHODS:
                    routes.append(f"{upper} {raw_path}")
    routes.sort()

    adk_version = _extract_adk_version(version_payload, openapi)
    internal = _internal_loader.load_internal()
    extra_flags = internal.runtime_info_flags(routes) if internal is not None else {}
    debug_trace = allow_debug_trace and ("GET /debug/trace/{event_id}" in routes)

    info: dict[str, Any] = {
        "agent": agent,
        "reachable": True,
        "routes": routes,
        "harness": bool(extra_flags.get("harness", False)),
        "debug_trace": debug_trace,
    }
    if env:
        info["env"] = env
    if repo:
        info["repo"] = repo
    if adk_version:
        info["adk_version"] = adk_version
    if local_traces is not None:
        info["local_traces"] = bool(local_traces)
    if language:
        info["language"] = language
    if local_runtime_supported is not None:
        info["local_runtime_supported"] = bool(local_runtime_supported)
    return info


def _is_session_route_path(path: str) -> bool:
    if path == "/sessions" or path.endswith("/sessions"):
        return True
    parts = tuple(p for p in path.split("/")[1:] if p)
    return (
        len(parts) in (5, 6)
        and parts[0] == "apps"
        and parts[2] == "users"
        and parts[4] == "sessions"
    )


def has_adk_chat_routes(routes: Iterable[str]) -> bool:
    """True when OpenAPI routes advertise ADK chat, A2A, or legacy `:streamQuery`."""
    has_run_sse = False
    has_sessions = False
    for entry in routes:
        if not isinstance(entry, str):
            continue
        parts = entry.strip().split(None, 1)
        if len(parts) != 2:
            continue
        method = parts[0].upper()
        path = parts[1].rstrip("/") or "/"
        if method == "GET" and path == "/list-apps":
            return True
        if method == "POST" and path == "/run_sse":
            has_run_sse = True
        elif method == "POST" and _is_session_route_path(path):
            has_sessions = True
        if (
            path == "/a2a"
            or path.startswith("/a2a/")
            or any(
                path == suffix or path.endswith(suffix) for suffix in _A2A_CARD_SUFFIXES
            )
        ):
            return True
        if method == "POST" and (
            path == "/:streamQuery" or path.endswith(":streamQuery")
        ):
            return True
    return has_run_sse and has_sessions


def _extract_adk_version(version_payload: Any, openapi: dict[str, Any]) -> str | None:
    if isinstance(version_payload, str) and version_payload.strip():
        return version_payload.strip()
    if isinstance(version_payload, dict):
        for key in ("version", "adk_version", "google_adk"):
            val = version_payload.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    info_block = openapi.get("info")
    if isinstance(info_block, dict):
        ver = info_block.get("version")
        if isinstance(ver, str) and ver.strip():
            return ver.strip()
    return None
