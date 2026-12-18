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

"""Reads one command makes for many agents, made once (`eval runs summary`).

Inside `sharing_reads()`, `shared(key, read)` runs `read` once per key and hands
every caller its result or its error; a caller that asks while the read runs
waits for it. Outside, it just runs `read`. A command's worker threads run in
copies of the context that entered `sharing_reads`, so they share one memo, which
ends with the block: nothing outlives the command.
"""

from __future__ import annotations

import contextlib
import contextvars
import threading
from collections.abc import Callable, Hashable, Iterator
from concurrent.futures import Future
from typing import TypeVar

T = TypeVar("T")

_memo: contextvars.ContextVar[dict[Hashable, Future] | None] = contextvars.ContextVar(
    "eval_shared_reads", default=None
)
_lock = threading.Lock()


@contextlib.contextmanager
def sharing_reads() -> Iterator[None]:
    """Make each `shared` read once until the block ends."""
    reset = _memo.set({})
    try:
        yield
    finally:
        _memo.reset(reset)


def sharing() -> bool:
    """Whether a `sharing_reads` block is open: the caller is one of many agents of one command."""
    return _memo.get() is not None


def shared(key: Hashable, read: Callable[[], T]) -> T:
    """`read()`, or the result of the read under `key` this command already made."""
    memo = _memo.get()
    if memo is None:
        return read()
    with _lock:
        pending = memo.get(key)
        mine = pending is None
        if pending is None:
            pending = memo[key] = Future()
    if not mine:
        return pending.result()
    try:
        result = read()
    except BaseException as e:
        pending.set_exception(e)
        raise
    pending.set_result(result)
    return result
