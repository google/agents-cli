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

"""Parse and validate agents-cli-extension.yaml (schema: agents-cli-extension/v1alpha1)."""

from __future__ import annotations

import difflib
import logging
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from types import MappingProxyType, UnionType
from typing import Annotated, Any, Literal, Union, get_args, get_origin

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from google.agents.cli._text import (
    CONTROL_CHARS,
    MATERIAL_SYMBOL_PATTERN,
    MAX_MATERIAL_SYMBOL,
    is_material_symbol,
)
from google.agents.cli.extension._compat import validate_range
from google.agents.cli.scaffold.utils.fs import (
    is_ignored_name,
    is_secret_file,
    is_windows_device_name,
)
from google.agents.cli.skills._bundle import SKILL_PREFIX

# The manifest format version, tracked separately from the agents-cli version.
# A second format would widen `ExtensionManifest.schema_version` to a Union.
# Alpha while the extension system is experimental: the format may still change
# in a breaking way, and `v1` is reserved for the point it stops doing so.
V1ALPHA1 = "agents-cli-extension/v1alpha1"
EXTENSION_FILE = "agents-cli-extension.yaml"
# A selected folder that holds no extension falls back to this subfolder.
TEMPLATE_DIR = "template"
# The Agent Skills name rule, since the key becomes the folder that SKILL.md's
# `name` must match. It also keeps names clear of hidden and staging folders.
_SKILL_NAME_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_SKILL_NAME_MAX_LENGTH = 64


class ExtensionSpecError(Exception):
    """Raised on structural errors in an extension spec."""


# --- Wire models -------------------------------------------------------------
# These mirror agents-cli-extension.yaml and generate the published JSON Schema.
# `extra="forbid"` so a typo like `reqires:` is an error rather than a section
# that silently does nothing.


def _reject_bool(value: Any) -> Any:
    """YAML 1.1 reads `yes`/`on` as True, which is not a number in JSON Schema."""
    if isinstance(value, bool):
        raise ValueError('expected a version range, e.g. ">=1.3,<2"')
    return value


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def _empty_key_means_absent(cls, data: Any) -> Any:
        """`commands:` with nothing under it is how authors comment a section out.

        Only for keys this model knows: dropping unknown ones would hide the
        typo that `extra="forbid"` exists to catch.
        """
        if not isinstance(data, dict):
            return data
        known = {f.alias or n for n, f in cls.model_fields.items()}
        return {k: v for k, v in data.items() if v is not None or k not in known}


class CommandEntry(_Strict):
    run: list[str] = Field(min_length=1)
    description: str = ""


class Commands(_Strict):
    override: dict[str, CommandEntry] = Field(default_factory=dict)
    add: dict[str, CommandEntry] = Field(default_factory=dict)


class SkillEntry(_Strict):
    path: str = Field(min_length=1)

    @field_validator("path")
    @classmethod
    def _inside_extension(cls, value: str) -> str:
        """Resolved against the vendored copy, which holds nothing outside the extension."""
        if "\\" in value:
            raise ValueError("use forward slashes")
        if any(ord(char) < 0x20 or ord(char) == 0x7F for char in value):
            raise ValueError("must not contain a control character")
        path = PurePosixPath(value)
        if path.is_absolute() or re.match(r"^[A-Za-z]:", value):
            raise ValueError("must be relative to the extension directory")
        if ".." in path.parts:
            raise ValueError("must stay inside the extension directory")
        if not path.parts:
            raise ValueError("must name a directory inside the extension")
        for part in path.parts:
            if is_ignored_name(part) or is_secret_file(part):
                raise ValueError(
                    f"must not use {part!r}: this name is reserved (in any letter "
                    "case); rename that folder"
                )
        return value


class Requires(_Strict):
    # `agents_cli: 1.2` is natural YAML and arrives as a number; the range is
    # validated semantically below, and a bad one is dropped rather than fatal.
    agents_cli: Annotated[str | float | None, BeforeValidator(_reject_bool)] = None
    on_incompatible: Literal["warn", "error"] = "warn"


class AccServes(_Strict):
    """Which agents the extension serves in the Agent Command Center: by catalog target or by driver."""

    targets: list[str] = Field(default_factory=list)
    drivers: list[str] = Field(default_factory=list)


def _reject_non_number(value: Any) -> Any:
    """Reject booleans and strings so JSON Schema (`number`) and Pydantic agree."""
    if isinstance(value, (bool, str)):
        raise ValueError("ttl_seconds must be a non-negative number")
    if isinstance(value, (int, float)) and not math.isfinite(value):
        raise ValueError("ttl_seconds must be finite")
    return value


def _validate_signal_tokens(values: list[str], *, field_name: str) -> list[str]:
    for item in values:
        if not item.strip():
            raise ValueError(f"{field_name} entries must be non-empty strings")
        if CONTROL_CHARS.search(item):
            raise ValueError(f"{field_name} entries must not contain control characters")
    return values


class AccSignals(_Strict):
    """Signal metadata declared in `acc.signals` for signal routing and TTL."""

    kinds: list[Annotated[str, Field(min_length=1)]] = Field(default_factory=list)
    classes: list[Annotated[str, Field(min_length=1)]] = Field(default_factory=list)
    ttl_seconds: Annotated[float | None, BeforeValidator(_reject_non_number)] = Field(
        default=None, ge=0
    )

    @field_validator("kinds")
    @classmethod
    def _valid_kinds(cls, value: list[str]) -> list[str]:
        return _validate_signal_tokens(value, field_name="kinds")

    @field_validator("classes")
    @classmethod
    def _valid_classes(cls, value: list[str]) -> list[str]:
        return _validate_signal_tokens(value, field_name="classes")


_GROUP_ID = r"^[a-z0-9]+(-[a-z0-9]+)*$"


CACHE_MAX_AGE_HOOKS = frozenset({"panels", "tabs", "bindings", "actions", "status"})
CACHE_MAX_AGE_MIN_S = 5
CACHE_MAX_AGE_MAX_S = 300
_ACC_PAGE_IDS = frozenset(
    {
        "overview",
        "playground",
        "eval-runs",
        "datasets",
        "deployments",
        "sessions",
        "traces",
        "logs",
        "monitoring",
    }
)


class AccEntryPlacement(_Strict):
    """Where an entry sits in its mode's nav: a group of the mode, after one of the group's core entries."""

    group: str = Field(pattern=_GROUP_ID, max_length=40)
    after: str | None = Field(default=None, pattern=_GROUP_ID, max_length=40)


class AccEntry(_Strict):
    """The extension's entry in the Builder or Manager nav."""

    mode: Literal["builder", "manager"]
    placement: AccEntryPlacement


class AccStaticPanelPlacement(_Strict):
    """Where a static panel sits in ACC: builder, manager, or agent group."""

    mode: Literal["builder", "manager", "agent"]
    group: str | None = Field(default=None, pattern=_GROUP_ID, max_length=40)
    after: str | None = Field(default=None, pattern=_GROUP_ID, max_length=40)

    @model_validator(mode="after")
    def _agent_needs_group(self) -> AccStaticPanelPlacement:
        if self.mode == "agent" and not self.group:
            raise ValueError("agent placement requires 'group'")
        return self


class AccStaticPanel(_Strict):
    """A static panel declared in `acc.panels` so ACC can list tabs without spawning a hook."""

    id: str = Field(pattern=_GROUP_ID, min_length=1, max_length=40)
    title: str = Field(min_length=1, max_length=80)
    placement: AccStaticPanelPlacement
    overview: bool = False
    # Material Symbols name for the panel's navigation row.
    icon: str | None = Field(
        default=None, pattern=MATERIAL_SYMBOL_PATTERN, max_length=MAX_MATERIAL_SYMBOL
    )

    @field_validator("id")
    @classmethod
    def _not_core_page_id(cls, value: str) -> str:
        if value in _ACC_PAGE_IDS:
            raise ValueError(f"panel id {value!r} is reserved for an ACC core page")
        return value

    @field_validator("overview", mode="before")
    @classmethod
    def _strict_overview_bool(cls, value: Any) -> bool:
        if not isinstance(value, bool):
            raise ValueError("overview must be a boolean")
        return value


_METRIC_ID_RE = r"^[a-z][a-z0-9_]*$"
_DIMENSION_RE = r"^[a-z][a-z0-9_.-]{0,63}$"


class AccStaticMetric(_Strict):
    """A static measure declared in `acc.metrics` so ACC sees source metrics without running a hook."""

    id: str = Field(pattern=_METRIC_ID_RE, min_length=1, max_length=40)
    label: str = Field(min_length=1, max_length=60)
    unit: Literal[
        "count",
        "ratio",
        "ms",
        "seconds",
        "tokens",
        "usd",
        "agents",
        "bytes",
        "custom",
    ]
    kind: Literal["count", "ratio", "percentile", "flow", "stock"] = "count"
    unit_label: str | None = Field(default=None, min_length=1, max_length=24)
    dimensions: list[str] = Field(default_factory=list, max_length=16)
    caveats: list[str] = Field(default_factory=list, max_length=8)
    description: str | None = Field(default=None, min_length=1, max_length=240)

    @field_validator("label")
    @classmethod
    def _plain_label(cls, value: str) -> str:
        if CONTROL_CHARS.search(value):
            raise ValueError("label must be plain text without control characters")
        return value

    @field_validator("dimensions")
    @classmethod
    def _valid_dimensions(cls, value: list[str]) -> list[str]:
        for dim in value:
            if not re.fullmatch(_DIMENSION_RE, dim):
                raise ValueError(f"dimension {dim!r} must match {_DIMENSION_RE}")
        return value

    @field_validator("caveats")
    @classmethod
    def _valid_caveats(cls, value: list[str]) -> list[str]:
        for note in value:
            if not note or len(note) > 240:
                raise ValueError("each caveat must be 1 to 240 characters")
        return value


def _keep_valid_entries(value: Any) -> Any:
    """A bad entry is dropped with a note, as a bad `requires` range is: it must not make the extension unloadable."""
    if not isinstance(value, list):
        logging.warning("acc.entries must be a list of entries; ignoring it.")
        return []
    kept: list[AccEntry] = []
    for index, raw in enumerate(value):
        try:
            entry = AccEntry.model_validate(raw)
        except ValidationError as e:
            problems = "; ".join(_describe(err) for err in e.errors())
            logging.warning("acc.entries[%d] is ignored: %s", index, problems)
            continue
        if any(k.mode == entry.mode for k in kept):
            logging.warning(
                "acc.entries[%d] is ignored: only one %s entry is allowed.",
                index,
                entry.mode,
            )
            continue
        kept.append(entry)
    return kept


def _keep_valid_cache_max_age(value: Any) -> dict[str, int]:
    """Validate `acc.cache_max_age`, dropping unknown hooks or out-of-range TTLs with a warning."""
    if not isinstance(value, Mapping):
        logging.warning(
            "acc.cache_max_age must be a mapping of hook names to seconds; ignoring it."
        )
        return {}
    kept: dict[str, int] = {}
    for hook_name, raw_ttl in value.items():
        if hook_name not in CACHE_MAX_AGE_HOOKS:
            logging.warning(
                "acc.cache_max_age.%s is ignored: expected one of %s.",
                hook_name,
                ", ".join(sorted(CACHE_MAX_AGE_HOOKS)),
            )
            continue
        if (
            isinstance(raw_ttl, bool)
            or not isinstance(raw_ttl, int)
            or not (CACHE_MAX_AGE_MIN_S <= raw_ttl <= CACHE_MAX_AGE_MAX_S)
        ):
            logging.warning(
                "acc.cache_max_age.%s is ignored: expected integer seconds between %d and %d.",
                hook_name,
                CACHE_MAX_AGE_MIN_S,
                CACHE_MAX_AGE_MAX_S,
            )
            continue
        kept[hook_name] = raw_ttl
    return kept


def _without_bad_icon(raw: Any, index: int) -> Any:
    """`raw` without a malformed `icon`, so the panel is kept and draws its extension's icon.

    Args:
        raw: One `acc.panels` entry as the manifest declares it.
        index: The entry's position in `acc.panels`, named in the warning.
    """
    if not isinstance(raw, dict) or "icon" not in raw:
        return raw
    icon = raw["icon"]
    if icon is None or is_material_symbol(icon):
        return raw
    logging.warning(
        "acc.panels[%d] icon %r is ignored: not a Material Symbols name.", index, icon
    )
    return {k: v for k, v in raw.items() if k != "icon"}


def _keep_valid_static_panels(value: Any) -> list[AccStaticPanel]:
    """Validate `acc.panels`, dropping malformed or duplicate panel declarations with a warning."""
    if not isinstance(value, list):
        logging.warning("acc.panels must be a list of panel definitions; ignoring it.")
        return []
    kept: list[AccStaticPanel] = []
    seen_ids: set[str] = set()
    for index, raw in enumerate(value):
        raw = _without_bad_icon(raw, index)
        try:
            panel = AccStaticPanel.model_validate(raw)
        except ValidationError as e:
            problems = "; ".join(_describe(err) for err in e.errors())
            logging.warning("acc.panels[%d] is ignored: %s", index, problems)
            continue
        if panel.id in seen_ids:
            logging.warning(
                "acc.panels[%d] is ignored: duplicate panel id %r.",
                index,
                panel.id,
            )
            continue
        seen_ids.add(panel.id)
        kept.append(panel)
    return kept


def _keep_valid_static_metrics(value: Any) -> list[AccStaticMetric]:
    """Validate `acc.metrics`, dropping malformed or duplicate metric declarations with a warning."""
    if not isinstance(value, list):
        logging.warning("acc.metrics must be a list of metric definitions; ignoring it.")
        return []
    kept: list[AccStaticMetric] = []
    seen_ids: set[str] = set()
    for index, raw in enumerate(value):
        try:
            metric = AccStaticMetric.model_validate(raw)
        except ValidationError as e:
            problems = "; ".join(_describe(err) for err in e.errors())
            logging.warning("acc.metrics[%d] is ignored: %s", index, problems)
            continue
        if metric.id in seen_ids:
            logging.warning(
                "acc.metrics[%d] is ignored: duplicate metric id %r.",
                index,
                metric.id,
            )
            continue
        seen_ids.add(metric.id)
        kept.append(metric)
    return kept


class Acc(_Strict):
    """How the Agent Command Center shows the extension. Only the extension that serves an agent may replace one of its tabs."""

    display_name: str | None = Field(default=None, min_length=1, max_length=80)
    serves: AccServes = Field(default_factory=AccServes)
    entries: Annotated[list[AccEntry], BeforeValidator(_keep_valid_entries)] = Field(
        default_factory=list,
        description=(
            "The extension's entries in the Builder and Manager nav, at most one per mode. "
            "ACC draws them as soon as it loads, with no hook read; an extension's pages "
            "come from its panels hook (`hub.<name>.panels`) when one is opened."
        ),
    )
    cache_max_age: Annotated[
        dict[str, int], BeforeValidator(_keep_valid_cache_max_age)
    ] = Field(
        default_factory=dict,
        json_schema_extra={
            "propertyNames": {"enum": sorted(CACHE_MAX_AGE_HOOKS)},
            "additionalProperties": {
                "type": "integer",
                "minimum": CACHE_MAX_AGE_MIN_S,
                "maximum": CACHE_MAX_AGE_MAX_S,
            },
        },
        description=(
            "Per-hook fresh cache duration in seconds (clamped to 5-300s) for "
            "panels, tabs, bindings, actions, or status hooks."
        ),
    )
    panels: Annotated[
        list[AccStaticPanel], BeforeValidator(_keep_valid_static_panels)
    ] = Field(
        default_factory=list,
        description=(
            "Static panel metadata (id, title, placement, overview, icon) served immediately "
            "on list requests without invoking `hub.<name>.panels`."
        ),
    )
    metrics: Annotated[
        list[AccStaticMetric], BeforeValidator(_keep_valid_static_metrics)
    ] = Field(
        default_factory=list,
        description=(
            "Static measure definitions advertised on `GET /api/v1/sources` without "
            "invoking `hub.<name>.metrics`."
        ),
    )
    dynamic_catalog: bool = Field(
        default=False,
        description=(
            "Whether this extension discovers workspace-configured measures lazily "
            "via `GET /api/v1/sources/{source}/catalog` instead of a fixed static list."
        ),
    )
    signals: AccSignals = Field(
        default_factory=AccSignals,
        description=(
            "Signal kinds, security classes, and recommended TTL override advertised "
            "for `hub.<name>.signals`."
        ),
    )

    @field_validator("dynamic_catalog", mode="before")
    @classmethod
    def _strict_dynamic_catalog_bool(cls, value: Any) -> bool:
        if not isinstance(value, bool):
            raise ValueError("dynamic_catalog must be a boolean")
        return value


class ExtensionManifest(_Strict):
    """`agents-cli-extension.yaml` as written on disk."""

    # This is the v1alpha1 document, so it accepts only v1alpha1: an editor
    # validating against it has to agree with the loader, which rejects
    # anything else.
    schema_version: Literal["agents-cli-extension/v1alpha1"] = Field(
        default=V1ALPHA1, alias="schema"
    )
    name: str | None = Field(default=None, min_length=1)
    version: str | None = Field(default=None, min_length=1, max_length=64)
    description: str = ""
    requires: Requires | None = None
    commands: Commands = Field(default_factory=Commands)
    acc: Acc | None = None
    skills: dict[str, SkillEntry] = Field(
        default_factory=dict,
        json_schema_extra={
            "propertyNames": {
                "pattern": f"^{_SKILL_NAME_RE.pattern}$",
                "maxLength": _SKILL_NAME_MAX_LENGTH,
            }
        },
    )

    @field_validator("version")
    @classmethod
    def _clean_version(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("version must be a non-empty string")
        if CONTROL_CHARS.search(stripped):
            raise ValueError("version must not contain control characters")
        return stripped

    @field_validator("skills")
    @classmethod
    def _skill_names_are_folder_names(
        cls, value: dict[str, SkillEntry]
    ) -> dict[str, SkillEntry]:
        """Each key becomes a folder under `.agents/skills`, so it must not leave it."""
        for skill_name in value:
            if len(skill_name) > _SKILL_NAME_MAX_LENGTH:
                raise ValueError(
                    f"skill name {skill_name!r} must be at most "
                    f"{_SKILL_NAME_MAX_LENGTH} characters"
                )
            if not _SKILL_NAME_RE.fullmatch(skill_name):
                raise ValueError(
                    f"skill name {skill_name!r} must use only lowercase letters, "
                    "digits and single hyphens, and must not start or end with "
                    "a hyphen"
                )
            if is_windows_device_name(skill_name):
                raise ValueError(
                    f"skill name {skill_name!r} is reserved by Windows and cannot "
                    "be a folder name"
                )
            if skill_name.startswith(SKILL_PREFIX):
                raise ValueError(
                    f"skill name {skill_name!r}: the {SKILL_PREFIX!r} prefix is "
                    "reserved for the skills `agents-cli setup` installs"
                )
        return value


def _describe(error: Mapping[str, Any]) -> str:
    """One validation error as a line an extension author can act on."""
    loc = ".".join(str(part) for part in error["loc"] if part != "[key]")
    if error["type"] == "extra_forbidden":
        key = str(error["loc"][-1])
        near = difflib.get_close_matches(key, _known_keys(error["loc"][:-1]), n=1)
        hint = f" (did you mean {near[0]!r}?)" if near else ""
        return f"unknown key {loc!r}{hint}"
    # Model class names mean nothing to someone editing YAML.
    msg = re.sub(r" or instance of \w+", "", error["msg"])
    return f"{loc!r}: {msg}" if loc else f"(root): {msg}"


def _known_keys(loc: tuple[Any, ...]) -> list[str]:
    """Field names of the manifest model at `loc`, for did-you-mean hints.

    A container's key or index consumes a `loc` part without changing the model,
    so `commands.add.<name>.<typo>` still resolves to CommandEntry's fields.
    """
    current: Any = ExtensionManifest
    for part in loc:
        fields = getattr(current, "model_fields", {})
        field = fields.get(str(part)) or next(
            (f for f in fields.values() if f.alias == str(part)), None
        )
        if field is None:
            # This part is a dict key or a list index, not a field name.
            nested = _model_in(current)
            if nested is None:
                return []
            current = nested
            continue
        current = _unwrap_optional(field.annotation)
    return [f.alias or n for n, f in getattr(current, "model_fields", {}).items()]


def _unwrap_optional(annotation: Any) -> Any:
    """`X | None` -> X, leaving `dict[str, X]` and `list[X]` for the key/index step."""
    if get_origin(annotation) not in (Union, UnionType):
        return annotation
    args = [a for a in get_args(annotation) if a is not type(None)]
    return args[0] if len(args) == 1 else annotation


def _model_in(annotation: Any) -> Any:
    """The model a container holds, e.g. dict[str, CommandEntry] -> CommandEntry."""
    for arg in getattr(annotation, "__args__", ()):
        if isinstance(arg, type) and issubclass(arg, BaseModel):
            return arg
    return None


@dataclass(frozen=True)
class ExtensionCommand:
    name: str  # dotted command path, e.g. "deploy" or "eval.generate"
    run: tuple[str, ...]
    description: str
    kind: str  # "override" | "add"


@dataclass(frozen=True)
class ExtensionSkill:
    name: str
    path: str  # relative to the extension root


@dataclass(frozen=True)
class ExtensionEntry:
    """An `acc.entries` item: where the extension's Builder or Manager entry sits."""

    mode: str
    group: str
    after: str | None = None


@dataclass(frozen=True)
class StaticPanelSpec:
    """An `acc.panels` item: static panel metadata declared in the manifest."""

    id: str
    title: str
    mode: str
    group: str | None = None
    after: str | None = None
    overview: bool = False
    icon: str | None = None


@dataclass(frozen=True)
class StaticMetricSpec:
    """An `acc.metrics` item: static measure metadata declared in the manifest."""

    id: str
    label: str
    unit: str
    kind: str = "count"
    unit_label: str | None = None
    dimensions: tuple[str, ...] = ()
    caveats: tuple[str, ...] = ()
    description: str | None = None


@dataclass(frozen=True)
class AccSignalsSpec:
    """An `acc.signals` declaration: signal kinds, security classes, and TTL override."""

    kinds: tuple[str, ...] = ()
    classes: tuple[str, ...] = ()
    ttl_seconds: float | None = None


@dataclass(frozen=True)
class ExtensionSpec:
    name: str
    description: str
    root: Path
    commands: tuple[ExtensionCommand, ...]
    # Optional author-declared version string (e.g. "0.1.0").
    version: str | None = None
    # Install scope ("user" | "project"), stamped by the loader at discovery —
    # it comes from where the extension was found, not from the manifest.
    scope: str = ""
    # Optional author-declared agents-cli compatibility range (e.g. ">=1.1,<2").
    requires_agents_cli: str | None = None
    # The manifest's "warn" | "error", resolved at parse time. Only two states
    # exist and the manifest model already validates them, so the rest of the
    # CLI reads a bool rather than re-comparing strings.
    error_on_incompatible: bool = False
    # Copied only from an installed extension's vendored copy; a project-root
    # manifest's skills are ignored.
    skills: tuple[ExtensionSkill, ...] = ()
    # The `source:` recorded for this extension's install in
    # agents-cli-extensions.yaml, as an `extension add` reference.
    source: str | None = None
    # `acc:` in the manifest: the name the Agent Command Center shows, and the
    # catalog targets and drivers whose agents this extension serves.
    display_name: str | None = None
    serves_targets: tuple[str, ...] = ()
    serves_drivers: tuple[str, ...] = ()
    entries: tuple[ExtensionEntry, ...] = ()
    cache_max_age: Mapping[str, int] = field(default_factory=dict, hash=False)
    static_panels: tuple[StaticPanelSpec, ...] = ()
    static_metrics: tuple[StaticMetricSpec, ...] = ()
    dynamic_catalog: bool = False
    signals: AccSignalsSpec = field(default_factory=AccSignalsSpec)


def _to_command(name: str, entry: CommandEntry, kind: str) -> ExtensionCommand:
    _warn_if_script_entrypoint(name, kind, entry.run[0])
    return ExtensionCommand(
        name=name, run=tuple(entry.run), description=entry.description, kind=kind
    )


# Suffixes that are run by an interpreter, not executed directly on Windows.
_SCRIPT_SUFFIXES = frozenset({".py", ".sh", ".js", ".ts", ".rb", ".pl"})


def _warn_if_script_entrypoint(name: str, kind: str, first_token: str) -> None:
    """Executed without a shell: a bare script needs +x and a shebang on POSIX, and never runs on Windows."""
    if PurePosixPath(first_token).suffix in _SCRIPT_SUFFIXES:
        logging.warning(
            "commands.%s.%s: `run` starts with the script %r; prefix an "
            'interpreter (e.g. ["uv", "run", "python", %r]) so it also '
            "runs on Windows.",
            kind,
            name,
            first_token,
            first_token,
        )


def parse_extension_spec(
    data: dict[str, Any], *, root: Path, default_name: str
) -> ExtensionSpec:
    """Raises ExtensionSpecError on any structural problem; the caller decides whether that is fatal."""
    try:
        manifest = ExtensionManifest.model_validate(data)
    except ValidationError as e:
        problems = "\n  - ".join(_describe(err) for err in e.errors())
        if len(e.errors()) > 1:
            problems = f"\n  - {problems}"
        raise ExtensionSpecError(problems) from e

    commands = [
        _to_command(name, entry, kind)
        for kind in ("override", "add")
        for name, entry in getattr(manifest.commands, kind).items()
    ]
    requires_agents_cli, error_on_incompatible = _parse_requires(manifest.requires)
    return ExtensionSpec(
        name=manifest.name or default_name,
        description=manifest.description,
        root=root,
        commands=tuple(commands),
        version=manifest.version,
        requires_agents_cli=requires_agents_cli,
        error_on_incompatible=error_on_incompatible,
        skills=tuple(
            ExtensionSkill(name=skill_name, path=entry.path)
            for skill_name, entry in manifest.skills.items()
        ),
        display_name=manifest.acc.display_name if manifest.acc else None,
        serves_targets=tuple(manifest.acc.serves.targets) if manifest.acc else (),
        serves_drivers=tuple(manifest.acc.serves.drivers) if manifest.acc else (),
        entries=tuple(
            ExtensionEntry(e.mode, e.placement.group, e.placement.after)
            for e in (manifest.acc.entries if manifest.acc else ())
        ),
        cache_max_age=MappingProxyType(
            dict(manifest.acc.cache_max_age) if manifest.acc else {}
        ),
        static_panels=tuple(
            StaticPanelSpec(
                id=p.id,
                title=p.title,
                mode=p.placement.mode,
                group=p.placement.group,
                after=p.placement.after,
                overview=p.overview,
                icon=p.icon,
            )
            for p in (manifest.acc.panels if manifest.acc else ())
        ),
        static_metrics=tuple(
            StaticMetricSpec(
                id=m.id,
                label=m.label,
                unit=m.unit,
                kind=m.kind,
                unit_label=m.unit_label,
                dimensions=tuple(m.dimensions),
                caveats=tuple(m.caveats),
                description=m.description,
            )
            for m in (manifest.acc.metrics if manifest.acc else ())
        ),
        dynamic_catalog=manifest.acc.dynamic_catalog if manifest.acc else False,
        signals=AccSignalsSpec(
            kinds=tuple(manifest.acc.signals.kinds),
            classes=tuple(manifest.acc.signals.classes),
            ttl_seconds=manifest.acc.signals.ttl_seconds,
        )
        if manifest.acc
        else AccSignalsSpec(),
    )


def _parse_requires(requires: Requires | None) -> tuple[str | None, bool]:
    """An unparseable range is warned about and dropped: a bad compat hint must not make an otherwise-valid extension unloadable."""
    if requires is None:
        return None, False
    raw_range = None if requires.agents_cli is None else str(requires.agents_cli)
    if raw_range is not None and not validate_range(raw_range):
        logging.warning(
            "requires.agents_cli %r is not a valid version range; ignoring the "
            "range (the extension still loads).",
            raw_range,
        )
        raw_range = None
    return raw_range, requires.on_incompatible == "error"
