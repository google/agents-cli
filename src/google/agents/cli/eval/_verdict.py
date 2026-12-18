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

"""Eval revision coverage helpers for Hub lifecycle."""

from __future__ import annotations

import datetime
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from google.agent_eval.verdicts import is_unjudged_completed, run_passed

DEFAULT_COVERAGE_DAYS = 30
# A short SHA shorter than this matches too much to count as the same commit.
_MIN_SHA = 7


@dataclass(frozen=True)
class Coverage:
    """Whether a passing run covers a revision, and which run does."""

    covered: bool
    run_id: str | None = None


def eval_coverage(
    runs: Iterable[Mapping[str, Any]],
    *,
    revision: str | None,
    since: datetime.datetime | None,
    now: datetime.datetime,
    window_days: int = DEFAULT_COVERAGE_DAYS,
    allow_unjudged: bool = False,
) -> Coverage:
    """Whether a run in the last `window_days` covers a revision.

    The run must be on `revision` (a git SHA: the serving revision's, or the
    current commit for a local agent). When the revision is not known, a run
    created at or after `since` (when the serving revision went live) counts.
    By default only passing runs count; set `allow_unjudged=True` when the
    agent has no verdicted runs so completed unjudged runs (no stored verdict
    and no declared thresholds) also count as coverage.
    """
    oldest = now - datetime.timedelta(days=window_days)
    for run in sorted(runs, key=_newest_first, reverse=True):
        created = parse_time(run.get("finished_at") or run.get("created_at"))
        if created is None or created < oldest:
            continue
        if run_passed(run) is not True and not (
            allow_unjudged and is_unjudged_completed(run)
        ):
            continue
        if revision is not None:
            if same_commit(_commit(run), revision):
                return Coverage(True, run["run_id"])
        elif since is not None and created >= since:
            return Coverage(True, run["run_id"])
    return Coverage(False)


def same_commit(a: str | None, b: str | None) -> bool:
    """Whether two SHAs, full or short, name the same commit."""
    if not a or not b or min(len(a), len(b)) < _MIN_SHA:
        return False
    a, b = a.lower(), b.lower()
    return a.startswith(b) or b.startswith(a)


def parse_time(value: Any) -> datetime.datetime | None:
    """An RFC 3339 timestamp as an aware datetime (UTC when it names no zone), or None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=datetime.UTC)


def _newest_first(run: Mapping[str, Any]) -> tuple[str, str]:
    """Sort key for runs, newest first with `reverse=True`."""
    return (run.get("created_at") or "", run.get("run_id") or "")


def _commit(run: Mapping[str, Any]) -> str | None:
    code = run.get("code")
    commit = code.get("commit") if isinstance(code, Mapping) else None
    return commit if isinstance(commit, str) else None


__all__ = [
    "DEFAULT_COVERAGE_DAYS",
    "Coverage",
    "eval_coverage",
    "parse_time",
    "same_commit",
]
