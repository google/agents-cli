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

"""What a signal producer is given, and how it reports that its source is not ready.

A producer module under `hub/signals/producers/` defines
`producers(context) -> Sequence[SignalProducer]`. The context holds the
signed-in person's agents in scope (their `agents-list/v1` rows), a viewer
credential GCP client, the time of the read and the producer's own hub config.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from google.agents.cli._targets import DEPLOYABLE_TARGETS as DEPLOYED_TARGETS
from google.agents.cli.extension._hook_dispatch import HookRunner
from google.agents.cli.hub.contracts import SignalScope, SourceStatus

if TYPE_CHECKING:
    from google.agents.cli._gcp_client import GcpClient
    from google.agents.cli.extension._spec import ExtensionSpec

MAX_SIGNAL_ID = 200
EvalSummaryReader = Callable[[Sequence[str], str | None, str | None], Mapping[str, Any]]


class ProducerError(RuntimeError):
    """A producer's source is not ready: raised from `poll` with the status to report."""

    def __init__(self, status: SourceStatus, note: str) -> None:
        super().__init__(note)
        self.status: SourceStatus = status
        self.note = note


@dataclass(frozen=True)
class ProducerContext:
    """One read's inputs, shared by every producer."""

    rows: tuple[Mapping[str, Any], ...]
    client: GcpClient | None = None
    now: datetime = field(default_factory=lambda: datetime.now(UTC))
    person: str | None = None
    scope: SignalScope = field(default_factory=SignalScope)
    # hub.yaml `signals: sources: <source_id>: {...}`, already checked to be mappings.
    source_settings: Mapping[str, Mapping[str, object]] = field(default_factory=dict)
    extensions: tuple[ExtensionSpec, ...] = ()
    run_hook: HookRunner | None = None
    cwd: Path | None = None
    user_config_dir: Path | None = None
    summarize_evals: EvalSummaryReader | None = None

    @property
    def agents(self) -> frozenset[str]:
        """The names of the agents in scope."""
        return frozenset(
            str(row["agent"]) for row in self.rows if isinstance(row.get("agent"), str)
        )

    def settings(self, source_id: str) -> Mapping[str, object]:
        """The producer's hub config, `{}` when hub.yaml sets none."""
        return self.source_settings.get(source_id, {})

    def deployed_rows(self) -> list[Mapping[str, Any]]:
        """Rows of core deployments whose project the hub knows."""
        return [
            row
            for row in self.rows
            if row.get("target") in DEPLOYED_TARGETS
            and isinstance(row.get("project"), str)
            and row["project"]
            and not row.get("extension")
        ]


def iso(moment: datetime) -> str:
    """RFC 3339 UTC with a `Z`, as signals/v1 stamps every time."""
    return moment.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def signal_id(*parts: object) -> str:
    """A stable dedupe key from `parts`, hashed down when it would pass the schema's 200 characters."""
    raw = ":".join(str(p) for p in parts if p not in (None, ""))
    if len(raw) <= MAX_SIGNAL_ID:
        return raw
    digest = hashlib.sha256(raw.encode()).hexdigest()[:16]
    return f"{raw[: MAX_SIGNAL_ID - 17]}~{digest}"
