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

"""POST /api/v1/agents/{agent}/evals/runs/{run_id}/grade: re-grade a run bundle as a job.

Wraps `agents-cli eval grade RUN_ID --json --no-fail-exit` in the agent's local
repo. Body: `{"metrics", "config", "output_run", "fail_under", "project",
"region", "qps"}`, each optional and mapped to one flag. `config` is confined to
the agent's repo and `output_run` must name a new direct child under
`<repo>/artifacts/runs/`. Answers `202 {"job_id"}`, `409 already_exists` when
`output_run` already exists, or `409 job_running` with the active job id. Local
hub only (`host: remote` answers `403 writes_refused`).
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route, error_response
from google.agents.cli.hub.jobs import JobRunningError
from google.agents.cli.hub.runner import (
    ExtensionScope,
    ParamError,
    RunPlan,
    id_param,
    name_param,
    path_param,
    scoped_env,
    text_param,
)

OPERATION = "eval-grade"
_ALLOWED_OPTIONS = frozenset(
    {"metrics", "config", "output_run", "fail_under", "project", "region", "qps"}
)


class _OutputRunExistsError(RuntimeError):
    """Requested `output_run` target already exists under `artifacts/runs/` (409)."""


def post_eval_run_grade(request: ApiRequest) -> ApiResponse:
    refusal = request.refuse_writes()
    if refusal is not None:
        return refusal

    agent = name_param(request.params["agent"], "agent")
    run_id = id_param(request.params["run_id"], "run_id")
    options = request.json_body()

    located = request.run_cli_for_agent(agent, ("hub", "agents", "path", agent, "--json"))
    if located.status != 200:
        return located
    repo = located.body.get("path") if isinstance(located.body, dict) else None
    if not repo:
        return error_response(404, "not_found", f"No local repo for agent {agent}.")

    repo_path = Path(repo)
    run_dir = repo_path / "artifacts" / "runs" / run_id
    run_json = run_dir / "run.json"
    if (
        run_dir.is_dir()
        and not run_dir.is_symlink()
        and run_json.is_file()
        and not run_json.is_symlink()
    ):
        # Lazy import: the eval readers are heavy and only this check needs them.
        from google.agents.cli.eval._bundles import load_local_run_bundle

        loaded = load_local_run_bundle(run_dir)
        if loaded is not None and str(loaded.run.get("state") or "").upper() == "RUNNING":
            return error_response(
                409,
                "run_running",
                f"Run Bundle {run_id!r} is still RUNNING; wait for it to finish before grading.",
            )

    try:
        option_flags = _flags(options, repo_path)
    except _OutputRunExistsError as e:
        return error_response(409, "already_exists", str(e))

    args = [
        "eval",
        "grade",
        run_id,
        "--json",
        "--no-fail-exit",
        *option_flags,
    ]
    plan = RunPlan(Path(repo), ExtensionScope.REPO)
    try:
        job_id = request.context.jobs.start(
            agent, OPERATION, args, Path(repo), env=scoped_env(plan)
        )
    except JobRunningError as e:
        return error_response(409, "job_running", str(e), job_id=e.job_id)
    return ApiResponse(202, {"job_id": job_id})


def _flags(options: dict[str, Any], repo: Path) -> list[str]:
    unknown = sorted(set(options) - _ALLOWED_OPTIONS)
    if unknown:
        raise ParamError(
            f"Unknown option {unknown[0]}. Use metrics, config, output_run, "
            "fail_under, project, region or qps."
        )
    flags: list[str] = []
    if options.get("metrics") is not None:
        metrics = options["metrics"]
        if not isinstance(metrics, list) or not metrics:
            raise ParamError("metrics must be a non-empty list of metric names.")
        flags += ["--metrics", ",".join(name_param(_str(m), "metric") for m in metrics)]
    if options.get("config") is not None:
        flags += [
            "--config",
            path_param(_str(options["config"], "config"), repo, "config"),
        ]
    if options.get("output_run") is not None:
        flags += [
            "--output-run",
            _output_run_path(_str(options["output_run"], "output_run"), repo),
        ]
    if options.get("fail_under") is not None:
        flags += ["--fail-under", str(_finite_float(options["fail_under"], "fail_under"))]
    if options.get("qps") is not None:
        qps = _finite_float(options["qps"], "qps")
        if qps <= 0:
            raise ParamError("qps must be a positive number.")
        flags += ["--qps", str(qps)]
    for key in ("project", "region"):
        if options.get(key) is not None:
            flags += [f"--{key}", name_param(_str(options[key], key), key)]
    return flags


def _output_run_path(value: str, repo: Path) -> str:
    """Resolve `output_run` to a non-existent direct child under `<repo>/artifacts/runs/`."""
    text_param(value, "output_run")
    repo_resolved = repo.resolve()
    artifacts_dir = repo_resolved / "artifacts"
    runs_dir = artifacts_dir / "runs"
    if artifacts_dir.is_symlink() or runs_dir.is_symlink():
        raise ParamError("output_run must not traverse symlinks.")

    raw_path = Path(value)
    candidate = raw_path if raw_path.is_absolute() else (repo_resolved / raw_path)
    if candidate.is_symlink():
        raise ParamError("output_run must not be a symlink.")

    runs_root = runs_dir.resolve()
    resolved = candidate.resolve()
    if resolved.parent != runs_root:
        raise ParamError(
            "output_run must be a direct subdirectory under artifacts/runs/."
        )
    run_name = id_param(resolved.name, "output_run")
    target = runs_root / run_name
    if target.is_symlink():
        raise ParamError("output_run must not be a symlink.")
    if target.exists():
        raise _OutputRunExistsError(
            f"Output run '{run_name}' already exists under artifacts/runs/."
        )
    return str(target)


def _str(value: object, field: str = "metric") -> str:
    if not isinstance(value, str):
        raise ParamError(f"{field} must be a string.")
    return value


def _finite_float(value: object, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ParamError(f"{field} must be a finite number.")
    num = float(value)
    if not math.isfinite(num):
        raise ParamError(f"{field} must be a finite number.")
    return num


ROUTE = Route("POST", "/agents/{agent}/evals/runs/{run_id}/grade", post_eval_run_grade)
