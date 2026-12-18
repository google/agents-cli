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

"""ACC landing page resolution and URL formatting for CLI entry points."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urlencode

STAGE_OVERVIEW = "overview"
STAGE_PLAYGROUND = "playground"
STAGE_EVAL_RUNS = "eval-runs"
STAGE_DATASETS = "datasets"
STAGE_DEPLOYMENTS = "deployments"
STAGE_TRACES = "traces"

STAGE_SEGMENTS: dict[str, str] = {
    STAGE_OVERVIEW: "",
    STAGE_PLAYGROUND: "/playground",
    STAGE_EVAL_RUNS: "/eval-runs",
    STAGE_DATASETS: "/datasets",
    STAGE_DEPLOYMENTS: "/deployments",
    STAGE_TRACES: "/traces",
}

# Ordered longest-prefix-first so subcommands (e.g. `eval.dataset`) win over groups (`eval`).
COMMAND_STAGE_RULES: tuple[tuple[str, str], ...] = (
    ("eval.dataset", STAGE_DATASETS),
    ("eval", STAGE_EVAL_RUNS),
    ("deployments.traces", STAGE_TRACES),
    ("deploy", STAGE_DEPLOYMENTS),
    ("deployments", STAGE_DEPLOYMENTS),
    ("observability", STAGE_TRACES),
    ("telemetry.setup", STAGE_TRACES),
)


@dataclass(frozen=True)
class LandingTarget:
    """Resolved ACC route path, semantic stage, and ordered query parameters."""

    path: str
    stage: str
    params: tuple[tuple[str, str], ...] = ()


def _normalize_command_path(command_path: str) -> str:
    parts = [seg.partition("~")[0] for seg in command_path.split(".")]
    return ".".join(part for part in parts if part)


def resolve_agent_stage(
    command_path: str | None = None,
    *,
    force_playground: bool = False,
    local_runtime_supported: bool = True,
) -> str:
    """Resolve the ACC stage id for an agent landing target."""
    if force_playground:
        return STAGE_PLAYGROUND
    if command_path:
        normalized = _normalize_command_path(command_path)
        for prefix, stage in COMMAND_STAGE_RULES:
            if normalized == prefix or normalized.startswith(f"{prefix}."):
                return stage
    return STAGE_PLAYGROUND if local_runtime_supported else STAGE_OVERVIEW


def resolve_agent_landing(
    agent: str,
    *,
    repo: Path | None = None,
    command_path: str | None = None,
    force_playground: bool = False,
    local_runtime_supported: bool = True,
    pin: bool = False,
    extra_params: Mapping[str, str] | None = None,
) -> LandingTarget:
    """Resolve the ACC route and query parameters for a specific agent."""
    stage = resolve_agent_stage(
        command_path,
        force_playground=force_playground,
        local_runtime_supported=local_runtime_supported,
    )
    path = f"/agents/{quote(agent, safe='')}{STAGE_SEGMENTS[stage]}"
    params: list[tuple[str, str]] = []
    if repo is not None:
        params.append(("repo", str(repo)))
    if pin:
        params.append(("pin", "1"))
    if extra_params:
        for key, value in extra_params.items():
            if key:
                params.append((key, value))
    return LandingTarget(path=path, stage=stage, params=tuple(params))


def resolve_home_landing(
    *,
    has_local_agents: bool = False,
    has_cloud_project: bool = False,
    command_path: str | None = None,
) -> LandingTarget:
    """Resolve the ACC Home landing route when no single agent is targeted."""
    if command_path:
        return LandingTarget(
            path="/",
            stage="home",
            params=(("cmd", command_path),),
        )
    if has_local_agents and not has_cloud_project:
        return LandingTarget(
            path="/",
            stage="home",
            params=(("view", "agents"),),
        )
    return LandingTarget(path="/", stage="home")


def format_landing_url(base_url: str, target: LandingTarget) -> str:
    """Format a resolved `LandingTarget` against `base_url`."""
    base = base_url.rstrip("/")
    if target.path == "/" and not target.params:
        return base or "/"
    query = urlencode(target.params, quote_via=quote)
    return f"{base}/#{target.path}" + (f"?{query}" if query else "")
