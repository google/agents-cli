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

"""The record fields `hub add` takes from a person, and the one check of each.

The command's flags go through `clean_fields`, so a value is accepted or refused
before anything is written.
Pure: no network, no files.
"""

from __future__ import annotations

import urllib.parse
from collections.abc import Mapping, Sequence
from typing import Any

from google.agents.cli._local_repos import is_eval_source
from google.agents.cli._trajectory_source import (
    InvalidTrajectorySourceError,
    parse_trajectory_source,
)
from google.agents.cli.hub.action_text import CONTROL_CHARS
from google.agents.cli.hub.record_check import PROJECT_ID
from google.agents.cli.hub.tiers import TIERS

PROTOCOLS = ("adk", "a2a")
# Scalar record fields and the longest value each takes; every flag is `--` + the key with `-`.
TEXT_LIMITS = {
    "repo": 200,
    "ref": 128,
    "deployed_by": 254,
    "framework": 100,
    "framework_version": 100,
    "harness": 100,
    "manifest_path": 300,
    "language": 50,
}
URL_FIELDS = ("url", "run_url")
MAX_URL = 2048
MAX_TRAJECTORIES = 512
MAX_OWNER = 254
MAX_OWNERS = 50
MAX_EVAL_SOURCE = 1024
MAX_EVAL_SOURCES = 10
# The scalar flags in the order the plan's command lists them.
SCALAR_KEYS = (
    "tier",
    *TEXT_LIMITS,
    *URL_FIELDS,
    "trajectories",
    "deployed_project",
)


class FieldError(ValueError):
    """A value `hub add` refuses; the message names the field and never repeats the value."""


def check_tier(value: Any) -> str:
    if not isinstance(value, str) or value not in TIERS:
        raise FieldError(f"tier must be one of: {', '.join(TIERS)}.")
    return value


def check_text(value: Any, field: str, limit: int) -> str:
    """One line of plain text: not empty, at most `limit` characters, no control, zero-width or bidi characters."""
    if not isinstance(value, str):
        raise FieldError(f"{field} must be a string.")
    if not value.strip():
        raise FieldError(f"{field} must not be empty.")
    if value != value.strip():
        raise FieldError(f"{field} must not start or end with whitespace.")
    if len(value) > limit:
        raise FieldError(f"{field} must be at most {limit} characters.")
    if CONTROL_CHARS.search(value):
        raise FieldError(
            f"{field} must not contain control, zero-width or bidi characters."
        )
    return value


def check_url(value: Any, field: str) -> str:
    """An http or https URL with a host, no spaces and no sign-in in it."""
    text = check_text(value, field, MAX_URL)
    try:
        parts = urllib.parse.urlsplit(text)
        ok = (
            parts.scheme in ("http", "https")
            and bool(parts.hostname)
            and parts.username is None
            and " " not in text
        )
    except ValueError:
        ok = False
    if not ok:
        raise FieldError(f"{field} must be an http or https URL, without a user name.")
    return text


def check_trajectories(value: Any) -> str:
    text = check_text(value, "trajectories", MAX_TRAJECTORIES)
    try:
        parse_trajectory_source(text)
    except InvalidTrajectorySourceError as exc:
        raise FieldError(str(exc)) from exc
    return text


def check_deployed_project(value: Any) -> str:
    text = check_text(value, "deployed_project", 30)
    if not PROJECT_ID.fullmatch(text):
        raise FieldError(
            "deployed_project must be a project id: 6 to 30 lowercase letters, "
            "digits or hyphens, starting with a letter."
        )
    return text


def check_eval_source(extension: Any, results: Any) -> tuple[str, str]:
    """An extension name and its `gs://BUCKET[/FOLDER]` results location."""
    if not isinstance(extension, str) or not isinstance(results, str):
        raise FieldError("eval_sources must map extension names to gs:// locations.")
    if len(results) > MAX_EVAL_SOURCE or CONTROL_CHARS.search(results):
        raise FieldError("An eval source location is too long or has bad characters.")
    if not is_eval_source(extension, results):
        raise FieldError(
            "An eval source must be EXTENSION=gs://BUCKET[/FOLDER], with a lowercase "
            "extension name and a folder of letters, digits, '.', '_' or '-'."
        )
    return extension, results


def parse_eval_source_flags(items: Sequence[str]) -> dict[str, str]:
    """`--eval-source EXT=gs://B/F` items as extension -> location; one source per extension."""
    if len(items) > MAX_EVAL_SOURCES:
        raise FieldError(f"--eval-source takes at most {MAX_EVAL_SOURCES} sources.")
    found: dict[str, str] = {}
    for item in items:
        extension, sep, results = item.partition("=")
        if not sep:
            raise FieldError("--eval-source must be EXTENSION=gs://BUCKET[/FOLDER].")
        extension, results = check_eval_source(extension, results)
        if extension in found:
            raise FieldError(f"--eval-source names {extension} twice.")
        found[extension] = results
    return found


def clean_fields(values: Mapping[str, Any]) -> dict[str, Any]:
    """The checked fields among `values`; a key that is None or absent is skipped.

    Keys are the flag names with `_`: the scalar ones in `SCALAR_KEYS`, `protocols`
    and `owners` (lists of strings) and `eval_sources` (extension -> location).
    """
    out: dict[str, Any] = {}
    if values.get("tier") is not None:
        out["tier"] = check_tier(values["tier"])
    for key, limit in TEXT_LIMITS.items():
        if values.get(key) is not None:
            out[key] = check_text(values[key], key, limit)
    for key in URL_FIELDS:
        if values.get(key) is not None:
            out[key] = check_url(values[key], key)
    if values.get("trajectories") is not None:
        out["trajectories"] = check_trajectories(values["trajectories"])
    if values.get("deployed_project") is not None:
        out["deployed_project"] = check_deployed_project(values["deployed_project"])
    if values.get("protocols") is not None:
        protocols = _strings(values["protocols"], "protocols")
        for protocol in protocols:
            if protocol not in PROTOCOLS:
                raise FieldError(f"protocols must be from {', '.join(PROTOCOLS)}.")
        out["protocols"] = list(dict.fromkeys(protocols))
    if values.get("owners") is not None:
        owners = _strings(values["owners"], "owners")
        if len(owners) > MAX_OWNERS:
            raise FieldError(f"owners must have at most {MAX_OWNERS} entries.")
        out["owners"] = list(
            dict.fromkeys(check_text(o, "owners", MAX_OWNER) for o in owners)
        )
    if values.get("eval_sources") is not None:
        sources = values["eval_sources"]
        if not isinstance(sources, Mapping):
            raise FieldError("eval_sources must be an object of extension to location.")
        if len(sources) > MAX_EVAL_SOURCES:
            raise FieldError(
                f"eval_sources must have at most {MAX_EVAL_SOURCES} entries."
            )
        out["eval_sources"] = dict(check_eval_source(k, v) for k, v in sources.items())
    return {k: v for k, v in out.items() if v not in ([], {})}


def _strings(value: Any, field: str) -> list[str]:
    if not isinstance(value, (list, tuple)) or not all(isinstance(v, str) for v in value):
        raise FieldError(f"{field} must be an array of strings.")
    return list(value)


def add_command(
    resource: str | None,
    *,
    agent: str,
    env_name: str | None = None,
    project: str | None = None,
    local: bool = False,
    target: str | None = None,
    region: str | None = None,
    fleet: str | None = None,
    telemetry_dataset: str | None = None,
    replace: bool = False,
    fields: Mapping[str, Any],
) -> list[str]:
    """`hub add`'s argv after `agents-cli`: `--flag=value` each, RESOURCE after `--`.

    `fields` is `clean_fields`' output. The `--` keeps RESOURCE from being read as a flag.
    """
    flags = [f"--agent={agent}"]
    if local:
        flags.append("--local")
    for flag, value in (
        ("--environment", env_name),
        ("--catalog-project", None if local else project),
        ("--target", target),
        ("--region", region),
        ("--fleet", fleet),
    ):
        if value:
            flags.append(f"{flag}={value}")
    if replace:
        flags.append("--replace")
    for key in SCALAR_KEYS:
        if key in fields:
            flags.append(f"--{key.replace('_', '-')}={fields[key]}")
    flags += [f"--protocol={p}" for p in fields.get("protocols", ())]
    flags += [f"--owner={o}" for o in fields.get("owners", ())]
    flags += [f"--eval-source={k}={v}" for k, v in fields.get("eval_sources", {}).items()]
    if telemetry_dataset:
        flags.append(f"--telemetry-dataset={telemetry_dataset}")
    return ["hub", "add", *flags, *(["--", resource] if resource else [])]
