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

"""On-demand local runtime process manager (`L1`, `L2`, `L3`, `X4`)."""

from __future__ import annotations

import contextlib
import logging
import os
import secrets
import shlex
import shutil
import socket
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from subprocess import Popen
from typing import Any

import click

from google.agents.cli import _internal_loader
from google.agents.cli._credentials import NotSignedInError
from google.agents.cli._defaults import GCP_PROJECT_PLACEHOLDER
from google.agents.cli._local_auth_check import uses_gemini_platform
from google.agents.cli._local_repos import read_hub_config, scan_local_workspace
from google.agents.cli._modes import MODE_ADK
from google.agents.cli._project import (
    DEFAULT_FRAMEWORK,
    SUPPORTED_LOCAL_RUNTIME_LANGUAGES,
    ProjectConfig,
    has_manifest,
    read_dotenv,
    read_nearest_dotenv,
)
from google.agents.cli._runner import popen_resolved_detached
from google.agents.cli._tools import ToolNotExecutableError, ToolNotFoundError
from google.agents.cli._uv_index import uv_index_env
from google.agents.cli.deployments._trace_quota import HUB_PROCESS_ENV
from google.agents.cli.hub.api import HubContext
from google.agents.cli.hub.catalog import list_agents
from google.agents.cli.hub.runtime.a2a import A2ASessionStore, protocols_from_openapi
from google.agents.cli.hub.runtime.local._launchers import (
    BUILD_TIMEOUT_SECONDS,
    GO_STARTUP_TIMEOUT_SECONDS,
    JVM_STARTUP_TIMEOUT_SECONDS,
    TS_STARTUP_TIMEOUT_SECONDS,
    build_go_launch_params,
    build_java_launch_params,
    build_kotlin_launch_params,
    build_typescript_launch_params,
)
from google.agents.cli.hub.runtime.local._probe import (
    LOOPBACK_HOST,
    RUNTIME_TOKEN_HEADER,
    build_runtime_info_entry,
)
from google.agents.cli.hub.runtime.local._probe import (
    http_get_json as _http_get_json,
)
from google.agents.cli.hub.runtime.local._probe import (
    tail_log as _tail_log,
)
from google.agents.cli.hub.runtime.local._probe import (
    terminate_process_tree as _terminate_process_tree,
)
from google.agents.cli.hub.runtime.local._probe import (
    unreachable_info as _unreachable_info,
)

__all__ = [
    "GO_STARTUP_TIMEOUT_SECONDS",
    "JVM_STARTUP_TIMEOUT_SECONDS",
    "LOOPBACK_HOST",
    "RUNTIME_TOKEN_HEADER",
    "SUPPORTED_LOCAL_RUNTIME_LANGUAGES",
    "TS_STARTUP_TIMEOUT_SECONDS",
    "AgentNotFoundError",
    "AgentRuntimeSpec",
    "LocalRuntimeManager",
    "RuntimeConfig",
    "RuntimeEndpoint",
    "RuntimeErrorBase",
    "RuntimeLaunchPlan",
    "RuntimeLauncher",
    "RuntimeNotRunningError",
    "build_runtime_info_entry",
    "default_runtime_launcher",
    "find_local_venv_python",
    "missing_internal_runtime_notice",
    "resolve_local_agent_spec",
    "resolve_python_script_argv",
]

logger = logging.getLogger(__name__)

_BOOTSTRAP_PATH = Path(__file__).with_name("_bootstrap.py").resolve()
_WATCHED_SUFFIXES = frozenset(
    {
        ".py",
        ".yaml",
        ".yml",
        ".json",
        ".go",
        ".ts",
        ".tsx",
        ".js",
        ".mjs",
        ".cjs",
        ".java",
        ".kt",
        ".kts",
        ".xml",
        ".gradle",
        ".properties",
        ".env",
    }
)
_ROOT_WATCH_FILES = (
    ".env",
    "build.gradle.kts",
    "build.gradle",
    "package.json",
    "tsconfig.json",
)
_SKIP_SCAN_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        "node_modules",
        "artifacts",
        "build",
        "dist",
        ".gradle",
        "target",
        ".kotlin",
    }
)
_STARTUP_TIMEOUT_SECONDS = 45.0
# Ephemeral `uv run --with google-adk` may resolve packages on first start.
_COLD_RUNTIME_STARTUP_TIMEOUT_SECONDS = 90.0
# Unreachable probe entries expire quickly so a transient timeout recovers within seconds.
_UNREACHABLE_PROBE_CACHE_SECONDS = 3.0


class RuntimeErrorBase(Exception):
    """Base error raised by `LocalRuntimeManager`."""


class AgentNotFoundError(RuntimeErrorBase):
    """No runnable local agent repo/directory exists for `{agent}` (HTTP 404)."""


class RuntimeNotRunningError(RuntimeErrorBase):
    """The agent exists locally, but its runtime failed to start or answer (HTTP 503)."""


# (agent name, the agents-list row's `repo` path): worktrees of one agent stay apart.
RuntimeKey = tuple[str, str]


@dataclass(frozen=True)
class RuntimeConfig:
    """Lifecycle settings applied to managed local runtimes."""

    reload_agents: bool = True
    otel_to_cloud: bool = False
    idle_timeout_seconds: float = field(
        default_factory=lambda: float(os.environ.get("ACC_RUNTIME_IDLE_SECONDS", "900"))
    )
    # 0 disables the cap; keeps browsing a large samples folder from accumulating dozens of runtimes.
    max_warm_runtimes: int = field(
        default_factory=lambda: _env_int("ACC_RUNTIME_MAX_WARM", 6)
    )
    # None: each launch plan's own limit (`RuntimeLaunchPlan.startup_timeout_seconds`).
    startup_timeout_seconds: float | None = field(
        default_factory=lambda: _env_seconds("ACC_RUNTIME_STARTUP_SECONDS")
    )
    probe_cache_seconds: float = 15.0


@dataclass(frozen=True)
class AgentRuntimeSpec:
    """Resolved on-disk metadata for one local agent."""

    agent: str
    repo_root: Path
    agent_dir: Path
    project_config: ProjectConfig
    # The agents-list row's `repo` path: with `agent` it keys the runtime.
    folder: str = ""

    @property
    def key(self) -> RuntimeKey:
        return (self.agent, self.folder)


@dataclass(frozen=True)
class RuntimeLaunchPlan:
    """Command vector and environment variables used to start one runtime child."""

    argv: list[str]
    cwd: Path
    env: dict[str, str]
    requires_token: bool = True
    process_reload: bool = False
    # How long to wait for it to answer, unless `RuntimeConfig` sets a limit.
    startup_timeout_seconds: float = _STARTUP_TIMEOUT_SECONDS
    # A line for the runtime's log before it starts, which a startup error shows.
    notice: str = ""
    # Optional compile/install commands executed in `cwd` before launching `argv`.
    build_commands: tuple[list[str], ...] = ()
    build_timeout_seconds: float = BUILD_TIMEOUT_SECONDS
    # Recomputes `argv` after `build_commands` finish (e.g. `gradle installDist` start script).
    resolve_argv_after_build: Callable[[], list[str]] | None = None


@dataclass(frozen=True)
class RuntimeEndpoint:
    """Connection target leased to the reverse proxy for one active request."""

    agent: str
    host: str
    port: int
    token: str
    log_path: Path
    protocols: tuple[str, ...] = ()
    app_name: str = ""


RuntimeLauncher = Callable[[AgentRuntimeSpec, int, str, RuntimeConfig], RuntimeLaunchPlan]


@dataclass
class _ProbeCacheEntry:
    fetched_at: float
    source_mtime_ns: int
    info: dict[str, Any]


@dataclass
class _ManagedRuntime:
    spec: AgentRuntimeSpec
    port: int
    token: str
    proc: Popen[Any]
    log_path: Path
    process_reload: bool
    source_mtime_ns: int
    started_at: float
    last_used: float
    protocols: tuple[str, ...] = ()
    active_requests: int = 0
    probe_cache: _ProbeCacheEntry | None = None


def _env_seconds(name: str) -> float | None:
    """The float seconds in env var `name`, or None when it is unset or empty."""
    value = os.environ.get(name, "").strip()
    return float(value) if value else None


def _env_int(name: str, default: int) -> int:
    """The integer in env var `name`, or `default` when unset or empty."""
    value = os.environ.get(name, "").strip()
    return int(value) if value else default


def _pick_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((LOOPBACK_HOST, 0))
        return int(sock.getsockname()[1])


def _source_mtime_ns(agent_dir: Path, repo_root: Path | None = None) -> int:
    latest = 0
    if repo_root is not None:
        for name in _ROOT_WATCH_FILES:
            candidate = repo_root / name
            if candidate.is_file():
                with contextlib.suppress(OSError):
                    latest = max(latest, candidate.stat().st_mtime_ns)
    if not agent_dir.exists():
        return latest
    try:
        entries = list(agent_dir.rglob("*"))
    except OSError:
        return latest
    for entry in entries:
        try:
            rel_parts = entry.relative_to(agent_dir).parts
        except ValueError:
            continue
        if any(part in _SKIP_SCAN_DIRS for part in rel_parts):
            continue
        if entry.suffix in _WATCHED_SUFFIXES or entry.name == ".env":
            with contextlib.suppress(OSError):
                latest = max(latest, entry.stat().st_mtime_ns)
    return latest


_CORE_FRAMEWORKS = frozenset({"", DEFAULT_FRAMEWORK, "adk", "custom"})
_CORE_SCAFFOLD_AGENTS_DIR = Path(__file__).resolve().parents[3] / "scaffold" / "agents"


def missing_internal_runtime_notice(agent: str, cfg: ProjectConfig) -> str:
    """Return an OSS-neutral fallback notice when ``cfg`` needs an unbundled internal runtime."""
    if _internal_loader.load_internal() is not None:
        return ""
    framework = (cfg.framework or "").strip()
    if framework not in _CORE_FRAMEWORKS:
        return (
            f"'{agent}' uses framework '{framework}', which is not included in this "
            "build; falling back to the standard ADK runtime. Full runtime support "
            "requires an internal build."
        )
    base_template = (cfg.base_template or "").strip()
    if (
        base_template
        and base_template != "custom"
        and "/" not in base_template
        and ":" not in base_template
    ):
        from google.agents.cli.scaffold.utils.template import resolve_agent_alias

        resolved = resolve_agent_alias(base_template) or base_template
        if not (_CORE_SCAFFOLD_AGENTS_DIR / resolved).is_dir():
            return (
                f"'{agent}' uses template '{base_template}', which is not included in "
                "this build; falling back to the standard ADK runtime. Full runtime "
                "support requires an internal build."
            )
    return ""


def _resolve_uv_project_args() -> list[str]:
    """`uv --project` for the child, only when `ACC_UV_PROJECT` names one."""
    explicit = os.environ.get("ACC_UV_PROJECT")
    if explicit:
        return ["--project", str(Path(explicit).expanduser().resolve())]
    return []


def _venv_python(venv_dir: Path) -> Path | None:
    """Return the Python interpreter inside a virtual environment directory, if present."""
    for rel in (Path("bin") / "python", Path("Scripts") / "python.exe"):
        candidate = venv_dir / rel
        if candidate.is_file():
            return candidate
    return None


def _iter_search_ancestors(repo_root: Path) -> Iterator[Path]:
    """Yield `repo_root` and ancestors up to (excluding) home or filesystem root."""
    try:
        current = repo_root.resolve()
    except OSError:
        current = repo_root
    try:
        home = Path.home().resolve()
    except OSError:
        home = None
    for directory in (current, *current.parents):
        if directory == directory.parent or (home is not None and directory == home):
            break
        yield directory


def _find_nearest_pyproject_root(repo_root: Path) -> Path | None:
    """Return the nearest ancestor (including `repo_root`) containing `pyproject.toml`."""
    for directory in _iter_search_ancestors(repo_root):
        if (directory / "pyproject.toml").is_file():
            return directory
    return None


def _find_nearest_python_env(repo_root: Path) -> tuple[Path | None, bool]:
    """Walk up from `repo_root` looking for a governing `pyproject.toml` or pip `.venv`.

    Returns `(venv_python, has_pyproject)`:
    - `(None, True)` when a `pyproject.toml` governs `repo_root` (`uv run` owns the project).
    - `(venv_py, False)` when a pip-style `.venv` (or local `venv`) exists with no
      `pyproject.toml` ahead of it.
    - `(None, False)` when `repo_root` has no local or ancestor Python project/venv.
    """
    for idx, directory in enumerate(_iter_search_ancestors(repo_root)):
        if (directory / "pyproject.toml").is_file():
            return None, True
        venv_py = _venv_python(directory / ".venv")
        if venv_py is None and idx == 0:
            venv_py = _venv_python(directory / "venv")
        if venv_py is not None:
            return venv_py, False
    return None, False


def _resolve_adk_venv_python() -> Path | None:
    """Locate the venv Python backing an installed `adk` CLI on PATH, if any."""
    adk_bin = shutil.which("adk")
    if not adk_bin:
        return None
    adk_path = Path(adk_bin)
    # 1. Inspect a wrapper script shebang (handles `uv tool install google-adk`
    #    and pip-installed entrypoints whose `adk` binary is a Python script).
    try:
        with adk_path.open("rb") as fh:
            first_line = fh.readline(512)
        if first_line.startswith(b"#!"):
            tokens = shlex.split(first_line[2:].decode("utf-8", errors="ignore").strip())
            if tokens:
                candidate_str = (
                    tokens[1]
                    if Path(tokens[0]).name == "env" and len(tokens) >= 2
                    else tokens[0]
                )
                candidate = Path(candidate_str)
                if (
                    candidate.is_absolute()
                    and candidate.is_file()
                    and "python" in candidate.name.lower()
                    and (candidate.parent.parent / "pyvenv.cfg").is_file()
                ):
                    return candidate
    except (OSError, ValueError):
        pass
    # 2. Fall back to a sibling Python inside the resolved `adk` venv directory.
    resolved_dir = adk_path.resolve().parent
    if (resolved_dir.parent / "pyvenv.cfg").is_file():
        for name in ("python.exe", "python", "python3"):
            sibling = resolved_dir / name
            if sibling.is_file():
                return sibling
    return None


def find_local_venv_python(repo_root: Path) -> Path | None:
    """Return the Python interpreter inside a local `.venv` or `venv` under `repo_root`, if any."""
    try:
        resolved = repo_root.resolve()
    except OSError:
        resolved = repo_root
    for name in (".venv", "venv"):
        candidate = _venv_python(resolved / name)
        if candidate is not None:
            return candidate
    return None


def resolve_python_script_argv(
    repo_root: Path, script_path: Path
) -> tuple[list[str], float]:
    """Build `(argv, startup_timeout_seconds)` to run a Python script in an agent's env.

    Resolution order:
    1. Explicit `ACC_UV_PROJECT` -> `uv run --project <dir> python <script>`.
    2. Nearest pip-style `.venv` (or local `venv`) with no `pyproject.toml` ahead of it
       -> `<venv>/bin/python <script>`.
    3. Governing `pyproject.toml` -> `uv run python <script>` (or `sys.executable`
       if `uv` is absent from PATH).
    4. Bare Python ADK folder (no `pyproject.toml`, no `.venv`, no `ACC_UV_PROJECT`):
       reuse the active `adk` venv Python when no manifest exists so extra tool deps
       installed alongside `adk` are available with zero cold-start overhead; otherwise
       run in an isolated ephemeral `uv` env with `google-adk` (and `uvicorn`), falling
       back to `sys.executable` only if `uv` is absent from PATH.
    """
    script = str(script_path)
    uv_project_args = _resolve_uv_project_args()
    if uv_project_args:
        return (
            ["uv", "run", *uv_project_args, "python", script],
            _STARTUP_TIMEOUT_SECONDS,
        )
    venv_py, has_pyproject = _find_nearest_python_env(repo_root)
    if venv_py is not None:
        return [str(venv_py), script], _STARTUP_TIMEOUT_SECONDS
    if has_pyproject:
        if shutil.which("uv") is None:
            return [sys.executable, script], _STARTUP_TIMEOUT_SECONDS
        return ["uv", "run", "python", script], _STARTUP_TIMEOUT_SECONDS
    if not has_manifest(repo_root):
        adk_python = _resolve_adk_venv_python()
        if adk_python is not None:
            return [str(adk_python), script], _STARTUP_TIMEOUT_SECONDS
    if shutil.which("uv") is None:
        return [sys.executable, script], _STARTUP_TIMEOUT_SECONDS
    return (
        [
            "uv",
            "run",
            "--no-project",
            "--isolated",
            "--with",
            "google-adk",
            "python",
            script,
        ],
        _COLD_RUNTIME_STARTUP_TIMEOUT_SECONDS,
    )


def _resolve_python_runtime_argv(repo_root: Path) -> tuple[list[str], float]:
    """Build `(argv, startup_timeout_seconds)` to run `_bootstrap.py` for a Python agent."""
    return resolve_python_script_argv(repo_root, _BOOTSTRAP_PATH)


def _launch_python(
    spec: AgentRuntimeSpec,
    port: int,
    token: str,
    config: RuntimeConfig,
) -> RuntimeLaunchPlan:
    artifacts_root = spec.repo_root / "artifacts"
    env: dict[str, str] = {}
    index_env = uv_index_env(spec.repo_root)
    if index_env:
        env.update(index_env)
    custom_runtime = None
    notice = ""
    internal = _internal_loader.load_internal()
    if internal is not None:
        custom_runtime = internal.resolve_local_runtime(
            agent=spec.agent,
            framework=spec.project_config.framework,
            agent_dir=spec.agent_dir,
        )
    else:
        notice = missing_internal_runtime_notice(spec.agent, spec.project_config)
        if notice:
            logger.warning("%s", notice)

    has_custom_fastapi = (spec.agent_dir / "fast_api_app.py").is_file()
    pyproject_root = _find_nearest_pyproject_root(spec.repo_root)
    try:
        resolved_repo = spec.repo_root.resolve()
    except OSError:
        resolved_repo = spec.repo_root
    env.update(
        {
            "ACC_PROJECT_ROOT": str(spec.repo_root),
            "ACC_AGENT_DIR": spec.project_config.agent_directory,
            "ACC_AGENT_NAME": spec.agent,
            "ACC_RUNTIME_PORT": str(port),
            "ACC_RUNTIME_TOKEN": token,
            "ACC_SESSION_DB_PATH": str(artifacts_root / "sessions.db"),
            "ACC_ARTIFACTS_DIR": str(artifacts_root / "files"),
            "ACC_RELOAD_AGENTS": "1" if config.reload_agents else "0",
            "ACC_OTEL_TO_CLOUD": "1" if config.otel_to_cloud else "0",
        }
    )
    if pyproject_root is not None and pyproject_root != resolved_repo:
        env["ACC_PYPROJECT_ROOT"] = str(pyproject_root)
    if custom_runtime is not None:
        env["ACC_CUSTOM_RUNTIME_SCRIPT"] = str(custom_runtime.script)
        env["ACC_CUSTOM_RUNTIME_FACTORY"] = custom_runtime.factory
    elif has_custom_fastapi and os.environ.get("ACC_AGENT_EVENTS_DIR") != "":
        # The template agent.py reads it; the ApiServer path attaches the plugin by name.
        env["ACC_AGENT_EVENTS_DIR"] = str(artifacts_root / "agent_events")

    argv, startup_timeout = _resolve_python_runtime_argv(spec.repo_root)
    return RuntimeLaunchPlan(
        argv=argv,
        cwd=spec.repo_root,
        env=env,
        requires_token=True,
        process_reload=has_custom_fastapi and custom_runtime is None,
        notice=notice,
        startup_timeout_seconds=startup_timeout,
    )


_API_KEY_ENV_VARS = ("GOOGLE_API_KEY", "GEMINI_API_KEY")
_VERTEX_FLAG_ENV_VARS = ("GOOGLE_GENAI_USE_ENTERPRISE", "GOOGLE_GENAI_USE_VERTEXAI")
_DEFAULT_VERTEX_LOCATION = "global"


def _apply_vertex_auth_defaults(
    run_env: dict[str, str],
    spec: AgentRuntimeSpec,
    context: HubContext,
) -> None:
    """Inject Vertex AI auth defaults when the hub daemon's env is project-neutral."""
    root_env = read_dotenv(spec.repo_root / ".env")
    nearest_env = read_nearest_dotenv(spec.agent_dir)
    effective = {**root_env, **nearest_env, **run_env}

    if any((effective.get(var) or "").strip() for var in _API_KEY_ENV_VARS):
        return

    has_vertex_flag = any(var in effective for var in _VERTEX_FLAG_ENV_VARS)
    vertex_enabled = uses_gemini_platform(effective)
    if has_vertex_flag and not vertex_enabled:
        return

    adc_creds: Any | None = None
    if not vertex_enabled:
        adc_creds = _peek_adc_credentials(context)
        if adc_creds is None:
            return

    existing_project = (effective.get("GOOGLE_CLOUD_PROJECT") or "").strip()
    needs_project = not existing_project or existing_project == GCP_PROJECT_PLACEHOLDER
    fallback_project = (
        _resolve_fallback_gcp_project(context, adc_creds) if needs_project else None
    )
    if needs_project and not fallback_project:
        return

    if needs_project and fallback_project:
        run_env["GOOGLE_CLOUD_PROJECT"] = fallback_project
    if not (effective.get("GOOGLE_CLOUD_LOCATION") or "").strip():
        run_env["GOOGLE_CLOUD_LOCATION"] = _DEFAULT_VERTEX_LOCATION
    if not has_vertex_flag:
        run_env["GOOGLE_GENAI_USE_VERTEXAI"] = "true"


def _resolve_fallback_gcp_project(
    context: HubContext,
    adc_creds: Any | None = None,
) -> str | None:
    """Resolve a fallback GCP project from ADC quota/default project, then `hub.yaml`."""
    creds = adc_creds if adc_creds is not None else _peek_adc_credentials(context)
    quota_project = _valid_gcp_project(getattr(creds, "quota_project_id", None))
    if quota_project:
        return quota_project

    if creds is not None:
        try:
            # Lazy: only look up default ADC project when local ADC exists on disk,
            # so missing ADC never triggers a blocking GCE metadata probe during spawn.
            from google.agents.cli.auth import _get_adc_project

            adc_project = _valid_gcp_project(_get_adc_project())
            if adc_project:
                return adc_project
        except (ImportError, OSError, ValueError, RuntimeError) as exc:
            logger.debug("Skipping ADC default project lookup: %s", exc)

    notes: list[str] = []
    try:
        hub_projects = read_hub_config(context.user_config_dir, notes).projects
    except (OSError, ValueError) as exc:
        logger.debug("Skipping hub.yaml project lookup: %s", exc)
        hub_projects = ()
    if notes:
        logger.debug("hub.yaml notes during project fallback: %s", "; ".join(notes))
    for project in hub_projects:
        cleaned = _valid_gcp_project(project)
        if cleaned:
            return cleaned

    return None


def _peek_adc_credentials(context: HubContext) -> Any | None:
    try:
        return context.credentials.peek_adc()
    except (NotSignedInError, OSError, ValueError) as exc:
        logger.debug("Skipping local ADC credential check: %s", exc)
        return None


def _valid_gcp_project(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or cleaned == GCP_PROJECT_PLACEHOLDER:
        return None
    return cleaned


def _launch_go(
    spec: AgentRuntimeSpec,
    port: int,
    token: str,
    config: RuntimeConfig,
) -> RuntimeLaunchPlan:
    return RuntimeLaunchPlan(
        **build_go_launch_params(
            agent=spec.agent,
            repo_root=spec.repo_root,
            agent_dir=spec.agent_dir,
            port=port,
            token=token,
            otel_to_cloud=config.otel_to_cloud,
        )
    )


def _launch_java(
    spec: AgentRuntimeSpec,
    port: int,
    _token: str,
    config: RuntimeConfig,
) -> RuntimeLaunchPlan:
    return RuntimeLaunchPlan(
        **build_java_launch_params(
            agent=spec.agent,
            repo_root=spec.repo_root,
            agent_dir=spec.agent_dir,
            port=port,
            otel_to_cloud=config.otel_to_cloud,
            error_cls=RuntimeNotRunningError,
        )
    )


def _launch_kotlin(
    spec: AgentRuntimeSpec,
    port: int,
    _token: str,
    config: RuntimeConfig,
) -> RuntimeLaunchPlan:
    return RuntimeLaunchPlan(
        **build_kotlin_launch_params(
            agent=spec.agent,
            repo_root=spec.repo_root,
            agent_dir=spec.agent_dir,
            port=port,
            otel_to_cloud=config.otel_to_cloud,
            error_cls=RuntimeNotRunningError,
        )
    )


def _launch_typescript(
    spec: AgentRuntimeSpec,
    port: int,
    _token: str,
    config: RuntimeConfig,
) -> RuntimeLaunchPlan:
    return RuntimeLaunchPlan(
        **build_typescript_launch_params(
            agent=spec.agent,
            repo_root=spec.repo_root,
            agent_dir=spec.agent_dir,
            port=port,
            otel_to_cloud=config.otel_to_cloud,
            error_cls=RuntimeNotRunningError,
        )
    )


_LANGUAGE_LAUNCHERS: dict[str, RuntimeLauncher] = {
    "python": _launch_python,
    "go": _launch_go,
    "java": _launch_java,
    "kotlin": _launch_kotlin,
    "typescript": _launch_typescript,
}


def default_runtime_launcher(
    spec: AgentRuntimeSpec,
    port: int,
    token: str,
    config: RuntimeConfig,
) -> RuntimeLaunchPlan:
    """Build the local runtime child command for `spec`."""
    lang = (spec.project_config.language or "python").lower()
    launcher = _LANGUAGE_LAUNCHERS.get(lang)
    if launcher is None:
        raise RuntimeNotRunningError(
            f"Local runtime is not supported for language '{lang}'."
        )
    return launcher(spec, port, token, config)


def resolve_local_agent_spec(
    context: HubContext, agent: str, repo: str | None = None
) -> AgentRuntimeSpec:
    """Resolve the on-disk repo root, agent dir, and config for a local agent."""
    found = scan_local_workspace(context.project_dir, context.user_config_dir).find(
        agent, repo
    )
    if found is None:
        raise AgentNotFoundError(f"No local agent named '{agent}'.")
    folder = str(found.repo_folder)
    if repo and folder != repo:
        # A repo the caller named is never swapped for another one of the name.
        raise AgentNotFoundError(f"No local agent '{agent}' in repo '{repo}'.")
    resolved_repo = found.root.resolve()
    cfg = found.config

    agent_dir = (resolved_repo / cfg.agent_directory).resolve()
    if not agent_dir.is_relative_to(resolved_repo) or not agent_dir.is_dir():
        raise AgentNotFoundError(
            f"Agent '{agent}' has no directory '{cfg.agent_directory}'."
        )

    return AgentRuntimeSpec(
        agent=agent,
        repo_root=resolved_repo,
        agent_dir=agent_dir,
        project_config=cfg,
        folder=folder or str(resolved_repo),
    )


class LocalRuntimeManager:
    """Starts, health-checks, reloads, reaps, and probes local agent runtimes."""

    def __init__(
        self,
        context: HubContext,
        *,
        config: RuntimeConfig | None = None,
        launcher: RuntimeLauncher = default_runtime_launcher,
    ) -> None:
        self.context = context
        self.config = config or RuntimeConfig()
        self._launcher = launcher
        self._lock = threading.Lock()
        self._agent_locks: dict[RuntimeKey, threading.Lock] = {}
        self._runtimes: dict[RuntimeKey, _ManagedRuntime] = {}
        self._local_languages: dict[RuntimeKey, str] = {}
        self._probe_refreshing: set[RuntimeKey] = set()
        self._stop_event = threading.Event()
        self._reaper_thread: threading.Thread | None = None
        self.a2a_sessions = A2ASessionStore()

    def configure(self, config: RuntimeConfig) -> None:
        with self._lock:
            self.config = config

    def _agent_lock(self, key: RuntimeKey) -> threading.Lock:
        with self._lock:
            lock = self._agent_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._agent_locks[key] = lock
            return lock

    def _ensure_reaper_started(self) -> None:
        with self._lock:
            if self._stop_event.is_set() or self._reaper_thread is not None:
                return
            thread = threading.Thread(
                target=self._reaper_loop,
                name="acc-local-runtime-reaper",
                daemon=True,
            )
            self._reaper_thread = thread
            thread.start()

    def _reaper_loop(self) -> None:
        while not self._stop_event.is_set():
            interval = max(0.25, min(self.config.idle_timeout_seconds / 2.0, 5.0))
            if self._stop_event.wait(interval):
                return
            with contextlib.suppress(Exception):
                self.reap_idle()

    def _resolve_spec(self, agent: str, repo: str | None = None) -> AgentRuntimeSpec:
        return resolve_local_agent_spec(self.context, agent, repo)

    def _wait_until_ready(
        self, proc: Popen[Any], port: int, token: str, log_path: Path, timeout: float
    ) -> tuple[str, ...]:
        deadline = time.monotonic() + timeout
        last_err = "runtime did not accept connections in time"
        while time.monotonic() < deadline:
            exit_code = proc.poll()
            if exit_code is not None:
                tail = _tail_log(log_path)
                detail = f" (log tail: {tail})" if tail else ""
                raise RuntimeNotRunningError(
                    f"Runtime exited during startup with code {exit_code}{detail}"
                )
            for probe_path in ("/openapi.json", "/list-apps"):
                try:
                    status, payload = _http_get_json(port, probe_path, token, timeout=1.0)
                    if status == 403:
                        last_err = "runtime rejected X-ACC-Runtime-Token"
                        break
                    if probe_path == "/openapi.json" and status == 200:
                        return protocols_from_openapi(
                            payload if isinstance(payload, dict) else None
                        )
                    if probe_path == "/list-apps" and status == 200:
                        return (MODE_ADK,)
                    if 200 <= status < 400 or (
                        probe_path == "/list-apps" and 200 <= status < 500
                    ):
                        return ()
                except OSError as exc:
                    last_err = str(exc)
                    break
            time.sleep(0.05)

        _terminate_process_tree(proc)
        tail = _tail_log(log_path)
        detail = f" (log tail: {tail})" if tail else ""
        raise RuntimeNotRunningError(
            f"Timed out waiting for runtime on {LOOPBACK_HOST}:{port}: {last_err}{detail}"
        )

    def _run_build_commands(
        self,
        spec: AgentRuntimeSpec,
        plan: RuntimeLaunchPlan,
        run_env: dict[str, str],
        log_path: Path,
    ) -> None:
        for build_cmd in plan.build_commands:
            if self._stop_event.is_set():
                raise RuntimeNotRunningError("Hub is shutting down.")
            try:
                with open(log_path, "a", encoding="utf-8") as log_file:
                    log_file.write(f"build: {shlex.join(build_cmd)}\n")
                    log_file.flush()
                    proc = popen_resolved_detached(
                        build_cmd,
                        cwd=str(plan.cwd),
                        env=run_env,
                        stdout=log_file,
                        stderr=log_file,
                    )
            except (
                FileNotFoundError,
                ToolNotFoundError,
                ToolNotExecutableError,
                OSError,
            ) as exc:
                raise RuntimeNotRunningError(
                    f"Could not build runtime for '{spec.agent}': {exc}"
                ) from exc

            deadline = time.monotonic() + plan.build_timeout_seconds
            while proc.poll() is None:
                if self._stop_event.is_set():
                    _terminate_process_tree(proc)
                    raise RuntimeNotRunningError("Hub is shutting down.")
                if time.monotonic() >= deadline:
                    _terminate_process_tree(proc)
                    tail = _tail_log(log_path)
                    detail = f" (log tail: {tail})" if tail else ""
                    raise RuntimeNotRunningError(
                        f"Timed out building runtime for '{spec.agent}'{detail}"
                    )
                time.sleep(0.1)

            rc = proc.returncode
            if rc != 0:
                tail = _tail_log(log_path)
                detail = f" (log tail: {tail})" if tail else ""
                raise RuntimeNotRunningError(
                    f"Build failed for '{spec.agent}' with code {rc}{detail}"
                )

    def _spawn_locked(self, spec: AgentRuntimeSpec) -> _ManagedRuntime:
        port = _pick_loopback_port()
        token = secrets.token_urlsafe(32)
        plan = self._launcher(spec, port, token, self.config)
        effective_token = token if plan.requires_token else ""

        log_dir = spec.repo_root / "artifacts" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"runtime-{spec.agent}.log"

        run_env = {**os.environ, **plan.env}
        run_env.pop(HUB_PROCESS_ENV, None)
        _apply_vertex_auth_defaults(run_env, spec, self.context)
        mtime_ns = _source_mtime_ns(spec.agent_dir, spec.repo_root)
        header = (
            f"\n--- [{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}] "
            f"starting {spec.agent} on {LOOPBACK_HOST}:{port} ---\n"
        )
        if plan.notice:
            header += f"{plan.notice}\n"
        with open(log_path, "a", encoding="utf-8") as log_file:
            log_file.write(header)
            log_file.flush()

        if plan.build_commands:
            self._run_build_commands(spec, plan, run_env, log_path)

        argv = plan.argv
        if plan.resolve_argv_after_build is not None:
            try:
                argv = plan.resolve_argv_after_build()
            except click.ClickException as exc:
                raise RuntimeNotRunningError(
                    f"Could not launch runtime for '{spec.agent}': {exc.message}"
                ) from exc

        try:
            with open(log_path, "a", encoding="utf-8") as log_file:
                proc = popen_resolved_detached(
                    argv,
                    cwd=str(plan.cwd),
                    env=run_env,
                    stdout=log_file,
                    stderr=log_file,
                )
        except (
            FileNotFoundError,
            ToolNotFoundError,
            ToolNotExecutableError,
            OSError,
        ) as exc:
            raise RuntimeNotRunningError(
                f"Could not launch runtime for '{spec.agent}': {exc}"
            ) from exc

        timeout = self.config.startup_timeout_seconds
        if timeout is None:
            timeout = plan.startup_timeout_seconds
        detected_protocols = self._wait_until_ready(
            proc, port, effective_token, log_path, timeout
        )
        now = time.monotonic()
        instance = _ManagedRuntime(
            spec=spec,
            port=port,
            token=effective_token,
            proc=proc,
            log_path=log_path,
            process_reload=plan.process_reload,
            source_mtime_ns=mtime_ns,
            started_at=now,
            last_used=now,
            protocols=detected_protocols,
        )
        with self._lock:
            self._runtimes[spec.key] = instance
        self._ensure_reaper_started()
        self._refresh_probe_background(spec.key, instance)
        return instance

    def _ensure_running(
        self, agent: str, repo: str | None = None, *, force_restart: bool = False
    ) -> _ManagedRuntime:
        """The runtime to use, already counted as leased (`lease` releases it)."""
        if self._stop_event.is_set():
            raise RuntimeNotRunningError("Hub is shutting down.")

        spec = self._resolve_spec(agent, repo)
        key = spec.key
        with self._agent_lock(key):
            with self._lock:
                current = self._runtimes.get(key)

            if current is not None:
                crashed = current.proc.poll() is not None
                current_mtime = _source_mtime_ns(spec.agent_dir, spec.repo_root)
                source_changed = current_mtime > current.source_mtime_ns
                if source_changed and not crashed:
                    current.source_mtime_ns = current_mtime
                    current.probe_cache = None
                needs_reload = (
                    self.config.reload_agents
                    and current.process_reload
                    and source_changed
                    and current.active_requests == 0
                )
                if not force_restart and not crashed and not needs_reload:
                    return self._take_lease(current)

                with self._lock:
                    self._runtimes.pop(key, None)
                _terminate_process_tree(current.proc)

            leased = self._take_lease(self._spawn_locked(spec))
        self._evict_overflow_idle(keep=key)
        return leased

    def _evict_overflow_idle(self, *, keep: RuntimeKey) -> list[RuntimeKey]:
        """Evict oldest idle runtimes when total warm runtimes exceed `max_warm_runtimes`."""
        cap = self.config.max_warm_runtimes
        if cap <= 0:
            return []
        with self._lock:
            overflow = len(self._runtimes) - cap
            if overflow <= 0:
                return []
            idle = [
                (inst.last_used, k)
                for k, inst in self._runtimes.items()
                if k != keep and inst.active_requests == 0
            ]
        idle.sort(key=lambda item: item[0])
        stopped: list[RuntimeKey] = []
        for _, cand_key in idle[:overflow]:
            with self._agent_lock(cand_key):
                instance = None
                with self._lock:
                    if len(self._runtimes) <= cap:
                        break
                    cur = self._runtimes.get(cand_key)
                    if cur is not None and cur.active_requests == 0:
                        instance = self._runtimes.pop(cand_key)
                if instance is not None:
                    _terminate_process_tree(instance.proc)
                    stopped.append(cand_key)
        return stopped

    def _take_lease(self, instance: _ManagedRuntime) -> _ManagedRuntime:
        # Called under the key lock, which the reaper also takes before it pops: a runtime
        # leased here cannot be reaped between being picked and being counted.
        with self._lock:
            instance.active_requests += 1
            instance.last_used = time.monotonic()
        return instance

    @contextlib.contextmanager
    def lease(
        self, agent: str, repo: str | None = None, *, force_restart: bool = False
    ) -> Iterator[RuntimeEndpoint]:
        """Ensure the runtime of `agent` in `repo` is up and hold it against idle stop during a call."""
        instance = self._ensure_running(agent, repo, force_restart=force_restart)
        try:
            yield RuntimeEndpoint(
                agent=agent,
                host=LOOPBACK_HOST,
                port=instance.port,
                token=instance.token,
                log_path=instance.log_path,
                protocols=instance.protocols,
                app_name=instance.spec.project_config.app_name,
            )
        finally:
            with self._lock:
                instance.active_requests = max(0, instance.active_requests - 1)
                instance.last_used = time.monotonic()

    def reap_idle(self, *, now: float | None = None) -> list[RuntimeKey]:
        """Stop runtimes with zero active requests idle past `idle_timeout_seconds`."""
        ts = time.monotonic() if now is None else now
        timeout = self.config.idle_timeout_seconds
        if timeout <= 0:
            return []
        candidates: list[RuntimeKey] = []
        exited: list[_ManagedRuntime] = []
        with self._lock:
            for key, instance in list(self._runtimes.items()):
                if instance.proc.poll() is not None:
                    exited.append(self._runtimes.pop(key))
                    continue
                if instance.active_requests == 0 and (ts - instance.last_used) >= timeout:
                    candidates.append(key)
        for instance in exited:
            _terminate_process_tree(instance.proc)

        stopped: list[RuntimeKey] = []
        for key in candidates:
            with self._agent_lock(key):
                instance = None
                with self._lock:
                    cur = self._runtimes.get(key)
                    if (
                        cur is not None
                        and cur.active_requests == 0
                        and (ts - cur.last_used) >= timeout
                    ):
                        instance = self._runtimes.pop(key)
                if instance is not None:
                    _terminate_process_tree(instance.proc)
                    stopped.append(key)
        return stopped

    def close(self) -> None:
        """Stop the idle reaper and terminate every child runtime process."""
        self._stop_event.set()
        with self._lock:
            instances = list(self._runtimes.values())
            self._runtimes.clear()
        for instance in instances:
            _terminate_process_tree(instance.proc)

    def _probe_running(
        self, instance: _ManagedRuntime, *, refresh: bool
    ) -> dict[str, Any]:
        agent = instance.spec.agent
        key = instance.spec.key
        repo = instance.spec.folder
        lang, local_supported = _spec_language_support(instance.spec)
        if instance.proc.poll() is not None:
            with self._lock:
                dropped = self._runtimes.get(key) is instance
                if dropped:
                    self._runtimes.pop(key, None)
            if dropped:
                _terminate_process_tree(instance.proc)
            return _unreachable_info(
                agent,
                repo=repo,
                language=lang,
                local_runtime_supported=local_supported,
            )

        now = time.monotonic()
        mtime = _source_mtime_ns(
            instance.spec.agent_dir, getattr(instance.spec, "repo_root", None)
        )
        cached = instance.probe_cache
        if not refresh and cached is not None:
            ttl = (
                self.config.probe_cache_seconds
                if cached.info.get("reachable")
                else min(
                    self.config.probe_cache_seconds, _UNREACHABLE_PROBE_CACHE_SECONDS
                )
            )
            stale = cached.source_mtime_ns != mtime or (now - cached.fetched_at) >= ttl
            if stale:
                self._refresh_probe_background(key, instance)
            return dict(cached.info)

        return self._fetch_probe(instance, now=now, mtime=mtime)

    def _refresh_probe_background(
        self, key: RuntimeKey, instance: _ManagedRuntime
    ) -> None:
        with self._lock:
            if key in self._probe_refreshing or self._stop_event.is_set():
                return
            self._probe_refreshing.add(key)

        def run() -> None:
            try:
                if instance.proc.poll() is not None:
                    return
                now = time.monotonic()
                mtime = _source_mtime_ns(
                    instance.spec.agent_dir, getattr(instance.spec, "repo_root", None)
                )
                self._fetch_probe(instance, now=now, mtime=mtime)
            except Exception:
                logger.debug(
                    "Background local runtime probe failed for %s",
                    instance.spec.agent,
                    exc_info=True,
                )
            finally:
                with self._lock:
                    self._probe_refreshing.discard(key)

        threading.Thread(target=run, daemon=True, name="local-info-probe").start()

    def _fetch_probe(
        self, instance: _ManagedRuntime, *, now: float, mtime: int
    ) -> dict[str, Any]:
        agent = instance.spec.agent
        repo = instance.spec.folder
        lang, local_supported = _spec_language_support(instance.spec)
        has_local_traces = (
            lang == "python" and os.environ.get("ACC_AGENT_EVENTS_DIR") != ""
        )
        prev_reachable = bool(
            instance.probe_cache and instance.probe_cache.info.get("reachable")
        )
        try:
            status, openapi = _http_get_json(
                instance.port, "/openapi.json", instance.token, timeout=3.0
            )
        except OSError:
            info = _unreachable_info(
                agent,
                repo=repo,
                language=lang,
                local_runtime_supported=local_supported,
            )
            instance.probe_cache = _ProbeCacheEntry(
                fetched_at=now,
                source_mtime_ns=mtime,
                info=dict(info),
            )
            return info

        if status != 200 or not isinstance(openapi, dict):
            # Non-FastAPI runtimes (e.g. ADK Go) can serve /list-apps without /openapi.json.
            reachable_no_openapi = False
            if 400 <= status < 500:
                with contextlib.suppress(OSError):
                    list_status, _ = _http_get_json(
                        instance.port, "/list-apps", instance.token, timeout=1.5
                    )
                    reachable_no_openapi = list_status == 200
            if reachable_no_openapi:
                instance.protocols = (MODE_ADK,)
            info = build_runtime_info_entry(
                agent,
                openapi=None,
                repo=repo,
                reachable_without_openapi=reachable_no_openapi,
                local_traces=has_local_traces,
                language=lang,
                local_runtime_supported=local_supported,
            )
        else:
            instance.protocols = protocols_from_openapi(openapi)
            version_payload: Any = None
            with contextlib.suppress(OSError):
                v_status, v_body = _http_get_json(
                    instance.port, "/version", instance.token, timeout=1.5
                )
                if v_status == 200:
                    version_payload = v_body

            info = build_runtime_info_entry(
                agent,
                openapi=openapi,
                version_payload=version_payload,
                allow_debug_trace=True,
                repo=repo,
                local_traces=has_local_traces,
                language=lang,
                local_runtime_supported=local_supported,
            )

        instance.probe_cache = _ProbeCacheEntry(
            fetched_at=now,
            source_mtime_ns=mtime,
            info=dict(info),
        )
        if (
            info.get("reachable")
            and not prev_reachable
            and self.context.activity is not None
        ):
            self.context.activity.emit_invalidated(("info",), agents=(agent,))
        return info

    def list_runtime_info(self, *, refresh: bool = False) -> list[dict[str, Any]]:
        """Report `hub-info/v1` `runtimes[]` entries for all local agents (`X4`)."""
        self.reap_idle()
        listing = (
            None
            if refresh
            else self.context.cache.peek_local_fleet_doc(self.context.project_dir)
        )
        if listing is None:
            listing = list_agents(self.context.project_dir, self.context.user_config_dir)
        local_rows = [
            (str(row["agent"]), str(row["repo"]))
            for row in listing.get("rows", ())
            if isinstance(row, dict)
            and row.get("target") == "local"
            and row.get("agent")
            and row.get("repo")
        ]

        with self._lock:
            instances = {key: self._runtimes.get(key) for key in local_rows}
            unstarted_missing = any(
                instances[key] is None and key not in self._local_languages
                for key in local_rows
            )
            lang_by_key = dict(self._local_languages)

        if local_rows and (refresh or unstarted_missing):
            workspace = scan_local_workspace(
                self.context.project_dir, self.context.user_config_dir
            )
            scanned = {
                (item.agent, str(item.repo_folder)): (
                    item.config.language or "python"
                ).lower()
                for item in workspace.repos
            }
            with self._lock:
                self._local_languages.update(scanned)
                lang_by_key = dict(self._local_languages)

        seen: set[RuntimeKey] = set()
        results: list[dict[str, Any]] = []
        for key in local_rows:
            seen.add(key)
            instance = instances[key]
            if instance is None:
                lang = lang_by_key.get(key)
                supported = (
                    lang in SUPPORTED_LOCAL_RUNTIME_LANGUAGES
                    if lang is not None
                    else True
                )
                results.append(
                    _unreachable_info(
                        key[0],
                        repo=key[1],
                        language=lang,
                        local_runtime_supported=supported,
                    )
                )
            else:
                results.append(self._probe_running(instance, refresh=refresh))

        with self._lock:
            extra_running = [
                inst for key, inst in sorted(self._runtimes.items()) if key not in seen
            ]
        for instance in extra_running:
            results.append(self._probe_running(instance, refresh=refresh))

        return results


def _spec_language_support(spec: Any) -> tuple[str, bool]:
    proj_cfg = getattr(spec, "project_config", None)
    lang = (getattr(proj_cfg, "language", None) or "python").lower()
    return lang, lang in SUPPORTED_LOCAL_RUNTIME_LANGUAGES
