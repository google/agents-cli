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

"""Shared request validation and CLI error mapping for trajectory label Hub routes."""

from __future__ import annotations

import math
import re
from typing import Any

from google.agents.cli._json_output import CommandError
from google.agents.cli._text import FREE_TEXT_CONTROL_CHARS
from google.agents.cli.eval._annotations import (
    MAX_REASON_LENGTH,
    VALID_ROLES,
    VALID_VERDICTS,
    resolve_label_key,
    validate_tags,
)
from google.agents.cli.hub.api import ApiResponse, cli_response
from google.agents.cli.hub.runner import (
    CliResult,
    ParamError,
    id_param,
    name_param,
    text_param,
)

MAX_LABEL_TAGS = 50
_NON_NEG_INT_RE = re.compile(r"^[0-9]+$")


def validate_non_neg_int_query(raw: str, field: str) -> int:
    """Validate a non-negative integer query parameter."""
    if not _NON_NEG_INT_RE.fullmatch(raw):
        raise ParamError(f"{field} must be a non-negative integer.")
    return int(raw)


def validate_bool_query(raw: str, field: str) -> bool:
    """Validate a boolean query parameter (`1`, `0`, `true`, `false`)."""
    lowered = raw.strip().lower()
    if lowered in ("1", "true"):
        return True
    if lowered in ("0", "false"):
        return False
    raise ParamError(f"{field} must be '1', '0', 'true', or 'false'.")


def validate_required_text(raw: Any, field: str) -> str:
    """Validate a required trimmed single-line text field."""
    if not isinstance(raw, str):
        raise ParamError(f"{field} must be a non-empty string.")
    text_param(raw, field)
    return text_param(raw.strip(), field)


def validate_optional_text(raw: Any, field: str) -> str | None:
    """Validate an optional trimmed single-line text field."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ParamError(f"{field} must be a non-empty string or null.")
    text_param(raw, field)
    return text_param(raw.strip(), field)


def validate_optional_name(raw: Any, field: str) -> str | None:
    """Validate an optional name field (`name_param`)."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ParamError(f"{field} must be a string or null.")
    return name_param(raw, field)


def validate_optional_id(raw: Any, field: str) -> str | None:
    """Validate an optional opaque ID field (`id_param`)."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ParamError(f"{field} must be a string or null.")
    return id_param(raw.strip(), field)


def validate_optional_int(raw: Any, field: str, *, minimum: int = 0) -> int | None:
    """Validate an optional integer field (rejecting booleans)."""
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < minimum:
        qualifier = "positive" if minimum == 1 else "non-negative"
        raise ParamError(f"{field} must be a {qualifier} integer.")
    return raw


def validate_optional_score(raw: Any, field: str = "score") -> float | None:
    """Validate an optional finite numeric score (rejecting booleans)."""
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ParamError(f"{field} must be a finite number.")
    value = float(raw)
    if not math.isfinite(value):
        raise ParamError(f"{field} must be a finite number.")
    return value


def validate_optional_bool(raw: Any, field: str) -> bool:
    """Validate an optional boolean field (default False when None)."""
    if raw is None:
        return False
    if not isinstance(raw, bool):
        raise ParamError(f"{field} must be a boolean.")
    return raw


def validate_optional_verdict(raw: Any) -> str | None:
    """Validate an optional verdict (`POSITIVE`, `NEGATIVE`, `INFORMATIONAL`, `NEEDS_REVIEW`)."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ParamError("verdict must be a string.")
    norm = raw.strip().upper()
    if norm not in VALID_VERDICTS:
        allowed = ", ".join(VALID_VERDICTS)
        raise ParamError(f"Invalid verdict {raw!r}. Expected one of: {allowed}.")
    return norm


def validate_optional_role(raw: Any) -> str | None:
    """Validate an optional reviewer role (`ANNOTATOR` or `ADJUDICATOR`)."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ParamError("role must be a string.")
    norm = raw.strip().upper()
    if norm not in VALID_ROLES:
        allowed = ", ".join(VALID_ROLES)
        raise ParamError(f"Invalid role {raw!r}. Expected one of: {allowed}.")
    return norm


def validate_optional_reason(raw: Any) -> str | None:
    """Validate an optional single-line reason bounded by `MAX_REASON_LENGTH`."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ParamError("reason must be a non-empty string or null.")
    if FREE_TEXT_CONTROL_CHARS.search(raw):
        raise ParamError("reason must not contain control characters.")
    cleaned = raw.strip()
    if not cleaned:
        raise ParamError("reason must not be empty.")
    if cleaned.startswith("-"):
        raise ParamError("reason must not start with '-'.")
    if len(cleaned) > MAX_REASON_LENGTH:
        raise ParamError(f"reason must be at most {MAX_REASON_LENGTH} characters.")
    return cleaned


def validate_optional_tags(raw: Any) -> list[str]:
    """Validate an optional bounded list of tag strings."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ParamError("tags must be a list of non-empty strings.")
    if len(raw) > MAX_LABEL_TAGS:
        raise ParamError(f"tags must contain at most {MAX_LABEL_TAGS} entries.")
    checked: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise ParamError("tags items must be strings.")
        checked.append(text_param(item.strip(), "tags"))
    try:
        return validate_tags(checked)
    except CommandError as exc:
        raise ParamError(exc.message) from exc


def validate_metric_and_key(
    raw_metric: Any, raw_key: Any
) -> tuple[str | None, str | None]:
    """Validate mutually exclusive `metric` and `key` fields via CLI rules."""
    metric = validate_optional_text(raw_metric, "metric")
    key = validate_optional_text(raw_key, "key")
    try:
        resolve_label_key(metric=metric, key=key)
    except CommandError as exc:
        raise ParamError(exc.message) from exc
    return metric, key


def label_cli_response(
    command_label: str,
    result: CliResult,
    *,
    success_status: int = 200,
) -> ApiResponse:
    """Convert an `eval annotate` / `eval labels` CLI result to an HTTP response."""
    return cli_response(
        (),
        result,
        success_status=success_status,
        command_label=command_label,
        usage_message="Invalid trajectory label parameters.",
    )
