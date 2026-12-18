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

"""Project configuration reader for agent projects."""

from __future__ import annotations

import logging
import os
import re
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

import click
from dotenv import dotenv_values

from google.agents.cli._defaults import DEFAULT_REGION
from google.agents.cli._environments import ENV_TIERS
from google.agents.cli._fs import stays_inside
from google.agents.cli._repo_read import (
    MAX_PYPROJECT_BYTES,
    load_repo_yaml,
    read_repo_bytes,
)

if TYPE_CHECKING:
    from packaging.version import Version

# Fallback for manifests written before the framework key existed. Those are all
# ADK; new projects get the value from their template.
DEFAULT_FRAMEWORK = "google-adk"

# Base template used when a project does not name one. `adk` is an alias for it.
DEFAULT_BASE_TEMPLATE = "adk_python"

# Languages whose local ADK HTTP runtime the hub can start and proxy today.
SUPPORTED_LOCAL_RUNTIME_LANGUAGES: frozenset[str] = frozenset(
    {"python", "go", "java", "kotlin", "typescript"}
)


def is_local_runtime_supported(language: str | None) -> bool:
    """Return whether the local hub can launch a local runtime for `language`."""
    return (language or "python").strip().lower() in SUPPORTED_LOCAL_RUNTIME_LANGUAGES


# Values of create_params.agent_runtime.identity_default.
AGENT_IDENTITY = "agent_identity"
SERVICE_ACCOUNT = "service_account"
AGENT_RUNTIME_IDENTITY_DEFAULTS = (AGENT_IDENTITY, SERVICE_ACCOUNT)


# Project configuration directory (2.0) and transparent 1.x root fallbacks.
PROJECT_CONFIG_DIR = ".agents-cli"
MANIFEST_RELPATH = f"{PROJECT_CONFIG_DIR}/manifest.yaml"
LEGACY_MANIFEST_FILENAME = "agents-cli-manifest.yaml"
EXTENSIONS_RELPATH = f"{PROJECT_CONFIG_DIR}/extensions.yaml"
LEGACY_EXTENSIONS_FILENAME = "agents-cli-extensions.yaml"
DEPLOYMENT_METADATA_RELPATH = f"{PROJECT_CONFIG_DIR}/deployment_metadata.json"
LEGACY_DEPLOYMENT_METADATA_FILENAME = "deployment_metadata.json"

ConfigLayout = Literal["dotdir", "legacy", "none"]
DEFAULT_OBSERVABILITY_BACKEND = "bqaa"


@dataclass(frozen=True)
class ObservabilityConfig:
    """Per-environment customer agent observability settings from the manifest."""

    enabled: bool
    backend: str = DEFAULT_OBSERVABILITY_BACKEND
    dataset: str | None = None


@dataclass(frozen=True)
class NestedCreateParam:
    """Where a create_param lives in the manifest, and what it may be set to."""

    section: str
    key: str
    allowed: tuple[str, ...]


# create_params the manifest keeps in a per-target section, keyed by the
# ProjectConfig field they populate.
NESTED_CREATE_PARAMS = {
    "agent_runtime_identity_default": NestedCreateParam(
        section="agent_runtime",
        key="identity_default",
        allowed=(AGENT_IDENTITY, SERVICE_ACCOUNT),
    ),
    "cloud_run_identity_default": NestedCreateParam(
        section="cloud_run",
        key="identity_default",
        allowed=(AGENT_IDENTITY, SERVICE_ACCOUNT),
    ),
}

# The create commands shown when a command runs outside a project, indented to
# sit under a "create a project first:" line.
CREATE_PROJECT_HINT = (
    "    agents-cli create my-agent -i    # choose options in prompts\n"
    "    agents-cli create my-agent -y    # accept the defaults (adk_python template, agent_runtime target)"
)

NO_MANIFEST_FOUND = f"No {MANIFEST_RELPATH} (or {LEGACY_MANIFEST_FILENAME}) found in the current directory or its parents."


def agent_package_name(agent_directory: str) -> str:
    """Return the package name (basename) of ``agent_directory``."""
    return PurePosixPath(agent_directory).name


def agents_root(agent_directory: str) -> str:
    """Return the parent of ``agent_directory``, ``.`` for a top-level one."""
    return PurePosixPath(agent_directory).parent.as_posix()


@dataclass
class ProjectConfig:
    """Configuration derived from `.agents-cli/manifest.yaml` (or legacy root manifest)."""

    project_name: str = ""
    deployment_target: str = "none"
    agent_directory: str = "app"
    is_a2a: bool = False
    region: str = DEFAULT_REGION
    region_explicit: bool = False
    base_template: str = DEFAULT_BASE_TEMPLATE
    base_template_sha: str = ""
    acli_version: str = ""
    # The manifest's language as written; None when it has no language key.
    # Read `language` unless you need to tell "unset" apart from "python".
    raw_language: str | None = None
    framework: str = DEFAULT_FRAMEWORK
    session_type: str = "none"
    cicd_runner: str = "skip"
    agent_gateway: bool = False
    agent_guidance_filename: str = "GEMINI.md"
    agent_runtime_identity_default: str = SERVICE_ACCOUNT
    cloud_run_identity_default: str = SERVICE_ACCOUNT
    # The ADK name of the root agent. Empty means "derive it from the project
    # name"; see resolve_root_agent_name.
    root_agent_name: str = ""
    # create_params.app_name as written; empty when the manifest predates it.
    # Read `app_name` instead.
    raw_app_name: str = ""
    # Optional catalog defaults (create_params.home_project, create_params.environments)
    # and team ACC link base URL (create_params.hub_url).
    home_project: str = ""
    hub_url: str = ""
    environments: dict[str, dict[str, Any]] = field(default_factory=dict)
    observability: dict[str, ObservabilityConfig] = field(default_factory=dict)
    eval_dataset_dirs: tuple[str, ...] = ()

    def observability_for_env(self, env_name: str | None) -> ObservabilityConfig | None:
        """Return manifest observability settings for ``env_name``, or None if unset."""
        if not env_name:
            return None
        return self.observability.get(env_name)

    @property
    def protocols(self) -> tuple[str, ...]:
        """What a deployment of this project serves: `adk`, plus `a2a` when A2A is built in.

        Another framework serves no ADK routes, so it lists only `a2a`, and only
        when its template built A2A in.
        """
        if self.framework != DEFAULT_FRAMEWORK:
            return ("a2a",) if self.is_a2a else ()
        return ("adk", "a2a") if self.is_a2a else ("adk",)

    @property
    def language(self) -> str:
        return self.raw_language or "python"

    @property
    def app_name(self) -> str:
        """The {app_name} the server serves the agent under (/apps/{app_name}/...)."""
        return self.raw_app_name or agent_package_name(self.agent_directory)

    @property
    def create_params(self) -> dict[str, Any]:
        return {
            "deployment_target": self.deployment_target,
            "is_a2a": self.is_a2a,
            "session_type": self.session_type,
            "cicd_runner": self.cicd_runner,
            "agent_gateway": self.agent_gateway,
            "agent_guidance_filename": self.agent_guidance_filename,
            "root_agent_name": self.root_agent_name,
            "agent_runtime_identity_default": self.agent_runtime_identity_default,
            "cloud_run_identity_default": self.cloud_run_identity_default,
        }

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any] | Any,
        filename: str = "agents-cli-manifest.yaml",
        *,
        allow_top_level_environments: bool = False,
    ) -> ProjectConfig:
        """Create a ProjectConfig from a raw manifest dictionary."""
        if not isinstance(data, Mapping):
            raise click.ClickException(f"malformed {filename}")

        cfg = cls()
        cfg.project_name = data.get("name", cfg.project_name)
        if cfg.project_name is None:
            cfg.project_name = ""
        if not isinstance(cfg.project_name, str):
            raise click.ClickException(f"malformed name in {filename}")
        cfg.agent_directory = data.get("agent_directory", cfg.agent_directory)
        if "region" in data:
            raw_region = data["region"]
            if isinstance(raw_region, str) and raw_region.strip():
                cfg.region = raw_region
                cfg.region_explicit = True
            elif raw_region is None or (
                isinstance(raw_region, str) and not raw_region.strip()
            ):
                cfg.region = ""
        cfg.base_template = data.get("base_template", cfg.base_template)
        raw_base_template_sha = data.get("base_template_sha")
        if raw_base_template_sha is not None and raw_base_template_sha != "":
            # Lazy: _git imports _runner (which pulls in rich); keep `import main` fast.
            from google.agents.cli._git import is_commit_sha

            if not isinstance(raw_base_template_sha, str) or not is_commit_sha(
                raw_base_template_sha
            ):
                raise click.ClickException(
                    f"invalid base_template_sha in {filename}: expected a "
                    "40-character lowercase hexadecimal commit SHA."
                )
            cfg.base_template_sha = raw_base_template_sha
        cfg.acli_version = (
            data.get("acli_version") or data.get("version") or cfg.acli_version
        )
        cfg.raw_language = data.get("language")
        # A non-string (a YAML date, a number) is treated as absent.
        framework = data.get("framework")
        if isinstance(framework, str):
            cfg.framework = framework

        create_params = data.get("create_params")
        if create_params is None:
            create_params = {}
        elif not isinstance(create_params, Mapping):
            raise click.ClickException(f"malformed create_params in {filename}")

        cfg.session_type = create_params.get("session_type", cfg.session_type)
        cfg.cicd_runner = create_params.get("cicd_runner", cfg.cicd_runner)
        cfg.agent_guidance_filename = create_params.get(
            "agent_guidance_filename", cfg.agent_guidance_filename
        )
        cfg.deployment_target = create_params.get(
            "deployment_target", cfg.deployment_target
        )
        cfg.is_a2a = create_params.get("is_a2a", cfg.is_a2a)
        cfg.agent_gateway = create_params.get("agent_gateway", cfg.agent_gateway)
        cfg.root_agent_name = create_params.get("root_agent_name") or ""
        cfg.raw_app_name = create_params.get("app_name") or ""
        cfg.home_project = _optional_string(create_params, "home_project", filename)
        cfg.hub_url = _hub_url(create_params, filename)
        create_envs, create_obs = _environments(
            create_params.get("environments"),
            filename,
            prefix="create_params.environments",
        )
        merged_envs = dict(create_envs)
        merged_obs = dict(create_obs)
        if allow_top_level_environments:
            top_envs, top_obs = _environments(
                data.get("environments"),
                filename,
                prefix="environments",
            )
            for name, env in top_envs.items():
                merged_envs[name] = {**merged_envs.get(name, {}), **env}
            merged_obs.update(top_obs)
        cfg.environments = merged_envs
        cfg.observability = merged_obs
        cfg.eval_dataset_dirs = _eval_dataset_dirs(data, filename)

        for flat_key, param in NESTED_CREATE_PARAMS.items():
            values = create_params.get(param.section)
            if values is None:
                continue
            if not isinstance(values, Mapping):
                raise click.ClickException(
                    f"malformed create_params.{param.section} in {filename}"
                )
            if param.key not in values:
                continue
            if values[param.key] not in param.allowed:
                raise click.ClickException(
                    f"invalid create_params.{param.section}.{param.key} in "
                    f"{filename}: {values[param.key]!r} is not one of "
                    f"{', '.join(param.allowed)}"
                )
            setattr(cfg, flat_key, values[param.key])

        return cfg


def validate_hub_url(value: str, *, source: str) -> str:
    """Validate an optional ACC hub base URL (`https://`, host, printable ASCII, no userinfo/spaces)."""
    if not value:
        return ""
    if not value.isascii() or not value.isprintable() or " " in value:
        raise click.ClickException(
            f"invalid {source}: {value!r} must be printable ASCII with no spaces"
        )
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        _ = parsed.port
    except ValueError as exc:
        raise click.ClickException(
            f"invalid {source}: {value!r} is not a valid https:// URL"
        ) from exc
    if (
        parsed.scheme != "https"
        or not parsed.netloc
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or "?" in value
        or "#" in value
    ):
        raise click.ClickException(
            f"invalid {source}: {value!r} must be an https:// URL with a host and no userinfo"
        )
    return value.rstrip("/")


def _hub_url(params: Mapping[str, Any], filename: str) -> str:
    value = params.get("hub_url")
    if value is None:
        return ""
    if not isinstance(value, str):
        raise click.ClickException(f"malformed create_params.hub_url in {filename}")
    return validate_hub_url(value, source=f"create_params.hub_url in {filename}")


def _eval_dataset_dirs(data: Mapping[str, Any], filename: str) -> tuple[str, ...]:
    raw_eval = data.get("eval")
    if raw_eval is None:
        return ()
    if not isinstance(raw_eval, Mapping):
        raise click.ClickException(f"malformed eval in {filename}")
    raw_dirs = raw_eval.get("dataset_dirs")
    if raw_dirs is None:
        return ()
    if isinstance(raw_dirs, (str, bytes)) or not isinstance(raw_dirs, Sequence):
        raise click.ClickException(
            f"malformed eval.dataset_dirs in {filename}: expected a list of relative directory paths"
        )
    result: list[str] = []
    seen: set[str] = set()
    for entry in raw_dirs:
        if not isinstance(entry, str) or not entry.strip():
            raise click.ClickException(
                f"invalid eval.dataset_dirs entry in {filename}: expected a non-empty relative path"
            )
        cleaned = entry.strip()
        if not stays_inside(cleaned):
            raise click.ClickException(
                f"invalid eval.dataset_dirs entry {entry!r} in {filename}: "
                "must be a relative path inside the repository"
            )
        normalized = PurePosixPath(cleaned).as_posix()
        if normalized not in seen:
            seen.add(normalized)
            result.append(normalized)
    return tuple(result)


def _optional_string(params: Mapping[str, Any], key: str, filename: str) -> str:
    value = params.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise click.ClickException(f"malformed create_params.{key} in {filename}")
    return value.strip()


def _parse_observability(
    value: Any, *, env_name: str, filename: str, prefix: str
) -> ObservabilityConfig | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise click.ClickException(
            f"malformed {prefix}.{env_name}.observability in {filename}: "
            "expected a mapping with `enabled` (true/false)"
        )
    enabled = value.get("enabled")
    if not isinstance(enabled, bool):
        raise click.ClickException(
            f"invalid {prefix}.{env_name}.observability.enabled in {filename}: "
            "expected a boolean (true or false)"
        )
    raw_backend = value.get("backend")
    if raw_backend is None:
        backend = DEFAULT_OBSERVABILITY_BACKEND
    elif isinstance(raw_backend, str) and raw_backend.strip():
        backend = raw_backend.strip()
    else:
        raise click.ClickException(
            f"invalid {prefix}.{env_name}.observability.backend in {filename}: "
            "expected a non-empty string"
        )
    raw_config = value.get("config")
    dataset: str | None = None
    if raw_config is not None:
        if not isinstance(raw_config, Mapping):
            raise click.ClickException(
                f"malformed {prefix}.{env_name}.observability.config in {filename}: "
                "expected a mapping"
            )
        raw_dataset = raw_config.get("dataset")
        if raw_dataset is not None:
            if not isinstance(raw_dataset, str) or not raw_dataset.strip():
                raise click.ClickException(
                    f"invalid {prefix}.{env_name}.observability.config.dataset in "
                    f"{filename}: expected a non-empty string"
                )
            dataset = raw_dataset.strip()
    return ObservabilityConfig(enabled=enabled, backend=backend, dataset=dataset)


def _environments(
    value: Any, filename: str, *, prefix: str = "create_params.environments"
) -> tuple[dict[str, dict[str, Any]], dict[str, ObservabilityConfig]]:
    if value is None:
        return {}, {}
    if not isinstance(value, Mapping) or not all(
        isinstance(name, str) and isinstance(env, Mapping) for name, env in value.items()
    ):
        raise click.ClickException(
            f"malformed {prefix} in {filename}: expected a "
            "mapping of environment name to its settings (project, region, observability)"
        )
    result: dict[str, dict[str, Any]] = {}
    observability: dict[str, ObservabilityConfig] = {}
    for name, env in value.items():
        if "tier" in env and env["tier"] is not None:
            tier = env["tier"]
            if not isinstance(tier, str) or tier not in ENV_TIERS:
                raise click.ClickException(
                    f"invalid {prefix}.{name}.tier in {filename}: "
                    f"{tier!r} is not one of {', '.join(ENV_TIERS)}"
                )
        obs = _parse_observability(
            env.get("observability"), env_name=name, filename=filename, prefix=prefix
        )
        if obs is not None:
            observability[name] = obs
        result[name] = dict(env)
    return result, observability


_WARNED_LEGACY_CONFIG = False


def _warn_legacy_config() -> None:
    """Warn about legacy configuration once."""
    global _WARNED_LEGACY_CONFIG
    if not _WARNED_LEGACY_CONFIG:
        logging.warning(
            "Legacy configuration detected in pyproject.toml. Run "
            "`agents-cli scaffold upgrade` to migrate to %s.",
            MANIFEST_RELPATH,
        )
        _WARNED_LEGACY_CONFIG = True


def resolve_manifest_path(project_dir: Path) -> Path | None:
    """Return the project's manifest path (`.agents-cli/manifest.yaml`, else legacy root)."""
    for relpath in (MANIFEST_RELPATH, LEGACY_MANIFEST_FILENAME):
        candidate = project_dir / relpath
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def has_manifest(project_dir: Path) -> bool:
    """True when `project_dir` has `.agents-cli/manifest.yaml` or legacy `agents-cli-manifest.yaml`."""
    return resolve_manifest_path(project_dir) is not None


def has_project_config(project_dir: Path) -> bool:
    """True when `project_dir` has a manifest or legacy `[tool.agents-cli]` pyproject section."""
    return has_manifest(project_dir) or _has_legacy_pyproject_agents_cli(project_dir)


def uses_legacy_config_layout(project_dir: Path) -> bool:
    """True when `project_dir` is an unmigrated 1.x repo using root config files."""
    try:
        if (project_dir / PROJECT_CONFIG_DIR).exists():
            return False
    except OSError:
        return False
    for legacy_name in (
        LEGACY_MANIFEST_FILENAME,
        LEGACY_EXTENSIONS_FILENAME,
        LEGACY_DEPLOYMENT_METADATA_FILENAME,
    ):
        candidate = project_dir / legacy_name
        try:
            if candidate.exists() or candidate.is_symlink():
                return True
        except OSError:
            continue
    return _has_legacy_pyproject_agents_cli(project_dir)


def _has_legacy_pyproject_agents_cli(project_dir: Path) -> bool:
    pyproject_path = project_dir / "pyproject.toml"
    try:
        if not pyproject_path.exists():
            return False
        data = tomllib.loads(
            read_repo_bytes(pyproject_path, MAX_PYPROJECT_BYTES).decode("utf-8")
        )
    except Exception:
        return False
    tool_data = data.get("tool")
    return isinstance(tool_data, Mapping) and "agents-cli" in tool_data


def manifest_write_path(project_dir: Path) -> Path:
    """Target path when writing a project's manifest (in-place for legacy 1.x repos)."""
    dotdir = project_dir / MANIFEST_RELPATH
    try:
        if dotdir.exists():
            return dotdir
    except OSError:
        pass
    if uses_legacy_config_layout(project_dir):
        return project_dir / LEGACY_MANIFEST_FILENAME
    return dotdir


def manifest_relpath_for_project(project_dir: Path) -> str:
    """Relative POSIX path of the project's manifest (`.agents-cli/manifest.yaml` by default)."""
    manifest = resolve_manifest_path(project_dir)
    if manifest is not None:
        try:
            return manifest.relative_to(project_dir).as_posix()
        except ValueError:
            return manifest.name
    return MANIFEST_RELPATH


def resolve_deployment_metadata_path(project_dir: Path | None = None) -> Path | None:
    """Return the existing deployment metadata path (`.agents-cli/` first, else root)."""
    root = project_dir if project_dir is not None else Path.cwd()
    for relpath in (DEPLOYMENT_METADATA_RELPATH, LEGACY_DEPLOYMENT_METADATA_FILENAME):
        candidate = root / relpath
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def deployment_metadata_write_path(project_dir: Path | None = None) -> Path:
    """Target path when writing deployment metadata (in-place for legacy 1.x repos)."""
    root = project_dir if project_dir is not None else Path.cwd()
    dotdir = root / DEPLOYMENT_METADATA_RELPATH
    legacy = root / LEGACY_DEPLOYMENT_METADATA_FILENAME
    try:
        if dotdir.exists():
            return dotdir
    except OSError:
        pass
    try:
        if legacy.exists():
            return legacy
    except OSError:
        pass
    if uses_legacy_config_layout(root):
        return legacy
    return dotdir


def project_config_layout(start_dir: Path | None = None) -> ConfigLayout:
    """Classify the active project config layout as ``dotdir``, ``legacy``, or ``none``.

    Never emits warnings or raises on filesystem errors, so telemetry can call it
    on every CLI invocation.
    """
    try:
        start = start_dir if start_dir is not None else Path.cwd()
        if not start.is_absolute():
            start = Path(os.path.abspath(start))
        for parent in (start, *start.parents):
            if (parent / MANIFEST_RELPATH).is_file():
                return "dotdir"
            if (parent / LEGACY_MANIFEST_FILENAME).is_file():
                return "legacy"
        if _find_legacy_project_root(start) is not None:
            return "legacy"
        for relpath in (EXTENSIONS_RELPATH, DEPLOYMENT_METADATA_RELPATH):
            if (start / relpath).is_file():
                return "dotdir"
        for legacy_name in (
            LEGACY_EXTENSIONS_FILENAME,
            LEGACY_DEPLOYMENT_METADATA_FILENAME,
        ):
            if (start / legacy_name).is_file():
                return "legacy"
    except OSError:
        return "none"
    return "none"


def _read_project_config_from_manifest(
    manifest_path: Path, *, root: Path | None = None
) -> ProjectConfig:
    """Read project configuration from a manifest file."""
    data = load_repo_yaml(manifest_path)
    if data is None:
        data = {}
    label = manifest_path.name
    if root is not None:
        try:
            label = manifest_path.relative_to(root).as_posix()
        except ValueError:
            pass
    return ProjectConfig.from_dict(
        data,
        filename=label,
        allow_top_level_environments=(manifest_path.name != LEGACY_MANIFEST_FILENAME),
    )


def _read_project_config_from_pyproject(pyproject_path: Path) -> ProjectConfig:
    """Read project configuration from a legacy pyproject.toml file."""
    pyproj_data = tomllib.loads(
        read_repo_bytes(pyproject_path, MAX_PYPROJECT_BYTES).decode("utf-8")
    )
    tool_section = pyproj_data.get("tool", {})
    if not isinstance(tool_section, Mapping) or "agents-cli" not in tool_section:
        return ProjectConfig()
    _warn_legacy_config()
    data = tool_section["agents-cli"]
    if data is None:
        data = {}
    elif isinstance(data, Mapping):
        data = dict(data)
        project_section = pyproj_data.get("project", {})
        if isinstance(project_section, Mapping):
            data["name"] = project_section.get("name", "")
    return ProjectConfig.from_dict(data, filename=pyproject_path.name)


def read_project_config(project_dir: str | None = None) -> ProjectConfig:
    """Read project metadata from `.agents-cli/manifest.yaml` or `agents-cli-manifest.yaml`.

    Falls back to sensible defaults if the file doesn't exist.

    Args:
        project_dir: Directory containing the project manifest.
            Defaults to current working directory.

    Returns:
        ProjectConfig with values from the manifest or defaults.
    """
    root = Path(project_dir) if project_dir else Path.cwd()
    manifest_path = resolve_manifest_path(root)
    pyproject_path = root / "pyproject.toml"

    if manifest_path is not None:
        return _read_project_config_from_manifest(manifest_path, root=root)
    elif pyproject_path.exists():
        return _read_project_config_from_pyproject(pyproject_path)
    else:
        # If neither exists, return a default project config
        return ProjectConfig()


def parse_version(v: str) -> Version:
    """Parse a release version for comparison.

    Raises ``ValueError`` for unparseable, ``0.0.0``, or dev versions (e.g.
    ``0.0.0-dev``), which callers treat as "version unknown — don't compare".
    """
    # Lazy: `_releases` pulls in `_git` and `_runner`, keeping CLI cold start fast.
    from google.agents.cli._releases import release_cap

    parsed = release_cap(v)
    if parsed is None:
        raise ValueError(f"Unparseable or dev version: {v!r}")
    return parsed


def scaffold_older_than(cfg: ProjectConfig, version: str) -> bool:
    """True when the version that scaffolded ``cfg`` is older than ``version``.

    Best-effort: returns False when the scaffold version is missing,
    unparseable, or a dev build (e.g. ``0.0.0-dev``), so callers fall back to
    generic guidance instead of guessing.
    """
    if not cfg.acli_version:
        return False
    try:
        return parse_version(cfg.acli_version) < parse_version(version)
    except ValueError:
        return False


def check_cli_version(cfg: ProjectConfig) -> None:
    """Warn if the running CLI version doesn't match the version that scaffolded the project.

    Compares ``acli_version`` from project config with the running
    ``__version__``.  Emits a warning with upgrade guidance when there is a
    mismatch; never blocks execution.
    """
    acli_version = cfg.acli_version
    if not acli_version:
        return

    from google.agents.cli import __version__

    try:
        project_ver = parse_version(acli_version)
        cli_ver = parse_version(__version__)
    except ValueError:
        return

    if cli_ver < project_ver:
        logging.warning(
            "Version mismatch: project was scaffolded with agents-cli %s, running "
            "%s. Upgrade the CLI: uv tool install google-agents-cli@%s",
            acli_version,
            __version__,
            acli_version,
        )
    elif cli_ver > project_ver:
        logging.warning(
            "Version mismatch: project was scaffolded with agents-cli %s, running "
            "%s. Upgrade the project: agents-cli scaffold upgrade",
            acli_version,
            __version__,
        )


def _find_legacy_project_root(start_dir: Path) -> Path | None:
    """Find a legacy project root containing a pyproject.toml with agents-cli config."""
    for parent in [start_dir, *start_dir.parents]:
        pyproject_path = parent / "pyproject.toml"
        if pyproject_path.exists():
            try:
                data = tomllib.loads(
                    read_repo_bytes(pyproject_path, MAX_PYPROJECT_BYTES).decode("utf-8")
                )
                tool_data = data.get("tool")
                if isinstance(tool_data, Mapping) and "agents-cli" in tool_data:
                    return parent
            except Exception:
                pass
    return None


def find_project_root(dir: Path | None = None) -> Path | None:
    """Find the project root by walking up looking for `.agents-cli/manifest.yaml` or `agents-cli-manifest.yaml`."""
    if dir is None:
        dir = Path.cwd()
    elif not dir.is_absolute():
        dir = Path(os.path.abspath(dir))
    for parent in [dir, *dir.parents]:
        if resolve_manifest_path(parent) is not None:
            return parent

    # Fallback to legacy project root discovery
    legacy_root = _find_legacy_project_root(dir)
    if legacy_root is not None:
        _warn_legacy_config()
        return legacy_root

    return None


def is_project_moved() -> bool:
    """Check if the project has been moved by comparing the current path with .venv/bin/activate."""
    root = find_project_root(Path.cwd())
    if not root:
        return False

    venv_dir = root / ".venv"
    # Support both Unix-style (bin) and Windows-style (Scripts) virtualenvs
    activate_script = venv_dir / "bin" / "activate"
    if not activate_script.exists():
        activate_script = venv_dir / "Scripts" / "activate"

    if not activate_script.exists():
        return False

    try:
        with open(activate_script, encoding="utf-8") as f:
            for line in f:
                if line.startswith("VIRTUAL_ENV="):
                    stored_path_str = line.split("=", 1)[1].strip().strip("'\"")
                    stored_path = Path(stored_path_str).resolve()
                    current_path = venv_dir.resolve()
                    return stored_path != current_path
    except Exception as e:
        logging.warning(f"Error checking if project moved: {e}")
    return False


# ---------------------------------------------------------------------------
# Prerequisite guards — reusable checks for CLI commands
# ---------------------------------------------------------------------------


def require_project_root(dir: Path | None = None) -> Path:
    """Return the project root above ``dir`` (default: cwd), or raise if none."""
    root = find_project_root(dir)
    if not root:
        raise click.ClickException(
            f"{NO_MANIFEST_FOUND}\n"
            "  Run this command from your project root, or create a project first:\n"
            f"{CREATE_PROJECT_HINT}"
        )
    return root


def chdir_project_root(dir: Path | None = None) -> None:
    """
    Locate the project root relative to the supplied directory and chdir to it.
    Raise if no root is found.
    """
    root = require_project_root(dir)
    # Only announce the root when we actually move (i.e. run from a subdir).
    if root.resolve() != Path.cwd().resolve():
        click.echo(f"Using project root directory: {root}", err=True)
    os.chdir(root)


def require_agent_directory(
    cfg: ProjectConfig,
    project_root: Path | None = None,
) -> None:
    """
    Raise if the configured agent_directory doesn't exist.
    Resolves against `project_root` when given, else cwd.
    """
    base = project_root if project_root is not None else Path.cwd()
    agent_path = base / cfg.agent_directory
    if not agent_path.is_dir():
        manifest_label = manifest_relpath_for_project(base)
        raise click.ClickException(
            f"Agent directory '{cfg.agent_directory}' not found.\n"
            "  Ensure you're in the project root and that the directory exists.\n"
            f"  The agent_directory is configured in {manifest_label}."
        )


def require_deployment_target(cfg: ProjectConfig) -> None:
    """Raise if no deployment target is configured."""
    if cfg.deployment_target in ("none", ""):
        manifest_label = manifest_relpath_for_project(Path.cwd())
        raise click.ClickException(
            "No deployment target configured.\n"
            f"  Set deployment_target in {manifest_label},\n"
            "  or add deployment support to your project:\n"
            "    agents-cli scaffold enhance"
        )


def find_project_config(project_dir: Path | None = None) -> ProjectConfig | None:
    """Read agents-cli config from project config files, resolving the project root.

    Args:
        project_dir: Optional path to start searching from. Defaults to cwd.

    Returns:
        ProjectConfig object if found, None otherwise.
    """
    project_root_dir = find_project_root(project_dir)
    if project_root_dir is None:
        return None

    return read_project_config(str(project_root_dir))


def root_agent_name(project_name: str) -> str:
    """The ADK agent name the scaffolded template gives a project's root agent.

    Single definition on purpose. The scaffold bakes this into
    ``Agent(name=...)``, and it then travels out in telemetry as the OpenTelemetry
    ``gen_ai.agent.name`` attribute -- which is what an observability backend
    filters an agent's traces on. Deriving it from the project name in one
    place is what lets agents-cli know the value without parsing the
    generated ``agent.py``.

    Coerced to a valid Python identifier, since ADK agent names must be:
    ``my-agent`` becomes ``my_agent``. Falls back to ``root_agent`` (the
    historical literal) when the project name has nothing usable in it.
    """
    candidate = re.sub(r"\W+", "_", project_name).strip("_").lower()
    if not candidate:
        return "root_agent"
    # A leading digit is legal in a project name but not in an identifier.
    return f"agent_{candidate}" if candidate[0].isdigit() else candidate


def resolve_root_agent_name(cfg: ProjectConfig) -> str:
    """The project's root agent name: recorded in the manifest, else derived.

    The recorded value wins so that renaming the agent in code stays
    expressible. Derivation alone can only produce names that follow from the
    project name, so a project called ``it-support-agent`` whose agent is
    ``billing_bot`` has no way to say so -- and nothing reports the mismatch,
    because a telemetry query filtered on the wrong name simply returns no rows.
    """
    return cfg.root_agent_name or root_agent_name(cfg.project_name)


def find_nearest_dotenv(start_dir: Path) -> Path | None:
    """The nearest ``.env`` at or above ``start_dir``, or None.

    Finds the same file an agent server loads: ADK's ``load_dotenv_for_agent``
    and python-dotenv's ``load_dotenv()`` both walk up from the agent folder
    and stop at the first ``.env``.
    """
    start = start_dir.resolve()
    for folder in (start, *start.parents):
        candidate = folder / ".env"
        if candidate.is_file():
            return candidate
    return None


def read_dotenv(dotenv_path: Path) -> dict[str, str]:
    """The values in ``dotenv_path`` if it exists; keys without a value are dropped."""
    if not dotenv_path.is_file():
        return {}
    return {
        key: value
        for key, value in dotenv_values(dotenv_path, encoding="utf-8").items()
        if value is not None
    }


def read_nearest_dotenv(start_dir: Path) -> dict[str, str]:
    """The values in the nearest ``.env`` at or above ``start_dir``; keys without one are dropped."""
    dotenv_path = find_nearest_dotenv(start_dir)
    if dotenv_path is None:
        return {}
    return read_dotenv(dotenv_path)
