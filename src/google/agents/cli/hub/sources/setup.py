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

"""Guided setup for `self_serve: true` free, reversible source prerequisites."""

from __future__ import annotations

from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Any

from google.agents.cli import _runner
from google.agents.cli._json_output import CommandError
from google.agents.cli.hub.contracts.sources import (
    SourceDeclaration,
    SourceRequirement,
    SourceScope,
    SourceStatusEntry,
)
from google.agents.cli.hub.sources._probe import ProbeClient
from google.agents.cli.hub.sources.registry import (
    SourceRegistry,
    default_registry,
    evaluate_source,
)

SOURCE_SETUP_SCHEMA = "source-setup/v1"
ProgressCallback = Callable[[str, str, int, int], None]
RunnerCallback = Callable[..., Any]


@dataclass(frozen=True)
class SourceSetupPlan:
    """Partitioned unsatisfied requirements for one source."""

    source: SourceDeclaration
    project: str | None
    entry: SourceStatusEntry
    runnable: tuple[SourceRequirement, ...]
    refused: tuple[SourceRequirement, ...]


def is_self_serve_step(req: SourceRequirement) -> bool:
    """Return True only for free, reversible API-enablement steps."""
    # Even if a declaration marks a paid tier, allowlist, or IAM grant as
    # self_serve, ACC only automates free API enablement.
    return req.self_serve and req.kind == "api"


def plan_source_setup(
    source: SourceDeclaration,
    scope: SourceScope,
    *,
    off_sources: Collection[str] = (),
) -> SourceSetupPlan:
    """Evaluate `source` and split unsatisfied steps into runnable vs refused."""
    entry = evaluate_source(source, scope, off_sources=off_sources)
    project = scope.project or (
        scope.catalog_projects[0] if scope.catalog_projects else None
    )
    unsatisfied = [r for r in entry.requirements if not r.satisfied]
    runnable = tuple(r for r in unsatisfied if is_self_serve_step(r))
    refused = tuple(r for r in unsatisfied if not is_self_serve_step(r))
    return SourceSetupPlan(
        source=source,
        project=project,
        entry=entry,
        runnable=runnable,
        refused=refused,
    )


def format_refused_guidance(requirements: Collection[SourceRequirement]) -> str:
    """Build an actionable message with console/docs links for manual steps."""
    lines: list[str] = []
    for req in requirements:
        parts = [f"{req.label} ({req.kind}, requires {req.who})"]
        if req.cost_note:
            parts.append(f"Cost: {req.cost_note}")
        links: list[str] = []
        if req.how.console_url:
            links.append(f"Console: {req.how.console_url}")
        if req.how.docs_url:
            links.append(f"Docs: {req.how.docs_url}")
        if req.how.command:
            links.append(f"Command: {req.how.command}")
        if links:
            parts.append(" | ".join(links))
        lines.append("- " + "; ".join(parts))
    return "\n".join(lines)


def run_source_setup(
    source_id: str,
    scope: SourceScope,
    *,
    registry: SourceRegistry | None = None,
    off_sources: Collection[str] = (),
    probe: ProbeClient | None = None,
    confirmed: bool = False,
    confirm_cb: Callable[[SourceSetupPlan], bool] | None = None,
    run_cmd: RunnerCallback | None = None,
    on_progress: ProgressCallback | None = None,
) -> dict[str, Any]:
    """Run only `self_serve: true` free steps for `source_id` after confirmation."""
    active_probe = probe or ProbeClient()
    active_registry = registry or default_registry(active_probe)
    source = active_registry.get(source_id)
    if source is None:
        valid = ", ".join(active_registry.ids())
        raise CommandError(
            "unknown_source",
            f"Unknown source {source_id!r}. Valid sources: {valid}.",
        )
    if source_id in off_sources:
        raise CommandError(
            "source_off",
            f"Source {source_id!r} is disabled in hub configuration.",
        )

    plan = plan_source_setup(source, scope, off_sources=off_sources)
    if plan.entry.status == "ready":
        return {
            "schema": SOURCE_SETUP_SCHEMA,
            "source": source_id,
            "project": plan.project,
            "status": plan.entry.status,
            "applied": [],
            "remaining": [],
            "entry": plan.entry.to_dict(),
        }

    if plan.project is None and plan.entry.status == "unavailable":
        raise CommandError(
            "no_project",
            "No Google Cloud project is configured. Pass --project or set one in hub.yaml.",
        )

    signed_in, sign_in_note = active_probe.check_signed_in()
    if not signed_in and plan.entry.status == "no_access":
        raise CommandError(
            "not_signed_in",
            sign_in_note or "Sign in with: gcloud auth application-default login",
        )

    if not plan.runnable:
        guidance = format_refused_guidance(plan.refused)
        raise CommandError(
            "setup_refused",
            f"Source {source_id!r} has no self-serve free steps to run; "
            f"paid tiers, allowlists, and IAM role grants require manual action:\n{guidance}",
        )

    if plan.project is None:
        raise CommandError(
            "no_project",
            "No Google Cloud project is configured. Pass --project or set one in hub.yaml.",
        )

    if not confirmed:
        if confirm_cb is None:
            raise CommandError(
                "confirmation_required",
                "Pass --yes to confirm applying free, reversible setup steps.",
            )
        if not confirm_cb(plan):
            raise CommandError(
                "cancelled",
                f"Setup cancelled for {source_id!r}.",
                exit_code=1,
            )

    runner = run_cmd or _runner.run
    applied: list[str] = []
    total = len(plan.runnable)
    for index, req in enumerate(plan.runnable, start=1):
        if on_progress is not None:
            on_progress(
                "enable_api",
                f"Enabling {req.label} ({req.id}) on {plan.project}...",
                index,
                total,
            )
        runner(
            ["gcloud", "services", "enable", req.id, f"--project={plan.project}"],
            capture=True,
            check=True,
        )
        applied.append(req.id)

    active_probe.clear_cache()
    if on_progress is not None:
        on_progress("verify", f"Re-checking readiness for {source_id}...", total, total)
    updated = evaluate_source(source, scope, off_sources=off_sources)
    remaining = [r.to_dict() for r in updated.requirements if not r.satisfied]
    return {
        "schema": SOURCE_SETUP_SCHEMA,
        "source": source_id,
        "project": plan.project,
        "status": updated.status,
        "applied": applied,
        "remaining": remaining,
        "entry": updated.to_dict(),
    }
