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

"""POST /api/v1/agents/{agent}/evals/run: start an eval run as a job.

Wraps `agents-cli eval run --events jsonl --no-fail-exit` in the agent's repo,
which `agents-cli hub agents path` names. Body: `{"dataset", "metrics",
"project", "region", "trials", "config", "case", "experiment"}`, each optional
and mapped to
one flag. Answers `202 {"job_id"}`, or `409 job_running` with the running job's
id.
"""

from __future__ import annotations

import re
from pathlib import Path

from google.agents.cli.hub._eval_experiment_http import require_experiment_id_param
from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route, error_response
from google.agents.cli.hub.jobs import JobRunningError
from google.agents.cli.hub.runner import (
    ExtensionScope,
    ParamError,
    RunPlan,
    name_param,
    path_param,
    scoped_env,
)

OPERATION = "eval-run"
_ALLOWED_OPTIONS = frozenset(
    {
        "dataset",
        "metrics",
        "project",
        "region",
        "trials",
        "config",
        "case",
        "experiment",
    }
)
# Case ID or glob pattern: non-empty, no leading '-', no whitespace/control chars.
_CASE_PATTERN_RE = re.compile(r"^[A-Za-z0-9_.*?\[][A-Za-z0-9_.*?\-\[\]:/@]{0,199}$")


def post_evals_run(request: ApiRequest) -> ApiResponse:
    refusal = request.refuse_writes()
    if refusal is not None:
        return refusal
    agent = name_param(request.params["agent"], "agent")
    options = request.json_body()

    located = request.run_cli_for_agent(agent, ("hub", "agents", "path", agent, "--json"))
    if located.status != 200:
        return located
    repo = located.body.get("path") if isinstance(located.body, dict) else None
    if not repo:
        return error_response(404, "not_found", f"No local repo for agent {agent}.")

    args = [
        "eval",
        "run",
        "--events",
        "jsonl",
        "--no-fail-exit",
        *_flags(options, Path(repo)),
    ]
    # The job runs as if typed in the repo, with the repo's own extensions.
    plan = RunPlan(Path(repo), ExtensionScope.REPO)
    try:
        job_id = request.context.jobs.start(
            agent, OPERATION, args, Path(repo), env=scoped_env(plan)
        )
    except JobRunningError as e:
        return error_response(409, "job_running", str(e), job_id=e.job_id)
    return ApiResponse(202, {"job_id": job_id})


def _case_pattern(value: object) -> str:
    text = _str(value, "case")
    if not _CASE_PATTERN_RE.fullmatch(text):
        raise ParamError(
            f"Invalid case filter {text!r}: expected a case ID or glob without "
            "spaces or a leading '-'."
        )
    return text


def _flags(options: dict, repo: Path) -> list[str]:
    unknown = sorted(set(options) - _ALLOWED_OPTIONS)
    if unknown:
        raise ParamError(
            f"Unknown option {unknown[0]}. Use dataset, metrics, project, region, "
            "trials, config, case or experiment."
        )
    flags: list[str] = []
    if options.get("dataset") is not None:
        flags += ["--dataset", path_param(_text(options, "dataset"), repo, "dataset")]
    if options.get("config") is not None:
        flags += ["--config", path_param(_text(options, "config"), repo, "config")]
    if options.get("metrics") is not None:
        metrics = options["metrics"]
        if not isinstance(metrics, list) or not metrics:
            raise ParamError("metrics must be a non-empty list of metric names.")
        flags += ["--metrics", ",".join(name_param(_str(m), "metric") for m in metrics)]
    if options.get("trials") is not None:
        trials = options["trials"]
        if isinstance(trials, bool) or not isinstance(trials, int) or trials < 1:
            raise ParamError("trials must be a positive integer.")
        flags += ["--trials", str(trials)]
    if options.get("case") is not None:
        raw_case = options["case"]
        if isinstance(raw_case, str):
            flags += ["--case", _case_pattern(raw_case)]
        elif isinstance(raw_case, list) and raw_case:
            for item in raw_case:
                flags += ["--case", _case_pattern(item)]
        else:
            raise ParamError(
                "case must be a string or a non-empty list of case patterns."
            )
    if options.get("experiment") is not None:
        flags += [
            "--experiment",
            require_experiment_id_param(options["experiment"], "experiment"),
        ]
    for key in ("project", "region"):
        if options.get(key) is not None:
            flags += [f"--{key}", name_param(_text(options, key), key)]
    return flags


def _text(options: dict, key: str) -> str:
    return _str(options[key], key)


def _str(value: object, field: str = "metric") -> str:
    if not isinstance(value, str):
        raise ParamError(f"{field} must be a string.")
    return value


ROUTE = Route("POST", "/agents/{agent}/evals/run", post_evals_run)
