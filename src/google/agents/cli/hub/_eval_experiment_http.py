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

"""Shared request validation and CLI error mapping for saved experiment Hub routes."""

from __future__ import annotations

from typing import Any

from google.agents.cli._json_output import CommandError
from google.agents.cli.eval._experiments import (
    validate_existing_experiment_id,
    validate_experiment_id,
)
from google.agents.cli.hub.api import ApiResponse, cli_response
from google.agents.cli.hub.runner import CliResult, ParamError, id_param, text_param

MAX_RUN_IDS = 50


def validate_experiment_text(
    value: Any, field: str, *, allow_null: bool = False
) -> str | None:
    """Validate a free-text experiment field (non-empty string, optionally null)."""
    if value is None and allow_null:
        return None
    if not isinstance(value, str):
        expected = "a non-empty string or null" if allow_null else "a non-empty string"
        raise ParamError(f"{field} must be {expected}.")
    text_param(value, field)
    return text_param(value.strip(), field)


def validate_run_ids(raw_runs: Any) -> list[str]:
    """Validate a non-empty bounded list of run IDs."""
    if not isinstance(raw_runs, list) or not raw_runs:
        raise ParamError("run_ids must be a non-empty list of run IDs.")
    if len(raw_runs) > MAX_RUN_IDS:
        raise ParamError(f"run_ids must contain at most {MAX_RUN_IDS} run IDs.")
    run_ids: list[str] = []
    for item in raw_runs:
        if not isinstance(item, str):
            raise ParamError("run_ids items must be strings.")
        run_ids.append(id_param(item, "run_ids"))
    return run_ids


def require_experiment_id_param(raw: Any, field: str = "experiment_id") -> str:
    """Validate a new experiment ID slug via `eval._experiments.validate_experiment_id`."""
    if not isinstance(raw, str):
        raise ParamError(f"{field} must be a string.")
    try:
        return validate_experiment_id(raw)
    except CommandError as exc:
        raise ParamError(exc.message) from exc


def require_existing_experiment_id_param(raw: Any, field: str = "experiment_id") -> str:
    """Validate an existing experiment ID slug (permissive for legacy files)."""
    if not isinstance(raw, str):
        raise ParamError(f"{field} must be a string.")
    try:
        return validate_existing_experiment_id(raw)
    except CommandError as exc:
        raise ParamError(exc.message) from exc


def experiment_id_argv(
    subcommand: str, experiment_id: str, flags: list[str]
) -> list[str]:
    """Build `eval experiment <subcommand>` argv, guarding leading-dash legacy IDs with `--`."""
    if experiment_id.startswith("-"):
        return ["eval", "experiment", subcommand, *flags, "--", experiment_id]
    return ["eval", "experiment", subcommand, experiment_id, *flags]


def validate_optional_experiment_id(raw: Any, field: str = "experiment_id") -> str | None:
    """Validate an optional experiment ID slug (null or valid experiment ID)."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ParamError(f"{field} must be a string or null.")
    return require_experiment_id_param(raw, field)


def validate_optional_id(raw: Any, field: str) -> str | None:
    """Validate an optional string ID field (null or valid `id_param`)."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ParamError(f"{field} must be a string or null.")
    return id_param(raw, field)


def experiment_cli_response(
    command_label: str,
    result: CliResult,
    *,
    success_status: int = 200,
) -> ApiResponse:
    """Convert an `eval experiment` CLI result to an HTTP response."""
    return cli_response(
        (),
        result,
        success_status=success_status,
        command_label=command_label,
        usage_message="Invalid experiment parameters.",
    )
