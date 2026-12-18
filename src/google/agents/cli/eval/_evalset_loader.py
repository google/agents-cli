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

"""Run-bundle dataset loader backed by `eval._dataset_catalog`."""

from __future__ import annotations

import fnmatch
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import click

from google.agents.cli.eval._dataset_catalog import (
    DatasetCatalog,
    InvalidDatasetJsonError,
    LoaderFormat,
    resolve_dataset_file,
)

DatasetFormat = LoaderFormat


@dataclass(frozen=True)
class LoadedDataset:
    """A normalized dataset ready for Run Bundle inference and grading."""

    dataset_id: str
    display_name: str
    path: Path
    source_format: DatasetFormat
    test_case_file: Any
    dataset_version: str
    selected_case_ids: tuple[str, ...] | None = None

    @property
    def cases(self) -> list[Any]:
        return list(self.test_case_file.test_cases)


def _filter_cases(
    cases: Sequence[Any], case_filters: Sequence[str]
) -> tuple[list[Any], tuple[str, ...] | None]:
    if not case_filters:
        return list(cases), None
    matched = [
        case
        for case in cases
        if any(
            fnmatch.fnmatchcase(case.eval_case_id, pattern) for pattern in case_filters
        )
    ]
    if not matched:
        available = ", ".join(c.eval_case_id for c in cases[:10])
        suffix = f" (and {len(cases) - 10} more)" if len(cases) > 10 else ""
        raise click.UsageError(
            f"No eval cases matched --case {list(case_filters)!r}. "
            f"Available cases: {available}{suffix}."
        )
    return matched, tuple(c.eval_case_id for c in matched)


def resolve_dataset_ref(
    raw_ref: str,
    *,
    directory: Path | None,
    catalog: DatasetCatalog,
) -> Path:
    """Resolve a `-d/--dataset` file path or catalog dataset ID / alias to a file path."""
    candidate = Path(raw_ref).expanduser()
    if candidate.is_absolute():
        return candidate
    if directory is not None:
        dir_candidate = directory / candidate
        if dir_candidate.is_file():
            return dir_candidate
        repo_candidate = catalog.repo_root / candidate
        if repo_candidate.is_file():
            return repo_candidate
    if candidate.is_file():
        return candidate
    if directory is None:
        repo_candidate = catalog.repo_root / candidate
        if repo_candidate.is_file():
            return repo_candidate
    entry = catalog.find(raw_ref)
    if entry is not None:
        return entry.path
    if directory is not None:
        return directory / candidate
    return candidate


def load_dataset(
    dataset_path: Path,
    *,
    case_filters: Sequence[str] = (),
    catalog: DatasetCatalog | None = None,
) -> LoadedDataset:
    """Load an ADK `*.evalset.json` or legacy agents-cli dataset JSON file."""
    # Lazy import keeps CLI cold startup fast when eval is not invoked.
    from google.agent_eval import test_case as test_case_lib

    try:
        resolved = resolve_dataset_file(dataset_path, catalog=catalog)
    except InvalidDatasetJsonError as exc:
        raise click.UsageError(exc.message) from exc.cause
    if resolved.test_cases_error is not None:
        raise click.UsageError(resolved.test_cases_error)
    assert resolved.dataset_version is not None

    filtered_cases, selected_ids = _filter_cases(resolved.test_cases, case_filters)
    test_case_file = test_case_lib.TestCaseFile(
        metadata=test_case_lib.FileMetadata(
            name=resolved.dataset_id,
            description=resolved.description,
            adk=dict(resolved.adk_meta) or None,
        ),
        test_cases=filtered_cases,
    )
    return LoadedDataset(
        dataset_id=resolved.dataset_id,
        display_name=resolved.display_name,
        path=resolved.path,
        source_format=resolved.loader_format,
        test_case_file=test_case_file,
        dataset_version=resolved.dataset_version,
        selected_case_ids=selected_ids,
    )
