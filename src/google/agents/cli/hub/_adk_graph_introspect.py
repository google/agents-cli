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

"""Read-only ADK agent/workflow graph introspector run in the agent's own Python env.

Imports zero `google.agents.cli` modules and never starts `ApiServer` or
`DevServer`, invokes user tools, or calls `InstructionProvider` callables.
"""

from __future__ import annotations

import contextlib
import importlib
import importlib.util
import inspect
import json
import sys
from pathlib import Path
from typing import Any

_WORKFLOW_CONTAINER_CLASSES = frozenset({"SequentialAgent", "ParallelAgent", "LoopAgent"})


def _load_dotenv_if_present(*paths: Path) -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    for path in paths:
        if path.is_file():
            load_dotenv(path, override=False)


def _mro_names(obj: Any) -> set[str]:
    return {cls.__name__ for cls in type(obj).__mro__}


def _extract_root_from_module(mod: Any) -> Any | None:
    app_obj = getattr(mod, "app", None)
    if app_obj is not None and getattr(app_obj, "root_agent", None) is not None:
        return app_obj.root_agent
    if getattr(mod, "root_agent", None) is not None:
        return mod.root_agent
    return None


def _load_from_file(module_name: str, file_path: Path) -> Any | None:
    spec = importlib.util.spec_from_file_location(module_name, file_path)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return _extract_root_from_module(mod)


def _load_root_agent(project_root: Path, agent_dir: Path) -> Any:
    for path in (str(project_root), str(agent_dir.parent)):
        if path not in sys.path:
            sys.path.insert(0, path)

    _load_dotenv_if_present(agent_dir / ".env", project_root / ".env")

    yaml_path = agent_dir / "root_agent.yaml"
    if yaml_path.is_file():
        from google.adk.agents import config_agent_utils

        return config_agent_utils.from_config(str(yaml_path))

    rel_parts: tuple[str, ...] = ()
    with contextlib.suppress(ValueError):
        rel_parts = agent_dir.resolve().relative_to(project_root.resolve()).parts

    if rel_parts and all(part.isidentifier() for part in rel_parts):
        pkg = ".".join(rel_parts)
        for mod_name in (f"{pkg}.agent", pkg):
            try:
                mod = importlib.import_module(mod_name)
            except ModuleNotFoundError as exc:
                if exc.name in (mod_name, pkg):
                    continue
                raise
            root = _extract_root_from_module(mod)
            if root is not None:
                return root

    for filename in ("agent.py", "__init__.py"):
        candidate = agent_dir / filename
        if candidate.is_file():
            root = _load_from_file(f"_acc_graph_introspect_{agent_dir.name}", candidate)
            if root is not None:
                return root

    raise RuntimeError(f"Could not find root_agent or app.root_agent under {agent_dir}")


def _extract_model(obj: Any) -> str | None:
    model = getattr(obj, "model", None)
    if isinstance(model, str):
        stripped = model.strip()
        return stripped or None
    inner = getattr(model, "model", None)
    if isinstance(inner, str):
        stripped = inner.strip()
        return stripped or None
    return None


def _extract_instruction(obj: Any) -> str | None:
    instruction = getattr(obj, "instruction", None)
    if callable(instruction):
        name = getattr(instruction, "__name__", None) or type(instruction).__name__
        return f"<InstructionProvider: {name}>"
    if isinstance(instruction, str):
        stripped = instruction.strip()
        return stripped or None
    return None


def _classify_tool_type(tool: Any) -> str | None:
    mro = _mro_names(tool)
    if "FunctionTool" in mro:
        return "function"
    if "AgentTool" in mro:
        return "agent_tool"
    if "BaseToolset" in mro or "McpToolset" in mro:
        return "toolset"
    if "BaseTool" in mro:
        return "tool"
    return None


def _extract_tools(obj: Any) -> list[dict[str, str]]:
    raw_tools = getattr(obj, "tools", None)
    if not raw_tools:
        return []
    tools: list[dict[str, str]] = []
    for tool in raw_tools:
        entry: dict[str, str]
        if callable(tool) and not hasattr(tool, "name"):
            name = getattr(tool, "__name__", None) or type(tool).__name__
            doc = inspect.getdoc(tool) or ""
            entry = {"name": str(name), "type": "function"}
            if doc:
                entry["description"] = doc
        elif isinstance(getattr(tool, "name", None), str) and tool.name.strip():
            name = tool.name.strip()
            entry = {"name": name}
            desc = getattr(tool, "description", None)
            if not isinstance(desc, str) or not desc.strip():
                func = getattr(tool, "func", None)
                desc = inspect.getdoc(func) if callable(func) else ""
            if isinstance(desc, str) and desc.strip():
                entry["description"] = desc.strip()
            tool_type = _classify_tool_type(tool)
            if tool_type:
                entry["type"] = tool_type
        else:
            entry = {"name": type(tool).__name__, "type": "toolset"}
        tools.append(entry)
    return tools


def _classify_node_kind(obj: Any, node_id: str) -> str:
    if node_id == "__START__":
        return "start"
    mro = _mro_names(obj)
    if "StartNode" in mro:
        return "start"
    graph_obj = getattr(obj, "graph", None)
    if (
        graph_obj is not None
        and hasattr(graph_obj, "nodes")
        and hasattr(graph_obj, "edges")
    ) or "Workflow" in mro:
        return "workflow"
    if "JoinNode" in mro or bool(getattr(obj, "_requires_all_predecessors", False)):
        return "join"
    if "FunctionNode" in mro:
        return "function"
    if "LlmAgent" in mro:
        return "agent"
    if mro & _WORKFLOW_CONTAINER_CLASSES:
        return "workflow-agent"
    return "non-llm-agent"


def _build_node_payload(obj: Any, node_id: str, kind: str) -> dict[str, Any]:
    node: dict[str, Any] = {"id": node_id, "kind": kind}
    desc = getattr(obj, "description", None)
    if isinstance(desc, str) and desc.strip():
        node["description"] = desc.strip()
    model = _extract_model(obj)
    if model:
        node["model"] = model
    instruction = _extract_instruction(obj)
    if instruction:
        node["instruction"] = instruction
    tools = _extract_tools(obj)
    if tools:
        node["tools"] = tools

    param_binding = getattr(obj, "parameter_binding", None)
    if isinstance(param_binding, str) and param_binding:
        node["parameter_binding"] = param_binding
    if kind in ("function", "join", "workflow", "start"):
        rerun = getattr(obj, "rerun_on_resume", None)
        if isinstance(rerun, bool):
            node["rerun_on_resume"] = rerun
        wait_for = getattr(obj, "wait_for_output", None)
        if isinstance(wait_for, bool):
            node["wait_for_output"] = wait_for
    return node


def _normalize_route_label(route: Any) -> str | int | float | bool | None:
    if route is None:
        return None
    if isinstance(route, (bool, int, float, str)):
        return route
    if isinstance(route, (list, tuple)):
        if len(route) == 0:
            return None
        if len(route) == 1 and isinstance(route[0], (bool, int, float, str)):
            return route[0]
        return ", ".join(str(item) for item in route)
    return str(route)


def _endpoint_name(endpoint: Any) -> str:
    if isinstance(endpoint, str):
        return endpoint
    name = getattr(endpoint, "name", None)
    if isinstance(name, str) and name:
        return name
    return str(endpoint)


def _introspect_workflow_dag(root: Any, app_name: str, root_name: str) -> dict[str, Any]:
    graph_obj = root.graph
    nodes: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for raw_node in getattr(graph_obj, "nodes", ()) or ():
        node_id = _endpoint_name(raw_node)
        if not node_id or node_id in seen_ids:
            continue
        seen_ids.add(node_id)
        kind = _classify_node_kind(raw_node, node_id)
        nodes.append(_build_node_payload(raw_node, node_id, kind))

    edges: list[dict[str, Any]] = []
    references_start = False
    for raw_edge in getattr(graph_obj, "edges", ()) or ():
        source = _endpoint_name(getattr(raw_edge, "from_node", ""))
        target = _endpoint_name(getattr(raw_edge, "to_node", ""))
        if not source or not target:
            continue
        if source == "__START__" or target == "__START__":
            references_start = True
        route = getattr(raw_edge, "route", None)
        if route is not None:
            edge: dict[str, Any] = {
                "source": source,
                "target": target,
                "kind": "conditional",
                "label": _normalize_route_label(route),
            }
        else:
            edge = {"source": source, "target": target, "kind": "direct"}
        edges.append(edge)

    if references_start and "__START__" not in seen_ids:
        nodes.insert(0, {"id": "__START__", "kind": "start"})

    doc: dict[str, Any] = {
        "schema_version": "agent-graph/v1",
        "app": app_name,
        "root_name": root_name,
        "framework": "adk",
        "layout": "dag",
        "entry": "__START__"
        if "__START__" in seen_ids or references_start
        else (nodes[0]["id"] if nodes else root_name),
        "nodes": nodes,
        "edges": edges,
        "provenance": {"source": "introspection", "completeness": "full"},
    }
    desc = getattr(root, "description", None)
    if isinstance(desc, str) and desc.strip():
        doc["description"] = desc.strip()
    return doc


def _introspect_tree(root: Any, app_name: str, root_name: str) -> dict[str, Any]:
    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    seen_objs: set[int] = set()
    seen_names: set[str] = set()

    def walk(obj: Any, parent_name: str | None) -> None:
        node_name = getattr(obj, "name", None)
        if not isinstance(node_name, str) or not node_name.strip():
            node_name = root_name if parent_name is None else type(obj).__name__
        node_name = node_name.strip()

        if parent_name is not None:
            edges.append(
                {"source": parent_name, "target": node_name, "kind": "hierarchy"}
            )

        obj_id = id(obj)
        if obj_id in seen_objs or node_name in seen_names:
            return
        seen_objs.add(obj_id)
        seen_names.add(node_name)

        kind = _classify_node_kind(obj, node_name)
        nodes.append(_build_node_payload(obj, node_name, kind))

        for sub in getattr(obj, "sub_agents", None) or ():
            walk(sub, node_name)

    walk(root, None)

    doc: dict[str, Any] = {
        "schema_version": "agent-graph/v1",
        "app": app_name,
        "root_name": root_name,
        "framework": "adk",
        "layout": "tree",
        "entry": root_name,
        "nodes": nodes,
        "edges": edges,
        "provenance": {"source": "introspection", "completeness": "full"},
    }
    desc = getattr(root, "description", None)
    if isinstance(desc, str) and desc.strip():
        doc["description"] = desc.strip()
    return doc


def introspect_agent(
    project_root: Path, agent_dir: Path, agent_name: str
) -> dict[str, Any]:
    root = _load_root_agent(project_root, agent_dir)
    root_name = getattr(root, "name", None)
    if not isinstance(root_name, str) or not root_name.strip():
        root_name = agent_name
    root_name = root_name.strip()

    graph_obj = getattr(root, "graph", None)
    if (
        graph_obj is not None
        and hasattr(graph_obj, "nodes")
        and hasattr(graph_obj, "edges")
    ):
        return _introspect_workflow_dag(root, agent_name, root_name)
    return _introspect_tree(root, agent_name, root_name)


def main(argv: list[str]) -> int:
    if len(argv) < 4:
        sys.stderr.write(
            "Usage: _adk_graph_introspect.py <project_root> <agent_dir> <agent_name>\n"
        )
        return 2
    project_root = Path(argv[1]).resolve()
    agent_dir = Path(argv[2]).resolve()
    agent_name = argv[3]

    real_stdout = sys.stdout
    with contextlib.redirect_stdout(sys.stderr):
        payload = introspect_agent(project_root, agent_dir, agent_name)
    real_stdout.write(json.dumps(payload))
    real_stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
