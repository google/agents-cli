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

"""The extension sets one hub command or request reads, each loaded once.

A hub command runs several hooks (one per fleet, one per extension). Before each
it checks whose `hub.<name>` it is, resolves the extension's settings and finds
the command to start, and each of those reads the same manifests from disk.
Inside `shared_extension_sets()` the first read of a set is kept and the rest
reuse it. The `hub` command group opens it for a command and the hub's server
for a request; outside it every read loads again, so a long-lived process never
keeps a set past the work that asked for it.
"""

from __future__ import annotations

import contextvars
import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from google.agents.cli._runner import (
    INSTALLED_EXTENSIONS_ONLY_ENV,
    USER_EXTENSIONS_ONLY_ENV,
)

if TYPE_CHECKING:
    from google.agents.cli.extension._loader import ExtensionSet

# What decides a set: the two folders, and whether a repo's own manifest loads.
_Key = tuple[Path | None, Path | None, bool]


@dataclass(frozen=True)
class _Shared:
    sets: dict[_Key, ExtensionSet] = field(default_factory=dict)
    # Hooks run from worker threads that copy the caller's context.
    lock: threading.Lock = field(default_factory=threading.Lock)


_shared: contextvars.ContextVar[_Shared | None] = contextvars.ContextVar(
    "hub_extension_sets", default=None
)


@contextmanager
def shared_extension_sets() -> Iterator[None]:
    """Inside this block `extension_set` loads each distinct set once.

    A block opened inside another shares the outer one's sets.
    """
    if _shared.get() is not None:
        yield
        return
    with own_extension_sets():
        yield


@contextmanager
def own_extension_sets() -> Iterator[None]:
    """A block that shares nothing with the one around it.

    For work that outlives its caller, such as a refresh started by a request
    that has since ended: it loads its own sets.
    """
    token = _shared.set(_Shared())
    try:
        yield
    finally:
        _shared.reset(token)


def extension_set(project_root: Path | None, user_root: Path | None) -> ExtensionSet:
    """`load_extension_set`, reusing the set this command or request already loaded."""
    # Lazy: a block is opened by commands that may never read a manifest.
    from google.agents.cli.extension._loader import load_extension_set

    shared = _shared.get()
    if shared is None:
        return load_extension_set(project_root, user_root)
    with shared.lock:
        key = _key(project_root, user_root)
        if key not in shared.sets:
            shared.sets[key] = load_extension_set(project_root, user_root)
        return shared.sets[key]


def _key(project_root: Path | None, user_root: Path | None) -> _Key:
    """As the loader reads its two env flags, so equal sets share one key.

    User-only drops the project folder, and installed-only matters only with one.
    """
    if os.environ.get(USER_EXTENSIONS_ONLY_ENV) == "1":
        project_root = None
    installed_only = os.environ.get(INSTALLED_EXTENSIONS_ONLY_ENV) == "1"
    return project_root, user_root, project_root is not None and installed_only
