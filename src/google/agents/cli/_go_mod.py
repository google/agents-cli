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

"""Read the ADK Go version a project's go.mod requires.

Mirrors `adk_go_version_at_least` in agents-cli's `scaffold/utils/go_overlay.py`
(agents-cli e2c4c05fa), which this repo's `cli/` predates.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

# adk-go's web launcher takes -host, defaulting to 127.0.0.1, from this version on.
ADK_GO_HOST_FLAG_SINCE = "v2.5.0"

_ADK_GO_MODULE_PATH = re.compile(r"^google\.golang\.org/adk(?:/v\d+)?$")
_REQUIRE_BLOCK = re.compile(r"^require\s*\(\s*(?://.*)?$")
_REQUIRE_LINE = re.compile(r"^require\s+(.*)$")
# The trailing group holds any "// indirect" marker.
_REQUIREMENT = re.compile(r"^(\S+)\s+(v\S+)(.*)$")


def adk_go_version_at_least(go_mod: Path, minimum: str) -> bool:
    """Whether go.mod's direct ADK Go requirement is `minimum` or newer.

    False when go.mod is missing, names no ADK Go version, or names one that
    doesn't parse, so callers fall back to what older ADK Go supports. Only the
    `require` line is read; a `replace` pointing ADK Go at a local checkout or
    fork is not followed.
    """
    try:
        text = go_mod.read_text(encoding="utf-8")
    except OSError:
        return False
    found = _adk_go_version(text)
    if found is None:
        return False
    try:
        return _GoVersion.parse(found) >= _GoVersion.parse(minimum)
    except ValueError:
        logging.debug("Could not parse ADK Go version %s in %s", found, go_mod)
        return False


@dataclass(frozen=True, order=True)
class _GoVersion:
    """A Go module version (`v1.2.3`, pre-release, pseudo-version) in semver order."""

    release: tuple[int, ...]
    is_final: bool
    # Pseudo-version timestamps compare as strings.
    prerelease: tuple[tuple[int, int, str], ...]

    @classmethod
    def parse(cls, version: str) -> _GoVersion:
        core, _, prerelease = version.removeprefix("v").split("+")[0].partition("-")
        release = tuple(int(n) for n in core.split("."))
        parts = tuple(
            (0, int(part), "") if part.isdigit() else (1, 0, part)
            for part in prerelease.split(".")
            if prerelease
        )
        return cls(release=release, is_final=not parts, prerelease=parts)


def _adk_go_version(go_mod_text: str) -> str | None:
    for module, version, rest in _requirements(go_mod_text):
        if _ADK_GO_MODULE_PATH.match(module) and "// indirect" not in rest:
            return version
    return None


def _requirements(go_mod_text: str) -> Iterator[tuple[str, str, str]]:
    """`(module, version, rest of line)` for each `require` entry in go.mod."""
    in_block = False
    for raw_line in go_mod_text.splitlines():
        line = raw_line.strip()
        if in_block:
            if line.startswith(")"):
                in_block = False
                continue
            entry = line
        elif _REQUIRE_BLOCK.match(line):
            in_block = True
            continue
        elif single := _REQUIRE_LINE.match(line):
            entry = single.group(1)
        else:
            continue
        if requirement := _REQUIREMENT.match(entry):
            yield requirement.group(1), requirement.group(2), requirement.group(3)
