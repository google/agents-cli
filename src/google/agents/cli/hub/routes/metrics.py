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

"""GET /api/v1/metrics?window=24h|7d: the fleet's metrics from extensions (route 21).

Wraps `agents-cli hub metrics --window W --json` (`metrics/v1`), 7d by
default. Metrics come from user-scope extensions only, so the run is in user
scope wherever the hub started.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route
from google.agents.cli.hub.executor import MetricsOp
from google.agents.cli.hub.freshness import ACTIVITY
from google.agents.cli.hub.metrics import WINDOWS
from google.agents.cli.hub.runner import CliResult, ExtensionScope, ParamError, RunPlan

# Reused per person, then served stale while it refreshes; `?refresh=1` skips it.
FRESHNESS = ACTIVITY.lasting(30)
# How long a read waits for a free slot before it answers busy.
WAIT_SECONDS = 30


def get_metrics(request: ApiRequest) -> ApiResponse:
    window = request.query.get("window", ["7d"])[0]
    if window not in WINDOWS:
        raise ParamError(f"window must be one of {', '.join(WINDOWS)}.")
    user_plan = replace(request.context.fleet_plan(), scope=ExtensionScope.USER)
    op = MetricsOp(window=window)
    metrics_args = list(op.to_argv())
    slots = request.context.metrics_reads_semaphore()

    # Only a read that runs takes a slot: a kept or joined read answers at once.
    def run_bounded(args: Sequence[str], plan: RunPlan) -> CliResult:
        del args
        if not slots.acquire(timeout=WAIT_SECONDS):
            return CliResult(
                1, error="Too many metrics reads at once; try again shortly."
            )
        try:
            return request.context.executor.run_op(op, plan)
        finally:
            slots.release()

    return request.run_cli(metrics_args, FRESHNESS, plan=user_plan, runner=run_bounded)


ROUTE = Route("GET", "/metrics", get_metrics, warm=True)
