# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Optional lazy loader for the internal feature bundle.

Public/alpha wheels omit the optional internal package; ``load_internal()``
returns ``None`` when absent so core CLI paths run with generic behavior.
This module is the only file in core permitted to import the internal package.
"""

from __future__ import annotations

import ast
import importlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol


@dataclass(frozen=True)
class CustomRuntimeSpec:
    """Custom ASGI runtime script and factory returned by an internal provider."""

    script: Path
    factory: str = "create_app"


# Temporary loader until these features ship as an extension or upstream ADK.
class InternalFeatures(Protocol):
    """Optional internal capabilities plugged into core when bundled."""

    def extra_experiments(self) -> Mapping[str, tuple[type, Any]]: ...

    def extra_agent_templates(self) -> Mapping[str, Path]: ...

    def template_priorities(self) -> Mapping[str, int]: ...

    def non_base_templates(self) -> frozenset[str]: ...

    def extra_bq_analytics_templates(self) -> frozenset[str]: ...

    def extra_bq_analytics_frameworks(self) -> frozenset[str]: ...

    def prepare_scaffold(self, agent_name: str, settings: Mapping[str, Any]) -> Any: ...

    def post_render_scaffold(
        self,
        agent_name: str,
        settings: Mapping[str, Any],
        project_dir: Path,
        *,
        is_remote: bool,
        context: Any,
    ) -> bool: ...

    def detect_python_framework(self, agent_dir: Path) -> str | None: ...

    def resolve_local_runtime(
        self,
        *,
        agent: str,
        framework: str,
        agent_dir: Path,
    ) -> CustomRuntimeSpec | None: ...

    def runtime_info_flags(self, routes: Sequence[str]) -> Mapping[str, bool]: ...

    def extract_ast_model(
        self,
        tree: ast.AST,
        constants: Mapping[str, str],
        *,
        extract_model_arg: Callable[[ast.AST, Mapping[str, str]], str | None],
        extract_str_expr: Callable[[ast.AST, Mapping[str, str]], str | None],
        call_name: Callable[[ast.AST], str],
    ) -> tuple[str | None, set[int]]: ...

    def extra_source_skip_dirs(self) -> frozenset[str]: ...

    def probe_runtime_configured_model(
        self,
        *,
        base_url: str,
        app_name: str,
        headers: dict[str, str],
        root_agent_type: str | None,
    ) -> str | None: ...

    def probe_runtime_agent_config(
        self,
        *,
        base_url: str,
        app_name: str,
        headers: dict[str, str],
        root_agent_type: str | None,
    ) -> tuple[str | None, dict[str, Any] | None]: ...

    def register_hub_commands(self, hub_group: Any) -> None: ...

    def serve_team_instance(
        self,
        *,
        port: int,
        ui_dir: Path | None,
        logo: Any,
        find_ui_dir: Callable[[Path], Path | None],
        start_fork_server: Callable[[Any, Path], None],
    ) -> None: ...

    def team_audit(self) -> Any: ...

    def first_party_extensions(self) -> frozenset[str]: ...

    def first_party_extension_aliases(self) -> Mapping[str, str]: ...


def load_internal() -> InternalFeatures | None:
    """Return the optional internal feature bundle, or ``None`` when absent."""
    try:
        mod = importlib.import_module("google.agents.cli._internal")
    except ModuleNotFoundError as exc:
        if exc.name == "google.agents.cli._internal":
            return None
        raise
    return mod.get_features()
