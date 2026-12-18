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

"""Parse and validate a `trajectories` source URI (`bq://`, `gs://`, or `file://`).

Pure: no network, no files, no imports from `hub/` or `deployments/`.
"""

from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass
from typing import Literal

BQ_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9_-]+$")
TRAJECTORY_SOURCE_EXPECTED = "expected 'bq://[project.]dataset[.table]', 'gs://bucket/prefix', or 'file:///ABSOLUTE/DIR'"


class InvalidTrajectorySourceError(ValueError):
    """A `trajectories` value that is not a valid `bq://`, `gs://`, or `file://` URI."""


@dataclass(frozen=True)
class TrajectorySource:
    """Parsed `trajectories` location."""

    kind: Literal["bq", "gs", "file"]
    uri: str
    project: str | None = None
    dataset: str | None = None
    table: str | None = None
    path: str | None = None


def parse_trajectory_source(value: str) -> TrajectorySource:
    """Parse an explicit `bq://`, `gs://`, or `file://` trajectories URI."""
    if not isinstance(value, str) or not value or value != value.strip():
        raise InvalidTrajectorySourceError(
            f"Invalid trajectories source: {TRAJECTORY_SOURCE_EXPECTED}."
        )
    if value.startswith("bq://"):
        parts = value.removeprefix("bq://").split(".")
        if len(parts) == 1 and BQ_IDENTIFIER_RE.match(parts[0]):
            return TrajectorySource(kind="bq", uri=value, project=None, dataset=parts[0])
        if len(parts) == 2 and all(BQ_IDENTIFIER_RE.match(p) for p in parts):
            return TrajectorySource(
                kind="bq", uri=value, project=parts[0], dataset=parts[1]
            )
        if len(parts) == 3 and all(BQ_IDENTIFIER_RE.match(p) for p in parts):
            return TrajectorySource(
                kind="bq",
                uri=value,
                project=parts[0],
                dataset=parts[1],
                table=parts[2],
            )
        raise InvalidTrajectorySourceError(
            f"Invalid BigQuery trajectories: {TRAJECTORY_SOURCE_EXPECTED}."
        )
    if value.startswith("gs://"):
        rest = value.removeprefix("gs://")
        bucket, _, _ = rest.partition("/")
        if not bucket or any(ch.isspace() for ch in rest):
            raise InvalidTrajectorySourceError(
                f"Invalid GCS trajectories: {TRAJECTORY_SOURCE_EXPECTED}."
            )
        return TrajectorySource(kind="gs", uri=value)
    if value.startswith("file://"):
        parts = urllib.parse.urlsplit(value)
        raw_path = urllib.parse.unquote(parts.path)
        if (
            parts.scheme != "file"
            or parts.netloc
            or parts.query
            or parts.fragment
            or not raw_path.startswith("/")
            or len(raw_path) <= 1
            or "\x00" in raw_path
            or ".." in raw_path.split("/")
        ):
            raise InvalidTrajectorySourceError(
                "A file:// trajectories value must be file:///ABSOLUTE/DIR "
                "with no host or '..'."
            )
        return TrajectorySource(kind="file", uri=value, path=raw_path)
    raise InvalidTrajectorySourceError(
        f"Invalid trajectories source: {TRAJECTORY_SOURCE_EXPECTED}."
    )
