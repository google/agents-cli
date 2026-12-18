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

"""Canonical `agent-graph/v1` resolution across local introspection and runtime app-info."""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from subprocess import DEVNULL, PIPE, TimeoutExpired
from typing import Any

from google.agents.cli._project import resolve_manifest_path
from google.agents.cli._runner import run_resolved
from google.agents.cli._tools import ToolNotExecutableError, ToolNotFoundError
from google.agents.cli._uv_index import uv_index_env
from google.agents.cli.deployments._trace_quota import HUB_PROCESS_ENV
from google.agents.cli.extension._paths import user_cache_root
from google.agents.cli.hub.api import ApiResponse, HubContext, error_response
from google.agents.cli.hub.runtime.local.manager import (
    AgentNotFoundError,
    AgentRuntimeSpec,
    find_local_venv_python,
    resolve_local_agent_spec,
    resolve_python_script_argv,
)

logger = logging.getLogger(__name__)

AGENT_GRAPH_SCHEMA = "agent-graph/v1"
_INTROSPECT_SCRIPT_PATH = Path(__file__).with_name("_adk_graph_introspect.py").resolve()
_INTROSPECT_TIMEOUT_SECONDS = 30.0
_MAX_CACHE_ENTRIES = 128
_DISK_CACHE_VERSION = 1
_STALE_TMP_SECONDS = 60.0
_FINGERPRINT_SUFFIXES = frozenset({".py", ".yaml", ".yml"})
_SKIP_SCAN_DIRS = frozenset(
    {".git", ".venv", "venv", "__pycache__", "node_modules", "artifacts"}
)
_NON_LLM_ROOT_RE = re.compile(r"not an llm\s*agent|non-llm", re.IGNORECASE)

RuntimeAppInfoResult = tuple[int, Any, str]
RuntimeAppInfoFetcher = Callable[..., RuntimeAppInfoResult]
LocalIntrospector = Callable[[AgentRuntimeSpec], dict[str, Any] | None]


@dataclass
class _InflightIntrospection:
    """Single-flight coordinator for concurrent Tier 1 requests sharing a key."""

    event: threading.Event = field(default_factory=threading.Event)
    doc: dict[str, Any] | None = None


_CACHE_LOCK = threading.Lock()
_GRAPH_CACHE: dict[tuple[str, str, str], dict[str, Any]] = {}
_INFLIGHT_LOCK = threading.Lock()
_INFLIGHT: dict[tuple[str, str, str], _InflightIntrospection] = {}


def _graph_disk_cache_dir() -> Path:
    return user_cache_root() / "hub" / "graphs"


def clear_graph_cache(*, include_disk: bool = False) -> None:
    """Clear the Tier 1 introspection cache (in-memory, and optionally on disk)."""
    with _CACHE_LOCK:
        _GRAPH_CACHE.clear()
    if include_disk:
        cache_dir = _graph_disk_cache_dir()
        if cache_dir.is_dir() and not cache_dir.is_symlink():
            for entry in cache_dir.glob("*.json"):
                with contextlib.suppress(OSError):
                    entry.unlink(missing_ok=True)


def _introspector_version_tag() -> str:
    with contextlib.suppress(OSError):
        st = _INTROSPECT_SCRIPT_PATH.stat()
        return f"{st.st_mtime_ns}:{st.st_size}"
    return "unknown"


def _disk_cache_path(spec: AgentRuntimeSpec, fingerprint: str) -> Path:
    repo_key = str(spec.repo_root)
    with contextlib.suppress(OSError):
        repo_key = str(spec.repo_root.resolve())
    raw_key = "\0".join(
        (
            str(_DISK_CACHE_VERSION),
            AGENT_GRAPH_SCHEMA,
            spec.agent,
            repo_key,
            fingerprint,
            _introspector_version_tag(),
        )
    )
    digest = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
    return _graph_disk_cache_dir() / f"{digest}.json"


def _disk_cache_get(path: Path) -> dict[str, Any] | None:
    """Return a cached `agent-graph/v1` payload from disk, or None on miss/invalid."""
    try:
        cache_dir = path.parent
        if cache_dir.is_symlink() or path.is_symlink() or not path.is_file():
            return None
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (
        not isinstance(doc, dict)
        or doc.get("schema_version") != AGENT_GRAPH_SCHEMA
        or not isinstance(doc.get("nodes"), list)
        or not isinstance(doc.get("edges"), list)
    ):
        return None
    with contextlib.suppress(OSError):
        os.utime(path, None)
    return doc


def _disk_cache_put(path: Path, doc: dict[str, Any]) -> None:
    """Atomically persist a valid `agent-graph/v1` payload to the user cache."""
    try:
        cache_dir = path.parent
        if cache_dir.is_symlink() or path.is_symlink():
            return
        cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        data = json.dumps(doc).encode("utf-8")
        tmp = cache_dir / f".{path.stem}.{os.getpid()}-{threading.get_ident()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        tmp.replace(path)
        cutoff = time.time() - _STALE_TMP_SECONDS
        for stale in cache_dir.glob("*.tmp"):
            with contextlib.suppress(OSError):
                if stale.stat().st_mtime < cutoff:
                    stale.unlink(missing_ok=True)
        entries: list[tuple[int, Path]] = []
        for entry in cache_dir.glob("*.json"):
            with contextlib.suppress(OSError):
                entries.append((entry.stat().st_mtime_ns, entry))
        if len(entries) > _MAX_CACHE_ENTRIES:
            entries.sort(key=lambda item: item[0], reverse=True)
            for _, victim in entries[_MAX_CACHE_ENTRIES:]:
                with contextlib.suppress(OSError):
                    victim.unlink(missing_ok=True)
    except OSError:
        return


def _store_memory_cache(cache_key: tuple[str, str, str], doc: dict[str, Any]) -> None:
    with _CACHE_LOCK:
        if len(_GRAPH_CACHE) >= _MAX_CACHE_ENTRIES:
            oldest = next(iter(_GRAPH_CACHE))
            _GRAPH_CACHE.pop(oldest, None)
        _GRAPH_CACHE[cache_key] = doc


def _resolve_local_introspection(
    spec: AgentRuntimeSpec,
    introspector: LocalIntrospector,
    *,
    refresh: bool,
) -> dict[str, Any] | None:
    fingerprint = _agent_dir_fingerprint(spec.repo_root, spec.agent_dir)
    cache_key = (spec.agent, str(spec.repo_root), fingerprint)
    disk_path = _disk_cache_path(spec, fingerprint)

    if refresh:
        doc = introspector(spec)
        if doc is not None:
            _store_memory_cache(cache_key, doc)
            _disk_cache_put(disk_path, doc)
        return doc

    with _CACHE_LOCK:
        cached = _GRAPH_CACHE.get(cache_key)
    if cached is not None:
        return cached

    disk_doc = _disk_cache_get(disk_path)
    if disk_doc is not None:
        _store_memory_cache(cache_key, disk_doc)
        return disk_doc

    with _INFLIGHT_LOCK:
        with _CACHE_LOCK:
            cached = _GRAPH_CACHE.get(cache_key)
        if cached is not None:
            return cached
        flight = _INFLIGHT.get(cache_key)
        if flight is None:
            flight = _InflightIntrospection()
            _INFLIGHT[cache_key] = flight
            is_owner = True
        else:
            is_owner = False

    if not is_owner:
        flight.event.wait()
        return flight.doc

    try:
        doc = introspector(spec)
        if doc is not None:
            _store_memory_cache(cache_key, doc)
            _disk_cache_put(disk_path, doc)
        flight.doc = doc
        return doc
    finally:
        with _INFLIGHT_LOCK:
            if _INFLIGHT.get(cache_key) is flight:
                _INFLIGHT.pop(cache_key, None)
        flight.event.set()


def _agent_dir_fingerprint(repo_root: Path, agent_dir: Path) -> str:
    """Hash mtime + size of Python/YAML files in `agent_dir` and the repo manifest."""
    entries: list[tuple[str, int, int]] = []
    manifest = resolve_manifest_path(repo_root)
    if manifest is not None:
        with contextlib.suppress(OSError):
            st = manifest.stat()
            rel = manifest.relative_to(repo_root).as_posix()
            entries.append((rel, st.st_mtime_ns, st.st_size))

    if agent_dir.is_dir():
        try:
            paths = list(agent_dir.rglob("*"))
        except OSError:
            paths = []
        for path in paths:
            if path.suffix not in _FINGERPRINT_SUFFIXES:
                continue
            try:
                rel_parts = path.relative_to(agent_dir).parts
            except ValueError:
                continue
            if any(part in _SKIP_SCAN_DIRS for part in rel_parts):
                continue
            with contextlib.suppress(OSError):
                st = path.stat()
                entries.append(("/".join(rel_parts), st.st_mtime_ns, st.st_size))

    entries.sort()
    digest = hashlib.sha256()
    for rel, mtime_ns, size in entries:
        digest.update(f"{rel}:{mtime_ns}:{size}\n".encode())
    return digest.hexdigest()


def _introspect_adk_python(spec: AgentRuntimeSpec) -> dict[str, Any] | None:
    """Run the read-only ADK Python introspector in the agent's own Python env."""
    lang = (spec.project_config.language or "python").strip().lower()
    if lang != "python":
        return None

    venv_py = (
        None
        if os.environ.get("ACC_UV_PROJECT")
        else find_local_venv_python(spec.repo_root)
    )
    if venv_py is not None:
        base_argv = [str(venv_py), str(_INTROSPECT_SCRIPT_PATH)]
    else:
        base_argv, _ = resolve_python_script_argv(spec.repo_root, _INTROSPECT_SCRIPT_PATH)

    argv = [*base_argv, str(spec.repo_root), str(spec.agent_dir), spec.agent]
    run_env = {**os.environ}
    run_env.pop(HUB_PROCESS_ENV, None)
    index_env = uv_index_env(spec.repo_root)
    if index_env:
        run_env.update(index_env)

    try:
        completed = run_resolved(
            argv,
            cwd=str(spec.repo_root),
            env=run_env,
            stdin=DEVNULL,
            stdout=PIPE,
            stderr=PIPE,
            text=True,
            timeout=_INTROSPECT_TIMEOUT_SECONDS,
        )
    except (
        TimeoutExpired,
        OSError,
        ToolNotFoundError,
        ToolNotExecutableError,
    ) as exc:
        logger.debug("Local ADK graph introspection failed for '%s': %s", spec.agent, exc)
        return None

    if completed.returncode != 0:
        stderr_line = (completed.stderr or "").strip().splitlines()
        logger.debug(
            "Local ADK graph introspection exited %d for '%s': %s",
            completed.returncode,
            spec.agent,
            stderr_line[-1] if stderr_line else "unknown error",
        )
        return None

    try:
        payload = json.loads(completed.stdout)
    except ValueError as exc:
        logger.warning(
            "Local ADK graph introspector returned invalid JSON for '%s': %s",
            spec.agent,
            exc,
        )
        return None

    if (
        not isinstance(payload, dict)
        or payload.get("schema_version") != AGENT_GRAPH_SCHEMA
    ):
        logger.warning(
            "Local ADK graph introspector returned unexpected payload for '%s'.",
            spec.agent,
        )
        return None
    return payload


# Extensible dispatch table by normalized framework name; future ADR 0008 `graph`
# extension hooks slot in beside these built-in local introspectors.
_LOCAL_INTROSPECTORS: dict[str, LocalIntrospector] = {
    "": _introspect_adk_python,
    "adk": _introspect_adk_python,
    "google-adk": _introspect_adk_python,
}


def _app_info_child_names(agent_obj: Mapping[str, Any]) -> list[str]:
    raw = agent_obj.get("sub_agents")
    if not isinstance(raw, list):
        raw = agent_obj.get("subAgents")
    if not isinstance(raw, list):
        return []
    return [name for name in raw if isinstance(name, str) and name]


def _app_info_tools(agent_obj: Mapping[str, Any]) -> list[dict[str, str]]:
    raw_tools = agent_obj.get("tools")
    if not isinstance(raw_tools, list):
        return []
    out: list[dict[str, str]] = []
    for tool in raw_tools:
        if not isinstance(tool, Mapping):
            continue
        decls = tool.get("functionDeclarations")
        if not isinstance(decls, list):
            continue
        for decl in decls:
            if not isinstance(decl, Mapping):
                continue
            name = decl.get("name")
            if not isinstance(name, str) or not name.strip():
                continue
            item: dict[str, str] = {"name": name.strip()}
            desc = decl.get("description")
            if isinstance(desc, str) and desc.strip():
                item["description"] = desc.strip()
            out.append(item)
    return out


def _app_info_agent_node(name: str, agent_obj: Mapping[str, Any]) -> dict[str, Any]:
    node: dict[str, Any] = {"id": name, "kind": "agent"}
    desc = agent_obj.get("description")
    if isinstance(desc, str) and desc.strip():
        node["description"] = desc.strip()
    model = agent_obj.get("model")
    if isinstance(model, str) and model.strip():
        node["model"] = model.strip()
    instruction = agent_obj.get("instruction")
    if isinstance(instruction, str) and instruction.strip():
        node["instruction"] = instruction.strip()
    tools = _app_info_tools(agent_obj)
    if tools:
        node["tools"] = tools
    return node


def _dag_node_name(raw_endpoint: Any) -> str:
    if isinstance(raw_endpoint, str):
        return raw_endpoint
    if isinstance(raw_endpoint, Mapping):
        name = raw_endpoint.get("name")
        if isinstance(name, str):
            return name
    return ""


def _normalize_app_info_dag(
    app_name: str,
    root_name: str,
    description: str,
    graph_obj: Mapping[str, Any],
) -> dict[str, Any]:
    raw_nodes = graph_obj.get("nodes")
    raw_edges = graph_obj.get("edges")
    nodes: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for raw in raw_nodes if isinstance(raw_nodes, list) else ():
        if not isinstance(raw, Mapping):
            continue
        node_id = raw.get("name") or raw.get("id")
        if not isinstance(node_id, str) or not node_id or node_id in seen_ids:
            continue
        seen_ids.add(node_id)
        kind = (
            raw.get("type")
            or raw.get("kind")
            or ("start" if node_id == "__START__" else "agent")
        )
        node: dict[str, Any] = {"id": node_id, "kind": str(kind)}
        for key in ("description", "model", "instruction", "parameter_binding"):
            val = raw.get(key)
            if isinstance(val, str) and val.strip():
                node[key] = val.strip()
        for bool_key in ("rerun_on_resume", "wait_for_output"):
            val = raw.get(bool_key)
            if isinstance(val, bool):
                node[bool_key] = val
        if isinstance(raw.get("tools"), list):
            tools = [
                {
                    "name": str(t["name"]),
                    **(
                        {"description": str(t["description"])}
                        if isinstance(t.get("description"), str) and t["description"]
                        else {}
                    ),
                    **(
                        {"type": str(t["type"])}
                        if isinstance(t.get("type"), str) and t["type"]
                        else {}
                    ),
                }
                for t in raw["tools"]
                if isinstance(t, Mapping) and t.get("name")
            ]
            if tools:
                node["tools"] = tools
        nodes.append(node)

    edges: list[dict[str, Any]] = []
    for raw_edge in raw_edges if isinstance(raw_edges, list) else ():
        if not isinstance(raw_edge, Mapping):
            continue
        source = _dag_node_name(raw_edge.get("from_node") or raw_edge.get("source"))
        target = _dag_node_name(raw_edge.get("to_node") or raw_edge.get("target"))
        if not source or not target:
            continue
        route = raw_edge.get("route") if "route" in raw_edge else raw_edge.get("label")
        if route is not None:
            edges.append(
                {
                    "source": source,
                    "target": target,
                    "kind": "conditional",
                    "label": route
                    if isinstance(route, (str, int, float, bool))
                    else str(route),
                }
            )
        else:
            edges.append({"source": source, "target": target, "kind": "direct"})

    entry = (
        "__START__"
        if "__START__" in seen_ids
        else (nodes[0]["id"] if nodes else root_name)
    )
    doc: dict[str, Any] = {
        "schema_version": AGENT_GRAPH_SCHEMA,
        "app": app_name,
        "root_name": root_name,
        "framework": "adk",
        "layout": "dag",
        "entry": entry,
        "nodes": nodes,
        "edges": edges,
        "provenance": {"source": "runtime_api", "completeness": "full"},
    }
    if description:
        doc["description"] = description
    return doc


def normalize_app_info_to_graph(agent: str, info: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize a runtime `GET /apps/{app}/app-info` payload into `agent-graph/v1`."""
    app_name = str(info.get("name") or agent)
    root_name = str(info.get("rootAgentName") or info.get("root_agent_name") or agent)
    description = (
        info["description"].strip()
        if isinstance(info.get("description"), str) and info["description"].strip()
        else ""
    )
    raw_agents = info.get("agents")
    agents: dict[str, Mapping[str, Any]] = (
        {
            str(k): v
            for k, v in raw_agents.items()
            if isinstance(k, str) and isinstance(v, Mapping)
        }
        if isinstance(raw_agents, Mapping)
        else {}
    )

    if root_name in agents:
        root_entry = agents[root_name]
        root_graph = root_entry.get("graph")
        if isinstance(root_graph, Mapping) and isinstance(root_graph.get("nodes"), list):
            root_desc = (
                root_entry["description"].strip()
                if isinstance(root_entry.get("description"), str)
                and root_entry["description"].strip()
                else description
            )
            return _normalize_app_info_dag(app_name, root_name, root_desc, root_graph)

    for entry in agents.values():
        entry_graph = entry.get("graph")
        if isinstance(entry_graph, Mapping) and isinstance(
            entry_graph.get("nodes"), list
        ):
            return _normalize_app_info_dag(app_name, root_name, description, entry_graph)

    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    seen: set[str] = set()

    def walk_agent(name: str) -> None:
        if name in seen or name not in agents:
            return
        seen.add(name)
        entry = agents[name]
        nodes.append(_app_info_agent_node(name, entry))
        for child in _app_info_child_names(entry):
            if child not in agents:
                continue
            edges.append({"source": name, "target": child, "kind": "hierarchy"})
            walk_agent(child)

    if root_name in agents:
        walk_agent(root_name)
        doc: dict[str, Any] = {
            "schema_version": AGENT_GRAPH_SCHEMA,
            "app": app_name,
            "root_name": root_name,
            "framework": "adk",
            "layout": "tree",
            "entry": root_name,
            "nodes": nodes,
            "edges": edges,
            "provenance": {"source": "runtime_api", "completeness": "full"},
        }
        if description:
            doc["description"] = description
        return doc

    if not agents:
        root_node: dict[str, Any] = {"id": root_name, "kind": "workflow-agent"}
        if description:
            root_node["description"] = description
        doc = {
            "schema_version": AGENT_GRAPH_SCHEMA,
            "app": app_name,
            "root_name": root_name,
            "framework": "adk",
            "layout": "tree",
            "entry": root_name,
            "nodes": [root_node],
            "edges": [],
            "provenance": {
                "source": "runtime_api",
                "completeness": "root_only",
                "note_cause": "non-llm-root",
                "note": (
                    "Runtime app-info returned no LLM agents for this workflow root. "
                    "Open locally to inspect full workflow nodes and edges."
                ),
            },
        }
        if description:
            doc["description"] = description
        return doc

    # Post-ADK-2.15 workflow roots omit the root from `agents` while listing its LLM descendants.
    root_node = {"id": root_name, "kind": "workflow-agent"}
    if description:
        root_node["description"] = description
    nodes.append(root_node)

    listed = {
        child for entry in agents.values() for child in _app_info_child_names(entry)
    }
    tops = [name for name in agents if name not in listed]
    for top in tops or list(agents.keys()):
        edges.append({"source": root_name, "target": top, "kind": "hierarchy"})
        walk_agent(top)

    doc = {
        "schema_version": AGENT_GRAPH_SCHEMA,
        "app": app_name,
        "root_name": root_name,
        "framework": "adk",
        "layout": "tree",
        "entry": root_name,
        "nodes": nodes,
        "edges": edges,
        "provenance": {
            "source": "runtime_api",
            "completeness": "partial",
            "note_cause": "partial-workflow-tree",
            "note": (
                "Showing LLM agents from runtime app-info; non-LLM workflow nodes and "
                "conditional edges require local code or a runtime graph endpoint."
            ),
        },
    }
    if description:
        doc["description"] = description
    return doc


def root_only_graph(
    agent: str,
    *,
    note_cause: str,
    note: str,
    source: str = "runtime_api",
) -> dict[str, Any]:
    """Build a valid `root_only` `agent-graph/v1` response with provenance metadata."""
    kind = "non-llm-agent" if note_cause == "non-llm-root" else "unknown"
    return {
        "schema_version": AGENT_GRAPH_SCHEMA,
        "app": agent,
        "root_name": agent,
        "layout": "tree",
        "entry": agent,
        "nodes": [{"id": agent, "kind": kind}],
        "edges": [],
        "provenance": {
            "source": source,
            "completeness": "root_only",
            "note_cause": note_cause,
            "note": note,
        },
    }


def _extract_error_message(body: Any) -> str:
    if isinstance(body, Mapping):
        err = body.get("error")
        if isinstance(err, Mapping) and isinstance(err.get("message"), str):
            return err["message"]
        for key in ("detail", "message"):
            val = body.get(key)
            if isinstance(val, str):
                return val
    if isinstance(body, str):
        return body
    return ""


def _map_runtime_error_cause(status: int, msg: str, error_code: str) -> str | None:
    if status == 400 and _NON_LLM_ROOT_RE.search(msg):
        return "non-llm-root"
    if status == 501:
        if (
            "team instance cannot chat to Cloud Run" in msg
            or "team instance cannot chat to this older" in msg
            or ("Cloud Run" in msg and "Open locally" in msg)
        ):
            return "team-cloud-run"
        if "Identity-Aware Proxy" in msg or "(IAP)" in msg or "IAP" in msg:
            return "iap"
        if "Legacy :streamQuery" in msg or ":streamQuery" in msg:
            return "legacy-engine"
        return "unavailable"
    if status == 404:
        if error_code == "not_deployed":
            return "no-deployment"
        if "Reasoning Engine Execution failed" in msg:
            return "not-adk-server"
        return "not-adk-runtime"
    if status == 500:
        return "server-error"
    if error_code == "instance_not_authorized":
        return "instance-not-authorized"
    if status in (502, 503):
        return "runtime-unreachable"
    if status == 401 or error_code == "not_signed_in":
        return "not-signed-in"
    if status == 403:
        if error_code in ("cloud_run_refused", "cloud_run_audience_missing"):
            return "team-cloud-run"
        return "permission-denied"
    if status == 409:
        return "no-deployment"
    return None


def graph_from_runtime_error(
    agent: str,
    status: int,
    body: Any,
    error_code: str = "",
) -> dict[str, Any] | None:
    """Convert a known runtime/proxy error into a `root_only` `agent-graph/v1` doc."""
    msg = _extract_error_message(body)
    cause = _map_runtime_error_cause(status, msg, error_code)
    if cause is None:
        return None
    return root_only_graph(
        agent,
        note_cause=cause,
        note=msg or f"Runtime app-info returned HTTP {status}.",
        source="runtime_api",
    )


def resolve_agent_graph(
    context: HubContext,
    agent: str,
    *,
    env: str | None = None,
    repo: str | None = None,
    project: str | None = None,
    region: str | None = None,
    catalog_project: str | None = None,
    resource: str | None = None,
    refresh: bool = False,
    runtime_fetcher: RuntimeAppInfoFetcher | None = None,
) -> ApiResponse:
    """Resolve `agent-graph/v1` via Tier 1 local introspection, falling back to Tier 2 `app-info`."""
    is_local = context.host == "local" and (env is None or env.lower() == "local")
    if is_local:
        try:
            spec = resolve_local_agent_spec(context, agent, repo)
        except AgentNotFoundError:
            spec = None
        if spec is not None:
            framework_key = (spec.project_config.framework or "").strip().lower()
            introspector = _LOCAL_INTROSPECTORS.get(framework_key)
            if introspector is not None:
                doc = _resolve_local_introspection(spec, introspector, refresh=refresh)
                if doc is not None:
                    return ApiResponse(200, doc)

    if runtime_fetcher is None:
        return ApiResponse(
            200,
            root_only_graph(
                agent,
                note_cause="unavailable",
                note="Runtime app-info fetcher is not mounted on this hub.",
                source="manifest_only",
            ),
        )

    status, body, err_code = runtime_fetcher(
        agent,
        env=env,
        repo=repo,
        project=project,
        region=region,
        catalog_project=catalog_project,
        resource=resource,
        refresh=refresh,
    )
    if status == 200 and isinstance(body, Mapping):
        return ApiResponse(200, normalize_app_info_to_graph(agent, body))

    mapped = graph_from_runtime_error(agent, status, body, err_code)
    if mapped is not None:
        return ApiResponse(200, mapped)

    msg = _extract_error_message(body) or f"Runtime app-info returned HTTP {status}."
    return error_response(
        status if status >= 400 else 502, err_code or "runtime_error", msg
    )
