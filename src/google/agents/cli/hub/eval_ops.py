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

"""Structured Hub read operations for eval routes."""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self

from google.agents.cli._runner import (
    INSTALLED_EXTENSIONS_ONLY_ENV,
    USER_EXTENSIONS_ONLY_ENV,
)
from google.agents.cli.hub.runner import ExtensionScope, RunPlan

_LIMITING_ENV = (INSTALLED_EXTENSIONS_ONLY_ENV, USER_EXTENSIONS_ONLY_ENV)


def _opt_flags(pairs: Sequence[tuple[str, str | None]]) -> list[str]:
    flags: list[str] = []
    for flag, value in pairs:
        if value is not None:
            flags += [flag, value]
    return flags


def _limiting_env_blocks_repo_scope(plan: RunPlan) -> bool:
    return plan.scope is ExtensionScope.REPO and any(
        os.environ.get(name) == "1" for name in _LIMITING_ENV
    )


@dataclass(frozen=True)
class _EvalOp:
    """Shared default for typed Hub eval read operations."""

    def with_refresh(self) -> Self:
        return self

    def can_run_in_process(self, plan: RunPlan) -> bool:
        return not _limiting_env_blocks_repo_scope(plan)


@dataclass(frozen=True)
class EvalRunsListOp(_EvalOp):
    """`agents-cli eval runs list --agent ...`."""

    agent: str
    project: str | None = None
    catalog_project: str | None = None
    cases: bool = False

    def to_argv(self) -> tuple[str, ...]:
        flags = _opt_flags(
            (
                ("--project", self.project),
                ("--catalog-project", self.catalog_project),
            )
        )
        if self.cases:
            flags.append("--cases")
        return ("eval", "runs", "list", "--agent", self.agent, *flags, "--json")

    def execute_in_process(
        self, client: Any, *, cwd: Path, user_config_dir: Path
    ) -> dict[str, Any]:
        from google.agents.cli.eval._bundles import list_eval_runs
        from google.agents.cli.eval.cmd_runs import CASES_DEFAULT

        return list_eval_runs(
            agent=self.agent,
            project=self.project,
            catalog_project=self.catalog_project,
            cwd=cwd,
            user_config_dir=user_config_dir,
            client=client,
            cases_limit=CASES_DEFAULT if self.cases else 0,
        )


@dataclass(frozen=True)
class EvalRunShowOp(_EvalOp):
    """`agents-cli eval runs show RUN_ID --agent ...`."""

    agent: str
    run_id: str
    project: str | None = None
    catalog_project: str | None = None

    def to_argv(self) -> tuple[str, ...]:
        flags = _opt_flags(
            (
                ("--project", self.project),
                ("--catalog-project", self.catalog_project),
            )
        )
        return (
            "eval",
            "runs",
            "show",
            self.run_id,
            "--agent",
            self.agent,
            *flags,
            "--json",
        )

    def execute_in_process(
        self, client: Any, *, cwd: Path, user_config_dir: Path
    ) -> dict[str, Any]:
        from google.agents.cli.eval._bundles import show_eval_run

        return show_eval_run(
            self.run_id,
            agent=self.agent,
            project=self.project,
            catalog_project=self.catalog_project,
            cwd=cwd,
            user_config_dir=user_config_dir,
            client=client,
        )


@dataclass(frozen=True)
class EvalRunTrajectoryOp(_EvalOp):
    """`agents-cli eval runs trajectory RUN_ID TRAJECTORY_ID --agent ...`."""

    agent: str
    run_id: str
    trajectory_id: str
    project: str | None = None
    catalog_project: str | None = None
    events: bool = False

    def to_argv(self) -> tuple[str, ...]:
        flags = _opt_flags(
            (
                ("--project", self.project),
                ("--catalog-project", self.catalog_project),
            )
        )
        if self.events:
            flags.append("--events")
        return (
            "eval",
            "runs",
            "trajectory",
            self.run_id,
            self.trajectory_id,
            "--agent",
            self.agent,
            *flags,
            "--json",
        )

    def execute_in_process(
        self, client: Any, *, cwd: Path, user_config_dir: Path
    ) -> dict[str, Any]:
        from google.agents.cli.eval._bundles import show_eval_trajectory

        return show_eval_trajectory(
            self.run_id,
            self.trajectory_id,
            agent=self.agent,
            project=self.project,
            catalog_project=self.catalog_project,
            cwd=cwd,
            user_config_dir=user_config_dir,
            client=client,
            events=self.events,
        )


@dataclass(frozen=True)
class EvalDatasetsListOp(_EvalOp):
    """`agents-cli eval dataset list --agent ...`."""

    agent: str

    def to_argv(self) -> tuple[str, ...]:
        return ("eval", "dataset", "list", "--agent", self.agent, "--json")

    def execute_in_process(
        self, client: Any, *, cwd: Path, user_config_dir: Path
    ) -> dict[str, Any]:
        del client
        from google.agents.cli.eval._datasets import list_eval_datasets

        return list_eval_datasets(
            agent=self.agent,
            cwd=cwd,
            user_config_dir=user_config_dir,
        )


@dataclass(frozen=True)
class EvalDatasetShowOp(_EvalOp):
    """`agents-cli eval dataset show DATASET_ID --agent ...`."""

    agent: str
    dataset_id: str

    def to_argv(self) -> tuple[str, ...]:
        return (
            "eval",
            "dataset",
            "show",
            self.dataset_id,
            "--agent",
            self.agent,
            "--json",
        )

    def execute_in_process(
        self, client: Any, *, cwd: Path, user_config_dir: Path
    ) -> dict[str, Any]:
        del client
        from google.agents.cli.eval._datasets import show_eval_dataset

        return show_eval_dataset(
            self.dataset_id,
            agent=self.agent,
            cwd=cwd,
            user_config_dir=user_config_dir,
        )


@dataclass(frozen=True)
class EvalExperimentsListOp(_EvalOp):
    """`agents-cli eval experiment list --agent ...`."""

    agent: str
    project: str | None = None
    catalog_project: str | None = None

    def to_argv(self) -> tuple[str, ...]:
        flags = _opt_flags(
            (
                ("--project", self.project),
                ("--catalog-project", self.catalog_project),
            )
        )
        return (
            "eval",
            "experiment",
            "list",
            "--agent",
            self.agent,
            *flags,
            "--json",
        )

    def execute_in_process(
        self, client: Any, *, cwd: Path, user_config_dir: Path
    ) -> dict[str, Any]:
        from google.agents.cli.eval._experiments import list_eval_experiments

        return list_eval_experiments(
            agent=self.agent,
            project=self.project,
            catalog_project=self.catalog_project,
            cwd=cwd,
            user_config_dir=user_config_dir,
            client=client,
        )


@dataclass(frozen=True)
class EvalExperimentShowOp(_EvalOp):
    """`agents-cli eval experiment show EXPERIMENT_ID --agent ...`."""

    agent: str
    experiment_id: str
    project: str | None = None
    catalog_project: str | None = None

    def to_argv(self) -> tuple[str, ...]:
        from google.agents.cli.hub._eval_experiment_http import experiment_id_argv

        flags = _opt_flags(
            (
                ("--project", self.project),
                ("--catalog-project", self.catalog_project),
            )
        )
        return tuple(
            experiment_id_argv(
                "show",
                self.experiment_id,
                ["--agent", self.agent, *flags, "--json"],
            )
        )

    def execute_in_process(
        self, client: Any, *, cwd: Path, user_config_dir: Path
    ) -> dict[str, Any]:
        from google.agents.cli.eval._experiments import show_eval_experiment

        return show_eval_experiment(
            self.experiment_id,
            agent=self.agent,
            project=self.project,
            catalog_project=self.catalog_project,
            include_acc_url=True,
            cwd=cwd,
            user_config_dir=user_config_dir,
            client=client,
        )


@dataclass(frozen=True)
class EvalLabelsListOp(_EvalOp):
    """`agents-cli eval labels list RUN_ID --agent ...`."""

    agent: str
    run_id: str
    case_id: str | None = None
    trial_index: int | None = None
    include_superseded: bool = False
    project: str | None = None
    catalog_project: str | None = None

    def to_argv(self) -> tuple[str, ...]:
        args = ["eval", "labels", "list", self.run_id, "--agent", self.agent]
        if self.case_id:
            args.extend(["--case", self.case_id])
        if self.trial_index is not None:
            args.extend(["--trial", str(self.trial_index)])
        if self.include_superseded:
            args.append("--include-superseded")
        args.extend(
            _opt_flags(
                (
                    ("--project", self.project),
                    ("--catalog-project", self.catalog_project),
                )
            )
        )
        args.append("--json")
        return tuple(args)

    def execute_in_process(
        self, client: Any, *, cwd: Path, user_config_dir: Path
    ) -> dict[str, Any]:
        from google.agents.cli.eval._annotations import (
            list_run_labels,
            resolve_run_for_list,
        )

        discovery_notes: list[str] = []
        run_id, repo_root, eff_agent, cfg, run_traj_ids = resolve_run_for_list(
            self.run_id,
            agent=self.agent,
            cwd=cwd,
            user_config_dir=user_config_dir,
            notes=discovery_notes,
        )
        return list_run_labels(
            run_id,
            repo_root=repo_root,
            agent_name=eff_agent,
            config=cfg,
            case_id=self.case_id,
            trial_index=self.trial_index,
            include_superseded=self.include_superseded,
            project=self.project,
            catalog_project=self.catalog_project,
            user_config_dir=user_config_dir,
            client=client,
            run_trajectory_ids=run_traj_ids,
            initial_notes=discovery_notes,
        )


@dataclass(frozen=True)
class EvalMetricsListOp(_EvalOp):
    """`agents-cli eval metric list [--agent ...]`."""

    agent: str | None = None

    def to_argv(self) -> tuple[str, ...]:
        if self.agent:
            return ("eval", "metric", "list", "--agent", self.agent, "--json")
        return ("eval", "metric", "list", "--json")

    def execute_in_process(
        self, client: Any, *, cwd: Path, user_config_dir: Path
    ) -> dict[str, Any]:
        del client
        from google.agents.cli.eval.cmd_metric import build_eval_metrics_doc

        payload, _shadowed, _metrics = build_eval_metrics_doc(
            agent=self.agent,
            cwd=cwd,
            user_config_dir=user_config_dir,
        )
        return payload


EVAL_OPS = (
    EvalRunsListOp,
    EvalRunShowOp,
    EvalRunTrajectoryOp,
    EvalDatasetsListOp,
    EvalDatasetShowOp,
    EvalExperimentsListOp,
    EvalExperimentShowOp,
    EvalLabelsListOp,
    EvalMetricsListOp,
)
