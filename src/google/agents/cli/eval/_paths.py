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

"""Canonical paths and file-name conventions for the eval module.

Single source of truth so eval commands stay consistent. Lifecycle stages:

  Stage 1 — eval cases ready for inference. Each case may use either:
      (a) a top-level ``prompt`` field (single user message), OR
      (b) ``agent_data`` whose turns end with a user message (continued
          conversation; ``eval generate`` appends the next agent
          response — the "N+1" pattern).
      Both shapes are valid input to ``eval generate``.
      Default location:  tests/eval/datasets/*.json or
                         eval/datasets/*.json (first match wins).
      Consumed by:       ``eval generate``
      Produced by:       scaffold (and, in future, ``eval dataset
                         synthesize`` when given a seed).

  Stage 2 — populated traces (eval cases with completed ``agent_data``,
            i.e. agent responses + tool calls already filled in):
      artifacts/traces/traces_<ts>.json
      Consumed by:  ``eval grade``
      Produced by:  ``eval generate``, ``eval dataset synthesize``.

  Stage 3 — graded results (scored evaluation):
      artifacts/grade_results/
      Consumed by:  ``eval analyze``
      Produced by:  ``eval grade``.

All four file kinds share the SDK type ``agentplatform.types.EvaluationDataset``
as a container, but they are NOT interchangeable: the populated fields
differ by stage.
"""

from __future__ import annotations

import datetime
import os
from pathlib import Path

from google.agents.cli._click import resolve_caller_path
from google.agents.cli.eval._config import DEFAULT_EVAL_CONFIGS as _CONFIG_CANDIDATES

# ---------------------------------------------------------------------------
# Top-level output directory (under the user's project root).
# ---------------------------------------------------------------------------

ARTIFACTS_DIR = "artifacts"

# ---------------------------------------------------------------------------
# Subdirectories under ARTIFACTS_DIR.
# ---------------------------------------------------------------------------

# Stage 2 — populated traces.
TRACES_SUBDIR = "traces"

# Stage 3 — graded results.
GRADE_RESULTS_SUBDIR = "grade_results"

# Run bundles.
RUNS_SUBDIR = "runs"

# Saved experiments.
EXPERIMENTS_SUBDIR = "experiments"

# Append-only trajectory labels (outside run bundles, #921).
LABELS_SUBDIR = "labels"
HUMAN_LABELS_SUBDIR = "human"
EXTERNAL_LABELS_SUBDIR = "external"

# ---------------------------------------------------------------------------
# Canonical file-name prefixes (a timestamp + ".json" gets appended).
# ---------------------------------------------------------------------------

# Stage 2 file prefix. Same value as ``TRACES_SUBDIR`` by coincidence;
# the two constants exist because they play different roles at the call
# site (directory name vs. file-name prefix).
TRACES_FILE_PREFIX = "traces"

# ---------------------------------------------------------------------------
# Scaffolded inputs (under the user's project root).
# ---------------------------------------------------------------------------

# Stage 1 defaults — the dataset files scaffolded by ``agents-cli create``,
# in lookup order (first match wins). ``tests/eval`` is the Python convention;
# Go keeps tests next to the code, so it uses a top-level ``eval`` instead.
DEFAULT_INPUT_DATASETS = [
    "tests/eval/datasets/basic-dataset.json",
    "eval/datasets/basic-dataset.json",
]

# Stage 3 default — the eval config scaffolded by ``agents-cli create``, in
# lookup order (first match wins). ``tests/eval`` is the Python convention; Go
# keeps tests next to the code, so it uses a top-level ``eval`` instead. Mirrors
# ``DEFAULT_INPUT_DATASETS`` so ``eval grade`` resolves its default the same,
# language-agnostic way ``eval generate`` resolves its dataset.
DEFAULT_EVAL_CONFIGS = list(_CONFIG_CANDIDATES)


def timestamp() -> str:
    """Return the canonical timestamp suffix used in default filenames."""
    return datetime.datetime.now().strftime("%Y%m%d_%H%M%S")


def timestamped_artifact_path(directory: Path, prefix: str, ext: str = "json") -> Path:
    """Return ``{directory}/{prefix}_<ts>.{ext}``, creating ``directory``.

    Low-level helper used by eval commands that write a fresh, timestamped
    artifact file. Callers compose ``directory`` themselves so this helper
    works for both project-root-relative paths (e.g. ``project_root /
    ARTIFACTS_DIR / TRACES_SUBDIR``) and cwd-relative paths (e.g.
    ``Path(ARTIFACTS_DIR)``).
    """
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"{prefix}_{timestamp()}.{ext}"


def resolve_relative_dataset_path(
    raw_path: str | Path,
    *,
    directory: Path | None = None,
    project_root: Path | None = None,
) -> Path:
    """Resolve a relative dataset path against ``-C/--directory``, ``project_root``, and cwd.

    When ``directory`` is given, checks ``directory`` and ``project_root`` before
    caller cwd so ``-C ../other-agent -d tests/eval/datasets/basic-dataset.json``
    targets ``other-agent`` rather than a same-named file in the caller's repo.
    """
    candidate = Path(raw_path)
    if candidate.is_absolute():
        return candidate
    if directory is not None:
        for base in (directory, project_root):
            if base is not None and (base / candidate).exists():
                return (base / candidate).resolve()
        return resolve_caller_path(candidate, Path.cwd(), fallback_dir=directory)
    fallback = (
        project_root
        if project_root is not None and (project_root / candidate).exists()
        else None
    )
    return resolve_caller_path(candidate, Path.cwd(), fallback_dir=fallback)


def resolve_input_dataset(project_root: Path, dataset: str | None) -> str | None:
    """The dataset to run inference over: the flag, else the scaffolded default.

    When no ``dataset`` is given, each path in ``DEFAULT_INPUT_DATASETS`` is
    tried in order and the first that exists is returned (first match wins).

    None means neither was available, which callers report as a usage error.
    """
    if dataset:
        return dataset
    for candidate in DEFAULT_INPUT_DATASETS:
        path = project_root / candidate
        if path.exists():
            return str(path)
    return None


def default_traces_path(project_root: Path) -> Path:
    """Return the default stage-2 traces output path.

    Form: ``{project_root}/{ARTIFACTS_DIR}/{TRACES_SUBDIR}/traces_<ts>.json``.

    Creates the parent directory tree if it does not exist.
    """
    return timestamped_artifact_path(
        project_root / ARTIFACTS_DIR / TRACES_SUBDIR, TRACES_FILE_PREFIX
    )


def resolve_output_path(
    project_root: Path,
    user_value: str | None,
    *,
    default_dir: Path,
    prefix: str,
    ext: str = "json",
) -> Path:
    """Resolve a user-supplied ``--output`` value to a concrete file path.

    Semantics (shared by ``eval generate`` and ``eval dataset synthesize``):

      * ``user_value is None`` -> ``{default_dir}/{prefix}_<ts>.{ext}``;
        ``default_dir`` is created if missing.
      * ``user_value`` is an existing directory, or ends with ``/`` or
        ``os.sep`` -> a timestamped file is written inside it (the
        directory is created if missing).
      * Otherwise ``user_value`` is treated as a file path. Relative paths
        are anchored at ``project_root``.

    Returns:
        Resolved output file path.
    """
    if not user_value:
        return timestamped_artifact_path(default_dir, prefix, ext)
    has_trailing_sep = user_value.endswith(("/", os.sep))
    output_path = Path(user_value)
    if not output_path.is_absolute():
        output_path = project_root / output_path
    if has_trailing_sep:
        output_path.mkdir(parents=True, exist_ok=True)
    if output_path.is_dir():
        return output_path / f"{prefix}_{timestamp()}.{ext}"
    return output_path


def default_traces_dir(project_root: Path) -> Path:
    """Return the default stage-2 traces *directory* (not a file path).

    Form: ``{project_root}/{ARTIFACTS_DIR}/{TRACES_SUBDIR}``.

    Use this when callers want the directory to scan for existing trace
    files (e.g. ``eval grade`` resolving its default ``--traces``). To
    write a fresh timestamped trace file inside it, use
    ``default_traces_path`` instead.

    Does NOT create the directory.
    """
    return project_root / ARTIFACTS_DIR / TRACES_SUBDIR


def default_grade_results_dir(project_root: Path) -> Path:
    """Return the default stage-3 results directory.

    Form: ``{project_root}/{ARTIFACTS_DIR}/{GRADE_RESULTS_SUBDIR}``.

    Does NOT create the directory; ``eval grade`` does that itself when
    it knows it is going to write.
    """
    return project_root / ARTIFACTS_DIR / GRADE_RESULTS_SUBDIR


def default_eval_config(project_root: Path) -> Path:
    """The scaffolded eval config to grade against; first match wins.

    Each path in ``DEFAULT_EVAL_CONFIGS`` is tried in order and the first that
    exists is returned, so a Python (``tests/eval``) and a Go (top-level
    ``eval``) project each resolve their own config without a ``--config`` flag.

    When none exist, the first candidate is returned as a stable fallback.
    ``eval grade`` passes this same value as its ``default_config_path``, which
    makes a missing default tolerated (it falls through to the ``--metrics``
    requirement) rather than raising "Configuration file not found".

    Does NOT create the file.
    """
    for candidate in DEFAULT_EVAL_CONFIGS:
        path = project_root / candidate
        if path.exists():
            return path
    return project_root / DEFAULT_EVAL_CONFIGS[0]


_EVALSET_SKIP_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        "node_modules",
        "artifacts",
        ".adk",
        ".pytest_cache",
        "dist",
        "build",
        "target",
    }
)


def discover_evalset_files(workspace_root: Path) -> list[Path]:
    """Discover `*.evalset.json` files under `workspace_root` in deterministic order."""
    seen: set[Path] = set()
    found: list[Path] = []

    def _add(candidate: Path) -> None:
        resolved = candidate.resolve()
        if resolved not in seen and resolved.is_file():
            seen.add(resolved)
            found.append(resolved)

    if not workspace_root.is_dir():
        return found

    for top_file in sorted(workspace_root.glob("*.evalset.json")):
        _add(top_file)

    for candidate in sorted(workspace_root.rglob("*.evalset.json")):
        rel_parts = candidate.relative_to(workspace_root).parts
        skip = any(p.startswith(".") or p in _EVALSET_SKIP_DIRS for p in rel_parts)
        if skip:
            continue
        _add(candidate)

    return found


def resolve_default_bundle_dataset(workspace_root: Path) -> str | None:
    """Resolve default dataset (`basic-dataset.json` or sole `*.evalset.json`).

    Raises `click.UsageError` when no scaffolded dataset exists and multiple
    `*.evalset.json` files are present so callers never pick an arbitrary file.
    """
    import click

    scaffolded = resolve_input_dataset(workspace_root, None)
    if scaffolded is not None:
        return scaffolded

    evalsets = discover_evalset_files(workspace_root)
    if len(evalsets) == 1:
        return str(evalsets[0])
    if len(evalsets) > 1:
        rels = ", ".join(p.relative_to(workspace_root).as_posix() for p in evalsets[:5])
        more = f" (and {len(evalsets) - 5} more)" if len(evalsets) > 5 else ""
        raise click.UsageError(
            f"Multiple *.evalset.json files found in {workspace_root} ({rels}{more}). "
            "Specify -d/--dataset PATH."
        )
    return None
