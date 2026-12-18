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

"""POST /api/v1/agents/{agent}/evals/runs/{run_id}/labels (route 11f).

Wraps `agents-cli eval annotate RUN_ID --agent AGENT --case CASE_ID ... --json`
to append one structured human `Label` row outside immutable Run
Bundles without modifying `scores.jsonl` or `run.json`.
Local hub only (`host: remote` answers `403 writes_refused`).
"""

from __future__ import annotations

from typing import Any

from google.agents.cli.hub._eval_label_http import (
    label_cli_response,
    validate_metric_and_key,
    validate_optional_bool,
    validate_optional_id,
    validate_optional_int,
    validate_optional_name,
    validate_optional_reason,
    validate_optional_role,
    validate_optional_score,
    validate_optional_tags,
    validate_optional_text,
    validate_optional_verdict,
    validate_required_text,
)
from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route
from google.agents.cli.hub.runner import ParamError, id_param, name_param

_ALLOWED_FIELDS = frozenset(
    {
        "case_id",
        "trial_index",
        "metric",
        "key",
        "score",
        "verdict",
        "reason",
        "tags",
        "step_number",
        "step_number_end",
        "action_id",
        "child_trajectory_id",
        "supersedes",
        "reviewer",
        "role",
        "blind",
        "project",
        "catalog_project",
        "no_publish",
    }
)


def post_eval_run_labels(request: ApiRequest) -> ApiResponse:
    refusal = request.refuse_writes()
    if refusal is not None:
        return refusal

    agent = name_param(request.params["agent"], "agent")
    run_id = id_param(request.params["run_id"], "run_id")
    body = request.json_body()
    flags = _validate_body_to_flags(body)

    args = ["eval", "annotate", run_id, "--agent", agent, *flags, "--json"]
    result = request.read_cli(args, plan=request.agent_plan(agent))
    response = label_cli_response("agents-cli eval annotate", result, success_status=201)
    if response.status == 201:
        request.context.invalidate_write("eval-annotate", agents=(agent,))
    return response


def _validate_body_to_flags(body: dict[str, Any]) -> list[str]:
    unknown = sorted(set(body) - _ALLOWED_FIELDS)
    if unknown:
        raise ParamError(f"Unknown field(s): {', '.join(unknown)}.")

    case_id = validate_required_text(body.get("case_id"), "case_id")
    trial_index = validate_optional_int(body.get("trial_index"), "trial_index", minimum=0)
    metric, key = validate_metric_and_key(body.get("metric"), body.get("key"))
    score = validate_optional_score(body.get("score"))
    verdict = validate_optional_verdict(body.get("verdict"))
    reason = validate_optional_reason(body.get("reason"))
    tags = validate_optional_tags(body.get("tags"))

    if score is None and verdict is None and reason is None and not tags:
        raise ParamError("Provide at least one of score, verdict, reason, or tags.")

    step_number = validate_optional_int(body.get("step_number"), "step_number", minimum=1)
    step_number_end = validate_optional_int(
        body.get("step_number_end"), "step_number_end", minimum=1
    )
    if step_number_end is not None:
        if step_number is None:
            raise ParamError("step_number_end requires step_number.")
        if step_number_end < step_number:
            raise ParamError(
                "step_number_end must be greater than or equal to step_number."
            )

    action_id = validate_optional_text(body.get("action_id"), "action_id")
    child_trajectory_id = validate_optional_text(
        body.get("child_trajectory_id"), "child_trajectory_id"
    )
    supersedes = validate_optional_id(body.get("supersedes"), "supersedes")
    reviewer = validate_optional_text(body.get("reviewer"), "reviewer")
    role = validate_optional_role(body.get("role"))
    blind = validate_optional_bool(body.get("blind"), "blind")
    project = validate_optional_name(body.get("project"), "project")
    catalog_project = validate_optional_name(
        body.get("catalog_project"), "catalog_project"
    )
    no_publish = validate_optional_bool(body.get("no_publish"), "no_publish")

    flags: list[str] = ["--case", case_id]
    if trial_index is not None:
        flags.extend(["--trial", str(trial_index)])
    if metric is not None:
        flags.extend(["--metric", metric])
    if key is not None:
        flags.extend(["--key", key])
    if score is not None:
        score_str = str(score)
        if score_str.startswith("-"):
            flags.append(f"--score={score_str}")
        else:
            flags.extend(["--score", score_str])
    if verdict is not None:
        flags.extend(["--verdict", verdict])
    if reason is not None:
        flags.extend(["--reason", reason])
    for tag in tags:
        flags.extend(["--tag", tag])
    if step_number is not None:
        flags.extend(["--step", str(step_number)])
    if step_number_end is not None:
        flags.extend(["--step-end", str(step_number_end)])
    if action_id is not None:
        flags.extend(["--action", action_id])
    if child_trajectory_id is not None:
        flags.extend(["--child-trajectory", child_trajectory_id])
    if supersedes is not None:
        flags.extend(["--supersedes", supersedes])
    if reviewer is not None:
        flags.extend(["--reviewer", reviewer])
    if role is not None:
        flags.extend(["--role", role])
    if blind:
        flags.append("--blind")
    if project is not None:
        flags.extend(["--project", project])
    if catalog_project is not None:
        flags.extend(["--catalog-project", catalog_project])
    if no_publish:
        flags.append("--no-publish")
    return flags


ROUTE = Route(
    "POST",
    "/agents/{agent}/evals/runs/{run_id}/labels",
    post_eval_run_labels,
)
