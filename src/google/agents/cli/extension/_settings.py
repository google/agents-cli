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

"""Typed, scoped per-extension settings (`extension-settings/v1`).

Extensions declare client preferences by adding `hub.<ext>.settings` next to
`hub.<ext>`. This module reads those declarations safely, merges them with
CLI-owned YAML storage across precedence layers:

    default < user < project < fleet (when scoped) < agent

Storage locations:
- User and fleet scopes: ``<user_config_dir>/extension_settings/<ext>.yaml``
- Agent scope: user settings file (keyed under ``agents.<agent>``) when the
  extension is installed in user scope (so ACC display matches what user-scope
  hooks read), or ``<project_root>/.agents/extension_settings.yaml`` for
  repo-scope extensions (falling back to the user file outside a project)
- Project scope: ``<project_root>/.agents/extension_settings.yaml``

Security:
- `secret_ref` accepts Secret Manager resource names (`projects/.../secrets/...`),
  `${VAR}` env placeholders, or safe non-secret identifiers only. Values that
  look like literal secrets, API keys, or tokens are rejected on write and
  never emitted on read or into `AGENTS_CLI_EXTENSION_SETTINGS`.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast

import yaml

from google.agents.cli._project import find_project_root
from google.agents.cli._repo_read import RepoFileRefused, load_repo_yaml
from google.agents.cli._runner import USER_EXTENSIONS_ONLY_ENV
from google.agents.cli.extension._hook_dispatch import (
    EXTENSION_SETTINGS_ENV,
    HookRunner,
    dispatch_extension_hook,
    find_hook_owner,
    hook_runner,
)
from google.agents.cli.extension._paths import user_config_root
from google.agents.cli.extension._resolver import ResolverError, validate_extension_name
from google.agents.cli.extension._shared_sets import extension_set
from google.agents.cli.extension._spec import EXTENSION_FILE

EXTENSION_SETTINGS_SCHEMA = "extension-settings/v1"
USER_SETTINGS_DIR = "extension_settings"
PROJECT_SETTINGS_RELPATH = Path(".agents") / "extension_settings.yaml"

SETTING_TYPES = ("enum", "bool", "number", "string", "agents", "secret_ref")
SETTING_SCOPES = ("user", "project", "agent", "fleet")
MAX_QUICK_SETTINGS = 3
DEFAULT_SPEC_CACHE_TTL_SECONDS = 30.0
MAX_HOOK_NOTES = 10

_SETTING_ID_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
_EXT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_AGENT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_DESC_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")

_MAX_LABEL_LEN = 80
_MAX_OPTION_LABEL_LEN = 120
_MAX_DESC_LEN = 500
_MAX_UNIT_LEN = 32
_MAX_STRING_LEN = 2048
_MAX_AGENTS = 200

# Accepted `secret_ref` formats:
# 1. Secret Manager resource name: projects/<project>/secrets/<secret>[/versions/<ver>]
_SECRET_MANAGER_RE = re.compile(
    r"^projects/[A-Za-z0-9][A-Za-z0-9._-]{0,63}"
    r"/secrets/[A-Za-z0-9][A-Za-z0-9_-]{0,254}"
    r"(?:/versions/(?:latest|[0-9]+))?$"
)
# 2. Environment placeholder: ${VAR_NAME} (no inline defaults that might smuggle secrets)
_ENV_PLACEHOLDER_RE = re.compile(r"^\$\{[A-Za-z_][A-Za-z0-9_]*\}$")
# 3. Safe identifier: uppercase env name (SLACK_BOT_TOKEN) or lowercase slug (gw-secret)
_UPPER_IDENT_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
_LOWER_IDENT_RE = re.compile(r"^[a-z][a-z0-9_-]{1,63}$")
# Patterns that resemble literal tokens, API keys, or random secret blobs:
_HEX_BLOB_RE = re.compile(r"^[0-9a-fA-F]{16,}$")
_LOWER_OPAQUE_TOKEN_RE = re.compile(r"^[a-z0-9]{24,}$")
_LITERAL_SECRET_PREFIXES = (
    "sk-",
    "sk_",
    "pk_",
    "rk_",
    "xoxb-",
    "xoxp-",
    "xoxa-",
    "xoxr-",
    "xoxs-",
    "xapp-",
    "ghp_",
    "gho_",
    "ghu_",
    "ghs_",
    "ghr_",
    "github_pat_",
    "glpat-",
    "ya29.",
    "AIza",
    "AKIA",
    "ASIA",
    "eyJ",
    "npm_",
    "pypi-",
    "hf_",
    "r8_",
    "Bearer ",
    "Basic ",
    "-----BEGIN",
)

SettingValue = str | int | float | bool | list[str] | None


class SettingError(Exception):
    """Raised when settings cannot be validated or persisted."""


class SettingValidationError(SettingError):
    """Raised when user-supplied setting key, scope, or value is invalid."""


@dataclass(frozen=True)
class SettingOption:
    value: str
    label: str

    def wire(self) -> dict[str, str]:
        return {"value": self.value, "label": self.label}


@dataclass(frozen=True)
class SettingSpec:
    id: str
    label: str
    type: str
    scope: str
    description: str | None = None
    options: tuple[SettingOption, ...] = ()
    unit: str | None = None
    default: SettingValue = None
    has_default: bool = False
    quick: bool = False

    def wire(self, value: SettingValue, effective_from: str) -> dict[str, Any]:
        body: dict[str, Any] = {
            "id": self.id,
            "label": self.label,
        }
        if self.description is not None:
            body["description"] = self.description
        body["type"] = self.type
        if self.options:
            body["options"] = [opt.wire() for opt in self.options]
        if self.unit is not None:
            body["unit"] = self.unit
        if self.has_default:
            body["default"] = self.default
        body["scope"] = self.scope
        if self.quick:
            body["quick"] = True
        body["value"] = value
        body["effective_from"] = effective_from
        return body


@dataclass(frozen=True)
class ResolvedSetting:
    spec: SettingSpec
    value: SettingValue
    effective_from: str

    def wire(self) -> dict[str, Any]:
        return self.spec.wire(self.value, self.effective_from)


@dataclass(frozen=True)
class ExtensionSettingsResult:
    extension: str
    settings: tuple[ResolvedSetting, ...]
    notes: tuple[str, ...] = ()

    def document(self) -> dict[str, Any]:
        return {
            "schema": EXTENSION_SETTINGS_SCHEMA,
            "extension": self.extension,
            "settings": [item.wire() for item in self.settings],
            "notes": list(self.notes),
        }

    def env_values(self) -> dict[str, Any]:
        return {
            item.spec.id: item.value for item in self.settings if item.value is not None
        }

    def find(self, key: str) -> ResolvedSetting | None:
        return next((item for item in self.settings if item.spec.id == key), None)


@dataclass(frozen=True)
class _StoredLayers:
    user: Mapping[str, Any]
    project: Mapping[str, Any]
    fleet_default: Mapping[str, Any]
    fleet_named: Mapping[str, Any]
    user_agent: Mapping[str, Any]
    project_agent: Mapping[str, Any]


_CacheKey = tuple[str, str, int, str, str]


class SettingsSpecCache:
    """Thread-safe TTL cache for parsed `hub.<ext>.settings` declarations."""

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        ttl_seconds: float = DEFAULT_SPEC_CACHE_TTL_SECONDS,
    ) -> None:
        self._clock = clock
        self._ttl = ttl_seconds
        self._lock = threading.Lock()
        self._entries: dict[
            _CacheKey, tuple[float, tuple[SettingSpec, ...], tuple[str, ...]]
        ] = {}

    def get(
        self, key: _CacheKey
    ) -> tuple[tuple[SettingSpec, ...], tuple[str, ...]] | None:
        now = self._clock()
        with self._lock:
            hit = self._entries.get(key)
            if hit is None:
                return None
            if hit[0] <= now:
                del self._entries[key]
                return None
            return hit[1], hit[2]

    def put(
        self,
        key: _CacheKey,
        specs: tuple[SettingSpec, ...],
        notes: tuple[str, ...],
    ) -> None:
        if self._ttl <= 0:
            return
        until = self._clock() + self._ttl
        with self._lock:
            self._entries[key] = (until, specs, notes)

    def invalidate(self, extension: str | None = None) -> None:
        with self._lock:
            if extension is None:
                self._entries.clear()
                return
            for key in [k for k in self._entries if k[0] == extension]:
                del self._entries[key]


def validate_extension_id(extension: str) -> str:
    """Validate `extension` as a safe config identifier and filename component."""
    if not isinstance(extension, str) or not _EXT_NAME_RE.fullmatch(extension):
        raise SettingValidationError(
            "extension must be 1 to 128 letters, digits, '_', '.' or '-', "
            "starting with a letter or digit."
        )
    try:
        return validate_extension_name(extension)
    except ResolverError as e:
        raise SettingValidationError(str(e)) from e


def validate_setting_key(key: str) -> str:
    """Validate `key` against the setting id rule."""
    if not isinstance(key, str) or not _SETTING_ID_RE.fullmatch(key):
        raise SettingValidationError(
            "key must be 1 to 64 lowercase letters, digits, '_', '.' or '-', "
            "starting with a lowercase letter."
        )
    return key


def validate_agent_name(agent: str) -> str:
    """Validate an agent name used for agent-scoped settings."""
    if not isinstance(agent, str) or not _AGENT_NAME_RE.fullmatch(agent):
        raise SettingValidationError(
            "agent must be 1 to 128 letters, digits, '_', '.' or '-', "
            "starting with a letter or digit."
        )
    return agent


def validate_fleet_name(fleet: str) -> str:
    """Validate a fleet identifier used for fleet-scoped settings."""
    if (
        not isinstance(fleet, str)
        or not fleet
        or len(fleet) > 1024
        or fleet.startswith("-")
        or _CONTROL_CHARS.search(fleet)
    ):
        raise SettingValidationError(
            "fleet must be a non-empty string without leading '-' or control characters."
        )
    return fleet


def looks_like_literal_secret(value: str) -> bool:
    """True when `value` matches known literal token/key prefixes or raw secret shapes."""
    if any(value.startswith(prefix) for prefix in _LITERAL_SECRET_PREFIXES):
        return True
    if _HEX_BLOB_RE.fullmatch(value):
        return True
    if _LOWER_OPAQUE_TOKEN_RE.fullmatch(value) and any(c.isdigit() for c in value):
        return True
    return False


def validate_secret_ref(value: Any, *, key: str = "secret_ref") -> str:
    """Require a Secret Manager resource name, `${VAR}` placeholder, or safe identifier.

    Accepted formats:
    - Secret Manager resource: ``projects/<project>/secrets/<name>[/versions/<ver>]``
    - Env placeholder: ``${VAR_NAME}``
    - Safe identifier: uppercase env name (``SLACK_BOT_TOKEN``) or lowercase
      slug (``webhook-secret``), rejecting known literal key/token prefixes and
      raw hex/token blobs.
    """
    if not isinstance(value, str) or not value:
        raise SettingValidationError(
            f"Setting {key!r} (type secret_ref) requires a non-empty Secret Manager "
            "resource name ('projects/.../secrets/...'), '${VAR}' placeholder, or "
            "safe identifier."
        )
    if _CONTROL_CHARS.search(value) or any(ch.isspace() for ch in value):
        raise SettingValidationError(
            f"Setting {key!r} (type secret_ref) must not contain whitespace or "
            "control characters."
        )
    if _SECRET_MANAGER_RE.fullmatch(value) or _ENV_PLACEHOLDER_RE.fullmatch(value):
        return value
    if not looks_like_literal_secret(value) and (
        _UPPER_IDENT_RE.fullmatch(value) or _LOWER_IDENT_RE.fullmatch(value)
    ):
        return value
    raise SettingValidationError(
        f"Setting {key!r} rejects values that look like literal secrets or tokens. "
        "Pass a Secret Manager resource name ('projects/<project>/secrets/<name>'), "
        "an env placeholder ('${VAR}'), or a safe identifier."
    )


def user_settings_path(extension: str, user_config_dir: Path | None = None) -> Path:
    """Return `<user_config_dir>/extension_settings/<ext>.yaml`, confined to its folder."""
    safe_ext = validate_extension_id(extension)
    base = (user_config_dir or user_config_root()) / USER_SETTINGS_DIR
    target = base / f"{safe_ext}.yaml"
    if target.resolve().parent != base.resolve():
        raise SettingValidationError(f"Unsafe extension name {extension!r}.")
    return target


def project_settings_path(project_root: Path) -> Path:
    """Return `<project_root>/.agents/extension_settings.yaml`."""
    return project_root / PROJECT_SETTINGS_RELPATH


def list_extension_settings(
    extension: str,
    *,
    agent: str | None = None,
    fleet: str | None = None,
    project_dir: Path | None = None,
    user_config_dir: Path | None = None,
    user_only: bool = False,
    run_hook: HookRunner | None = None,
    spec_cache: SettingsSpecCache | None = None,
) -> ExtensionSettingsResult:
    """Resolve `extension-settings/v1` declarations and scoped values for `extension`."""
    safe_ext = validate_extension_id(extension)
    if agent is not None:
        validate_agent_name(agent)
    if fleet is not None:
        validate_fleet_name(fleet)

    effective_user_only = user_only or os.environ.get(USER_EXTENSIONS_ONLY_ENV) == "1"
    cwd = project_dir or Path.cwd()
    user_dir = user_config_dir or user_config_root()
    project_root = None if effective_user_only else find_project_root(cwd)
    notes: list[str] = []

    specs, hook_declared, hook_failed = _discover_setting_specs(
        safe_ext,
        agent=agent,
        fleet=fleet,
        project_root=project_root,
        user_config_dir=user_dir,
        user_only=effective_user_only,
        run_hook=run_hook,
        spec_cache=spec_cache,
        notes=notes,
    )
    layers = _load_stored_layers(
        safe_ext,
        agent=agent,
        fleet=fleet,
        project_root=project_root,
        user_config_dir=user_dir,
        notes=notes,
    )
    if (
        project_root is not None
        and layers.project_agent
        and _is_user_scope_extension(safe_ext, user_config_dir=user_dir)
    ):
        legacy_keys = ", ".join(sorted(str(k) for k in layers.project_agent))
        notes.append(
            f"Ignored legacy repo-layer agent setting(s) ({legacy_keys}) for "
            f"user-scope extension {safe_ext} in {project_settings_path(project_root)}; "
            "save again to store them in user scope."
        )
        layers = replace(layers, project_agent={})

    if specs:
        resolved = tuple(
            _resolve_declared_setting(safe_ext, spec, layers, notes) for spec in specs
        )
    elif not hook_declared and not hook_failed:
        resolved = _resolve_undeclared_settings(safe_ext, layers, notes)
    else:
        resolved = ()

    return ExtensionSettingsResult(
        extension=safe_ext,
        settings=resolved,
        notes=tuple(notes),
    )


def get_extension_setting(
    extension: str,
    key: str,
    *,
    agent: str | None = None,
    fleet: str | None = None,
    project_dir: Path | None = None,
    user_config_dir: Path | None = None,
    run_hook: HookRunner | None = None,
    spec_cache: SettingsSpecCache | None = None,
) -> tuple[ResolvedSetting | None, tuple[str, ...]]:
    """Resolve one setting `key` for `extension`, returning `(setting, notes)`."""
    safe_key = validate_setting_key(key)
    result = list_extension_settings(
        extension,
        agent=agent,
        fleet=fleet,
        project_dir=project_dir,
        user_config_dir=user_config_dir,
        run_hook=run_hook,
        spec_cache=spec_cache,
    )
    return result.find(safe_key), result.notes


def set_extension_setting(
    extension: str,
    key: str,
    *,
    scope: str = "user",
    value: Any = None,
    unset: bool = False,
    from_cli_text: bool = False,
    agent: str | None = None,
    fleet: str | None = None,
    project_dir: Path | None = None,
    user_config_dir: Path | None = None,
    run_hook: HookRunner | None = None,
) -> ExtensionSettingsResult:
    """Validate and persist a setting override (or unset it), returning updated settings."""
    safe_ext = validate_extension_id(extension)
    safe_key = validate_setting_key(key)
    if scope not in SETTING_SCOPES:
        raise SettingValidationError(f"scope must be one of {', '.join(SETTING_SCOPES)}.")
    if scope == "agent":
        if not agent:
            raise SettingValidationError("agent scope requires --agent NAME.")
        validate_agent_name(agent)
    elif agent is not None:
        raise SettingValidationError("--agent is only valid with agent scope.")
    if fleet is not None:
        if scope != "fleet":
            raise SettingValidationError("--fleet is only valid with fleet scope.")
        validate_fleet_name(fleet)

    cwd = project_dir or Path.cwd()
    user_dir = user_config_dir or user_config_root()
    project_root = find_project_root(cwd)
    if scope == "project" and project_root is None:
        raise SettingError(
            "No .agents-cli/manifest.yaml (or agents-cli-manifest.yaml) found. "
            "Run inside a project for --project scope, or omit --project to save "
            "at user scope."
        )

    notes: list[str] = []
    specs, hook_declared, hook_failed = _discover_setting_specs(
        safe_ext,
        agent=agent,
        fleet=fleet,
        project_root=project_root,
        user_config_dir=user_dir,
        user_only=False,
        run_hook=run_hook,
        spec_cache=None,
        notes=notes,
    )
    if hook_declared and hook_failed:
        detail = notes[-1] if notes else "hook failed."
        raise SettingError(
            f"Cannot validate setting {safe_key!r} for extension {safe_ext!r}: {detail}"
        )

    matched_spec = next((s for s in specs if s.id == safe_key), None)
    if hook_declared and matched_spec is None:
        known = ", ".join(s.id for s in specs) or "none"
        raise SettingValidationError(
            f"Unknown setting {safe_key!r} for extension {safe_ext!r}. "
            f"Declared settings: {known}."
        )

    stored_value: SettingValue = None
    if not unset:
        if matched_spec is not None:
            stored_value = _validate_or_coerce_for_spec(
                matched_spec, value, from_cli_text=from_cli_text
            )
        else:
            stored_value = _validate_untyped_value(
                safe_key, value, from_cli_text=from_cli_text
            )

    is_user_ext = _is_user_scope_extension(safe_ext, user_config_dir=user_dir)
    _write_setting(
        safe_ext,
        safe_key,
        scope=scope,
        value=stored_value,
        unset=unset,
        agent=agent,
        fleet=fleet,
        project_root=project_root,
        user_config_dir=user_dir,
        user_scope_extension=is_user_ext,
    )

    return list_extension_settings(
        safe_ext,
        agent=agent,
        fleet=fleet,
        project_dir=cwd,
        user_config_dir=user_dir,
        run_hook=run_hook,
    )


def resolve_hook_settings_env(
    args: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    project_dir: Path | None = None,
    user_config_dir: Path | None = None,
    run_hook: HookRunner | None = None,
    spec_cache: SettingsSpecCache | None = None,
) -> dict[str, str]:
    """Build `{AGENTS_CLI_EXTENSION_SETTINGS: json}` for a `hub <ext> ...` hook call.

    Returns `{}` when invoking `hub <ext> settings` itself so the settings
    declaration hook never triggers recursive settings resolution.
    """
    if len(args) < 2 or args[0] != "hub":
        return {}
    if len(args) >= 3 and args[2] == "settings":
        return {}
    extension = args[1]
    try:
        validate_extension_id(extension)
    except SettingValidationError:
        return {}
    agent = _extract_flag(args, "--agent")
    fleet = _extract_flag(args, "--fleet")
    if agent is not None:
        try:
            validate_agent_name(agent)
        except SettingValidationError:
            agent = None
    if fleet is not None:
        try:
            validate_fleet_name(fleet)
        except SettingValidationError:
            fleet = None

    env_map = os.environ if env is None else env
    user_only = env_map.get(USER_EXTENSIONS_ONLY_ENV) == "1"

    # Fast path: when no settings hook is declared and no settings files exist,
    # skip YAML loading and never spawn any subprocess.
    cwd = project_dir or Path.cwd()
    user_dir = user_config_dir or user_config_root()
    project_root = None if user_only else find_project_root(cwd)
    if run_hook is None:
        ext_set = extension_set(project_root, user_dir)
        spec, _ = find_hook_owner(ext_set, extension, ("settings",))
        has_files = user_settings_path(extension, user_dir).exists() or (
            project_root is not None and project_settings_path(project_root).exists()
        )
        if spec is None and not has_files:
            return {}

    effective_runner = run_hook
    if effective_runner is None and env is not None:
        effective_runner = hook_runner(
            user_scope=user_only,
            id_token=False,
            inject_settings=False,
            user_config_dir=user_dir,
            cwd=project_root,
            base_env=env,
            direct_only=True,
        )

    result = list_extension_settings(
        extension,
        agent=agent,
        fleet=fleet,
        project_dir=project_dir,
        user_config_dir=user_config_dir,
        user_only=user_only,
        run_hook=effective_runner,
        spec_cache=spec_cache,
    )
    return {EXTENSION_SETTINGS_ENV: json.dumps(result.env_values())}


def _extract_flag(args: Sequence[str], flag: str) -> str | None:
    prefix = f"{flag}="
    for idx, arg in enumerate(args):
        if arg == flag and idx + 1 < len(args):
            return args[idx + 1]
        if arg.startswith(prefix):
            return arg.removeprefix(prefix)
    return None


def _discover_setting_specs(
    extension: str,
    *,
    agent: str | None,
    fleet: str | None,
    project_root: Path | None,
    user_config_dir: Path,
    user_only: bool = False,
    run_hook: HookRunner | None,
    spec_cache: SettingsSpecCache | None,
    notes: list[str],
) -> tuple[tuple[SettingSpec, ...], bool, bool]:
    """Return `(specs, hook_declared, hook_failed)` for `extension`."""
    effective_user_only = user_only or os.environ.get(USER_EXTENSIONS_ONLY_ENV) == "1"
    ext_set = extension_set(
        None if effective_user_only else project_root, user_config_dir
    )
    spec, command = find_hook_owner(ext_set, extension, ("settings",))
    if spec is None:
        return (), False, False
    if command is None or command.extension_name != extension:
        notes.append(
            f"Skipped settings declarations of extension {extension}: "
            f"hub.{extension} is not owned by extension {extension}."
        )
        return (), True, True
    if command.blocked_requires is not None:
        notes.append(
            f"Skipped settings declarations of extension {extension}: "
            f"requires agents-cli {command.blocked_requires}."
        )
        return (), True, True

    cache_key = (
        extension,
        str(spec.root),
        _spec_stamp(spec.root, command.contribution.run),
        agent or "",
        fleet or "",
    )
    if spec_cache is not None:
        cached = spec_cache.get(cache_key)
        if cached is not None:
            notes.extend(cached[1])
            return cached[0], True, False

    hook_args = ["hub", extension, "settings"]
    if agent is not None:
        hook_args.extend(["--agent", agent])
    if fleet is not None:
        hook_args.extend(["--fleet", fleet])
    hook_args.append("--json")

    if run_hook is not None:
        printed = run_hook(hook_args)
    else:
        printed = dispatch_extension_hook(
            hook_args,
            user_scope=effective_user_only,
            id_token=False,
            inject_settings=False,
            user_config_dir=user_config_dir,
            cwd=project_root,
            direct_only=True,
        )
    if isinstance(printed, str):
        notes.append(f"Skipped settings declarations of extension {extension}: {printed}")
        return (), True, True

    parsed_notes: list[str] = []
    specs, parse_failed = _parse_hook_declarations(extension, printed, parsed_notes)
    notes.extend(parsed_notes)
    if parse_failed:
        return (), True, True
    if spec_cache is not None:
        spec_cache.put(cache_key, specs, tuple(parsed_notes))
    return specs, True, False


def _spec_stamp(extension_root: Path, run_vector: Sequence[str]) -> int:
    stamp = 0
    for candidate in (
        extension_root / EXTENSION_FILE,
        *_run_paths(extension_root, run_vector),
    ):
        try:
            stamp ^= candidate.stat().st_mtime_ns
        except OSError:
            pass
    return stamp


def _run_paths(extension_root: Path, run_vector: Sequence[str]) -> Iterator[Path]:
    for token in run_vector:
        if "/" in token or os.sep in token:
            p = Path(token)
            yield p if p.is_absolute() else extension_root / p


def _parse_hook_declarations(
    extension: str, printed: Any, notes: list[str]
) -> tuple[tuple[SettingSpec, ...], bool]:
    """Parse `hub.<ext>.settings --json` output into validated `SettingSpec` items."""
    raw_items: list[Any]
    if isinstance(printed, list):
        raw_items = printed
    elif isinstance(printed, Mapping):
        if not printed:
            return (), False
        raw_settings = printed.get("settings")
        if not isinstance(raw_settings, list):
            notes.append(
                f"Skipped settings declarations of extension {extension}: "
                "expected 'settings' to be a list."
            )
            return (), True
        raw_items = raw_settings
        raw_notes = printed.get("notes")
        if isinstance(raw_notes, list):
            for note in raw_notes[:MAX_HOOK_NOTES]:
                if isinstance(note, str) and note.strip():
                    notes.append(f"{extension}: {note.strip()}")
    else:
        notes.append(
            f"Skipped settings declarations of extension {extension}: "
            "expected a list of settings or an object with 'settings'."
        )
        return (), True

    specs: list[SettingSpec] = []
    seen_ids: set[str] = set()
    quick_count = 0
    for index, raw in enumerate(raw_items):
        spec, problem = _parse_one_spec(raw, seen_ids)
        if spec is None:
            notes.append(f"Skipped setting {index} of extension {extension}: {problem}")
            continue
        if spec.quick:
            if spec.type not in ("enum", "bool"):
                notes.append(
                    f"Setting {spec.id!r} of extension {extension} cannot be quick: "
                    "only enum and bool settings can be quick."
                )
                spec = SettingSpec(
                    id=spec.id,
                    label=spec.label,
                    type=spec.type,
                    scope=spec.scope,
                    description=spec.description,
                    options=spec.options,
                    unit=spec.unit,
                    default=spec.default,
                    has_default=spec.has_default,
                    quick=False,
                )
            elif quick_count >= MAX_QUICK_SETTINGS:
                notes.append(
                    f"Setting {spec.id!r} of extension {extension} is not quick: "
                    f"at most {MAX_QUICK_SETTINGS} quick settings are allowed."
                )
                spec = SettingSpec(
                    id=spec.id,
                    label=spec.label,
                    type=spec.type,
                    scope=spec.scope,
                    description=spec.description,
                    options=spec.options,
                    unit=spec.unit,
                    default=spec.default,
                    has_default=spec.has_default,
                    quick=False,
                )
            else:
                quick_count += 1
        seen_ids.add(spec.id)
        specs.append(spec)
    return tuple(specs), False


def _parse_one_spec(raw: Any, seen_ids: set[str]) -> tuple[SettingSpec | None, str]:
    if not isinstance(raw, Mapping):
        return None, "expected an object."
    setting_id = raw.get("id")
    if not isinstance(setting_id, str) or not _SETTING_ID_RE.fullmatch(setting_id):
        return None, "id must match ^[a-z][a-z0-9_.-]{0,63}$."
    if setting_id in seen_ids:
        return None, f"duplicate setting id {setting_id!r}."

    label = raw.get("label")
    if (
        not isinstance(label, str)
        or not label.strip()
        or len(label) > _MAX_LABEL_LEN
        or _CONTROL_CHARS.search(label)
    ):
        return None, f"label must be 1 to {_MAX_LABEL_LEN} printable characters."

    setting_type = raw.get("type")
    if not isinstance(setting_type, str) or setting_type not in SETTING_TYPES:
        return None, f"type must be one of {', '.join(SETTING_TYPES)}."

    scope = raw.get("scope")
    if not isinstance(scope, str) or scope not in SETTING_SCOPES:
        return None, f"scope must be one of {', '.join(SETTING_SCOPES)}."

    description: str | None = None
    if "description" in raw and raw["description"] is not None:
        desc = raw["description"]
        if (
            not isinstance(desc, str)
            or len(desc) > _MAX_DESC_LEN
            or _DESC_CONTROL_CHARS.search(desc)
        ):
            return None, f"description must be at most {_MAX_DESC_LEN} characters."
        description = desc

    options: tuple[SettingOption, ...] = ()
    if "options" in raw and raw["options"] is not None:
        parsed_opts, opt_problem = _parse_options(raw["options"], setting_type)
        if opt_problem:
            return None, opt_problem
        options = parsed_opts

    unit: str | None = None
    if "unit" in raw and raw["unit"] is not None:
        raw_unit = raw["unit"]
        if (
            not isinstance(raw_unit, str)
            or not raw_unit
            or len(raw_unit) > _MAX_UNIT_LEN
            or _CONTROL_CHARS.search(raw_unit)
        ):
            return None, f"unit must be 1 to {_MAX_UNIT_LEN} printable characters."
        unit = raw_unit

    quick = False
    if "quick" in raw and raw["quick"] is not None:
        if not isinstance(raw["quick"], bool):
            return None, "quick must be a boolean."
        quick = raw["quick"]

    has_default = "default" in raw
    default_val: SettingValue = None
    if has_default and raw["default"] is not None:
        probe = SettingSpec(
            id=setting_id,
            label=label,
            type=setting_type,
            scope=scope,
            options=options,
        )
        try:
            default_val = _validate_or_coerce_for_spec(
                probe, raw["default"], from_cli_text=False
            )
        except SettingValidationError as e:
            return None, f"invalid default: {e}"

    return (
        SettingSpec(
            id=setting_id,
            label=label,
            type=setting_type,
            scope=scope,
            description=description,
            options=options,
            unit=unit,
            default=default_val,
            has_default=has_default,
            quick=quick,
        ),
        "",
    )


def _parse_options(
    raw_options: Any, setting_type: str
) -> tuple[tuple[SettingOption, ...], str]:
    if setting_type != "enum":
        return (), "options is only valid when type is 'enum'."
    if not isinstance(raw_options, list):
        return (), "options must be a list."
    parsed: list[SettingOption] = []
    seen_values: set[str] = set()
    for item in raw_options:
        if not isinstance(item, Mapping):
            return (), "each option must be an object with 'value' and 'label'."
        val = item.get("value")
        lbl = item.get("label")
        if not isinstance(val, str) or _CONTROL_CHARS.search(val):
            return (), "each option value must be a printable string."
        if (
            not isinstance(lbl, str)
            or not lbl.strip()
            or len(lbl) > _MAX_OPTION_LABEL_LEN
            or _CONTROL_CHARS.search(lbl)
        ):
            return (
                (),
                f"each option label must be 1 to {_MAX_OPTION_LABEL_LEN} characters.",
            )
        if val in seen_values:
            return (), f"duplicate option value {val!r}."
        seen_values.add(val)
        parsed.append(SettingOption(value=val, label=lbl))
    return tuple(parsed), ""


def _validate_or_coerce_for_spec(
    spec: SettingSpec, raw_value: Any, *, from_cli_text: bool
) -> SettingValue:
    setting_type = spec.type
    key = spec.id
    if setting_type == "bool":
        return _parse_bool(raw_value, key=key, from_cli_text=from_cli_text)
    if setting_type == "number":
        return _parse_number(raw_value, key=key, from_cli_text=from_cli_text)
    if setting_type == "agents":
        return _parse_agents(raw_value, key=key, from_cli_text=from_cli_text)
    if setting_type == "secret_ref":
        return validate_secret_ref(raw_value, key=key)
    if setting_type == "enum":
        if not isinstance(raw_value, str):
            raise SettingValidationError(f"Setting {key!r} expects a string choice.")
        if _CONTROL_CHARS.search(raw_value):
            raise SettingValidationError(
                f"Setting {key!r} must not contain control characters."
            )
        if spec.options:
            allowed = [opt.value for opt in spec.options]
            if raw_value not in allowed:
                raise SettingValidationError(
                    f"Setting {key!r} must be one of: {', '.join(allowed)}."
                )
        return raw_value
    if setting_type == "string":
        if not isinstance(raw_value, str):
            raise SettingValidationError(f"Setting {key!r} expects a string.")
        if len(raw_value) > _MAX_STRING_LEN or _CONTROL_CHARS.search(raw_value):
            raise SettingValidationError(
                f"Setting {key!r} must be at most {_MAX_STRING_LEN} characters "
                "without control characters."
            )
        return raw_value
    raise SettingValidationError(f"Unsupported setting type {setting_type!r}.")


def _validate_untyped_value(
    key: str, raw_value: Any, *, from_cli_text: bool
) -> SettingValue:
    """Validate a value when no `hub.<ext>.settings` declaration exists."""
    if isinstance(raw_value, str):
        if len(raw_value) > _MAX_STRING_LEN or _CONTROL_CHARS.search(raw_value):
            raise SettingValidationError(
                f"Setting {key!r} must be at most {_MAX_STRING_LEN} characters "
                "without control characters."
            )
        if looks_like_literal_secret(raw_value):
            raise SettingValidationError(
                f"Setting {key!r} rejects values that look like literal secrets or "
                "tokens. Use a Secret Manager reference ('projects/.../secrets/...') "
                "or '${VAR}' placeholder instead."
            )
        return raw_value
    if from_cli_text:
        raise SettingValidationError(f"Setting {key!r} expects a string.")
    if isinstance(raw_value, bool):
        return raw_value
    if isinstance(raw_value, (int, float)):
        if not math.isfinite(raw_value):
            raise SettingValidationError(f"Setting {key!r} must be a finite number.")
        return raw_value
    if isinstance(raw_value, list):
        return _parse_agents(raw_value, key=key, from_cli_text=False)
    raise SettingValidationError(
        f"Setting {key!r} value must be a string, number, boolean, or string list."
    )


def _parse_bool(raw_value: Any, *, key: str, from_cli_text: bool) -> bool:
    if isinstance(raw_value, bool):
        return raw_value
    if from_cli_text and isinstance(raw_value, str):
        lowered = raw_value.strip().lower()
        if lowered in ("true", "1", "yes", "on"):
            return True
        if lowered in ("false", "0", "no", "off"):
            return False
    raise SettingValidationError(f"Setting {key!r} expects a boolean (true or false).")


def _parse_number(raw_value: Any, *, key: str, from_cli_text: bool) -> int | float:
    if isinstance(raw_value, bool):
        raise SettingValidationError(f"Setting {key!r} expects a number, not boolean.")
    if isinstance(raw_value, (int, float)):
        if not math.isfinite(raw_value):
            raise SettingValidationError(f"Setting {key!r} must be a finite number.")
        return raw_value
    if from_cli_text and isinstance(raw_value, str):
        text = raw_value.strip()
        if not text:
            raise SettingValidationError(f"Setting {key!r} expects a number.")
        try:
            if re.fullmatch(r"[+-]?[0-9]+", text):
                return int(text)
            num = float(text)
        except ValueError as e:
            raise SettingValidationError(f"Setting {key!r} expects a number.") from e
        if not math.isfinite(num):
            raise SettingValidationError(f"Setting {key!r} must be a finite number.")
        return num
    raise SettingValidationError(f"Setting {key!r} expects a number.")


def _parse_agents(raw_value: Any, *, key: str, from_cli_text: bool) -> list[str]:
    items: list[Any]
    if isinstance(raw_value, list):
        items = raw_value
    elif from_cli_text and isinstance(raw_value, str):
        text = raw_value.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                loaded = json.loads(text)
            except ValueError as e:
                raise SettingValidationError(
                    f"Setting {key!r} has invalid JSON list: {e}."
                ) from e
            if not isinstance(loaded, list):
                raise SettingValidationError(
                    f"Setting {key!r} expects a list of agent names."
                )
            items = loaded
        else:
            parts = [part.strip() for part in text.split(",")]
            if any(not part for part in parts):
                raise SettingValidationError(
                    f"Setting {key!r} expects comma-separated non-empty agent names."
                )
            items = parts
    else:
        raise SettingValidationError(f"Setting {key!r} expects a list of agent names.")

    if len(items) > _MAX_AGENTS:
        raise SettingValidationError(
            f"Setting {key!r} accepts at most {_MAX_AGENTS} agents."
        )
    deduped: list[str] = []
    seen: set[str] = set()
    for item in items:
        if (
            not isinstance(item, str)
            or not item
            or _CONTROL_CHARS.search(item)
            or item != item.strip()
        ):
            raise SettingValidationError(
                f"Setting {key!r} entries must be non-empty strings without "
                "leading/trailing spaces or control characters."
            )
        if item not in seen:
            seen.add(item)
            deduped.append(item)
    return deduped


def _load_stored_layers(
    extension: str,
    *,
    agent: str | None,
    fleet: str | None,
    project_root: Path | None,
    user_config_dir: Path,
    notes: list[str],
) -> _StoredLayers:
    user_path = user_settings_path(extension, user_config_dir)
    user_doc = _read_yaml_mapping(user_path, notes)

    project_doc: dict[str, Any] = {}
    if project_root is not None:
        project_doc = _read_yaml_mapping(project_settings_path(project_root), notes)

    user_settings = _sub_mapping(user_doc, "settings", user_path, notes)
    fleet_default = _sub_mapping(user_doc, "fleet", user_path, notes)

    fleet_named: Mapping[str, Any] = {}
    if fleet is not None:
        fleets_map = _sub_mapping(user_doc, "fleets", user_path, notes)
        fleet_named = _sub_mapping(fleets_map, fleet, user_path, notes)

    user_agent: Mapping[str, Any] = {}
    if agent is not None:
        user_agents = _sub_mapping(user_doc, "agents", user_path, notes)
        user_agent = _sub_mapping(user_agents, agent, user_path, notes)

    project_settings: Mapping[str, Any] = {}
    project_agent: Mapping[str, Any] = {}
    if project_root is not None:
        proj_path = project_settings_path(project_root)
        exts_map = _sub_mapping(project_doc, "extensions", proj_path, notes)
        ext_section = _sub_mapping(exts_map, extension, proj_path, notes)
        project_settings = _sub_mapping(ext_section, "settings", proj_path, notes)
        if agent is not None:
            proj_agents = _sub_mapping(ext_section, "agents", proj_path, notes)
            project_agent = _sub_mapping(proj_agents, agent, proj_path, notes)

    return _StoredLayers(
        user=user_settings,
        project=project_settings,
        fleet_default=fleet_default,
        fleet_named=fleet_named,
        user_agent=user_agent,
        project_agent=project_agent,
    )


def _read_yaml_mapping(path: Path, notes: list[str]) -> dict[str, Any]:
    try:
        raw = load_repo_yaml(path)
    except (FileNotFoundError, NotADirectoryError) as e:
        if path.is_symlink():
            notes.append(f"Ignored {path}: broken symlink ({e}).")
        return {}
    except (
        OSError,
        RepoFileRefused,
        RecursionError,
        UnicodeDecodeError,
        yaml.YAMLError,
    ) as e:
        notes.append(f"Ignored {path}: {e}")
        return {}
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        notes.append(f"Ignored {path}: expected a YAML mapping.")
        return {}
    return cast(dict[str, Any], raw)


def _sub_mapping(
    parent: Mapping[str, Any], key: str, path: Path, notes: list[str]
) -> Mapping[str, Any]:
    value = parent.get(key)
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        notes.append(f"Ignored {key!r} in {path}: expected a mapping.")
        return {}
    return value


def _precedence_layers(
    layers: _StoredLayers,
) -> tuple[tuple[str, Mapping[str, Any]], ...]:
    """Precedence chain from lowest to highest: user < project < fleet < agent."""
    return (
        ("user", layers.user),
        ("project", layers.project),
        ("fleet", layers.fleet_default),
        ("fleet", layers.fleet_named),
        ("agent", layers.user_agent),
        ("agent", layers.project_agent),
    )


def _resolve_declared_setting(
    extension: str,
    spec: SettingSpec,
    layers: _StoredLayers,
    notes: list[str],
) -> ResolvedSetting:
    value: SettingValue = spec.default if spec.has_default else None
    effective_from = "default"
    for source, mapping in _precedence_layers(layers):
        if spec.id not in mapping or mapping[spec.id] is None:
            continue
        raw_val = mapping[spec.id]
        try:
            value = _validate_or_coerce_for_spec(spec, raw_val, from_cli_text=False)
            effective_from = source
        except SettingValidationError:
            # Never repeat secret_ref or invalid stored values in notes.
            notes.append(
                f"Ignored invalid {source} value for setting {spec.id!r} "
                f"of extension {extension}."
            )
    return ResolvedSetting(spec=spec, value=value, effective_from=effective_from)


def _resolve_undeclared_settings(
    extension: str,
    layers: _StoredLayers,
    notes: list[str],
) -> tuple[ResolvedSetting, ...]:
    ordered = _precedence_layers(layers)
    keys: set[str] = set()
    for _, mapping in ordered:
        for k, v in mapping.items():
            if isinstance(k, str) and v is not None:
                keys.add(k)

    resolved: list[ResolvedSetting] = []
    for key in sorted(keys):
        try:
            validate_setting_key(key)
        except SettingValidationError:
            notes.append(f"Ignored invalid setting key {key!r} of extension {extension}.")
            continue
        effective_val: SettingValue = None
        effective_from: str | None = None
        for source, mapping in ordered:
            if key not in mapping or mapping[key] is None:
                continue
            try:
                effective_val = _validate_untyped_value(
                    key, mapping[key], from_cli_text=False
                )
                effective_from = source
            except SettingValidationError:
                notes.append(
                    f"Ignored invalid {source} value for setting {key!r} "
                    f"of extension {extension}."
                )
        if effective_from is None:
            continue
        spec = SettingSpec(
            id=key,
            label=key,
            type=_infer_setting_type(effective_val),
            scope=effective_from,
        )
        resolved.append(
            ResolvedSetting(spec=spec, value=effective_val, effective_from=effective_from)
        )
    return tuple(resolved)


def _infer_setting_type(value: SettingValue) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, list):
        return "agents"
    return "string"


def _is_user_scope_extension(extension: str, *, user_config_dir: Path) -> bool:
    """True when `extension` is installed in user scope (so its hooks run user-scope)."""
    user_ext = extension_set(None, user_config_dir)
    return any(s.name == extension and s.scope == "user" for s in user_ext.extensions)


def _write_setting(
    extension: str,
    key: str,
    *,
    scope: str,
    value: SettingValue,
    unset: bool,
    agent: str | None,
    fleet: str | None,
    project_root: Path | None,
    user_config_dir: Path,
    user_scope_extension: bool = False,
) -> None:
    use_project_file = scope == "project" or (
        scope == "agent" and project_root is not None and not user_scope_extension
    )
    if use_project_file:
        assert project_root is not None
        path = project_settings_path(project_root)
        with _locked(path):
            data = _load_for_update(path)
            _mutate_project_doc(
                data,
                extension,
                key,
                scope=scope,
                value=value,
                unset=unset,
                agent=agent,
                path=path,
            )
            _atomic_write_yaml(path, data, private=False)
        return

    path = user_settings_path(extension, user_config_dir)
    with _locked(path):
        data = _load_for_update(path)
        _mutate_user_doc(
            data,
            key,
            scope=scope,
            value=value,
            unset=unset,
            agent=agent,
            fleet=fleet,
            path=path,
        )
        _atomic_write_yaml(path, data, private=True)

    # Migrate on next write: remove any stale repo-layer agent entry for a user-scope extension.
    if scope == "agent" and user_scope_extension and project_root is not None and agent:
        _clear_legacy_project_agent_key(project_root, extension, agent, key)


def _clear_legacy_project_agent_key(
    project_root: Path, extension: str, agent: str, key: str
) -> None:
    proj_path = project_settings_path(project_root)
    if not proj_path.exists():
        return
    try:
        with _locked(proj_path):
            data = _load_for_update(proj_path)
            exts = data.get("extensions")
            if not isinstance(exts, dict):
                return
            ext_sec = exts.get(extension)
            if not isinstance(ext_sec, dict):
                return
            agents = ext_sec.get("agents")
            if not isinstance(agents, dict):
                return
            agent_sec = agents.get(agent)
            if not isinstance(agent_sec, dict) or key not in agent_sec:
                return
            _mutate_project_doc(
                data,
                extension,
                key,
                scope="agent",
                value=None,
                unset=True,
                agent=agent,
                path=proj_path,
            )
            _atomic_write_yaml(proj_path, data, private=False)
    except SettingError:
        return


def _load_for_update(path: Path) -> dict[str, Any]:
    try:
        raw = load_repo_yaml(path)
    except (FileNotFoundError, NotADirectoryError) as e:
        if path.is_symlink():
            raise SettingError(
                f"Cannot update {path}: it is a link to a missing file ({e})."
            ) from e
        return {}
    except (
        OSError,
        RepoFileRefused,
        RecursionError,
        UnicodeDecodeError,
        yaml.YAMLError,
    ) as e:
        raise SettingError(f"Cannot update {path}: {e}. Fix or remove the file.") from e
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise SettingError(
            f"Cannot update {path}: expected a mapping, not {type(raw).__name__}."
        )
    return cast(dict[str, Any], raw)


def _ensure_section(parent: dict[str, Any], name: str, path: Path) -> dict[str, Any]:
    section = parent.get(name)
    if section is None:
        section = {}
        parent[name] = section
    if not isinstance(section, dict):
        raise SettingError(f"Cannot update {path}: {name!r} must be a mapping.")
    return section


def _mutate_user_doc(
    data: dict[str, Any],
    key: str,
    *,
    scope: str,
    value: SettingValue,
    unset: bool,
    agent: str | None,
    fleet: str | None,
    path: Path,
) -> None:
    if scope == "user":
        target = _ensure_section(data, "settings", path)
        _apply_key_mutation(target, key, value, unset=unset)
        if not target:
            data.pop("settings", None)
        return
    if scope == "fleet":
        if fleet is None:
            target = _ensure_section(data, "fleet", path)
            _apply_key_mutation(target, key, value, unset=unset)
            if not target:
                data.pop("fleet", None)
        else:
            fleets = _ensure_section(data, "fleets", path)
            target = _ensure_section(fleets, fleet, path)
            _apply_key_mutation(target, key, value, unset=unset)
            if not target:
                fleets.pop(fleet, None)
            if not fleets:
                data.pop("fleets", None)
        return
    if scope == "agent":
        assert agent is not None
        agents = _ensure_section(data, "agents", path)
        target = _ensure_section(agents, agent, path)
        _apply_key_mutation(target, key, value, unset=unset)
        if not target:
            agents.pop(agent, None)
        if not agents:
            data.pop("agents", None)


def _mutate_project_doc(
    data: dict[str, Any],
    extension: str,
    key: str,
    *,
    scope: str,
    value: SettingValue,
    unset: bool,
    agent: str | None,
    path: Path,
) -> None:
    extensions = _ensure_section(data, "extensions", path)
    ext_section = _ensure_section(extensions, extension, path)
    if scope == "project":
        target = _ensure_section(ext_section, "settings", path)
        _apply_key_mutation(target, key, value, unset=unset)
        if not target:
            ext_section.pop("settings", None)
    elif scope == "agent":
        assert agent is not None
        agents = _ensure_section(ext_section, "agents", path)
        target = _ensure_section(agents, agent, path)
        _apply_key_mutation(target, key, value, unset=unset)
        if not target:
            agents.pop(agent, None)
        if not agents:
            ext_section.pop("agents", None)
    if not ext_section:
        extensions.pop(extension, None)
    if not extensions:
        data.pop("extensions", None)


def _apply_key_mutation(
    target: dict[str, Any], key: str, value: SettingValue, *, unset: bool
) -> None:
    if unset:
        target.pop(key, None)
    else:
        target[key] = value


def _atomic_write_yaml(path: Path, data: dict[str, Any], *, private: bool) -> None:
    dir_mode = 0o700 if private else 0o755
    path.parent.mkdir(mode=dir_mode, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        if private:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                yaml.safe_dump(data, f, sort_keys=False)
        else:
            with open(tmp, "w", encoding="utf-8") as f:
                yaml.safe_dump(data, f, sort_keys=False)
        os.replace(tmp, path)
    except OSError as e:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise SettingError(f"Could not write {path}: {e}") from e


@contextlib.contextmanager
def _locked(path: Path) -> Iterator[None]:
    """Hold an exclusive lock beside `path` so concurrent config writes stay intact."""
    try:
        import fcntl
    except ImportError:  # Windows: no fcntl lock.
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(path.name + ".lock").open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield
