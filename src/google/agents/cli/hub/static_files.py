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

"""The built UI's files as the hub serves them: read once, gzipped once, with an ETag."""

from __future__ import annotations

import gzip
import threading
from dataclasses import dataclass
from pathlib import Path

# Text types worth compressing; fonts and images are compressed already.
_COMPRESSIBLE = (
    "text/",
    "application/javascript",
    "application/json",
    "image/svg+xml",
)
# Below this a gzip header and the CPU cost more than they save.
_MIN_GZIP_BYTES = 1024


def etag_matches(etag: str, if_none_match: str) -> bool:
    """True when an `If-None-Match` header names `etag` (or `*`)."""
    if not if_none_match:
        return False
    tags = {tag.strip().removeprefix("W/") for tag in if_none_match.split(",")}
    return etag in tags or "*" in tags


@dataclass(frozen=True)
class StaticFile:
    body: bytes
    # None when the type does not compress or the file is small.
    gzipped: bytes | None
    etag: str

    def matches(self, if_none_match: str) -> bool:
        """True when an `If-None-Match` header names this version."""
        return etag_matches(self.etag, if_none_match)


class StaticFiles:
    """Files by path, kept until their size or mtime changes.

    The UI folder is a build output, so it holds a few megabytes at most.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._files: dict[Path, tuple[tuple[int, int], StaticFile]] = {}

    def get(self, path: Path, content_type: str) -> StaticFile:
        stat = path.stat()
        version = (stat.st_size, stat.st_mtime_ns)
        with self._lock:
            hit = self._files.get(path)
        if hit is not None and hit[0] == version:
            return hit[1]
        body = path.read_bytes()
        gzipped = None
        if len(body) >= _MIN_GZIP_BYTES and content_type.startswith(_COMPRESSIBLE):
            gzipped = gzip.compress(body, compresslevel=6, mtime=0)
        found = StaticFile(body, gzipped, f'"{version[0]:x}-{version[1]:x}"')
        with self._lock:
            self._files[path] = (version, found)
        return found
