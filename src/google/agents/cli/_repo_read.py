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

"""Read a repo's own files without letting them hang or exhaust the hub.

The hub parses `agents-cli-manifest.yaml`, the extension manifests and
`deployment_metadata.json` of every repo it lists, in its own process and on
every request. A repo's file can be a pipe, a device, far too big, or a few
hundred bytes of nested YAML aliases that expand to billions of nodes, so each
read checks the file type, caps the size, and caps the expanded node count.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any

import yaml

# Every route re-parses every listed manifest, so keep this small.
MAX_REPO_FILE_BYTES = 64 * 1024
# A pyproject.toml is not parsed by the YAML loader and can carry long tool tables.
MAX_PYPROJECT_BYTES = 256 * 1024
# Nodes after alias expansion. A real manifest has hundreds.
MAX_YAML_NODES = 50_000
# Collection nesting depth before compose_node recurses (CSafeLoader recurses on the C
# stack and can segfault on Python 3.12 before Python raises RecursionError).
MAX_YAML_DEPTH = 128


class RepoFileRefused(yaml.YAMLError):
    """A repo file the hub will not read: too big, not a regular file, nested too
    deeply, undecodable or malformed. A YAMLError, so a caller that treats a
    malformed manifest as skippable treats this the same way."""


_BASE_YAML_LOADER: type[Any] = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


class _NoMergeLoader(_BASE_YAML_LOADER):
    """SafeLoader (C-backed when libyaml is available) that refuses `<<` merge keys.

    Merges expand while the data is built, before the node cap can see them, and
    the cost is quadratic in the file size.
    """

    def flatten_mapping(self, node: yaml.MappingNode) -> None:
        for key_node, _ in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                raise RepoFileRefused("it uses YAML merge keys, which are not allowed.")
        super().flatten_mapping(node)


def read_repo_bytes(path: Path, limit: int = MAX_REPO_FILE_BYTES) -> bytes:
    """The file's bytes: a regular file of at most `limit`."""

    # O_NONBLOCK so opening a pipe does not wait for a writer; the type is checked
    # on the open descriptor, so the file cannot be swapped between check and read.
    # Windows has neither flag. `open` closes the descriptor if it fails, which
    # `os.fdopen` does not for a folder.
    def opener(p: str, flags: int) -> int:
        return os.open(
            p, flags | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0)
        )

    with open(path, "rb", opener=opener) as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise RepoFileRefused(f"{path.name} is not a regular file.")
        raw = f.read(limit + 1)
    if len(raw) > limit:
        raise RepoFileRefused(f"{path.name} is bigger than {limit // 1024} KiB.")
    return raw


def _check_depth(text: str, name: str) -> None:
    """Reject deeply nested YAML iteratively before CSafeLoader recurses in C."""
    depth = 0
    for event in yaml.parse(text, Loader=_BASE_YAML_LOADER):
        if isinstance(event, (yaml.SequenceStartEvent, yaml.MappingStartEvent)):
            depth += 1
            if depth > MAX_YAML_DEPTH:
                raise RepoFileRefused(f"{name} is nested too deeply.")
        elif isinstance(event, (yaml.SequenceEndEvent, yaml.MappingEndEvent)):
            depth -= 1


def load_repo_yaml(path: Path) -> Any:
    """A safe YAML load of a repo file, bounded in size and in expanded nodes."""
    raw = read_repo_bytes(path)
    try:
        text = raw.decode("utf-8")
        _check_depth(text, path.name)
        data = yaml.load(text, Loader=_NoMergeLoader)
    except RecursionError as e:
        raise RepoFileRefused(f"{path.name} is nested too deeply.") from e
    except ValueError as e:
        # Includes UnicodeDecodeError and out-of-range timestamps.
        raise RepoFileRefused(f"{path.name} cannot be read: {e}") from e
    _check_nodes(data, path.name)
    return data


def _check_nodes(data: Any, name: str) -> None:
    # Count without remembering what was seen: shared aliases count every time they
    # are reached, which is what a later walk of the data would pay.
    stack = [data]
    visited = 0
    while stack:
        node = stack.pop()
        visited += 1
        if visited > MAX_YAML_NODES:
            raise RepoFileRefused(f"{name} expands to more than {MAX_YAML_NODES} values.")
        if isinstance(node, dict):
            stack.extend(node.keys())
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
