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

"""Unified dataset discovery, identity, disambiguation, parsing, and versioning.

Strictly below `_datasets.py`, `_evalset_loader.py`, `eval_utils.py`,
`_experiments.py`, and CLI commands. Reads each dataset file once per catalog
scan or resolution and computes canonical `sha256:<64-hex>` dataset and
per-case versions in a single pass.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, cast

import click

from google.agents.cli._fs import stays_inside
from google.agents.cli._project import (
    PROJECT_CONFIG_DIR,
    ProjectConfig,
    find_project_root,
    has_manifest,
    has_project_config,
    read_project_config,
)

DatasetFileFormat = Literal["adk-evalset", "eval-rfc", "agents-cli"]
LoaderFormat = Literal["adk_evalset", "agents_cli"]

_EVALSET_SUFFIX = ".evalset.json"
_TEST_JSON_SUFFIX = ".test.json"

_DATASET_HINT_KEYS = frozenset(
    {
        "eval_cases",
        "evalCases",
        "cases",
    }
)

# Matches hub `id_param` so every emitted dataset ID works in hub URLs and CLI flags.
_VALID_DATASET_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:~@+=-]{0,255}$")

_SKIP_DIR_NAMES = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        "node_modules",
        "artifacts",
        ".adk",
        PROJECT_CONFIG_DIR,
        ".google-agents-cli",
        ".pytest_cache",
        "dist",
        "build",
        "target",
    }
)


def dataset_stem(path: Path) -> str:
    """Return the filename stem of a dataset file, stripping ADK suffixes."""
    return (
        path.name.removesuffix(_EVALSET_SUFFIX)
        .removesuffix(_TEST_JSON_SUFFIX)
        .removesuffix(".json")
        or path.stem
    )


def _nonempty_str(value: Any) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


def _is_valid_dataset_id(value: str) -> bool:
    return bool(_VALID_DATASET_ID_RE.fullmatch(value) and ".." not in value)


def _get(mapping: Mapping[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return default


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (OSError, ValueError):
        return False


def is_adk_evalset_path(path: Path) -> bool:
    """True when the filename uses ADK's `*.evalset.json` convention."""
    return path.name.lower().endswith(_EVALSET_SUFFIX)


def _is_adk_eval_case_mapping(item: Mapping[str, Any]) -> bool:
    if any(
        k in item
        for k in ("conversation", "conversation_scenario", "conversationScenario")
    ):
        return True
    return (
        ("eval_id" in item or "evalId" in item)
        and "query" not in item
        and "data" not in item
        and "prompt" not in item
        and "agent_data" not in item
    )


def _is_legacy_adk_evalset_item(item: Mapping[str, Any]) -> bool:
    return "data" in item and isinstance(item.get("data"), list)


def _is_legacy_adk_invocation_item(item: Mapping[str, Any]) -> bool:
    return "query" in item


def _is_adk_list_payload(raw: Sequence[Any]) -> bool:
    mapping_items = [item for item in raw if isinstance(item, Mapping)]
    if not mapping_items:
        return False
    return any(
        _is_adk_eval_case_mapping(item)
        or _is_legacy_adk_evalset_item(item)
        or _is_legacy_adk_invocation_item(item)
        for item in mapping_items
    )


def _detect_content_loader_format(data: Mapping[str, Any]) -> LoaderFormat:
    """Detect ADK vs agents-cli format purely from JSON payload content."""
    if "eval_set_id" in data or "evalSetId" in data:
        return "adk_evalset"
    raw_cases = _get(data, "eval_cases", "evalCases")
    if isinstance(raw_cases, list) and raw_cases:
        first = raw_cases[0]
        if isinstance(first, Mapping) and (
            "conversation" in first
            or "conversation_scenario" in first
            or "conversationScenario" in first
            or "eval_id" in first
            or "evalId" in first
        ):
            return "adk_evalset"
    return "agents_cli"


def detect_dataset_format(
    raw: Any,
    *,
    path: Path | None = None,
) -> DatasetFileFormat:
    """Detect canonical dataset format: `adk-evalset`, `eval-rfc`, or `agents-cli`."""
    if path is not None:
        lower_name = path.name.lower()
        if lower_name.endswith(_EVALSET_SUFFIX):
            return "adk-evalset"
        if lower_name.endswith(_TEST_JSON_SUFFIX) and isinstance(raw, list):
            return "adk-evalset"

    if isinstance(raw, list) and _is_adk_list_payload(raw):
        return "adk-evalset"

    if isinstance(raw, Mapping):
        if "eval_set_id" in raw or "evalSetId" in raw:
            return "adk-evalset"
        raw_cases = raw.get("eval_cases") or raw.get("evalCases")
        if isinstance(raw_cases, list) and raw_cases:
            first = raw_cases[0]
            if isinstance(first, Mapping) and (
                "eval_id" in first
                or "evalId" in first
                or "conversation" in first
                or "conversation_scenario" in first
                or "conversationScenario" in first
            ):
                return "adk-evalset"
        raw_meta = raw.get("metadata")
        if (isinstance(raw_meta, Mapping) and "format_version" in raw_meta) or (
            "FORMAT_VERSION" in raw or "cases" in raw
        ):
            return "eval-rfc"
    return "agents-cli"


def peek_is_adk_evalset(path: Path) -> bool:
    """Best-effort check whether `path` is an ADK EvalSet file."""
    if is_adk_evalset_path(path):
        return True
    if not path.is_file():
        return False
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if isinstance(parsed, Mapping):
        return _detect_content_loader_format(parsed) == "adk_evalset"
    if isinstance(parsed, list):
        return _is_adk_list_payload(parsed)
    return False


class InvalidDatasetJsonError(click.UsageError):
    """Raised when a dataset file cannot be read or decoded as JSON."""

    def __init__(self, path: Path, resolved: Path, cause: Exception) -> None:
        super().__init__(f"Dataset file {path} is not valid JSON: {cause}")
        self.path = path
        self.resolved = resolved
        self.cause = cause


@dataclass(frozen=True)
class _SingleFileIdentity:
    dataset_id: str
    display_name: str
    aliases: tuple[str, ...]
    invalid_id_note: str | None = None


def _resolve_single_identity(
    path: Path,
    raw: Any,
    *,
    is_adk_evalset: bool,
) -> _SingleFileIdentity:
    """Derive declared id, display name, and all historical aliases for one file.

    Aliases include every identifier this file could have recorded under current
    or earlier rules: canonical id, filename stem, declared display name,
    explicit id (even when non-URL-safe), and the older loader rule
    (`dataset_id or name or stem`).
    """
    stem = dataset_stem(path)
    if not isinstance(raw, Mapping):
        return _SingleFileIdentity(
            dataset_id=stem,
            display_name=stem,
            aliases=(stem,),
        )

    invalid_note: str | None = None
    candidates: list[str] = []

    def _add_alias(val: str | None) -> None:
        if val and val not in candidates:
            candidates.append(val)

    if is_adk_evalset:
        raw_id = _nonempty_str(raw.get("eval_set_id")) or _nonempty_str(
            raw.get("evalSetId")
        )
        declared_name = _nonempty_str(raw.get("name"))
        if raw_id:
            if _is_valid_dataset_id(raw_id):
                ds_id = raw_id
            else:
                ds_id = stem
                invalid_note = (
                    f"Dataset {path.name} declares non-URL-safe eval_set_id "
                    f"{raw_id!r}; using '{ds_id}' as id."
                )
        else:
            ds_id = stem
        display_name = declared_name or ds_id
        _add_alias(ds_id)
        _add_alias(stem)
        _add_alias(path.stem)
        _add_alias(raw_id)
        _add_alias(declared_name)
        return _SingleFileIdentity(
            dataset_id=ds_id,
            display_name=display_name,
            aliases=tuple(candidates),
            invalid_id_note=invalid_note,
        )

    raw_meta = raw.get("metadata")
    meta_map = raw_meta if isinstance(raw_meta, Mapping) else {}
    top_dataset_id = _nonempty_str(raw.get("dataset_id"))
    top_id = _nonempty_str(raw.get("id"))
    meta_id = _nonempty_str(meta_map.get("id"))
    explicit_id = top_dataset_id or top_id or meta_id

    top_name = _nonempty_str(raw.get("name"))
    meta_name = _nonempty_str(meta_map.get("name"))
    declared_name = top_name or meta_name

    if explicit_id:
        if _is_valid_dataset_id(explicit_id):
            ds_id = explicit_id
        elif declared_name and _is_valid_dataset_id(declared_name):
            ds_id = declared_name
            invalid_note = (
                f"Dataset {path.name} declares non-URL-safe id "
                f"{explicit_id!r}; using '{ds_id}' as id."
            )
        else:
            ds_id = stem
            invalid_note = (
                f"Dataset {path.name} declares non-URL-safe id "
                f"{explicit_id!r}; using filename stem '{ds_id}' as id."
            )
    elif declared_name and _is_valid_dataset_id(declared_name):
        ds_id = declared_name
    else:
        ds_id = stem

    display_name = declared_name or ds_id
    _add_alias(ds_id)
    _add_alias(stem)
    _add_alias(path.stem)
    # Include the older loader rule (`dataset_id or name or stem`).
    _add_alias(top_dataset_id or top_name or path.stem)
    _add_alias(top_name)
    _add_alias(meta_name)
    _add_alias(top_dataset_id)
    _add_alias(top_id)
    _add_alias(meta_id)
    return _SingleFileIdentity(
        dataset_id=ds_id,
        display_name=display_name,
        aliases=tuple(candidates),
        invalid_id_note=invalid_note,
    )


def _validate_dataset_payload(path: Path, raw: Any, *, is_adk: bool) -> str | None:
    """Return an error reason when `raw` does not contain a dataset cases list."""
    if isinstance(raw, list):
        if raw and not all(isinstance(item, Mapping) for item in raw):
            return f"Expected list of JSON objects in {path}."
        return None
    if not isinstance(raw, Mapping):
        if is_adk:
            return f"Expected object or list in {path}."
        return f"Expected JSON object or list in {path}."
    if is_adk:
        raw_cases = raw.get("eval_cases")
        if raw_cases is None:
            raw_cases = raw.get("evalCases")
        if not isinstance(raw_cases, list):
            return f"Expected 'eval_cases' list in ADK eval set {path}."
        return None
    raw_cases = raw.get("cases")
    if raw_cases is None:
        raw_cases = raw.get("eval_cases")
    if not isinstance(raw_cases, list):
        return f"Expected 'eval_cases' or 'cases' list in {path}."
    return None


def _is_bare_adk_root(root: Path) -> bool:
    """True when `root` itself is a standalone ADK agent folder without a manifest."""
    if has_manifest(root):
        return False
    if (root / "agent.py").is_file() or (root / "root_agent.yaml").is_file():
        return True
    init_file = root / "__init__.py"
    if init_file.is_file():
        try:
            return "root_agent" in init_file.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return False
    return False


def _looks_like_dataset_payload(raw: Any) -> bool:
    """True when a parsed JSON object carries top-level eval dataset keys."""
    return isinstance(raw, Mapping) and any(k in raw for k in _DATASET_HINT_KEYS)


def project_config_for_repo_root(root: Path) -> ProjectConfig:
    """Return manifest/pyproject ProjectConfig, or `agent_directory='.'` for bare ADK dirs."""
    if has_manifest(root):
        return read_project_config(str(root))
    if has_project_config(root):
        cfg = read_project_config(str(root))
        if _is_bare_adk_root(root) and not (root / cfg.agent_directory).is_dir():
            cfg.agent_directory = "."
        return cfg
    if _is_bare_adk_root(root):
        return ProjectConfig(agent_directory=".")
    return ProjectConfig()


def infer_repo_root_for_dataset_path(resolved: Path) -> tuple[Path, ProjectConfig]:
    """Infer the repo root + ProjectConfig that `eval dataset list` uses for `resolved`."""
    project_root = find_project_root(resolved.parent)
    if project_root is not None:
        return project_root, project_config_for_repo_root(project_root)
    home_dir = Path.home().resolve()
    for ancestor in resolved.parents:
        if ancestor == home_dir or ancestor == ancestor.parent:
            break
        if _is_bare_adk_root(ancestor):
            return ancestor, ProjectConfig(agent_directory=".")
    for ancestor in resolved.parents:
        if ancestor == home_dir or ancestor == ancestor.parent:
            break
        if ancestor.name == "datasets":
            parent = ancestor.parent
            if parent.name == "eval" and parent != parent.parent:
                grandparent = parent.parent
                if grandparent.name == "tests" and grandparent != grandparent.parent:
                    return grandparent.parent, ProjectConfig()
                return grandparent, ProjectConfig()
        if ancestor.name == "evals":
            return ancestor.parent, ProjectConfig()
    return resolved.parent, ProjectConfig()


@dataclass(frozen=True)
class _DiscoveredFile:
    path: Path
    strict: bool


def _walk_json_files(base: Path) -> list[Path]:
    """Recursively collect `*.json` files under `base`, skipping `_SKIP_DIR_NAMES`."""
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIR_NAMES)
        for name in sorted(filenames):
            if name.lower().endswith(".json"):
                found.append(Path(dirpath) / name)
    return found


def _discover_dataset_files(
    repo_root: Path,
    cfg: ProjectConfig,
    *,
    extra_dataset_dirs: Sequence[Path] = (),
) -> list[_DiscoveredFile]:
    resolved_root = repo_root.resolve()
    seen: set[Path] = set()
    found: list[_DiscoveredFile] = []

    def _add(p: Path, *, strict: bool, allowed_root: Path = resolved_root) -> None:
        try:
            resolved = p.resolve()
        except OSError:
            return
        if not resolved.is_relative_to(allowed_root):
            return
        if resolved not in seen and resolved.is_file():
            seen.add(resolved)
            found.append(_DiscoveredFile(path=resolved, strict=strict))

    for rel_dir in ("tests/eval/datasets", "eval/datasets"):
        d = repo_root / rel_dir
        if d.is_dir() and _is_within(d, resolved_root):
            for child in _walk_json_files(d):
                _add(child, strict=True)

    for rel_dir in cfg.eval_dataset_dirs:
        if not stays_inside(rel_dir):
            continue
        d = repo_root / rel_dir
        if d.is_dir() and _is_within(d, resolved_root):
            for child in _walk_json_files(d):
                _add(child, strict=True)

    for extra_dir in extra_dataset_dirs:
        d = extra_dir.expanduser().resolve()
        if d.is_dir():
            for child in _walk_json_files(d):
                _add(child, strict=True, allowed_root=d)

    for pattern in ("*.evalset.json", "*.test.json"):
        for top_evalset in sorted(repo_root.glob(pattern)):
            _add(top_evalset, strict=True)

    search_roots = [
        (repo_root / cfg.agent_directory, False),
        (repo_root / "tests", False),
        (repo_root / "eval", True),
        (repo_root / "evals", True),
        (repo_root / "eval_sets", False),
        (repo_root / "test_files", False),
    ]
    for base, include_plain_json in search_roots:
        if not base.is_dir() or not _is_within(base, resolved_root):
            continue
        evalsets: list[Path] = []
        test_jsons: list[Path] = []
        plain_jsons: list[Path] = []
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIR_NAMES)
            for name in filenames:
                lower_name = name.lower()
                if lower_name.endswith(_EVALSET_SUFFIX):
                    evalsets.append(Path(dirpath) / name)
                elif lower_name.endswith(_TEST_JSON_SUFFIX):
                    test_jsons.append(Path(dirpath) / name)
                elif include_plain_json and lower_name.endswith(".json"):
                    plain_jsons.append(Path(dirpath) / name)
        for candidate in sorted(evalsets):
            _add(candidate, strict=True)
        for candidate in sorted(test_jsons):
            _add(candidate, strict=True)
        for candidate in sorted(plain_jsons):
            _add(candidate, strict=False)
    return found


def _path_slug_id(rel_path: str, fallback_idx: int) -> str:
    rel_no_ext = (
        rel_path.removesuffix(_EVALSET_SUFFIX)
        .removesuffix(_TEST_JSON_SUFFIX)
        .removesuffix(".json")
    )
    slug = re.sub(r"[^A-Za-z0-9_.:~@+=-]+", "-", rel_no_ext).strip("-")
    if slug and _is_valid_dataset_id(slug):
        return slug
    return f"dataset-{fallback_idx}"


def _assign_repo_dataset_ids(
    entries: Sequence[tuple[Path, str, _SingleFileIdentity]],
) -> tuple[list[tuple[str, tuple[str, ...]]], tuple[str, ...]]:
    """Assign unique disambiguated IDs and unambiguous aliases across repo dataset files."""
    final_ids = [info.dataset_id for _, _, info in entries]
    repo_notes: list[str] = []

    by_id: dict[str, list[int]] = {}
    for idx, ds_id in enumerate(final_ids):
        by_id.setdefault(ds_id, []).append(idx)

    taken_ids: set[str] = {ds_id for ds_id, indices in by_id.items() if len(indices) == 1}
    for dup_id, indices in by_id.items():
        if len(indices) <= 1:
            continue
        paths_str = ", ".join(entries[i][1] for i in indices)
        repo_notes.append(
            f"Duplicate dataset id '{dup_id}' declared by {paths_str}; "
            "using filename stems to keep them distinct."
        )
        stem_counts: dict[str, int] = {}
        for i in indices:
            stem = dataset_stem(entries[i][0])
            stem_counts[stem] = stem_counts.get(stem, 0) + 1
        for i in indices:
            path, rel_path, _ = entries[i]
            stem = dataset_stem(path)
            if (
                stem
                and _is_valid_dataset_id(stem)
                and stem_counts[stem] == 1
                and stem not in taken_ids
            ):
                chosen = stem
            else:
                base_slug = _path_slug_id(rel_path, i + 1)
                chosen = base_slug
                suffix = 2
                while chosen in taken_ids:
                    chosen = f"{base_slug}-{suffix}"
                    suffix += 1
            final_ids[i] = chosen
            taken_ids.add(chosen)

    claimed_ids = set(final_ids)
    alias_counts: dict[str, int] = {}
    for idx, (_, _, info) in enumerate(entries):
        seen_for_file: set[str] = set()
        for alias in info.aliases:
            if alias != final_ids[idx] and alias not in seen_for_file:
                seen_for_file.add(alias)
                alias_counts[alias] = alias_counts.get(alias, 0) + 1

    assigned: list[tuple[str, tuple[str, ...]]] = []
    for idx, (_, _, info) in enumerate(entries):
        unambiguous = tuple(
            a
            for a in info.aliases
            if a != final_ids[idx]
            and a not in claimed_ids
            and alias_counts.get(a, 0) == 1
        )
        assigned.append((final_ids[idx], unambiguous))
    return assigned, tuple(repo_notes)


@dataclass(frozen=True)
class CatalogEntry:
    """One discovered dataset file inside a `DatasetCatalog`."""

    dataset_id: str
    display_name: str
    aliases: tuple[str, ...]
    format: DatasetFileFormat
    path: Path
    rel_path: str
    invalid_id_note: str | None = None
    _raw: Any = field(default=None, repr=False, compare=False)

    def all_names(self) -> frozenset[str]:
        return frozenset((self.dataset_id, *self.aliases))


@dataclass(frozen=True)
class DatasetCatalog:
    """Repo-wide catalog of discovered datasets with disambiguated IDs and aliases."""

    repo_root: Path
    entries: tuple[CatalogEntry, ...]
    notes: tuple[str, ...] = ()
    skip_notes: tuple[str, ...] = ()
    _by_path: Mapping[Path, CatalogEntry] = field(
        default_factory=dict, repr=False, compare=False
    )
    _canonical_map: Mapping[str, str] = field(
        default_factory=dict, repr=False, compare=False
    )

    @classmethod
    def for_repo(
        cls,
        repo_root: Path,
        *,
        cfg: ProjectConfig | None = None,
        extra_dataset_dirs: Sequence[Path] = (),
        _preloaded: Mapping[Path, Any] | None = None,
    ) -> DatasetCatalog:
        """Scan `repo_root` once, disambiguate duplicate IDs, and index aliases."""
        resolved_root = repo_root.expanduser().resolve()
        eff_cfg = cfg if cfg is not None else project_config_for_repo_root(resolved_root)
        discovered = _discover_dataset_files(
            resolved_root,
            eff_cfg,
            extra_dataset_dirs=extra_dataset_dirs,
        )
        return cls._from_discovered(
            resolved_root,
            discovered,
            preloaded=_preloaded,
        )

    @classmethod
    def _from_discovered(
        cls,
        resolved_root: Path,
        discovered: Sequence[_DiscoveredFile],
        *,
        preloaded: Mapping[Path, Any] | None = None,
    ) -> DatasetCatalog:
        preloaded_map = preloaded or {}
        raw_records: list[
            tuple[Path, str, DatasetFileFormat, _SingleFileIdentity, Any]
        ] = []
        skip_notes: list[str] = []

        for item in discovered:
            path = item.path
            rel_path = (
                path.relative_to(resolved_root).as_posix()
                if _is_within(path, resolved_root)
                else str(path)
            )
            if path in preloaded_map:
                raw = preloaded_map[path]
            else:
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    if item.strict:
                        skip_notes.append(
                            f"Skipped {rel_path}: Invalid dataset JSON in {path}: {exc}"
                        )
                    continue

            if not item.strict and not _looks_like_dataset_payload(raw):
                continue

            fmt = detect_dataset_format(raw, path=path)
            is_adk = fmt == "adk-evalset"
            invalid_reason = _validate_dataset_payload(path, raw, is_adk=is_adk)
            if invalid_reason is not None:
                skip_notes.append(f"Skipped {rel_path}: {invalid_reason}")
                continue

            info = _resolve_single_identity(path, raw, is_adk_evalset=is_adk)
            raw_records.append((path, rel_path, fmt, info, raw))

        assigned, repo_notes = _assign_repo_dataset_ids(
            [(path, rel_path, info) for path, rel_path, _, info, _ in raw_records]
        )
        entries: list[CatalogEntry] = []
        by_path: dict[Path, CatalogEntry] = {}
        canonical_map: dict[str, str] = {}
        for (path, rel_path, fmt, info, raw), (final_id, aliases) in zip(
            raw_records, assigned, strict=True
        ):
            entry = CatalogEntry(
                dataset_id=final_id,
                display_name=info.display_name,
                aliases=aliases,
                format=fmt,
                path=path,
                rel_path=rel_path,
                invalid_id_note=info.invalid_id_note,
                _raw=raw,
            )
            entries.append(entry)
            by_path[path] = entry
            canonical_map[final_id] = final_id
            for alias in aliases:
                canonical_map[alias] = final_id

        return cls(
            repo_root=resolved_root,
            entries=tuple(entries),
            notes=repo_notes,
            skip_notes=tuple(skip_notes),
            _by_path=by_path,
            _canonical_map=canonical_map,
        )

    def entry_for_path(self, path: Path) -> CatalogEntry | None:
        return self._by_path.get(path.expanduser().resolve())

    def find(self, ref: str) -> CatalogEntry | None:
        """Find a dataset by canonical id, `folder:<app>/<id>`, rel path, alias, or stem."""
        wanted = ref
        if wanted.startswith("folder:") and "/" in wanted:
            wanted = wanted.split("/", 1)[1]

        alias_fallback: CatalogEntry | None = None
        for entry in self.entries:
            if entry.dataset_id in (ref, wanted) or entry.rel_path == ref:
                return entry
            if alias_fallback is None and (
                ref in entry.aliases
                or wanted in entry.aliases
                or dataset_stem(entry.path) in (ref, wanted)
            ):
                alias_fallback = entry
        return alias_fallback

    def canonical_id(self, id_or_alias: str) -> str:
        """Map an id or unambiguous alias to its canonical dataset id."""
        return self._canonical_map.get(id_or_alias, id_or_alias)

    def are_aliases(self, ds_a: str, ds_b: str) -> bool:
        """True when `ds_a` and `ds_b` refer to the same unambiguous dataset."""
        if ds_a == ds_b:
            return True
        canon_a = self._canonical_map.get(ds_a)
        return canon_a is not None and canon_a == self._canonical_map.get(ds_b)


@dataclass(frozen=True)
class ResolvedDataset:
    """Single-pass resolved identity, versions, format, and parsed test cases."""

    dataset_id: str
    display_name: str
    aliases: tuple[str, ...]
    format: DatasetFileFormat
    path: Path
    rel_path: str
    dataset_version: str | None
    case_versions: tuple[str, ...]
    test_cases: tuple[Any, ...]
    raw: Any = field(repr=False, compare=False)
    loader_format: LoaderFormat = "agents_cli"
    description: str | None = None
    adk_meta: Mapping[str, Any] = field(default_factory=dict)
    invalid_id_note: str | None = None
    test_cases_error: str | None = None


def _normalize_content(
    raw: Any,
    *,
    default_role: str,
    drop_empty: bool = False,
) -> dict[str, Any] | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        return {"role": default_role, "parts": [{"text": raw}]}
    if not isinstance(raw, Mapping):
        raise click.UsageError(
            f"Expected content object or string, got {type(raw).__name__}."
        )
    parts_raw = raw.get("parts")
    parts: list[dict[str, Any]] = []
    if isinstance(parts_raw, list):
        for part in parts_raw:
            if isinstance(part, Mapping):
                cleaned = {k: v for k, v in part.items() if v is not None}
                if cleaned:
                    parts.append(cleaned)
            elif isinstance(part, str):
                parts.append({"text": part})
    if drop_empty and not parts:
        return None
    role = raw.get("role") or default_role
    return {"role": role, "parts": parts}


def _extract_adk_reference_tool_calls(
    intermediate_data: Any, *, test_case_lib: Any
) -> list[Any] | None:
    """Convert ADK `IntermediateData` or `InvocationEvents` to `ReferenceToolCall`s."""
    if intermediate_data is None:
        return None
    if not isinstance(intermediate_data, Mapping):
        raise click.UsageError(
            "Invalid 'intermediate_data' in evalset invocation: expected JSON object."
        )

    calls: list[Any] = []
    inv_events = _get(intermediate_data, "invocation_events", "invocationEvents")
    if isinstance(inv_events, list):
        for event in inv_events:
            if not isinstance(event, Mapping):
                continue
            content = event.get("content")
            if not isinstance(content, Mapping):
                continue
            for part in content.get("parts") or []:
                if not isinstance(part, Mapping):
                    continue
                fc = _get(part, "function_call", "functionCall")
                if isinstance(fc, Mapping):
                    calls.append(
                        test_case_lib.ReferenceToolCall(
                            name=fc.get("name"),
                            args=dict(fc["args"])
                            if isinstance(fc.get("args"), Mapping)
                            else fc.get("args"),
                        )
                    )
        return calls

    tool_uses = _get(intermediate_data, "tool_uses", "toolUses")
    if isinstance(tool_uses, list):
        for call in tool_uses:
            if not isinstance(call, Mapping):
                continue
            calls.append(
                test_case_lib.ReferenceToolCall(
                    name=call.get("name"),
                    args=dict(call["args"])
                    if isinstance(call.get("args"), Mapping)
                    else call.get("args"),
                )
            )
        return calls

    return []


def _convert_adk_rubrics(raw_rubrics: Any, *, test_case_lib: Any) -> list[Any] | None:
    if not isinstance(raw_rubrics, list) or not raw_rubrics:
        return None
    converted: list[Any] = []
    for idx, raw_item in enumerate(raw_rubrics):
        if not isinstance(raw_item, Mapping):
            continue
        item = cast(Mapping[str, Any], raw_item)
        rubric_id = str(_get(item, "rubric_id", "rubricId", default=f"rubric_{idx}"))
        raw_content = _get(item, "rubric_content", "rubricContent")
        description: str | None = None
        if isinstance(raw_content, Mapping):
            text_prop = _get(
                cast(Mapping[str, Any], raw_content), "text_property", "textProperty"
            )
            if isinstance(text_prop, str):
                description = text_prop
        elif isinstance(item.get("content"), Mapping):
            prop = cast(Mapping[str, Any], item["content"]).get("property")
            if isinstance(prop, Mapping):
                desc_val = cast(Mapping[str, Any], prop).get("description")
                if isinstance(desc_val, str):
                    description = desc_val
        content = (
            test_case_lib.RubricContent(
                property=test_case_lib.RubricProperty(description=description)
            )
            if description is not None
            else None
        )
        converted.append(
            test_case_lib.Rubric(
                rubric_id=rubric_id,
                content=content,
                type=item.get("type"),
                importance=item.get("importance"),
            )
        )
    return converted or None


def _group_rubrics(rubrics: Sequence[Any], *, test_case_lib: Any) -> dict[str, Any]:
    grouped: dict[str, list[Any]] = {}
    for rubric in rubrics:
        key = rubric.type or test_case_lib.UNTYPED_RUBRIC_GROUP
        grouped.setdefault(key, []).append(rubric)
    return {
        group_key: test_case_lib.RubricGroup(group_id=group_key, rubrics=items)
        for group_key, items in grouped.items()
    }


def _parse_user_scenario(raw_scenario: Any, case_id: str, *, test_case_lib: Any) -> Any:
    """Validate and normalize an ADK `conversation_scenario` or RFC-1167 `user_scenario`."""
    if not isinstance(raw_scenario, Mapping):
        raise click.UsageError(
            f"Eval case {case_id!r} 'conversation_scenario' must be an object."
        )
    starting_prompt = _get(raw_scenario, "starting_prompt", "startingPrompt")
    if not isinstance(starting_prompt, str) or not starting_prompt.strip():
        raise click.UsageError(
            f"Eval case {case_id!r} 'conversation_scenario' must contain a non-empty "
            "'starting_prompt'."
        )
    conversation_plan = _get(raw_scenario, "conversation_plan", "conversationPlan")
    if not isinstance(conversation_plan, str) or not conversation_plan.strip():
        raise click.UsageError(
            f"Eval case {case_id!r} 'conversation_scenario' must contain a non-empty "
            "'conversation_plan'."
        )
    raw_persona = _get(raw_scenario, "user_persona", "userPersona")
    user_persona: str | dict[str, Any] | None = None
    if raw_persona is not None:
        if isinstance(raw_persona, str):
            if not raw_persona.strip():
                raise click.UsageError(
                    f"Eval case {case_id!r} 'user_persona' string cannot be empty."
                )
            user_persona = raw_persona.strip()
        elif isinstance(raw_persona, Mapping):
            user_persona = dict(raw_persona)
        else:
            raise click.UsageError(
                f"Eval case {case_id!r} 'user_persona' must be a persona ID string "
                "or object."
            )
    raw_max_turns = _get(raw_scenario, "max_turns", "maxTurns")
    max_turns: int | None = None
    if raw_max_turns is not None:
        if (
            isinstance(raw_max_turns, bool)
            or not isinstance(raw_max_turns, int)
            or (raw_max_turns < 1 and raw_max_turns != -1)
        ):
            raise click.UsageError(
                f"Eval case {case_id!r} 'max_turns' must be an integer >= 1 (or -1)."
            )
        max_turns = raw_max_turns
    return test_case_lib.UserScenario(
        starting_prompt=starting_prompt,
        conversation_plan=conversation_plan,
        user_persona=user_persona,
        max_turns=max_turns,
    )


_SESSION_NORMALIZED_KEYS = frozenset(
    {
        "user_id",
        "userId",
        "session_id",
        "sessionId",
        "state",
        "app_name",
        "appName",
    }
)


def _validate_session_id(value: Any, *, case_id: str, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise click.UsageError(
            f"Eval case {case_id!r} '{field_name}' must be a non-empty string."
        )
    cleaned = value.strip()
    if (
        "/" in cleaned
        or "\\" in cleaned
        or cleaned in {".", ".."}
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
    ):
        raise click.UsageError(
            f"Eval case {case_id!r} '{field_name}' must not contain '/', '\\\\', "
            "path segments ('.', '..'), or control characters."
        )
    return cleaned


def _validate_session_state(
    value: Any, *, case_id: str, field_name: str
) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise click.UsageError(
            f"Eval case {case_id!r} '{field_name}' must be a JSON object."
        )
    return dict(value)


def normalize_case_session(
    raw_case: Mapping[str, Any], *, case_id: str
) -> dict[str, Any] | None:
    """Normalize session fields from `session`, `session_input`, and top-level aliases.

    Merges all three forms into the canonical `TestCase.session` shape
    (`{user_id, session_id, state, app_name}`), with precedence:
    `session.*` > `session_input.*` / `sessionInput.*` > top-level `session_id` /
    `sessionId` and `initial_state` / `initialState`.
    """
    raw_session = raw_case.get("session")
    if raw_session is not None and not isinstance(raw_session, Mapping):
        raise click.UsageError(f"Eval case {case_id!r} 'session' must be a JSON object.")

    raw_session_input = (
        raw_case.get("session_input")
        if raw_case.get("session_input") is not None
        else raw_case.get("sessionInput")
    )
    if raw_session_input is not None and not isinstance(raw_session_input, Mapping):
        raise click.UsageError(
            f"Eval case {case_id!r} 'session_input' must be a JSON object."
        )

    top_sid_raw = (
        raw_case.get("session_id")
        if raw_case.get("session_id") is not None
        else raw_case.get("sessionId")
    )
    top_sid = _validate_session_id(top_sid_raw, case_id=case_id, field_name="session_id")
    top_state_raw = (
        raw_case.get("initial_state")
        if raw_case.get("initial_state") is not None
        else raw_case.get("initialState")
    )
    top_state = _validate_session_state(
        top_state_raw, case_id=case_id, field_name="initial_state"
    )

    input_sid: str | None = None
    input_state: dict[str, Any] | None = None
    input_user_id: Any = None
    input_app_name: Any = None
    if isinstance(raw_session_input, Mapping):
        in_sid_raw = (
            raw_session_input.get("session_id")
            if raw_session_input.get("session_id") is not None
            else raw_session_input.get("sessionId")
        )
        input_sid = _validate_session_id(
            in_sid_raw, case_id=case_id, field_name="session_input.session_id"
        )
        input_state = _validate_session_state(
            raw_session_input.get("state"),
            case_id=case_id,
            field_name="session_input.state",
        )
        input_user_id = _get(raw_session_input, "user_id", "userId")
        input_app_name = _get(raw_session_input, "app_name", "appName")

    sess_sid: str | None = None
    sess_state: dict[str, Any] | None = None
    sess_user_id: Any = None
    sess_app_name: Any = None
    if isinstance(raw_session, Mapping):
        s_sid_raw = (
            raw_session.get("session_id")
            if raw_session.get("session_id") is not None
            else raw_session.get("sessionId")
        )
        sess_sid = _validate_session_id(
            s_sid_raw, case_id=case_id, field_name="session.session_id"
        )
        sess_state = _validate_session_state(
            raw_session.get("state"),
            case_id=case_id,
            field_name="session.state",
        )
        sess_user_id = _get(raw_session, "user_id", "userId")
        sess_app_name = _get(raw_session, "app_name", "appName")

    merged: dict[str, Any] = {}
    if isinstance(raw_session_input, Mapping):
        for k, v in raw_session_input.items():
            if k not in _SESSION_NORMALIZED_KEYS and v is not None:
                merged[str(k)] = v
    if isinstance(raw_session, Mapping):
        for k, v in raw_session.items():
            if k not in _SESSION_NORMALIZED_KEYS and v is not None:
                merged[str(k)] = v

    user_id = sess_user_id if sess_user_id is not None else input_user_id
    app_name = sess_app_name if sess_app_name is not None else input_app_name
    session_id = (
        sess_sid
        if sess_sid is not None
        else (input_sid if input_sid is not None else top_sid)
    )

    merged_state: dict[str, Any] | None = None
    for st in (top_state, input_state, sess_state):
        if st is not None:
            if merged_state is None:
                merged_state = {}
            merged_state.update(st)

    if user_id is not None:
        merged["user_id"] = user_id
    if session_id is not None:
        merged["session_id"] = session_id
    if merged_state is not None:
        merged["state"] = merged_state
    if app_name is not None:
        merged["app_name"] = app_name

    if raw_session is None and raw_session_input is None and not merged:
        return None
    return merged


def _convert_adk_eval_case(
    raw_case: Mapping[str, Any], index: int, *, test_case_lib: Any
) -> Any:
    case_id = str(_get(raw_case, "eval_id", "evalId", default=f"case_{index}"))
    scenario = _get(raw_case, "conversation_scenario", "conversationScenario")
    conversation = raw_case.get("conversation")
    has_conversation = isinstance(conversation, list) and len(conversation) > 0

    if scenario is not None and has_conversation:
        raise click.UsageError(
            f"Eval case {case_id!r} cannot specify both 'conversation' and "
            "'conversation_scenario'."
        )

    user_scenario: Any = None
    agent_turns: list[Any] = []
    ref_turns: list[Any] = []
    has_any_ref = False
    if scenario is not None:
        user_scenario = _parse_user_scenario(
            scenario, case_id, test_case_lib=test_case_lib
        )
    else:
        if not has_conversation:
            raise click.UsageError(
                f"Eval case {case_id!r} must contain a non-empty 'conversation' list "
                "or a 'conversation_scenario'."
            )
        assert isinstance(conversation, list)
        for turn_idx, raw_invocation in enumerate(conversation):
            if not isinstance(raw_invocation, Mapping):
                raise click.UsageError(
                    f"Eval case {case_id!r} conversation[{turn_idx}] must be an object."
                )
            invocation = cast(Mapping[str, Any], raw_invocation)
            user_raw = _get(invocation, "user_content", "userContent")
            user_content = _normalize_content(
                user_raw,
                default_role="user",
                drop_empty=True,
            )
            if user_content is None:
                raise click.UsageError(
                    f"Eval case {case_id!r} conversation[{turn_idx}] "
                    "is missing 'user_content'."
                )
            turn_id = _get(invocation, "invocation_id", "invocationId")
            agent_turns.append(
                test_case_lib.AgentDataTurn(
                    turn_index=turn_idx,
                    turn_id=str(turn_id) if turn_id else f"turn_{turn_idx}",
                    events=[test_case_lib.TurnEvent(author="user", content=user_content)],
                )
            )

            final_resp = _normalize_content(
                _get(invocation, "final_response", "finalResponse"),
                default_role="model",
                drop_empty=True,
            )
            tool_calls = _extract_adk_reference_tool_calls(
                _get(invocation, "intermediate_data", "intermediateData"),
                test_case_lib=test_case_lib,
            )
            turn_rubrics = _convert_adk_rubrics(
                invocation.get("rubrics"), test_case_lib=test_case_lib
            )
            if (
                final_resp is not None
                or tool_calls is not None
                or turn_rubrics is not None
            ):
                has_any_ref = True
            ref_turns.append(
                test_case_lib.ReferenceTurn(
                    response=final_resp,
                    tool_calls=tool_calls,
                    rubrics=turn_rubrics,
                )
            )

    final_state = _get(raw_case, "final_session_state", "finalSessionState")
    if isinstance(final_state, Mapping) and final_state:
        has_any_ref = True

    reference: Any = None
    if has_any_ref:
        if len(ref_turns) == 0:
            reference = test_case_lib.Reference(
                final_state=dict(final_state)
                if isinstance(final_state, Mapping) and final_state
                else None,
            )
        elif len(ref_turns) == 1 and ref_turns[0].rubrics is None:
            reference = test_case_lib.Reference(
                response=ref_turns[0].response,
                tool_calls=ref_turns[0].tool_calls,
                final_state=dict(final_state)
                if isinstance(final_state, Mapping) and final_state
                else None,
            )
        else:
            reference = test_case_lib.Reference(
                turns=ref_turns,
                final_state=dict(final_state)
                if isinstance(final_state, Mapping) and final_state
                else None,
            )

    case_rubrics = _convert_adk_rubrics(
        raw_case.get("rubrics"), test_case_lib=test_case_lib
    )
    rubric_groups = (
        _group_rubrics(case_rubrics, test_case_lib=test_case_lib)
        if case_rubrics
        else None
    )

    normalized_session = normalize_case_session(raw_case, case_id=case_id)
    session: Any = (
        test_case_lib.Session.model_validate(normalized_session)
        if normalized_session is not None
        else None
    )

    metadata: dict[str, Any] | None = None
    creation_ts = _get(raw_case, "creation_timestamp", "creationTimestamp")
    if creation_ts is not None:
        metadata = {"adk": {"creation_timestamp": creation_ts}}

    if len(agent_turns) == 0:
        prompt = None
        agent_data = None
    elif len(agent_turns) == 1:
        prompt = agent_turns[0].events[0].content
        agent_data = None
    else:
        prompt = None
        agent_data = test_case_lib.AgentData(turns=agent_turns)

    return test_case_lib.TestCase(
        eval_case_id=case_id,
        metadata=metadata,
        prompt=prompt,
        agent_data=agent_data,
        reference=reference,
        rubric_groups=rubric_groups,
        session=session,
        user_scenario=user_scenario,
    ).with_version()


def _convert_legacy_eval_case(
    raw_case: Mapping[str, Any], index: int, *, test_case_lib: Any
) -> Any:
    case_id = str(
        _get(raw_case, "eval_case_id", "eval_id", "id", default=f"case_{index}")
    )
    prompt = _normalize_content(raw_case.get("prompt"), default_role="user")
    raw_agent_data = raw_case.get("agent_data")
    agent_data: Any = None
    if isinstance(raw_agent_data, Mapping) and isinstance(
        raw_agent_data.get("turns"), list
    ):
        turns: list[Any] = []
        for idx, raw_turn in enumerate(raw_agent_data["turns"]):
            if not isinstance(raw_turn, Mapping):
                continue
            events: list[Any] = []
            for raw_ev in raw_turn.get("events") or []:
                if not isinstance(raw_ev, Mapping):
                    continue
                author = raw_ev.get("author")
                content = _normalize_content(
                    raw_ev.get("content"),
                    default_role="user" if author in (None, "user") else "model",
                )
                extra_ev = {
                    str(k): v
                    for k, v in raw_ev.items()
                    if k not in ("author", "content") and v is not None
                }
                events.append(
                    test_case_lib.TurnEvent(author=author, content=content, **extra_ev)
                )
            turns.append(
                test_case_lib.AgentDataTurn(
                    turn_index=int(raw_turn.get("turn_index", idx)),
                    turn_id=raw_turn.get("turn_id"),
                    events=events,
                )
            )
        if turns:
            agent_data = test_case_lib.AgentData(turns=turns)

    raw_scenario = _get(
        raw_case, "user_scenario", "conversation_scenario", "conversationScenario"
    )
    user_scenario: Any = None
    if raw_scenario is not None:
        user_scenario = _parse_user_scenario(
            raw_scenario, case_id, test_case_lib=test_case_lib
        )

    if prompt is None and agent_data is None and user_scenario is None:
        raise click.UsageError(
            f"Eval case {case_id!r} is missing both 'prompt' and 'agent_data.turns' "
            "(and no 'user_scenario')."
        )

    raw_ref = raw_case.get("reference")
    reference: Any = None
    if isinstance(raw_ref, Mapping):
        reference = test_case_lib.Reference.model_validate(raw_ref)
    elif isinstance(raw_ref, str):
        reference = test_case_lib.Reference(
            response=_normalize_content(raw_ref, default_role="model")
        )

    normalized_session = normalize_case_session(raw_case, case_id=case_id)
    session = (
        test_case_lib.Session.model_validate(normalized_session)
        if normalized_session is not None
        else None
    )

    raw_rubric_groups = raw_case.get("rubric_groups")
    rubric_groups: dict[str, Any] | None = None
    if isinstance(raw_rubric_groups, Mapping):
        rubric_groups = {
            str(group_key): test_case_lib.RubricGroup.model_validate(group_val)
            for group_key, group_val in raw_rubric_groups.items()
            if isinstance(group_val, Mapping)
        } or None

    raw_metadata = raw_case.get("metadata")
    metadata = dict(raw_metadata) if isinstance(raw_metadata, Mapping) else None

    handled_keys = {
        "eval_case_id",
        "eval_id",
        "id",
        "case_version",
        "prompt",
        "agent_data",
        "reference",
        "rubric_groups",
        "session",
        "session_input",
        "sessionInput",
        "session_id",
        "sessionId",
        "initial_state",
        "initialState",
        "metadata",
        "user_scenario",
        "conversation_scenario",
        "conversationScenario",
    }
    extra_fields = {
        str(k): v for k, v in raw_case.items() if k not in handled_keys and v is not None
    }

    return test_case_lib.TestCase(
        eval_case_id=case_id,
        metadata=metadata,
        prompt=prompt,
        agent_data=agent_data,
        reference=reference,
        rubric_groups=rubric_groups,
        session=session,
        user_scenario=user_scenario,
        **extra_fields,
    ).with_version()


def _convert_legacy_invocation_dict(
    raw_inv: Mapping[str, Any],
    *,
    context: str,
) -> dict[str, Any]:
    """Convert one legacy ADK `{query, expected_tool_use, reference}` turn to an Invocation dict."""
    query = raw_inv.get("query")
    if not isinstance(query, str) or not query.strip():
        raise click.UsageError(
            f"Legacy ADK eval entry {context} is missing a non-empty 'query' string."
        )
    invocation: dict[str, Any] = {
        "user_content": {"role": "user", "parts": [{"text": query}]},
    }
    raw_ref = raw_inv.get("reference")
    if isinstance(raw_ref, str):
        if raw_ref:
            invocation["final_response"] = {
                "role": "model",
                "parts": [{"text": raw_ref}],
            }
    elif isinstance(raw_ref, Mapping):
        invocation["final_response"] = dict(raw_ref)
    elif raw_ref is not None:
        raise click.UsageError(
            f"Legacy ADK eval entry {context} has invalid 'reference': expected string or object."
        )

    intermediate_data: dict[str, Any] = {}
    raw_tools = raw_inv.get("expected_tool_use")
    if raw_tools is not None:
        if not isinstance(raw_tools, list):
            raise click.UsageError(
                f"Legacy ADK eval entry {context} has invalid 'expected_tool_use': expected a list."
            )
        tool_uses: list[dict[str, Any]] = []
        for t_idx, tool_item in enumerate(raw_tools):
            if not isinstance(tool_item, Mapping):
                raise click.UsageError(
                    f"Legacy ADK eval entry {context} expected_tool_use[{t_idx}] must be an object."
                )
            tool_map = cast(Mapping[str, Any], tool_item)
            tool_name = _get(tool_map, "tool_name", "name")
            if not isinstance(tool_name, str) or not tool_name:
                raise click.UsageError(
                    f"Legacy ADK eval entry {context} expected_tool_use[{t_idx}] is missing 'tool_name'."
                )
            tool_args = _get(tool_map, "tool_input", "args", default={})
            if tool_args is not None and not isinstance(tool_args, Mapping):
                raise click.UsageError(
                    f"Legacy ADK eval entry {context} expected_tool_use[{t_idx}] 'tool_input' must be an object."
                )
            tool_uses.append(
                {
                    "name": tool_name,
                    "args": dict(tool_args) if isinstance(tool_args, Mapping) else {},
                }
            )
        intermediate_data["tool_uses"] = tool_uses

    raw_inter_resps = raw_inv.get("expected_intermediate_agent_responses")
    if isinstance(raw_inter_resps, list) and raw_inter_resps:
        intermediate_data["intermediate_responses"] = raw_inter_resps

    if intermediate_data:
        invocation["intermediate_data"] = intermediate_data
    return invocation


def normalize_adk_list_cases(
    raw: Sequence[Any],
    *,
    dataset_path: Path,
) -> list[Mapping[str, Any]]:
    """Normalize a JSON-array ADK dataset into standard ADK `EvalCase`-shaped dicts.

    Supports all three ADK JSON-array conventions:
    1. Modern ADK `EvalCase` objects (`[{"eval_id": ..., "conversation": [...]}]`).
    2. Legacy v0 `*.evalset.json` objects (`[{"name": ..., "data": [{"query": ...}], ...}]`).
    3. Legacy v0 `*.test.json` invocation arrays (`[{"query": ..., "expected_tool_use": [...], "reference": ...}]`).
    """
    if not raw:
        raise click.UsageError(
            f"Dataset {dataset_path} must contain a non-empty list of eval cases."
        )
    if not all(isinstance(item, Mapping) for item in raw):
        raise click.UsageError(
            f"Dataset {dataset_path} list entries must be JSON objects."
        )
    items = [cast(Mapping[str, Any], item) for item in raw]

    if all(_is_legacy_adk_invocation_item(item) for item in items):
        has_explicit_ids = any(
            _nonempty_str(_get(item, "eval_id", "evalId", "eval_case_id", "id"))
            is not None
            for item in items
        )
        if has_explicit_ids:
            cases: list[Mapping[str, Any]] = []
            for idx, item in enumerate(items):
                case_id = (
                    _nonempty_str(_get(item, "eval_id", "evalId", "eval_case_id", "id"))
                    or f"case_{idx}"
                )
                case_doc: dict[str, Any] = {
                    "eval_id": case_id,
                    "conversation": [
                        _convert_legacy_invocation_dict(item, context=f"[{idx}]")
                    ],
                }
                raw_sess = _get(item, "session_input", "sessionInput", "initial_session")
                if isinstance(raw_sess, Mapping) and raw_sess:
                    case_doc["session_input"] = dict(raw_sess)
                cases.append(case_doc)
            return cases

        return [
            {
                "eval_id": dataset_stem(dataset_path),
                "conversation": [
                    _convert_legacy_invocation_dict(item, context=f"[{idx}]")
                    for idx, item in enumerate(items)
                ],
            }
        ]

    if all(_is_legacy_adk_evalset_item(item) for item in items):
        cases = []
        for idx, item in enumerate(items):
            raw_data = item.get("data")
            if not isinstance(raw_data, list) or not raw_data:
                raise click.UsageError(
                    f"Legacy ADK eval entry [{idx}] in {dataset_path} must contain a non-empty 'data' list."
                )
            if not all(isinstance(turn, Mapping) for turn in raw_data):
                raise click.UsageError(
                    f"Legacy ADK eval entry [{idx}] 'data' in {dataset_path} must contain JSON objects."
                )
            case_id = (
                _nonempty_str(_get(item, "eval_id", "evalId", "name")) or f"case_{idx}"
            )
            v0_case_doc: dict[str, Any] = {
                "eval_id": case_id,
                "conversation": [
                    _convert_legacy_invocation_dict(
                        cast(Mapping[str, Any], turn),
                        context=f"[{idx}].data[{t_idx}]",
                    )
                    for t_idx, turn in enumerate(raw_data)
                ],
            }
            raw_sess = _get(item, "session_input", "sessionInput", "initial_session")
            if isinstance(raw_sess, Mapping) and raw_sess:
                v0_case_doc["session_input"] = dict(raw_sess)
            cases.append(v0_case_doc)
        return cases

    if any(_is_adk_eval_case_mapping(item) for item in items):
        return items

    raise click.UsageError(
        f"Dataset {dataset_path} list entries must use ADK EvalCase ('conversation') "
        "or legacy ADK ('query' or 'data') format."
    )


def _parse_test_cases(
    raw: Any,
    *,
    dataset_path: Path,
    test_case_lib: Any,
) -> tuple[LoaderFormat, str | None, dict[str, Any], list[Any]]:
    """Parse a JSON object or list dataset into normalized `TestCase` records with `case_version`."""
    if isinstance(raw, list):
        if not raw:
            raise click.UsageError(
                f"Dataset {dataset_path} must contain a non-empty list of eval cases."
            )
        if not all(isinstance(item, Mapping) for item in raw):
            raise click.UsageError(
                f"Dataset {dataset_path} list entries must be JSON objects."
            )
        if _is_adk_list_payload(raw):
            normalized = normalize_adk_list_cases(raw, dataset_path=dataset_path)
            cases = [
                _convert_adk_eval_case(item, i, test_case_lib=test_case_lib)
                for i, item in enumerate(normalized)
            ]
            return "adk_evalset", None, {}, cases
        cases = [
            _convert_legacy_eval_case(
                cast(Mapping[str, Any], item), i, test_case_lib=test_case_lib
            )
            for i, item in enumerate(raw)
        ]
        return "agents_cli", None, {}, cases

    if not isinstance(raw, Mapping):
        raise click.UsageError(
            f"Dataset file {dataset_path} must be a JSON object or list."
        )

    source_format = _detect_content_loader_format(raw)
    raw_cases = _get(raw, "eval_cases", "evalCases")
    if not isinstance(raw_cases, list) or not raw_cases:
        raise click.UsageError(
            f"Dataset {dataset_path} must contain a non-empty 'eval_cases' list."
        )

    if source_format == "adk_evalset":
        description = raw.get("description")
        adk_meta: dict[str, Any] = {}
        if raw.get("name"):
            adk_meta["name"] = raw["name"]
        creation_ts = _get(raw, "creation_timestamp", "creationTimestamp")
        if creation_ts is not None:
            adk_meta["creation_timestamp"] = creation_ts
        cases = [
            _convert_adk_eval_case(
                cast(Mapping[str, Any], item), i, test_case_lib=test_case_lib
            )
            for i, item in enumerate(raw_cases)
            if isinstance(item, Mapping)
        ]
    else:
        raw_meta = raw.get("metadata")
        meta_desc = raw_meta.get("description") if isinstance(raw_meta, Mapping) else None
        description = raw.get("description") or meta_desc
        adk_meta = {}
        cases = [
            _convert_legacy_eval_case(
                cast(Mapping[str, Any], item), i, test_case_lib=test_case_lib
            )
            for i, item in enumerate(raw_cases)
            if isinstance(item, Mapping)
        ]

    return source_format, (str(description) if description else None), adk_meta, cases


def _compute_raw_fallback_versions(
    raw: Any, *, ids_lib: Any
) -> tuple[str | None, tuple[str, ...]]:
    """Fallback sha256 versions for RFC `cases`, raw lists, or `conversation_scenario`."""
    raw_cases: list[Any] | None = None
    if isinstance(raw, list):
        raw_cases = raw
    elif isinstance(raw, Mapping):
        for key in ("cases", "eval_cases", "evalCases"):
            candidate = raw.get(key)
            if isinstance(candidate, list):
                raw_cases = candidate
                break
    if raw_cases is None:
        return None, ()

    by_id: dict[str, str] = {}
    per_case: list[str] = []
    for idx, item in enumerate(raw_cases):
        if not isinstance(item, Mapping):
            continue
        case_map: dict[str, Any] = {str(k): v for k, v in item.items()}
        raw_cid = (
            case_map.get("eval_case_id") or case_map.get("eval_id") or case_map.get("id")
        )
        cid = (
            str(raw_cid).strip()
            if isinstance(raw_cid, str) and raw_cid.strip()
            else f"case_{idx}"
        )
        try:
            cv = ids_lib.case_version(case_map)
        except ValueError:
            continue
        by_id[cid] = cv
        per_case.append(cv)

    return ids_lib.dataset_version(by_id), tuple(per_case)


def resolve_dataset_file(
    path: Path,
    *,
    catalog: DatasetCatalog | None = None,
) -> ResolvedDataset:
    """Resolve one dataset file's identity, aliases, format, versions, and test cases.

    When `catalog` is provided and contains `path`, reuses its cached JSON and
    repo-disambiguated identity without re-reading disk or re-scanning the repo.
    When `catalog` is omitted, infers the repo root to apply the same duplicate-ID
    disambiguation as `eval dataset list`.
    """
    # Lazy import keeps CLI cold startup fast when eval is not invoked.
    from google.agent_eval import ids
    from google.agent_eval import test_case as test_case_lib

    resolved = path.expanduser().resolve()
    entry = catalog.entry_for_path(resolved) if catalog is not None else None

    if entry is not None:
        raw = entry._raw
        dataset_id = entry.dataset_id
        display_name = entry.display_name
        aliases = entry.aliases
        fmt = entry.format
        rel_path = entry.rel_path
        invalid_id_note = entry.invalid_id_note
    else:
        if not resolved.is_file():
            raise click.UsageError(f"Dataset file not found: {path}")
        try:
            raw = json.loads(resolved.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise InvalidDatasetJsonError(path, resolved, exc) from exc

        fmt = detect_dataset_format(raw, path=resolved)
        is_adk = fmt == "adk-evalset"
        single_info = _resolve_single_identity(resolved, raw, is_adk_evalset=is_adk)
        dataset_id = single_info.dataset_id
        display_name = single_info.display_name
        aliases = tuple(a for a in single_info.aliases if a != dataset_id)
        invalid_id_note = single_info.invalid_id_note

        if catalog is not None:
            rel_path = (
                resolved.relative_to(catalog.repo_root).as_posix()
                if _is_within(resolved, catalog.repo_root)
                else str(resolved)
            )
        else:
            eff_root, eff_cfg = infer_repo_root_for_dataset_path(resolved)
            rel_path = (
                resolved.relative_to(eff_root).as_posix()
                if _is_within(resolved, eff_root)
                else str(resolved)
            )
            discovered = _discover_dataset_files(eff_root, eff_cfg)
            if any(item.path == resolved for item in discovered):
                if len(discovered) > 1:
                    inferred_catalog = DatasetCatalog._from_discovered(
                        eff_root,
                        discovered,
                        preloaded={resolved: raw},
                    )
                    inferred_entry = inferred_catalog.entry_for_path(resolved)
                    if inferred_entry is not None:
                        dataset_id = inferred_entry.dataset_id
                        display_name = inferred_entry.display_name
                        aliases = inferred_entry.aliases
                        rel_path = inferred_entry.rel_path
                        invalid_id_note = inferred_entry.invalid_id_note

    if isinstance(raw, Mapping):
        loader_format: LoaderFormat = _detect_content_loader_format(raw)
    elif isinstance(raw, list) and _is_adk_list_payload(raw):
        loader_format = "adk_evalset"
    else:
        loader_format = "agents_cli"
    description: str | None = None
    adk_meta: dict[str, Any] = {}
    test_cases: tuple[Any, ...] = ()
    test_cases_error: str | None = None
    dataset_version: str | None = None
    case_versions: tuple[str, ...] = ()

    try:
        loader_format, description, adk_meta, parsed_cases = _parse_test_cases(
            raw,
            dataset_path=path,
            test_case_lib=test_case_lib,
        )
        test_cases = tuple(parsed_cases)
        all_versions = {
            case.eval_case_id: case.case_version
            for case in parsed_cases
            if case.case_version is not None
        }
        dataset_version = ids.dataset_version(all_versions)
        case_versions = tuple(
            case.case_version or ids.case_version(case.model_dump(mode="json"))
            for case in parsed_cases
        )
    except click.ClickException as exc:
        test_cases_error = exc.message
        dataset_version, case_versions = _compute_raw_fallback_versions(raw, ids_lib=ids)
    except ValueError as exc:
        test_cases_error = str(exc)
        dataset_version, case_versions = _compute_raw_fallback_versions(raw, ids_lib=ids)

    return ResolvedDataset(
        dataset_id=dataset_id,
        display_name=display_name,
        aliases=aliases,
        format=fmt,
        path=resolved,
        rel_path=rel_path,
        dataset_version=dataset_version,
        case_versions=case_versions,
        test_cases=test_cases,
        raw=raw,
        loader_format=loader_format,
        description=description,
        adk_meta=adk_meta,
        invalid_id_note=invalid_id_note,
        test_cases_error=test_cases_error,
    )
