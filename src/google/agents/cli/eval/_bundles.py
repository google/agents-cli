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

"""Normalize Eval RFC run bundles and legacy grade results."""

from __future__ import annotations

import contextlib
import contextvars
import datetime
import functools
import json
import re
import threading
import urllib.parse
from collections.abc import Callable, Collection, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, cast

import click

if TYPE_CHECKING:
    from google.agents.cli._project import ProjectConfig

from google.agents.cli._gcp_client import (
    HTTP_POOL_SIZE,
    STORAGE_API_BASE,
    GcpClient,
    GcpHttpError,
    GcsObject,
    catalog_bucket_name,
    list_gcs_level,
    list_gcs_objects,
)
from google.agents.cli._json_output import CommandError
from google.agents.cli.deployments._atif2_ndjson import parse_trajectory_bytes
from google.agents.cli.deployments._gcp import configured_catalog_projects
from google.agents.cli.eval import _config, _paths
from google.agents.cli.eval._adk_history import (
    adk_eval_history_trajectory,
    discover_adk_eval_history_files,
    is_adk_evalset_result_file,
    normalize_adk_evalset_result_file,
)
from google.agents.cli.eval._agentdata_atif import case_to_atif
from google.agents.cli.eval._dataset_catalog import DatasetCatalog
from google.agents.cli.eval._datasets import resolve_local_eval_repo
from google.agents.cli.eval._run_model import (
    EVAL_RUNS_LIST_SCHEMA,
    EVAL_RUNS_SHOW_SCHEMA,
    EVAL_RUNS_SUMMARY_SCHEMA,
    EVAL_TRAJECTORY_SCHEMA,
    LISTING_MAX_BYTES,
    MAX_FILE_BYTES,
    RESERVED_RESULTS_FOLDERS,
    BundleEntry,
    NormalizedBundle,
    normalize_legacy_grade_result,
    normalize_rfc_run_bundle,
    sanitize_finite,
    sanitize_trajectory,
    strip_env_values,
)
from google.agents.cli.eval._served_evals import (
    HARBOR_REPO_HOOK,
    ServedEvals,
    deadline,
    inside_evals_hook,
    served_eval_run,
    served_eval_runs,
    served_eval_runs_many,
    served_eval_trajectory,
    served_harbor_results_run,
    served_harbor_results_runs,
    served_harbor_results_trajectory,
    served_repo_harbor_run,
    served_repo_harbor_runs,
    served_repo_harbor_trajectory,
)
from google.agents.cli.eval._shared_reads import shared, sharing, sharing_reads
from google.agents.cli.hub import records as hub_records

# Valid GCS bucket name (lowercase letters, digits, hyphens, dots, underscores).
_GCS_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]$")
# Agents read at once by `summarize_eval_runs`; each read waits on GCS, not CPU.
_SUMMARY_WORKERS = 16
# Newest published runs read per home bucket for list vs fleet summary contexts.
PUBLISHED_RUNS_LIST_WINDOW = 30
PUBLISHED_RUNS_SUMMARY_WINDOW = 10
# Shared HTTP concurrency bound across parallel agent reads in `summarize_eval_runs`.
_published_http_sem: contextvars.ContextVar[threading.Semaphore | None] = (
    contextvars.ContextVar("eval_published_http_sem", default=None)
)


def list_eval_runs(
    *,
    agent: str | None = None,
    project: str | None = None,
    catalog_project: str | None = None,
    repo_path: Path | None = None,
    harbor_results: str | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
    client: GcpClient | None = None,
    cases_limit: int = 0,
    until: float | None = None,
    read_served: Callable[[], list[ServedEvals]] | None = None,
    published_limit: int = PUBLISHED_RUNS_LIST_WINDOW,
    runs_limit: int | None = None,
    unread_out: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return `eval-runs-list/v1` with normalized runs.

    A `cases_limit` above 0 adds `cases`: the case results of the newest
    `cases_limit` runs by run id, as `eval runs show` prints them, so a reader
    needs no show call per run. For an agent no local repo or flag resolves, the
    runs of the extensions' evals hooks are added (`_served_evals`), by `until`
    (`_served_evals.deadline()` from now when None). `read_served` answers for the hooks
    when the caller has already asked them (`summarize_eval_runs`).
    """
    notes: list[str] = []
    until = deadline() if until is None else until
    resolved_local = resolve_local_eval_repo(
        agent=agent,
        repo_path=repo_path,
        cwd=cwd,
        user_config_dir=user_config_dir,
        notes=notes,
    )
    repo_root, _resolved_agent, _cfg = resolved_local
    asked = (
        agent
        if agent
        and repo_root is None
        and repo_path is None
        and not harbor_results
        and not inside_evals_hook()
        else None
    )
    # The hooks wait on their own reads, so they run beside core's.
    with ThreadPoolExecutor(max_workers=1) as pool:
        served = (
            pool.submit(
                contextvars.copy_context().run,
                read_served
                or functools.partial(
                    served_eval_runs,
                    asked,
                    cases_limit=cases_limit,
                    runs_limit=runs_limit,
                    project=project,
                    catalog_project=catalog_project,
                    client=client,
                    user_config_dir=user_config_dir,
                    until=until,
                ),
            )
            if asked
            else None
        )
        bundles, eff_agent, repo_root, history_only_ids = _collect_all_eval_data(
            agent=agent,
            project=project,
            catalog_project=catalog_project,
            repo_path=repo_path,
            bundle_location=harbor_results,
            bundle_index=True,
            cwd=cwd,
            user_config_dir=user_config_dir,
            client=client,
            notes=notes,
            cases_limit=cases_limit,
            published_limit=published_limit,
            runs_limit=runs_limit,
            until=until,
            resolved_local=resolved_local,
        )
        # Context.run hides the return type from the checker.
        answers = cast("list[ServedEvals]", served.result() if served is not None else [])
    if repo_root is not None and not harbor_results:
        repo_served = shared(
            (
                "repo-harbor-list",
                str(repo_root),
                cases_limit,
                runs_limit,
                project,
                str(user_config_dir),
            ),
            lambda: served_repo_harbor_runs(
                eff_agent or agent or repo_root.name,
                repo_root,
                cases_limit=cases_limit,
                runs_limit=runs_limit,
                project=project,
                user_config_dir=user_config_dir,
                until=until,
            ),
        )
        answers = [*answers, repo_served]
    returned_bundles = (
        [b for b in bundles if b.run["run_id"] not in history_only_ids]
        if history_only_ids
        else bundles
    )
    served_added = _served_bundles(
        answers, returned_bundles, notes, unread_out=unread_out
    )
    if history_only_ids and served_added:
        served_ids = {b.run["run_id"] for b in served_added}
        history_only_ids -= served_ids
        bundles = [b for b in bundles if b.run["run_id"] not in served_ids]
    bundles += served_added
    runs = [
        _strip_list_heavy_config(dict(r))
        for r in sorted((b.run for b in bundles), key=_newest_first, reverse=True)
    ]
    from google.agent_eval.verdicts import annotate_run_verdicts

    annotate_run_verdicts(runs)
    if history_only_ids:
        runs = [r for r in runs if r["run_id"] not in history_only_ids]
    doc: dict[str, Any] = {
        "schema": EVAL_RUNS_LIST_SCHEMA,
        "agent": eff_agent,
        "runs": runs,
        "notes": notes,
    }
    if cases_limit > 0:
        doc["cases"] = _newest_cases(bundles, runs, cases_limit)
    return doc


def _extension_agent(
    agent: str | None,
    repo_path: Path | None,
    harbor_results: str | None,
    cwd: Path | None,
    user_config_dir: Path | None,
) -> str | None:
    """`agent` when the extensions' evals hooks answer for it: no flag or local repo says where its runs are.

    Never inside an evals hook, so a hook that asks `eval runs` again can't loop.
    """
    if not agent or repo_path is not None or harbor_results or inside_evals_hook():
        return None
    repo_root, _, _ = resolve_local_eval_repo(
        agent=agent,
        repo_path=None,
        cwd=cwd,
        user_config_dir=user_config_dir,
        notes=[],
    )
    return agent if repo_root is None else None


def _served_bundles(
    answers: Sequence[ServedEvals],
    bundles: Sequence[NormalizedBundle],
    notes: list[str],
    *,
    unread_out: list[dict[str, Any]] | None = None,
) -> list[NormalizedBundle]:
    """The hooks' runs that core does not have; core's run wins on a shared id."""
    ids = {b.run["run_id"] for b in bundles}
    added: list[NormalizedBundle] = []
    for answer in answers:
        notes.extend(n for n in answer.notes if n not in notes)
        if unread_out is not None and answer.unread:
            unread_out.extend(answer.unread)
        if answer.doc is None:
            continue
        for run in answer.doc["runs"]:
            if run["run_id"] in ids:
                continue
            ids.add(run["run_id"])
            added.append(
                NormalizedBundle(run, answer.doc["cases"].get(run["run_id"], []))
            )
    return added


def _strip_list_heavy_config(run_doc: dict[str, Any]) -> dict[str, Any]:
    """Omit large `instructions` text from `agent.config` on list responses (`show` keeps full)."""
    raw_agent = run_doc.get("agent")
    if not isinstance(raw_agent, Mapping):
        return run_doc
    raw_cfg = raw_agent.get("config")
    if not isinstance(raw_cfg, Mapping) or "instructions" not in raw_cfg:
        return run_doc
    trimmed_cfg = {k: v for k, v in raw_cfg.items() if k != "instructions"}
    updated_agent = dict(raw_agent)
    if trimmed_cfg:
        updated_agent["config"] = trimmed_cfg
    else:
        updated_agent.pop("config", None)
    return {**run_doc, "agent": updated_agent}


def _newest_first(run: Mapping[str, Any]) -> tuple[str, str]:
    """Sort key for runs, newest first with `reverse=True`."""
    return (run.get("created_at") or "", run.get("run_id") or "")


def _newest_cases(
    bundles: Sequence[NormalizedBundle], runs: Sequence[Mapping[str, Any]], limit: int
) -> dict[str, list[dict[str, Any]]]:
    """The cases of the first `limit` run ids in `runs` order."""
    by_id: dict[str, list[dict[str, Any]]] = {}
    for bundle in bundles:
        # The first bundle with an id wins, as in `show_eval_run`.
        by_id.setdefault(bundle.run["run_id"], bundle.cases)
    cases: dict[str, list[dict[str, Any]]] = {}
    for run in runs:
        if len(cases) == limit:
            break
        cases.setdefault(run["run_id"], by_id[run["run_id"]])
    return cases


def summarize_eval_runs(
    agents: Sequence[str],
    *,
    project: str | None = None,
    catalog_project: str | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
    client: GcpClient | None = None,
) -> dict[str, Any]:
    """Return `eval-runs-summary/v1`: `list_eval_runs` for each agent, read in one process.

    An agent whose read fails is listed under `errors`; when every agent fails,
    the first failure is raised. A read every agent makes the same way (the
    catalog's records, Harbor's answer for agents with no repo) is made once
    (`_shared_reads`), and so is each extension's evals hook for a fleet: it is asked
    about all of the fleet's agents in one run (`served_eval_runs_many`). A hook
    that could not answer is listed under `unread`, so the hub keeps no such read.
    """
    names = list(dict.fromkeys(agents))
    shared = client or GcpClient()
    # One deadline for every agent's evals hooks: the hub stops the whole command.
    until = deadline()

    sem_token = _published_http_sem.set(threading.Semaphore(HTTP_POOL_SIZE))
    try:
        with (
            sharing_reads(),
            ThreadPoolExecutor(
                max_workers=max(1, min(_SUMMARY_WORKERS, len(names)))
            ) as pool,
        ):
            # A context can't be entered by two threads at once, so each task gets a copy.
            asked = [
                a for a in names if _extension_agent(a, None, None, cwd, user_config_dir)
            ]
            served = pool.submit(
                contextvars.copy_context().run,
                functools.partial(
                    served_eval_runs_many,
                    asked,
                    runs_limit=PUBLISHED_RUNS_SUMMARY_WINDOW,
                    project=project,
                    catalog_project=catalog_project,
                    client=shared,
                    user_config_dir=user_config_dir,
                    until=until,
                ),
            )

            def _answers() -> dict[str, list[ServedEvals]]:
                # One hook exception must not fail the agents' own reads.
                return (
                    {}
                    if served.exception()
                    else cast("dict[str, list[ServedEvals]]", served.result())
                )

            repo_unread: list[dict[str, Any]] = []
            repo_unread_lock = threading.Lock()

            def read(agent: str) -> dict[str, Any] | click.ClickException:
                agent_unread: list[dict[str, Any]] = []
                try:
                    return list_eval_runs(
                        agent=agent,
                        project=project,
                        catalog_project=catalog_project,
                        cwd=cwd,
                        user_config_dir=user_config_dir,
                        client=shared,
                        until=until,
                        read_served=lambda: _answers().get(agent, []),
                        published_limit=PUBLISHED_RUNS_SUMMARY_WINDOW,
                        runs_limit=PUBLISHED_RUNS_SUMMARY_WINDOW,
                        unread_out=agent_unread,
                    )
                except click.ClickException as exc:
                    return exc
                finally:
                    if agent_unread:
                        with repo_unread_lock:
                            repo_unread.extend(agent_unread)

            contexts = [contextvars.copy_context() for _ in names]
            results = list(pool.map(lambda c, a: c.run(read, a), contexts, names))
            answers = _answers()
    finally:
        _published_http_sem.reset(sem_token)
    docs = [r for r in results if isinstance(r, dict)]
    failures = [
        (agent, r)
        for agent, r in zip(names, results, strict=True)
        if isinstance(r, click.ClickException)
    ]
    if failures and not docs:
        raise failures[0][1]
    doc: dict[str, Any] = {
        "schema": EVAL_RUNS_SUMMARY_SCHEMA,
        "agents": docs,
        "errors": [{"agent": a, "message": e.message} for a, e in failures],
    }
    unread = _unread(answers, extra=repo_unread)
    if unread:
        doc["unread"] = unread
    return doc


def _unread(
    answers: Mapping[str, Sequence[ServedEvals]],
    *,
    extra: Sequence[Mapping[str, Any]] = (),
) -> list[dict[str, Any]]:
    """The hooks that could not answer, each once however many agents it was asked about."""
    seen: dict[tuple[Any, ...], dict[str, Any]] = {}
    for served in answers.values():
        for answer in served:
            for entry in answer.unread:
                seen.setdefault(tuple(entry.values()), dict(entry))
    for entry in extra:
        seen.setdefault(tuple(entry.values()), dict(entry))
    return list(seen.values())


def show_eval_run(
    run_id: str,
    *,
    agent: str | None = None,
    project: str | None = None,
    catalog_project: str | None = None,
    repo_path: Path | None = None,
    harbor_results: str | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
    client: GcpClient | None = None,
) -> dict[str, Any]:
    """Return `eval-runs-show/v1` for a single normalized run bundle.

    For an agent no local repo or flag resolves, the extensions' evals hooks are
    asked when core has no such run (`_served_evals`).
    """
    notes: list[str] = []
    until = deadline()
    cand_path = Path(run_id).expanduser()
    if cand_path.exists():
        resolved = cand_path.resolve()
        if resolved.is_dir() and (resolved / "run.json").is_file():
            loaded = load_local_run_bundle(resolved, repo_root=None, notes=notes)
            if loaded is not None:
                return {
                    "schema": EVAL_RUNS_SHOW_SCHEMA,
                    "run": loaded.run,
                    "cases": loaded.cases,
                    "notes": notes,
                }
        if resolved.is_file():
            if is_adk_evalset_result_file(resolved):
                loaded = normalize_adk_evalset_result_file(
                    resolved,
                    repo_root=None,
                    agent_name=agent,
                    framework=None,
                    notes=notes,
                )
            else:
                loaded = normalize_legacy_result_file(
                    resolved,
                    repo_root=None,
                    agent_name=agent,
                    framework=None,
                    notes=notes,
                )
            return {
                "schema": EVAL_RUNS_SHOW_SCHEMA,
                "run": loaded.run,
                "cases": loaded.cases,
                "notes": notes,
            }

    resolved_local = resolve_local_eval_repo(
        agent=agent,
        repo_path=repo_path,
        cwd=cwd,
        user_config_dir=user_config_dir,
        notes=notes,
    )
    local_root, _local_agent, _local_cfg = resolved_local
    if local_root is not None and not harbor_results and hub_records.is_name(run_id):
        artifacts_dir = local_root / _paths.ARTIFACTS_DIR
        runs_dir = artifacts_dir / "runs"
        cand_dir = runs_dir / run_id
        run_json = cand_dir / "run.json"
        if (
            not artifacts_dir.is_symlink()
            and runs_dir.is_dir()
            and not runs_dir.is_symlink()
            and cand_dir.is_dir()
            and not cand_dir.is_symlink()
            and _is_within(cand_dir, local_root)
            and cand_dir.resolve().parent == runs_dir.resolve()
            and run_json.is_file()
            and _is_within(run_json, cand_dir)
        ):
            loaded = load_local_run_bundle(cand_dir, repo_root=local_root, notes=notes)
            if loaded is not None and loaded.run.get("run_id") == run_id:
                return {
                    "schema": EVAL_RUNS_SHOW_SCHEMA,
                    "run": loaded.run,
                    "cases": loaded.cases,
                    "notes": notes,
                }

    # A published catalog run or explicit bundle location reads only the matched run.
    bundles, eff_agent, repo_root, _ = _collect_all_eval_data(
        agent=agent,
        project=project,
        catalog_project=catalog_project,
        repo_path=repo_path,
        bundle_location=harbor_results,
        bundle_index=False,
        cwd=cwd,
        user_config_dir=user_config_dir,
        client=client,
        notes=notes,
        published_run_id=run_id,
        until=until,
        resolved_local=resolved_local,
    )
    for bundle in bundles:
        if bundle.run["run_id"] == run_id:
            return {
                "schema": EVAL_RUNS_SHOW_SCHEMA,
                "run": bundle.run,
                "cases": bundle.cases,
                "notes": notes,
            }
    if repo_root is not None and not harbor_results:
        repo_served = served_repo_harbor_run(
            eff_agent or agent or repo_root.name,
            repo_root,
            run_id,
            project=project,
            user_config_dir=user_config_dir,
            until=until,
        )
        if repo_served.doc is not None:
            return repo_served.doc
        notes.extend(repo_served.notes)
    asked = (
        agent
        if agent
        and repo_root is None
        and repo_path is None
        and not harbor_results
        and not inside_evals_hook()
        else None
    )
    if asked:
        served = served_eval_run(
            asked,
            run_id,
            project=project,
            catalog_project=catalog_project,
            client=client,
            user_config_dir=user_config_dir,
            until=until,
        )
        if served.doc is not None:
            return served.doc
        notes.extend(served.notes)

    raise CommandError(
        "not_found",
        f"Evaluation run '{run_id}' not found. "
        "Run `agents-cli eval runs list` to view available run IDs."
        + "".join(f"\n{note}" for note in notes),
    )


def show_eval_trajectory(
    run_id: str,
    trajectory_id: str,
    *,
    agent: str | None = None,
    project: str | None = None,
    catalog_project: str | None = None,
    repo_path: Path | None = None,
    harbor_results: str | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
    client: GcpClient | None = None,
    events: bool = False,
) -> dict[str, Any]:
    """Return `eval-trajectory/v1`: one case's trajectory, read on its own.

    A local run bundle (`artifacts/runs/<run_id>/`) answers from its
    `trajectories/index.jsonl`; an `eval run` with no bundle answers from its
    `artifacts/grade_results/results_*.json`, folding the case's `agent_data` events
    into ATIF with `format` `agentdata` (no tokens or cost: the file records none);
    a published catalog run (`gs://<home>-agents-cli/evals/<agent>/runs/<run_id>/`)
    reads its `trajectories/index.jsonl` and the single matched trajectory object;
    an explicit `--harbor-results` location reads directly from its Run Bundles;
    a local repo with Harbor files asks the user-scope `hub.harbor.evals` hook.
    For an agent no local repo or flag resolves, the extensions' evals hooks are
    asked when core can't read it (`_served_evals`).

    A local run bundle also says whether the trial kept its ADK events
    (`adk_events_available`), and with `events` returns them (`adk_events`), so
    the Playground can show the eval session read only.
    """
    notes: list[str] = []
    until = deadline()
    repo_root, eff_agent, cfg = resolve_local_eval_repo(
        agent=agent,
        repo_path=repo_path,
        cwd=cwd,
        user_config_dir=user_config_dir,
        notes=notes,
    )
    doc: dict[str, Any] = {
        "schema": EVAL_TRAJECTORY_SCHEMA,
        "run_id": run_id,
        "trajectory_id": trajectory_id,
        "format": None,
        "trajectory": None,
        "source_path": None,
        "notes": notes,
    }
    runs_dir = (
        repo_root / _paths.ARTIFACTS_DIR / "runs" if repo_root is not None else None
    )
    bundle_dir = runs_dir / run_id if runs_dir is not None else None
    if (
        bundle_dir is not None
        and runs_dir is not None
        and _is_within(bundle_dir, runs_dir)
        and (bundle_dir / "run.json").is_file()
    ):
        return _local_bundle_trajectory(bundle_dir, doc, events=events)

    if repo_root is not None:
        legacy = _legacy_result_trajectory(repo_root, doc)
        if legacy is not None:
            return legacy
        adk_traj = adk_eval_history_trajectory(repo_root, cfg, doc)
        if adk_traj is not None:
            return adk_traj

    published = _catalog_bundle_trajectory(
        doc,
        agent=eff_agent,
        project=project,
        catalog_project=catalog_project,
        user_config_dir=user_config_dir,
        client=client,
    )
    if published is not None:
        return published

    if harbor_results:
        loc_traj = _bundle_location_trajectory(
            doc,
            raw_location=harbor_results,
            repo_root=repo_root,
            project=project,
            catalog_project=catalog_project,
            user_config_dir=user_config_dir,
            client=client,
            until=until,
        )
        if loc_traj is not None:
            return loc_traj
    elif repo_root is not None:
        repo_traj = served_repo_harbor_trajectory(
            eff_agent or agent or repo_root.name,
            repo_root,
            run_id,
            trajectory_id,
            project=project,
            user_config_dir=user_config_dir,
            until=until,
        )
        if repo_traj.doc is not None:
            return repo_traj.doc
        notes.extend(repo_traj.notes)

    asked = _extension_agent(agent, repo_path, harbor_results, cwd, user_config_dir)
    if asked:
        served = served_eval_trajectory(
            asked,
            run_id,
            trajectory_id,
            project=project,
            catalog_project=catalog_project,
            client=client,
            user_config_dir=user_config_dir,
            until=until,
        )
        if served.doc is not None:
            return served.doc
        notes.extend(served.notes)

    raise CommandError(
        "not_found",
        f"Evaluation run '{run_id}' not found. "
        "Run `agents-cli eval runs list` to view available run IDs."
        + "".join(f"\n{note}" for note in notes),
    )


def _legacy_result_trajectory(
    repo_root: Path, doc: dict[str, Any]
) -> dict[str, Any] | None:
    """`doc` filled from a `grade_results/<run_id>.json` that `eval run` saved, or None.

    Those runs have no bundle: the case's events sit in the result's dataset, and the
    case's `trajectory_id` is the one `normalize_legacy_result_file` made for it.
    """
    run_id, trajectory_id = doc["run_id"], doc["trajectory_id"]
    grade_dir = repo_root / _paths.ARTIFACTS_DIR / _paths.GRADE_RESULTS_SUBDIR
    path = grade_dir / f"{run_id}.json"
    # Only what the run listing reads (`results_*.json`).
    if not (
        run_id.startswith("results_") and _is_within(path, grade_dir) and path.is_file()
    ):
        return None
    if path.stat().st_size > MAX_FILE_BYTES:
        doc["notes"].append(f"{run_id}: {path.name} is over {MAX_FILE_BYTES} bytes.")
        return doc
    try:
        raw = sanitize_finite(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(raw, Mapping):
        return None
    bundle = normalize_legacy_result_file(
        path, repo_root=repo_root, agent_name=None, framework=None, parsed=raw
    )
    pos = next(
        (i for i, c in enumerate(bundle.cases) if c["trajectory_id"] == trajectory_id),
        None,
    )
    if pos is None:
        raise CommandError(
            "not_found",
            f"Run '{run_id}' has no trajectory '{trajectory_id}'. "
            f"Run `agents-cli eval runs show {run_id}` to see its trajectory ids.",
        )
    # Index as `normalize_legacy_result_file` does: both lists drop non-dict entries first.
    results = [c for c in raw.get("eval_case_results") or [] if isinstance(c, Mapping)]
    datasets = raw.get("evaluation_dataset") or []
    first = datasets[0] if datasets and isinstance(datasets[0], Mapping) else {}
    cases = [c for c in first.get("eval_cases") or [] if isinstance(c, Mapping)]
    raw_idx = results[pos].get("eval_case_index")
    index = raw_idx if isinstance(raw_idx, int) and raw_idx >= 0 else pos
    if index >= len(cases) or not cases[index].get("agent_data"):
        doc["notes"].append(f"{run_id}: {trajectory_id} has no recorded events.")
        return doc
    doc.update(
        format="agentdata",
        trajectory=sanitize_trajectory(
            case_to_atif(cases[index], session_id=trajectory_id), reprice=False
        ),
        source_path=str(path),
    )
    return doc


def _gcs_bundle_trajectory(
    doc: dict[str, Any],
    client: GcpClient,
    *,
    billing_project: str,
    bucket: str,
    run_prefix: str,
) -> dict[str, Any] | None:
    """`doc` filled from one GCS Run Bundle prefix's `trajectories/index.jsonl` and trajectory object."""
    run_id, trajectory_id, notes = doc["run_id"], doc["trajectory_id"], doc["notes"]
    traj_prefix = f"{run_prefix}trajectories/"
    try:
        top_items, top_prefixes = _gcs_list_level(
            client, billing_project=billing_project, bucket=bucket, prefix=run_prefix
        )
    except (GcpHttpError, click.ClickException, OSError) as exc:
        _note_published_home_error(exc, bucket=bucket, home=billing_project, notes=notes)
        return None

    # Only runs with `run.json` (commit marker) count.
    if not any(obj.name == f"{run_prefix}run.json" for obj in top_items):
        return None

    traj_items: list[GcsObject] = []
    if traj_prefix in top_prefixes:
        try:
            traj_items, _ = _gcs_list_level(
                client,
                billing_project=billing_project,
                bucket=bucket,
                prefix=traj_prefix,
            )
        except (GcpHttpError, click.ClickException, OSError) as exc:
            notes.append(
                f"{run_id}: could not list trajectories in gs://{bucket}/{traj_prefix} ({exc})."
            )
            return doc

    listed_trajs: dict[str, GcsObject] = {
        obj.name[len(run_prefix) :]: obj
        for obj in traj_items
        if obj.name.startswith(traj_prefix)
    }
    index_obj = listed_trajs.get("trajectories/index.jsonl")
    row: Mapping[str, Any] | None = None
    if index_obj is not None:
        if index_obj.size > LISTING_MAX_BYTES:
            notes.append(
                f"{run_id}: trajectories/index.jsonl is over "
                f"{LISTING_MAX_BYTES} bytes, so it was not read."
            )
            return doc
        try:
            index_bytes = _gcs_get_bytes(
                client,
                billing_project=billing_project,
                bucket=bucket,
                object_name=index_obj.name,
                max_bytes=LISTING_MAX_BYTES,
            )
        except (GcpHttpError, click.ClickException, OSError) as exc:
            notes.append(f"{run_id}: could not read trajectories/index.jsonl ({exc}).")
            return doc
        row = _find_trajectory_index_row(index_bytes, trajectory_id)

    if row is None:
        raise CommandError(
            "not_found",
            f"Run '{run_id}' has no trajectory '{trajectory_id}'. "
            f"Run `agents-cli eval runs show {run_id}` to see its trajectory ids.",
        )

    rel = _as_str(row.get("path") or row.get("trajectory_path"))
    if not rel:
        notes.append(f"{run_id}: trajectory {trajectory_id} has no file.")
        return doc

    # Resolve strictly by matching listed object names under `trajectories/`
    # (never string path arithmetic).
    if (
        not rel.startswith("trajectories/")
        or "/" in rel[len("trajectories/") :]
        or rel == "trajectories/index.jsonl"
    ):
        notes.append(
            f"{run_id}: trajectory {trajectory_id} names a file outside trajectories/."
        )
        return doc
    if not rel.endswith(
        (".atif.jsonl", ".atif-e.jsonl", ".atif.json", ".atif-b.json", ".agentdata.json")
    ):
        notes.append(
            f"{run_id}: trajectory {trajectory_id} names an unsupported file {rel}."
        )
        return doc
    target_obj = listed_trajs.get(rel)
    if target_obj is None:
        notes.append(f"{run_id}: trajectory file {rel} is missing.")
        return doc
    if target_obj.size > MAX_FILE_BYTES:
        notes.append(
            f"{run_id}: {rel} is over {MAX_FILE_BYTES} bytes, so it was not read."
        )
        return doc
    try:
        raw_bytes = _gcs_get_bytes(
            client,
            billing_project=billing_project,
            bucket=bucket,
            object_name=target_obj.name,
            max_bytes=MAX_FILE_BYTES,
        )
    except (GcpHttpError, click.ClickException, OSError) as exc:
        notes.append(f"{run_id}: could not read {rel} ({exc}).")
        return doc
    return _populate_trajectory_doc(
        doc,
        raw_bytes=raw_bytes,
        row=row,
        filename=target_obj.name.rsplit("/", 1)[-1],
        rel=rel,
        source_path=f"gs://{bucket}/{target_obj.name}",
    )


def _bundle_location_trajectory(
    doc: dict[str, Any],
    *,
    raw_location: str,
    repo_root: Path | None,
    project: str | None,
    catalog_project: str | None,
    user_config_dir: Path | None,
    client: GcpClient | None,
    until: float,
) -> dict[str, Any] | None:
    """`doc` filled from a plain Run Bundle location (local dir or `gs://`) matching `doc['run_id']`."""
    run_id, trajectory_id, notes = doc["run_id"], doc["trajectory_id"], doc["notes"]
    if not hub_records.is_name(run_id):
        return None
    loc = _parse_bundle_location(
        raw_location,
        repo_root=repo_root,
        billing_project=project,
        catalog_project=catalog_project,
        user_config_dir=user_config_dir,
        notes=notes,
    )
    if loc is None:
        return None
    if loc.local_dir is not None:
        dirs, raw_count = _discover_local_bundle_dirs(
            loc.local_dir, target_run_id=run_id, notes=notes
        )
        for bundle_dir in dirs:
            if bundle_dir.name == run_id or _run_json_id(bundle_dir) == run_id:
                return _local_bundle_trajectory(bundle_dir, doc)
        served, unavailable = served_harbor_results_trajectory(
            loc.uri,
            run_id,
            trajectory_id,
            is_local=True,
            project=None,
            user_config_dir=user_config_dir,
            until=until,
        )
        if served.doc is not None:
            return served.doc
        if unavailable and raw_count:
            _note_raw_harbor_location(loc.uri, raw_count, notes)
        else:
            notes.extend(n for n in served.notes if n not in notes)
        return None
    assert loc.bucket is not None and loc.billing_project is not None
    eff_client = client or GcpClient()
    prefixes, raw_count = _discover_gcs_bundle_prefixes(
        eff_client, loc, target_run_id=run_id, notes=notes
    )
    for run_prefix in prefixes:
        found = _gcs_bundle_trajectory(
            doc,
            eff_client,
            billing_project=loc.billing_project,
            bucket=loc.bucket,
            run_prefix=run_prefix,
        )
        if found is not None:
            return found
    served, unavailable = served_harbor_results_trajectory(
        loc.uri,
        run_id,
        trajectory_id,
        is_local=False,
        project=loc.billing_project,
        user_config_dir=user_config_dir,
        until=until,
    )
    if served.doc is not None:
        return served.doc
    if unavailable and raw_count:
        _note_raw_harbor_location(loc.uri, raw_count, notes)
    else:
        notes.extend(n for n in served.notes if n not in notes)
    return None


def _local_bundle_trajectory(
    bundle_dir: Path, doc: dict[str, Any], *, events: bool = False
) -> dict[str, Any]:
    """`doc` filled from a run bundle folder's trajectory index and file."""
    run_id, trajectory_id, notes = doc["run_id"], doc["trajectory_id"], doc["notes"]
    index_file = bundle_dir / "trajectories" / "index.jsonl"
    row: Mapping[str, Any] | None = None
    if index_file.is_file():
        if not _is_within(index_file, bundle_dir):
            notes.append(f"{run_id}: trajectories/index.jsonl points outside its bundle.")
            return doc
        if index_file.stat().st_size <= LISTING_MAX_BYTES:
            row = _find_trajectory_index_row(index_file.read_bytes(), trajectory_id)
    if row is None:
        raise CommandError(
            "not_found",
            f"Run '{run_id}' has no trajectory '{trajectory_id}'. "
            f"Run `agents-cli eval runs show {run_id}` to see its trajectory ids.",
        )
    _add_adk_events(bundle_dir, row, doc, read=events)
    rel = _as_str(row.get("path") or row.get("trajectory_path"))
    if not rel:
        notes.append(f"{run_id}: trajectory {trajectory_id} has no file.")
        return doc
    target = (bundle_dir / rel).resolve()
    if not _is_within(target, bundle_dir):
        notes.append(
            f"{run_id}: trajectory {trajectory_id} names a file outside its bundle."
        )
        return doc
    if not target.is_file():
        notes.append(f"{run_id}: trajectory file {rel} is missing.")
        return doc
    if target.stat().st_size > MAX_FILE_BYTES:
        notes.append(
            f"{run_id}: {rel} is over {MAX_FILE_BYTES} bytes, so it was not read."
        )
        return doc
    try:
        raw_bytes = target.read_bytes()
    except OSError as exc:
        notes.append(f"{run_id}: could not read {rel} ({exc}).")
        return doc
    return _populate_trajectory_doc(
        doc,
        raw_bytes=raw_bytes,
        row=row,
        filename=target.name,
        rel=rel,
        source_path=str(target),
    )


def _add_adk_events(
    bundle_dir: Path, row: Mapping[str, Any], doc: dict[str, Any], *, read: bool
) -> None:
    """Say whether the trial kept its ADK events (`raw_path`), and with `read` add them.

    The events are the session the eval ran, one JSON event per line, with env
    values stripped as the trajectory's are. A line that is not a JSON object is
    skipped.
    """
    run_id, notes = doc["run_id"], doc["notes"]
    rel = _as_str(row.get("raw_path"))
    target = (bundle_dir / rel).resolve() if rel else None
    available = target is not None and _is_within(target, bundle_dir) and target.is_file()
    doc["adk_events_available"] = available
    if not read:
        return
    doc["adk_events"] = None
    if not available or target is None:
        notes.append(f"{run_id}: this trial kept no ADK events.")
        return
    if target.stat().st_size > MAX_FILE_BYTES:
        notes.append(
            f"{run_id}: {rel} is over {MAX_FILE_BYTES} bytes, so it was not read."
        )
        return
    try:
        text = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        notes.append(f"{run_id}: could not read {rel} ({exc}).")
        return
    parsed: list[Any] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, Mapping):
            parsed.append(event)
    cleaned = strip_env_values(sanitize_finite(parsed))
    doc["adk_events"] = cleaned if isinstance(cleaned, list) else []


def _populate_trajectory_doc(
    doc: dict[str, Any],
    *,
    raw_bytes: bytes,
    row: Mapping[str, Any],
    filename: str,
    rel: str,
    source_path: str,
) -> dict[str, Any]:
    """Decode and sanitize trajectory bytes into `doc`, matching local bundle reads."""
    run_id, trajectory_id, notes = doc["run_id"], doc["trajectory_id"], doc["notes"]
    try:
        parsed, parse_notes = parse_trajectory_bytes(raw_bytes, source_label=rel)
    except ValueError as exc:
        notes.append(f"{run_id}: could not read {rel} ({exc}).")
        return doc
    for note in parse_notes:
        if note not in notes:
            notes.append(note)
    is_agentdata = filename.endswith(".agentdata.json") or (
        isinstance(parsed, Mapping)
        and "turns" in parsed
        and "schema_version" not in parsed
    )
    if is_agentdata and isinstance(parsed, Mapping):
        doc.update(
            format="agentdata",
            trajectory=sanitize_trajectory(
                case_to_atif({"agent_data": parsed}, session_id=trajectory_id),
                reprice=False,
            ),
            source_path=source_path,
        )
    else:
        doc.update(
            format=_as_str(row.get("trajectory_format")) or "atif",
            trajectory=sanitize_trajectory(parsed)
            if isinstance(parsed, Mapping)
            else None,
            source_path=source_path,
        )
    return doc


def _find_trajectory_index_row(
    raw_bytes: bytes, trajectory_id: str
) -> Mapping[str, Any] | None:
    """Return the resolved `trajectories/index.jsonl` row matching `trajectory_id` (`latest OK wins`)."""
    from google.agent_eval.bundle_io import find_index_row_by_trajectory_id

    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return None
    rows: list[Mapping[str, Any]] = []
    for line in text.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, Mapping):
            rows.append(entry)
    return find_index_row_by_trajectory_id(rows, trajectory_id)


def _catalog_bundle_trajectory(
    doc: dict[str, Any],
    *,
    agent: str | None,
    project: str | None,
    catalog_project: str | None,
    user_config_dir: Path | None,
    client: GcpClient | None,
) -> dict[str, Any] | None:
    """`doc` filled from a published catalog run's trajectory index and single file, or None."""
    run_id, notes = doc["run_id"], doc["notes"]
    if not hub_records.is_name(run_id):
        return None
    homes = _resolve_published_homes(
        agent=agent,
        project=project,
        catalog_project=catalog_project,
        user_config_dir=user_config_dir,
        notes=notes,
    )
    if not homes or not agent:
        return None

    eff_client = client or GcpClient()
    for home in homes:
        bucket = catalog_bucket_name(home)
        found = _gcs_bundle_trajectory(
            doc,
            eff_client,
            billing_project=home,
            bucket=bucket,
            run_prefix=f"evals/{agent}/runs/{run_id}/",
        )
        if found is not None:
            return found
    return None


def normalize_legacy_result_file(
    path: Path,
    *,
    repo_root: Path | None,
    agent_name: str | None,
    framework: str | None,
    notes: list[str] | None = None,
    parsed: Mapping[str, Any] | None = None,
) -> NormalizedBundle:
    """Adapt a legacy `EvaluationResult` JSON (`results_*.json`) into a `NormalizedBundle`.

    `parsed` is the file's JSON when the caller already read it.
    """
    try:
        raw = (
            parsed if parsed is not None else json.loads(path.read_text(encoding="utf-8"))
        )
    except (OSError, ValueError) as exc:
        raise CommandError(
            "bad_param", f"Invalid eval result JSON in {path}: {exc}"
        ) from exc

    if not isinstance(raw, Mapping):
        raise CommandError("bad_param", f"Expected JSON object in {path}.")

    rel_source = (
        path.relative_to(repo_root).as_posix()
        if repo_root is not None and _is_within(path, repo_root)
        else str(path)
    )
    declared_thresholds = _load_config_thresholds(repo_root)
    raw_meta = raw.get("metadata")
    meta_map = raw_meta if isinstance(raw_meta, Mapping) else {}
    raw_ds_rows = meta_map.get("dataset")
    ds_rows: list[dict[str, Any]] = (
        [dict(r) for r in raw_ds_rows if isinstance(r, Mapping)]
        if isinstance(raw_ds_rows, list)
        else []
    )
    raw_grading = raw.get("grading")
    grading_ds = (
        raw_grading.get("dataset")
        if isinstance(raw_grading, Mapping)
        and isinstance(raw_grading.get("dataset"), Mapping)
        else {}
    )
    has_recorded_ds_id = bool(
        _as_str(grading_ds.get("id")) or _as_str(meta_map.get("dataset_id"))
    )
    if has_recorded_ds_id and ds_rows:
        dataset_id, dataset_name, fallback_rows = None, None, []
    else:
        dataset_id, dataset_name, fallback_rows = _match_legacy_dataset_metadata(
            repo_root=repo_root, existing_rows=ds_rows
        )
    return normalize_legacy_grade_result(
        raw,
        run_id=path.stem,
        source_path=rel_source,
        created_at=_mtime_iso(path),
        agent_name=agent_name,
        framework=framework,
        declared_thresholds=declared_thresholds,
        dataset_id=dataset_id,
        dataset_name=dataset_name,
        fallback_dataset_rows=fallback_rows,
        notes=notes,
    )


def _collect_all_eval_data(
    *,
    agent: str | None,
    project: str | None,
    catalog_project: str | None,
    repo_path: Path | None,
    bundle_location: str | None,
    bundle_index: bool,
    cwd: Path | None,
    user_config_dir: Path | None,
    client: GcpClient | None,
    notes: list[str],
    cases_limit: int = 0,
    published_limit: int = PUBLISHED_RUNS_LIST_WINDOW,
    runs_limit: int | None = None,
    published_run_id: str | None = None,
    until: float | None = None,
    resolved_local: tuple[Path | None, str | None, ProjectConfig] | None = None,
) -> tuple[list[NormalizedBundle], str | None, Path | None, set[str]]:
    """Every run bundle the agent has and its name.

    `cases_limit` above 0 hydrates case detail for index-loaded GCS Run Bundles
    (published catalog runs and `--harbor-results gs://...` locations) among the
    newest that many runs. When `published_run_id` is set (`show`), only that
    run's prefix is listed and read in full.
    """
    if resolved_local is not None:
        repo_root, eff_agent, cfg = resolved_local
    else:
        repo_root, eff_agent, cfg = resolve_local_eval_repo(
            agent=agent,
            repo_path=repo_path,
            cwd=cwd,
            user_config_dir=user_config_dir,
            notes=notes,
        )
    bundles_by_id: dict[str, NormalizedBundle] = {}

    if repo_root is not None:
        runs_dir = repo_root / _paths.ARTIFACTS_DIR / "runs"
        if runs_dir.is_dir():
            for child in sorted(runs_dir.iterdir()):
                if child.is_dir() and (child / "run.json").is_file():
                    loaded = load_local_run_bundle(
                        child, repo_root=repo_root, notes=notes
                    )
                    if loaded is not None:
                        bundles_by_id[loaded.run["run_id"]] = loaded

        grade_dir = repo_root / _paths.ARTIFACTS_DIR / _paths.GRADE_RESULTS_SUBDIR
        if grade_dir.is_dir():
            for res_file in sorted(grade_dir.glob("results_*.json")):
                try:
                    legacy = normalize_legacy_result_file(
                        res_file,
                        repo_root=repo_root,
                        agent_name=eff_agent,
                        framework=cfg.framework or None,
                        notes=notes,
                    )
                except click.ClickException as exc:
                    notes.append(f"Skipped {res_file.name}: {exc.message}")
                    continue
                bundles_by_id.setdefault(legacy.run["run_id"], legacy)

        adk_files = discover_adk_eval_history_files(repo_root, cfg)
        if adk_files:
            ds_catalog = DatasetCatalog.for_repo(repo_root, cfg=cfg)
            for hist_file in adk_files:
                try:
                    adk_bundle = normalize_adk_evalset_result_file(
                        hist_file,
                        repo_root=repo_root,
                        agent_name=eff_agent,
                        framework=cfg.framework or None,
                        dataset_catalog=ds_catalog,
                        notes=notes,
                    )
                except click.ClickException as exc:
                    notes.append(f"Skipped {hist_file.name}: {exc.message}")
                    continue
                bundles_by_id.setdefault(adk_bundle.run["run_id"], adk_bundle)

    # `(billing_project, bucket, run_prefix, expected_run_id)` for GCS index hydration.
    gcs_sources: dict[str, tuple[str, str, str, str | None]] = {}
    history_only_ids: set[str] = set()
    if published_run_id is not None:
        if published_run_id not in bundles_by_id:
            pub_one = _read_catalog_published_run(
                run_id=published_run_id,
                agent=eff_agent,
                project=project,
                catalog_project=catalog_project,
                user_config_dir=user_config_dir,
                client=client,
                notes=notes,
            )
            if pub_one is not None:
                bundles_by_id.setdefault(pub_one.run["run_id"], pub_one)
    else:
        pub_bundles, published_sources, history_only_ids = _read_catalog_published_runs(
            agent=eff_agent,
            project=project,
            catalog_project=catalog_project,
            user_config_dir=user_config_dir,
            client=client,
            existing_ids=bundles_by_id,
            limit=published_limit,
            notes=notes,
        )
        for p_bundle in pub_bundles:
            bundles_by_id.setdefault(p_bundle.run["run_id"], p_bundle)
        for rid, (home, bucket, pub_agent, prefix_rid) in published_sources.items():
            gcs_sources[rid] = (
                home,
                bucket,
                f"evals/{pub_agent}/runs/{prefix_rid}/",
                prefix_rid,
            )

    if bundle_location:
        loc_bundles, loc_gcs = _read_bundle_location(
            bundle_location,
            repo_root=repo_root,
            project=project,
            catalog_project=catalog_project,
            user_config_dir=user_config_dir,
            client=client,
            target_run_id=published_run_id,
            index=bundle_index,
            cases_limit=cases_limit,
            runs_limit=runs_limit,
            until=deadline() if until is None else until,
            notes=notes,
        )
        for lb in loc_bundles:
            bundles_by_id.setdefault(lb.run["run_id"], lb)
        for rid, src in loc_gcs.items():
            gcs_sources.setdefault(rid, src)

    if cases_limit > 0 and bundle_index and gcs_sources:
        newest = sorted(
            (b for rid, b in bundles_by_id.items() if rid not in history_only_ids),
            key=lambda b: _newest_first(b.run),
            reverse=True,
        )[:cases_limit]
        to_hydrate = [
            (b.run["run_id"], gcs_sources[b.run["run_id"]])
            for b in newest
            if b.run["run_id"] in gcs_sources and not b.cases
        ]
        if to_hydrate:
            eff_client = client or GcpClient()

            def _hydrate_gcs(
                item: tuple[str, tuple[str, str, str, str | None]],
            ) -> tuple[str, NormalizedBundle | None, list[str]]:
                rid, (billing_proj, bucket, run_prefix, expected_rid) = item
                run_notes: list[str] = []
                hydrated = _load_gcs_bundle_full(
                    eff_client,
                    billing_project=billing_proj,
                    bucket=bucket,
                    run_prefix=run_prefix,
                    expected_run_id=expected_rid,
                    notes=run_notes,
                )
                return rid, hydrated, run_notes

            with ThreadPoolExecutor(
                max_workers=max(1, min(HTTP_POOL_SIZE, len(to_hydrate)))
            ) as pool:
                futures = [
                    pool.submit(contextvars.copy_context().run, _hydrate_gcs, item)
                    for item in to_hydrate
                ]
                for fut in futures:
                    rid, hydrated, run_notes = cast(
                        "tuple[str, NormalizedBundle | None, list[str]]",
                        fut.result(),
                    )
                    notes.extend(n for n in run_notes if n not in notes)
                    if hydrated is not None and rid in bundles_by_id:
                        bundles_by_id[rid] = hydrated

    return (
        list(bundles_by_id.values()),
        eff_agent,
        repo_root,
        history_only_ids,
    )


@dataclass(frozen=True)
class _BundleLocation:
    """A plain local folder or `gs://bucket[/prefix]` holding standard Run Bundles."""

    uri: str
    local_dir: Path | None = None
    bucket: str | None = None
    prefix: str = ""
    billing_project: str | None = None


def _parse_bundle_location(
    raw: str,
    *,
    repo_root: Path | None,
    billing_project: str | None,
    catalog_project: str | None,
    user_config_dir: Path | None,
    notes: list[str],
) -> _BundleLocation | None:
    target = raw.strip()
    if not target:
        return None
    if target.startswith("gs://"):
        rest = target[5:]
        bucket, _, prefix = rest.partition("/")
        if not bucket or not _GCS_BUCKET_RE.fullmatch(bucket):
            notes.append(f"Skipped invalid GCS bundle URI: {target!r}.")
            return None
        clean_prefix = prefix.strip("/")
        if clean_prefix and ".." in PurePosixPath(clean_prefix).parts:
            notes.append(f"Skipped unsafe GCS bundle URI: {target!r}.")
            return None
        eff_project = billing_project
        if not eff_project:
            homes = configured_catalog_projects(
                explicit_catalog_project=catalog_project,
                target_project=billing_project,
                user_config_dir=user_config_dir,
                notes=[],
            )
            eff_project = homes[0] if homes else None
        if not eff_project:
            from google.agents.cli import _gcp_project

            eff_project = _gcp_project.resolve_gcp_project(None, required=False) or None
        if not eff_project:
            notes.append(
                f"Skipped {target}: pass --project PROJECT for GCS viewer quota billing."
            )
            return None
        return _BundleLocation(
            uri=f"gs://{bucket}/{clean_prefix}" if clean_prefix else f"gs://{bucket}",
            bucket=bucket,
            prefix=clean_prefix,
            billing_project=eff_project,
        )
    path = Path(target).expanduser()
    if not path.is_absolute():
        path = (repo_root or Path.cwd()) / path
    resolved = path.resolve()
    if not resolved.is_dir():
        notes.append(f"Run bundle location does not exist: {resolved}")
        return None
    return _BundleLocation(uri=str(resolved), local_dir=resolved)


def _run_json_id(bundle_dir: Path) -> str | None:
    run_file = bundle_dir / "run.json"
    if (
        not run_file.is_file()
        or not _is_within(run_file, bundle_dir)
        or run_file.stat().st_size > LISTING_MAX_BYTES
    ):
        return None
    try:
        raw = json.loads(run_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return _as_str(raw.get("run_id")) if isinstance(raw, Mapping) else None


def _note_raw_harbor_location(uri: str, count: int, notes: list[str]) -> None:
    noun = "raw Harbor job folder" if count == 1 else f"{count} raw Harbor job folders"
    msg = (
        f"Skipped {noun} under {uri} with no converted Run Bundles: "
        "convert raw benchmark job outputs to standard Run Bundles (`run.json` / "
        "ATIF format) and pass `--harbor-results DIR`, or install an eval-source "
        "extension hook (RUNNING/STOPPED jobs and live reads require a matching hook)."
    )
    if msg not in notes:
        notes.append(msg)


def _discover_local_bundle_dirs(
    root: Path, *, target_run_id: str | None, notes: list[str]
) -> tuple[list[Path], int]:
    """Discover standard Run Bundle folders under `root` (`run.json`, `<run_id>/`, `runs/`, `<job>/runs/`).

    Returns `(bundle_dirs, raw_harbor_folder_count)`.
    """
    if target_run_id is not None and not hub_records.is_name(target_run_id):
        return [], 0
    root_run_json = root / "run.json"
    if root_run_json.is_file():
        if not _is_within(root_run_json, root):
            notes.append(f"Skipped symlink outside bundle root: {root_run_json}")
            return [], 0
        return [root], 0

    found: list[Path] = []
    seen: set[Path] = set()

    def _add(candidate: Path, parent_bound: Path) -> None:
        resolved = candidate.resolve()
        if not _is_within(resolved, parent_bound) or not _is_within(resolved, root):
            notes.append(f"Skipped symlink outside bundle root: {candidate}")
            return
        if resolved in seen:
            return
        run_json = resolved / "run.json"
        if run_json.is_file():
            if not _is_within(run_json, resolved):
                notes.append(f"Skipped symlink outside bundle root: {run_json}")
                return
            seen.add(resolved)
            found.append(resolved)

    runs_sub = root / "runs"
    if runs_sub.is_dir():
        if not _is_within(runs_sub, root):
            notes.append(f"Skipped symlink outside bundle root: {runs_sub}")
        elif target_run_id is not None:
            _add(runs_sub / target_run_id, runs_sub)
        else:
            for sub in sorted(runs_sub.iterdir()):
                if sub.is_dir() and not sub.name.startswith("."):
                    _add(sub, runs_sub)
        if found:
            return found, 0

    if any((root / marker).is_file() for marker in HARBOR_REPO_HOOK.raw_folder_markers):
        return found, 0 if found else 1

    try:
        children = sorted(root.iterdir())
    except OSError as exc:
        notes.append(f"Could not list {root}: {exc}")
        return found, 0

    raw_count = 0
    for child in children:
        if (
            not child.is_dir()
            or child.name.startswith(".")
            or child.name in RESERVED_RESULTS_FOLDERS
            or child.name == "runs"
        ):
            continue
        if not _is_within(child, root):
            notes.append(f"Skipped symlink outside bundle root: {child}")
            continue
        if (child / "run.json").is_file():
            if target_run_id is None or child.name == target_run_id:
                _add(child, root)
            continue
        child_runs = child / "runs"
        if child_runs.is_dir():
            if not _is_within(child_runs, root):
                notes.append(f"Skipped symlink outside bundle root: {child_runs}")
                continue
            if target_run_id is not None:
                _add(child_runs / target_run_id, child_runs)
            else:
                for sub in sorted(child_runs.iterdir()):
                    if sub.is_dir() and not sub.name.startswith("."):
                        _add(sub, child_runs)
            continue
        if any(
            (child / marker).is_file() for marker in HARBOR_REPO_HOOK.raw_folder_markers
        ):
            raw_count += 1

    return found, raw_count


def _discover_gcs_bundle_prefixes(
    client: GcpClient,
    loc: _BundleLocation,
    *,
    target_run_id: str | None,
    notes: list[str],
) -> tuple[list[str], int]:
    """Discover GCS Run Bundle prefixes (`.../run.json`) under `loc`, skipping reserved folders.

    Returns `(bundle_prefixes, raw_harbor_folder_count)`.
    """
    assert loc.bucket is not None and loc.billing_project is not None
    if target_run_id is not None and not hub_records.is_name(target_run_id):
        return [], 0
    base = f"{loc.prefix}/" if loc.prefix else ""
    try:
        top_items, top_prefixes = _gcs_list_level(
            client, billing_project=loc.billing_project, bucket=loc.bucket, prefix=base
        )
    except (GcpHttpError, click.ClickException, OSError) as exc:
        _note_published_home_error(
            exc, bucket=loc.bucket, home=loc.billing_project, notes=notes
        )
        return [], 0

    top_names = {obj.name for obj in top_items}
    if f"{base}run.json" in top_names:
        return [base], 0

    found: list[str] = []
    if f"{base}runs/" in top_prefixes:
        if target_run_id is not None:
            return [f"{base}runs/{target_run_id}/"], 0
        try:
            _, run_prefixes = _gcs_list_level(
                client,
                billing_project=loc.billing_project,
                bucket=loc.bucket,
                prefix=f"{base}runs/",
            )
        except (GcpHttpError, click.ClickException, OSError) as exc:
            _note_published_home_error(
                exc, bucket=loc.bucket, home=loc.billing_project, notes=notes
            )
            return [], 0
        for rp in sorted(run_prefixes):
            leaf = rp[len(f"{base}runs/") :].rstrip("/")
            if leaf and not leaf.startswith("."):
                found.append(rp)
        if found:
            return found, 0

    if any(
        f"{base}{marker}" in top_names for marker in HARBOR_REPO_HOOK.raw_folder_markers
    ):
        return [], 1

    sub_folders: list[tuple[str, str]] = []
    for p in sorted(top_prefixes):
        if not p.startswith(base):
            continue
        leaf = p[len(base) :].rstrip("/")
        if not leaf or leaf.startswith(".") or leaf in RESERVED_RESULTS_FOLDERS:
            continue
        sub_folders.append((leaf, p))

    if target_run_id is not None:
        # Check exact flat match first, then job folders whose name appears in `target_run_id`.
        ordered = sorted(
            sub_folders,
            key=lambda item: (
                0 if item[0] == target_run_id else (1 if item[0] in target_run_id else 2),
                item[0],
            ),
        )
        for leaf, p in ordered:
            if leaf == target_run_id:
                found.append(p)
            else:
                found.append(f"{p}runs/{target_run_id}/")
        return found, 0

    def _inspect_folder(
        item: tuple[str, str],
    ) -> tuple[list[str], list[str], bool]:
        _, folder_prefix = item
        folder_notes: list[str] = []
        try:
            items, prefixes = _gcs_list_level(
                client,
                billing_project=loc.billing_project or "",
                bucket=loc.bucket or "",
                prefix=folder_prefix,
            )
        except (GcpHttpError, click.ClickException, OSError) as exc:
            _note_published_home_error(
                exc,
                bucket=loc.bucket or "",
                home=loc.billing_project or "",
                notes=folder_notes,
            )
            return [], folder_notes, False
        names = {obj.name for obj in items}
        if f"{folder_prefix}run.json" in names:
            return [folder_prefix], folder_notes, False
        if f"{folder_prefix}runs/" in prefixes:
            try:
                _, run_prefixes = _gcs_list_level(
                    client,
                    billing_project=loc.billing_project or "",
                    bucket=loc.bucket or "",
                    prefix=f"{folder_prefix}runs/",
                )
            except (GcpHttpError, click.ClickException, OSError) as exc:
                _note_published_home_error(
                    exc,
                    bucket=loc.bucket or "",
                    home=loc.billing_project or "",
                    notes=folder_notes,
                )
                return [], folder_notes, False
            return (
                [
                    rp
                    for rp in sorted(run_prefixes)
                    if not rp[len(f"{folder_prefix}runs/") :].startswith(".")
                ],
                folder_notes,
                False,
            )
        is_raw = any(
            f"{folder_prefix}{marker}" in names
            for marker in HARBOR_REPO_HOOK.raw_folder_markers
        )
        return [], folder_notes, is_raw

    if not sub_folders:
        return [], 0
    raw_count = 0
    with ThreadPoolExecutor(
        max_workers=max(1, min(HTTP_POOL_SIZE, len(sub_folders)))
    ) as pool:
        futures = [
            pool.submit(contextvars.copy_context().run, _inspect_folder, item)
            for item in sub_folders
        ]
        for fut in futures:
            prefixes_out, folder_notes, is_raw = cast(
                "tuple[list[str], list[str], bool]", fut.result()
            )
            notes.extend(n for n in folder_notes if n not in notes)
            found.extend(prefixes_out)
            if is_raw:
                raw_count += 1
    return found, raw_count


def _read_bundle_location(
    raw_location: str,
    *,
    repo_root: Path | None,
    project: str | None,
    catalog_project: str | None,
    user_config_dir: Path | None,
    client: GcpClient | None,
    target_run_id: str | None,
    index: bool,
    cases_limit: int = 0,
    runs_limit: int | None = None,
    until: float | None = None,
    notes: list[str],
) -> tuple[list[NormalizedBundle], dict[str, tuple[str, str, str, str | None]]]:
    """Read standard Run Bundles (and raw Harbor jobs via the installed hook) from `--harbor-results`."""
    loc = _parse_bundle_location(
        raw_location,
        repo_root=repo_root,
        billing_project=project,
        catalog_project=catalog_project,
        user_config_dir=user_config_dir,
        notes=notes,
    )
    if loc is None:
        return [], {}
    eff_until = deadline() if until is None else until

    def _fallback_raw_hook(
        existing: list[NormalizedBundle], raw_count: int, *, is_local: bool
    ) -> list[NormalizedBundle]:
        if not index:
            if (
                existing
                or target_run_id is None
                or not hub_records.is_name(target_run_id)
            ):
                return existing
            served, unavailable = served_harbor_results_run(
                loc.uri,
                target_run_id,
                is_local=is_local,
                project=None if is_local else loc.billing_project,
                user_config_dir=user_config_dir,
                until=eff_until,
            )
            if served.doc is not None:
                notes.extend(n for n in served.notes if n not in notes)
                return [NormalizedBundle(served.doc["run"], served.doc["cases"])]
            if unavailable and raw_count:
                _note_raw_harbor_location(loc.uri, raw_count, notes)
            else:
                notes.extend(n for n in served.notes if n not in notes)
            return existing
        if raw_count <= 0:
            return existing
        served, unavailable = served_harbor_results_runs(
            loc.uri,
            is_local=is_local,
            cases_limit=cases_limit,
            runs_limit=runs_limit,
            project=None if is_local else loc.billing_project,
            user_config_dir=user_config_dir,
            until=eff_until,
        )
        if unavailable:
            _note_raw_harbor_location(loc.uri, raw_count, notes)
            return existing
        return existing + _served_bundles([served], existing, notes)

    if loc.local_dir is not None:
        found: list[NormalizedBundle] = []
        dirs, raw_count = _discover_local_bundle_dirs(
            loc.local_dir, target_run_id=target_run_id, notes=notes
        )
        for bundle_dir in dirs:
            loaded = load_local_run_bundle(bundle_dir, repo_root=repo_root, notes=notes)
            if loaded is not None and (
                target_run_id is None or loaded.run["run_id"] == target_run_id
            ):
                found.append(loaded)
        return _fallback_raw_hook(found, raw_count, is_local=True), {}

    assert loc.bucket is not None and loc.billing_project is not None
    eff_client = client or GcpClient()
    prefixes, raw_count = _discover_gcs_bundle_prefixes(
        eff_client, loc, target_run_id=target_run_id, notes=notes
    )
    if not prefixes:
        return _fallback_raw_hook([], raw_count, is_local=False), {}

    if not index:
        for run_prefix in prefixes:
            loaded = _load_gcs_bundle_full(
                eff_client,
                billing_project=loc.billing_project,
                bucket=loc.bucket,
                run_prefix=run_prefix,
                expected_run_id=None,
                notes=notes,
            )
            if loaded is not None and (
                target_run_id is None or loaded.run["run_id"] == target_run_id
            ):
                return [loaded], {}
        return _fallback_raw_hook([], raw_count, is_local=False), {}

    # Index mode: fetch `run.json` + optional `multirun_summary.json` in parallel.
    def _fetch_index(
        run_prefix: str,
    ) -> tuple[str, NormalizedBundle | None, list[str]]:
        run_notes: list[str] = []
        run_bytes, run_err = _fetch_optional_gcs_file(
            eff_client,
            home=loc.billing_project or "",
            bucket=loc.bucket or "",
            object_name=f"{run_prefix}run.json",
            max_bytes=LISTING_MAX_BYTES,
        )
        if run_err is not None:
            run_notes.append(run_err)
            return run_prefix, None, run_notes
        if run_bytes is None:
            return run_prefix, None, run_notes
        summary_bytes, summary_err = _fetch_optional_gcs_file(
            eff_client,
            home=loc.billing_project or "",
            bucket=loc.bucket or "",
            object_name=f"{run_prefix}multirun_summary.json",
            max_bytes=LISTING_MAX_BYTES,
        )
        if summary_err is not None:
            run_notes.append(summary_err)
        entries: dict[str, BundleEntry] = {
            "run.json": BundleEntry(
                rel_path="run.json",
                size=len(run_bytes),
                loader=_bytes_loader(run_bytes),
            )
        }
        if summary_bytes is not None:
            entries["multirun_summary.json"] = BundleEntry(
                rel_path="multirun_summary.json",
                size=len(summary_bytes),
                loader=_bytes_loader(summary_bytes),
            )
        source_uri = f"gs://{loc.bucket}/{run_prefix.rstrip('/')}"
        try:
            normalized = normalize_rfc_run_bundle(entries, source_uri, run_notes)
        except Exception as exc:
            run_notes.append(f"Skipped {source_uri}: {exc}")
            return run_prefix, None, run_notes
        return run_prefix, normalized, run_notes

    bundles_out: list[NormalizedBundle] = []
    gcs_sources: dict[str, tuple[str, str, str, str | None]] = {}
    with ThreadPoolExecutor(
        max_workers=max(1, min(HTTP_POOL_SIZE, len(prefixes)))
    ) as pool:
        futures = [
            pool.submit(contextvars.copy_context().run, _fetch_index, p) for p in prefixes
        ]
        for fut in futures:
            run_prefix, normalized, run_notes = cast(
                "tuple[str, NormalizedBundle | None, list[str]]", fut.result()
            )
            notes.extend(n for n in run_notes if n not in notes)
            if normalized is None:
                continue
            rid = normalized.run["run_id"]
            if rid not in gcs_sources:
                bundles_out.append(normalized)
                gcs_sources[rid] = (loc.billing_project, loc.bucket, run_prefix, None)
    return _fallback_raw_hook(bundles_out, raw_count, is_local=False), gcs_sources


def _is_local_running_stale(
    run: Mapping[str, Any],
    run_json_path: Path,
    *,
    now: datetime.datetime | None = None,
) -> bool:
    """True when a local `RUNNING` bundle's runner stopped writing past the staleness cutoff."""
    from google.agents.cli.eval._bundle_writer import LOCAL_RUNNING_STALE_SECONDS

    eff_now = now or datetime.datetime.now(datetime.UTC)
    heartbeat: datetime.datetime | None = None
    raw_updated = run.get("updated_at")
    if isinstance(raw_updated, str) and raw_updated.strip():
        try:
            parsed = datetime.datetime.fromisoformat(raw_updated.replace("Z", "+00:00"))
            heartbeat = parsed if parsed.tzinfo else parsed.replace(tzinfo=datetime.UTC)
        except ValueError:
            heartbeat = None
    if heartbeat is None:
        try:
            heartbeat = datetime.datetime.fromtimestamp(
                run_json_path.stat().st_mtime, tz=datetime.UTC
            )
        except OSError:
            return False
    return (eff_now - heartbeat).total_seconds() > LOCAL_RUNNING_STALE_SECONDS


def load_local_run_bundle(
    bundle_dir: Path,
    *,
    repo_root: Path | None = None,
    notes: list[str] | None = None,
    now: datetime.datetime | None = None,
) -> NormalizedBundle | None:
    """Walk a local RFC-1226 Run Bundle directory and normalize it with symlink and byte-limit guards."""
    eff_notes = notes if notes is not None else []
    bundle_root = bundle_dir.resolve()
    entries: dict[str, BundleEntry] = {}
    for p in sorted(bundle_root.rglob("*")):
        if not p.is_file():
            continue
        if not _is_within(p, bundle_root):
            eff_notes.append(f"Skipped symlink outside bundle: {p}")
            continue
        try:
            sz = p.stat().st_size
        except OSError:
            continue
        rel = p.relative_to(bundle_root).as_posix()

        def _make_loader(fp: Path) -> Any:
            def _load(limit: int) -> bytes:
                if not _is_within(fp, bundle_root):
                    raise CommandError(
                        "invalid_path",
                        f"Bundle file {fp} points outside its bundle.",
                    )
                with fp.open("rb") as fh:
                    b = fh.read(limit + 1)
                if len(b) > limit:
                    raise click.ClickException(
                        f"Bundle file {fp} exceeds size limit (> {limit} bytes)."
                    )
                return b

            return _load

        entries[rel] = BundleEntry(rel_path=rel, size=sz, loader=_make_loader(p))

    source_str = (
        bundle_root.relative_to(repo_root.resolve()).as_posix()
        if repo_root is not None and _is_within(bundle_root, repo_root)
        else str(bundle_dir)
    )
    normalized = normalize_rfc_run_bundle(entries, source_str, eff_notes)
    if (
        normalized is not None
        and normalized.run.get("state") == "RUNNING"
        and _is_local_running_stale(normalized.run, bundle_root / "run.json", now=now)
    ):
        stopped_run = {k: v for k, v in normalized.run.items() if k != "verdict"}
        stopped_run["state"] = "STOPPED"
        return NormalizedBundle(run=stopped_run, cases=normalized.cases)
    return normalized


def _gcs_object_url(bucket: str, object_name: str) -> str:
    enc_b = urllib.parse.quote(bucket, safe="")
    enc_o = urllib.parse.quote(object_name, safe="")
    return f"{STORAGE_API_BASE}/b/{enc_b}/o/{enc_o}"


def _gcs_get_bytes(
    client: GcpClient,
    *,
    billing_project: str,
    bucket: str,
    object_name: str,
    max_bytes: int,
) -> bytes:
    url = _gcs_object_url(bucket, object_name)
    with _published_http_sem.get() or contextlib.nullcontext():
        return client.get_bytes(
            billing_project, url, params={"alt": "media"}, max_bytes=max_bytes
        )


def _gcs_list_level(
    client: GcpClient,
    *,
    billing_project: str,
    bucket: str,
    prefix: str,
) -> tuple[list[GcsObject], list[str]]:
    with _published_http_sem.get() or contextlib.nullcontext():
        return list_gcs_level(
            client, billing_project=billing_project, bucket=bucket, prefix=prefix
        )


def _gcs_list_objects(
    client: GcpClient,
    *,
    billing_project: str,
    bucket: str,
    prefix: str,
) -> list[dict[str, Any]]:
    with _published_http_sem.get() or contextlib.nullcontext():
        return list_gcs_objects(
            client, billing_project=billing_project, bucket=bucket, prefix=prefix
        )


def _gcs_loader(
    client: GcpClient,
    bucket: str,
    billing_project: str,
    object_name: str,
) -> Callable[[int], bytes]:
    def _load(limit: int) -> bytes:
        try:
            return _gcs_get_bytes(
                client,
                billing_project=billing_project,
                bucket=bucket,
                object_name=object_name,
                max_bytes=limit,
            )
        except GcpHttpError as exc:
            raise click.ClickException(
                f"Could not read gs://{bucket}/{object_name}: {exc.message}"
            ) from exc

    return _load


def _bytes_loader(data: bytes) -> Callable[[int], bytes]:
    def _load(limit: int) -> bytes:
        if len(data) > limit:
            raise click.ClickException(
                f"Object exceeds size limit ({len(data)} > {limit} bytes)."
            )
        return data

    return _load


def _object_size(obj: Mapping[str, Any]) -> int:
    raw = obj.get("size", 0)
    if isinstance(raw, bool):
        return 0
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0


def _note_published_home_error(
    exc: Exception, *, bucket: str, home: str, notes: list[str]
) -> None:
    if isinstance(exc, GcpHttpError):
        if exc.status_code == 404:
            return
        if exc.status_code == 403:
            notes.append(
                f"Cannot read published runs in gs://{bucket} in project {home} "
                "(grant roles/storage.objectViewer)."
            )
            return
        notes.append(f"Could not read published runs in gs://{bucket}: {exc.message}")
        return
    if isinstance(exc, click.ClickException):
        notes.append(f"Could not read published runs in gs://{bucket}: {exc.message}")
        return
    notes.append(f"Could not read published runs in gs://{bucket}: {exc}")


def _resolve_published_homes(
    *,
    agent: str | None,
    project: str | None,
    catalog_project: str | None,
    user_config_dir: Path | None,
    notes: list[str],
) -> list[str]:
    if not agent:
        return []
    home_projects = configured_catalog_projects(
        explicit_catalog_project=catalog_project,
        target_project=project,
        user_config_dir=user_config_dir,
        notes=notes,
    )
    if not home_projects:
        return []
    try:
        hub_records.check_name(agent, "agent")
    except click.ClickException as exc:
        notes.append(f"Skipped published runs: {exc.message}")
        return []
    valid_homes: list[str] = []
    for home in home_projects:
        try:
            valid_homes.append(hub_records.check_project(home))
        except click.ClickException as exc:
            notes.append(f"Skipped catalog home project {home!r}: {exc.message}")
    return valid_homes


def _fetch_optional_gcs_file(
    client: GcpClient,
    *,
    home: str,
    bucket: str,
    object_name: str,
    max_bytes: int,
) -> tuple[bytes | None, str | None]:
    try:
        data = _gcs_get_bytes(
            client,
            billing_project=home,
            bucket=bucket,
            object_name=object_name,
            max_bytes=max_bytes,
        )
        return data, None
    except GcpHttpError as exc:
        if exc.status_code == 404:
            return None, None
        return None, f"Could not read gs://{bucket}/{object_name}: {exc.message}"
    except click.ClickException as exc:
        return None, f"Skipped gs://{bucket}/{object_name}: {exc.message}"
    except OSError as exc:
        return None, f"Could not read gs://{bucket}/{object_name}: {exc}"


def _history_run_needs_summary(
    run_bytes: bytes, normalized_run: Mapping[str, Any]
) -> bool:
    """True when `multirun_summary.json` could change whether a history run passed."""
    if (
        normalized_run.get("state") != "COMPLETED"
        or normalized_run.get("is_control") is True
    ):
        return False
    try:
        raw = json.loads(run_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return False
    if not isinstance(raw, Mapping):
        return False
    # Check the stored verdict as the normalizer parses it, not the derived one:
    # a run without a stored verdict may derive PASS from counts alone while summary metrics fail `fail_under`.
    stored = raw.get("verdict")
    verdict = stored.upper() if isinstance(stored, str) else None
    if verdict == "PASS":
        # Without `counts` in `run.json`, `multirun_summary.json` could mark all trials crashed.
        return not isinstance(raw.get("counts"), Mapping)
    if verdict in ("FAIL", "INCONCLUSIVE"):
        return False
    from google.agent_eval.verdicts import has_declared_thresholds

    return has_declared_thresholds(normalized_run) or has_declared_thresholds(raw)


def _fetch_and_normalize_history_runs(
    client: GcpClient,
    *,
    home: str,
    bucket: str,
    agent: str,
    runs_prefix: str,
    rids: Sequence[str],
    prefetched: Mapping[tuple[str, str], tuple[bytes | None, str | None]],
    worker_cap: int,
    exclude_ids: Collection[str],
) -> dict[str, NormalizedBundle]:
    """Normalize prefetched history `run.json` headers and lazily fetch `multirun_summary.json`."""
    if not rids:
        return {}

    def _fetch_one(rid: str, rel: str) -> tuple[str, str, bytes | None, str | None]:
        data, err = _fetch_optional_gcs_file(
            client,
            home=home,
            bucket=bucket,
            object_name=f"{runs_prefix}{rid}/{rel}",
            max_bytes=LISTING_MAX_BYTES,
        )
        return rid, rel, data, err

    normalized_by_id: dict[str, NormalizedBundle] = {}
    need_summary: list[tuple[str, bytes]] = []
    for rid in rids:
        run_bytes, run_err = prefetched.get((rid, "run.json"), (None, None))
        if run_err is not None or run_bytes is None:
            continue
        source_uri = f"gs://{bucket}/evals/{agent}/runs/{rid}"
        entries = {
            "run.json": BundleEntry(
                rel_path="run.json",
                size=len(run_bytes),
                loader=_bytes_loader(run_bytes),
            )
        }
        try:
            normalized = normalize_rfc_run_bundle(entries, source_uri, [])
        except Exception:
            continue
        if normalized is None:
            continue
        actual_id = normalized.run["run_id"]
        if actual_id != rid or actual_id in exclude_ids or actual_id in normalized_by_id:
            continue
        normalized_by_id[actual_id] = normalized
        if _history_run_needs_summary(run_bytes, normalized.run):
            need_summary.append((rid, run_bytes))

    if need_summary:
        extra_fetched: dict[str, bytes | None] = {}
        extra_workers = max(1, min(worker_cap, len(need_summary)))
        with ThreadPoolExecutor(max_workers=extra_workers) as pool:
            extra_futures = [
                pool.submit(
                    contextvars.copy_context().run,
                    _fetch_one,
                    rid,
                    "multirun_summary.json",
                )
                for rid, _ in need_summary
            ]
            for fut in extra_futures:
                rid, _rel, data, _err = cast(
                    "tuple[str, str, bytes | None, str | None]",
                    fut.result(),
                )
                extra_fetched[rid] = data
        for rid, run_bytes in need_summary:
            summary_bytes = extra_fetched.get(rid)
            if summary_bytes is None:
                continue
            source_uri = f"gs://{bucket}/evals/{agent}/runs/{rid}"
            entries = {
                "run.json": BundleEntry(
                    rel_path="run.json",
                    size=len(run_bytes),
                    loader=_bytes_loader(run_bytes),
                ),
                "multirun_summary.json": BundleEntry(
                    rel_path="multirun_summary.json",
                    size=len(summary_bytes),
                    loader=_bytes_loader(summary_bytes),
                ),
            }
            try:
                re_norm = normalize_rfc_run_bundle(entries, source_uri, [])
            except Exception:
                normalized_by_id.pop(rid, None)
                continue
            if re_norm is not None and re_norm.run["run_id"] == rid:
                normalized_by_id[rid] = re_norm
            else:
                normalized_by_id.pop(rid, None)

    return normalized_by_id


def _published_agents_in_bucket(
    client: GcpClient,
    *,
    home: str,
    bucket: str,
) -> tuple[frozenset[str] | None, Exception | None]:
    """List top-level `evals/<agent>/` prefixes once per catalog bucket when sharing reads."""
    try:
        _, prefixes = _gcs_list_level(
            client,
            billing_project=home,
            bucket=bucket,
            prefix="evals/",
        )
    except (GcpHttpError, click.ClickException, OSError) as exc:
        return None, exc
    agents: set[str] = set()
    for child in prefixes:
        if not child.startswith("evals/"):
            continue
        leaf = child[len("evals/") :].rstrip("/")
        if leaf and "/" not in leaf:
            agents.add(leaf)
    return frozenset(agents), None


def _read_catalog_published_runs(
    *,
    agent: str | None,
    project: str | None,
    catalog_project: str | None,
    user_config_dir: Path | None,
    client: GcpClient | None,
    existing_ids: Collection[str],
    limit: int,
    notes: list[str],
) -> tuple[
    list[NormalizedBundle],
    dict[str, tuple[str, str, str, str]],
    set[str],
]:
    """Read the newest `limit` published runs per home catalog bucket (index mode).

    When `0 < limit < PUBLISHED_RUNS_LIST_WINDOW`, also reads `run.json` headers
    for older runs up to `PUBLISHED_RUNS_LIST_WINDOW` so `annotate_run_verdicts`
    sees the same published history as `list_eval_runs`.
    """
    if limit <= 0:
        return [], {}, set()
    homes = _resolve_published_homes(
        agent=agent,
        project=project,
        catalog_project=catalog_project,
        user_config_dir=user_config_dir,
        notes=notes,
    )
    if not homes or not agent:
        return [], {}, set()

    eff_client = client or GcpClient()
    eff_history = max(limit, PUBLISHED_RUNS_LIST_WINDOW)
    seen_return_ids = set(existing_ids)
    history_only_ids: set[str] = set()
    found_by_id: dict[str, NormalizedBundle] = {}
    sources: dict[str, tuple[str, str, str, str]] = {}
    worker_cap = _SUMMARY_WORKERS if sharing() else HTTP_POOL_SIZE

    def _list_home(
        home: str,
    ) -> tuple[str, str, str, list[str] | tuple[str, ...], list[str]]:
        home_notes: list[str] = []
        bucket = catalog_bucket_name(home)
        runs_prefix = f"evals/{agent}/runs/"
        if sharing():
            known_agents, list_err = shared(
                ("published-eval-agents", home, bucket),
                lambda _h=home, _b=bucket: _published_agents_in_bucket(
                    eff_client, home=_h, bucket=_b
                ),
            )
            if list_err is not None:
                _note_published_home_error(
                    list_err, bucket=bucket, home=home, notes=home_notes
                )
                return home, bucket, runs_prefix, (), home_notes
            if known_agents is not None and agent not in known_agents:
                return home, bucket, runs_prefix, (), home_notes
        try:
            _, prefixes = _gcs_list_level(
                eff_client,
                billing_project=home,
                bucket=bucket,
                prefix=runs_prefix,
            )
        except (GcpHttpError, click.ClickException, OSError) as exc:
            _note_published_home_error(exc, bucket=bucket, home=home, notes=home_notes)
            return home, bucket, runs_prefix, (), home_notes
        return home, bucket, runs_prefix, prefixes, home_notes

    if len(homes) > 1:
        with ThreadPoolExecutor(max_workers=max(1, min(worker_cap, len(homes)))) as pool:
            futures = [
                pool.submit(
                    lambda ctx, h: ctx.run(_list_home, h),
                    contextvars.copy_context(),
                    home,
                )
                for home in homes
            ]
            listed_homes = [fut.result() for fut in futures]
    else:
        listed_homes = [_list_home(homes[0])]

    home_plans: list[tuple[str, str, str, list[str], list[str]]] = []
    all_tasks: list[tuple[str, str, str, str, str]] = []
    seen_task_keys: set[tuple[str, str, str]] = set()
    for home, bucket, runs_prefix, prefixes, home_notes in listed_homes:
        notes.extend(home_notes)
        if not prefixes:
            continue
        run_ids: list[str] = []
        for child in prefixes:
            if not child.startswith(runs_prefix):
                continue
            leaf = child[len(runs_prefix) :].rstrip("/")
            if leaf and "/" not in leaf and hub_records.is_name(leaf):
                run_ids.append(leaf)
        run_ids.sort()

        total_runs = len(run_ids)
        if total_runs > limit:
            older = total_runs - limit
            notes.append(
                f"Showing the newest {limit} of {total_runs} published runs for "
                f"{agent} in gs://{bucket}/{runs_prefix} ({older} older runs omitted)."
            )
            selected = run_ids[-limit:]
            history_selected = run_ids[-eff_history:-limit] if eff_history > limit else []
        else:
            selected = run_ids
            history_selected = []

        to_fetch = [rid for rid in selected if rid not in seen_return_ids]
        to_fetch_set = set(to_fetch)
        to_fetch_history = [
            rid
            for rid in history_selected
            if rid not in seen_return_ids
            and rid not in history_only_ids
            and rid not in to_fetch_set
        ]
        if not to_fetch and not to_fetch_history:
            continue
        home_plans.append((home, bucket, runs_prefix, to_fetch, to_fetch_history))
        for rid in to_fetch:
            for rel in ("run.json", "multirun_summary.json"):
                tkey = (home, rid, rel)
                if tkey not in seen_task_keys:
                    seen_task_keys.add(tkey)
                    all_tasks.append((home, bucket, runs_prefix, rid, rel))
        for rid in to_fetch_history:
            tkey = (home, rid, "run.json")
            if tkey not in seen_task_keys:
                seen_task_keys.add(tkey)
                all_tasks.append((home, bucket, runs_prefix, rid, "run.json"))

    def _fetch_one(
        home: str, bucket: str, runs_prefix: str, rid: str, rel: str
    ) -> tuple[str, str, str, bytes | None, str | None]:
        data, err = _fetch_optional_gcs_file(
            eff_client,
            home=home,
            bucket=bucket,
            object_name=f"{runs_prefix}{rid}/{rel}",
            max_bytes=LISTING_MAX_BYTES,
        )
        return home, rid, rel, data, err

    fetched_all: dict[tuple[str, str, str], tuple[bytes | None, str | None]] = {}
    if all_tasks:
        max_workers = max(1, min(worker_cap, len(all_tasks)))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = [
                pool.submit(
                    contextvars.copy_context().run,
                    _fetch_one,
                    home,
                    bucket,
                    runs_prefix,
                    rid,
                    rel,
                )
                for home, bucket, runs_prefix, rid, rel in all_tasks
            ]
            for fut in futures:
                home, rid, rel, data, err = cast(
                    "tuple[str, str, str, bytes | None, str | None]",
                    fut.result(),
                )
                fetched_all[home, rid, rel] = (data, err)

    for home, bucket, runs_prefix, to_fetch, to_fetch_history in home_plans:
        eff_to_fetch = [rid for rid in to_fetch if rid not in seen_return_ids]
        eff_to_fetch_set = set(eff_to_fetch)
        eff_history_list = [
            rid
            for rid in to_fetch_history
            if rid not in seen_return_ids
            and rid not in history_only_ids
            and rid not in eff_to_fetch_set
        ]
        for rid in eff_to_fetch:
            run_bytes, run_err = fetched_all[home, rid, "run.json"]
            if run_err is not None:
                notes.append(run_err)
                continue
            # Only runs whose `run.json` commit marker exists count.
            if run_bytes is None:
                continue
            summary_bytes, summary_err = fetched_all[home, rid, "multirun_summary.json"]
            if summary_err is not None:
                notes.append(summary_err)

            entries: dict[str, BundleEntry] = {
                "run.json": BundleEntry(
                    rel_path="run.json",
                    size=len(run_bytes),
                    loader=_bytes_loader(run_bytes),
                )
            }
            if summary_bytes is not None:
                entries["multirun_summary.json"] = BundleEntry(
                    rel_path="multirun_summary.json",
                    size=len(summary_bytes),
                    loader=_bytes_loader(summary_bytes),
                )
            source_uri = f"gs://{bucket}/evals/{agent}/runs/{rid}"
            try:
                normalized = normalize_rfc_run_bundle(entries, source_uri, notes)
            except Exception as exc:
                notes.append(f"Skipped {source_uri}: {exc}")
                continue
            if normalized is None:
                continue
            actual_id = normalized.run["run_id"]
            if actual_id != rid:
                notes.append(
                    f"Skipped {source_uri}: run.json run_id {actual_id!r} "
                    f"does not match folder {rid!r}."
                )
                continue
            if actual_id in seen_return_ids:
                continue
            seen_return_ids.add(actual_id)
            history_only_ids.discard(actual_id)
            found_by_id[actual_id] = normalized
            sources[actual_id] = (home, bucket, agent, rid)

        if eff_history_list:
            home_prefetched = {
                (rid, "run.json"): fetched_all[home, rid, "run.json"]
                for rid in eff_history_list
            }
            hist_bundles = _fetch_and_normalize_history_runs(
                eff_client,
                home=home,
                bucket=bucket,
                agent=agent,
                runs_prefix=runs_prefix,
                rids=eff_history_list,
                prefetched=home_prefetched,
                worker_cap=worker_cap,
                exclude_ids=seen_return_ids | history_only_ids,
            )
            for actual_id, normalized in hist_bundles.items():
                history_only_ids.add(actual_id)
                found_by_id[actual_id] = normalized

    return list(found_by_id.values()), sources, history_only_ids


def _load_gcs_bundle_full(
    client: GcpClient,
    *,
    billing_project: str,
    bucket: str,
    run_prefix: str,
    notes: list[str],
    expected_run_id: str | None = None,
) -> NormalizedBundle | None:
    """List one GCS Run Bundle prefix (skipping `trajectories/*.atif.json[l]` and `raw/`) and normalize it."""
    try:
        top_items, top_prefixes = _gcs_list_level(
            client, billing_project=billing_project, bucket=bucket, prefix=run_prefix
        )
    except (GcpHttpError, click.ClickException, OSError) as exc:
        _note_published_home_error(exc, bucket=bucket, home=billing_project, notes=notes)
        return None

    # Commit marker: ignore incomplete uploads without `run.json`.
    if not any(obj.name == f"{run_prefix}run.json" for obj in top_items):
        return None

    entries: dict[str, BundleEntry] = {}
    for obj in top_items:
        if not obj.name.startswith(run_prefix):
            continue
        rel = obj.name[len(run_prefix) :]
        if rel:
            entries[rel] = BundleEntry(
                rel_path=rel,
                size=obj.size,
                loader=_gcs_loader(client, bucket, billing_project, obj.name),
            )

    traj_prefix = f"{run_prefix}trajectories/"
    if traj_prefix in top_prefixes:
        try:
            traj_items, _ = _gcs_list_level(
                client,
                billing_project=billing_project,
                bucket=bucket,
                prefix=traj_prefix,
            )
        except (GcpHttpError, click.ClickException, OSError) as exc:
            notes.append(f"Could not list gs://{bucket}/{traj_prefix}: {exc}")
        else:
            for obj in traj_items:
                if obj.name == f"{traj_prefix}index.jsonl":
                    entries["trajectories/index.jsonl"] = BundleEntry(
                        rel_path="trajectories/index.jsonl",
                        size=obj.size,
                        loader=_gcs_loader(client, bucket, billing_project, obj.name),
                    )

    ann_prefix = f"{run_prefix}annotations/"
    if ann_prefix in top_prefixes:
        try:
            ann_objs = _gcs_list_objects(
                client,
                billing_project=billing_project,
                bucket=bucket,
                prefix=ann_prefix,
            )
        except (GcpHttpError, click.ClickException, OSError) as exc:
            notes.append(f"Could not list gs://{bucket}/{ann_prefix}: {exc}")
        else:
            for raw_obj in ann_objs:
                name = raw_obj.get("name")
                if (
                    isinstance(name, str)
                    and name.startswith(ann_prefix)
                    and name.endswith(".jsonl")
                ):
                    rel = name[len(run_prefix) :]
                    entries[rel] = BundleEntry(
                        rel_path=rel,
                        size=_object_size(raw_obj),
                        loader=_gcs_loader(client, bucket, billing_project, name),
                    )

    inputs_prefix = f"{run_prefix}inputs/"
    if inputs_prefix in top_prefixes:
        try:
            input_items, _ = _gcs_list_level(
                client,
                billing_project=billing_project,
                bucket=bucket,
                prefix=inputs_prefix,
            )
        except (GcpHttpError, click.ClickException, OSError) as exc:
            notes.append(f"Could not list gs://{bucket}/{inputs_prefix}: {exc}")
        else:
            for obj in input_items:
                if obj.name == f"{inputs_prefix}graded_cases.json":
                    entries["inputs/graded_cases.json"] = BundleEntry(
                        rel_path="inputs/graded_cases.json",
                        size=obj.size,
                        loader=_gcs_loader(client, bucket, billing_project, obj.name),
                    )

    source_uri = f"gs://{bucket}/{run_prefix.rstrip('/')}"
    normalized = normalize_rfc_run_bundle(entries, source_uri, notes)
    if normalized is None:
        return None
    if expected_run_id is not None and normalized.run["run_id"] != expected_run_id:
        notes.append(
            f"Skipped {source_uri}: run.json run_id {normalized.run['run_id']!r} "
            f"does not match folder {expected_run_id!r}."
        )
        return None
    return normalized


def _load_published_run_full(
    client: GcpClient,
    *,
    home: str,
    bucket: str,
    agent: str,
    run_id: str,
    notes: list[str],
) -> NormalizedBundle | None:
    """List one published run prefix and normalize it."""
    return _load_gcs_bundle_full(
        client,
        billing_project=home,
        bucket=bucket,
        run_prefix=f"evals/{agent}/runs/{run_id}/",
        expected_run_id=run_id,
        notes=notes,
    )


def _read_catalog_published_run(
    *,
    run_id: str,
    agent: str | None,
    project: str | None,
    catalog_project: str | None,
    user_config_dir: Path | None,
    client: GcpClient | None,
    notes: list[str],
) -> NormalizedBundle | None:
    """Read a single published run from configured home catalogs (`show`)."""
    if not hub_records.is_name(run_id):
        return None
    homes = _resolve_published_homes(
        agent=agent,
        project=project,
        catalog_project=catalog_project,
        user_config_dir=user_config_dir,
        notes=notes,
    )
    if not homes or not agent:
        return None
    eff_client = client or GcpClient()
    if len(homes) == 1:
        return _load_published_run_full(
            eff_client,
            home=homes[0],
            bucket=catalog_bucket_name(homes[0]),
            agent=agent,
            run_id=run_id,
            notes=notes,
        )

    def _probe_home(home: str) -> tuple[NormalizedBundle | None, list[str]]:
        home_notes: list[str] = []
        loaded = _load_published_run_full(
            eff_client,
            home=home,
            bucket=catalog_bucket_name(home),
            agent=agent,
            run_id=run_id,
            notes=home_notes,
        )
        return loaded, home_notes

    with ThreadPoolExecutor(max_workers=max(1, min(HTTP_POOL_SIZE, len(homes)))) as pool:
        futures = [
            pool.submit(
                lambda ctx, h: ctx.run(_probe_home, h),
                contextvars.copy_context(),
                home,
            )
            for home in homes
        ]
        probed = [fut.result() for fut in futures]
    for loaded, home_notes in probed:
        notes.extend(home_notes)
        if loaded is not None:
            return loaded
    return None


def _load_config_thresholds(repo_root: Path | None) -> dict[str, float]:
    if repo_root is None:
        return {}
    return _config.load_eval_config_thresholds(_paths.default_eval_config(repo_root))


def _match_legacy_dataset_metadata(
    *, repo_root: Path | None, existing_rows: list[dict[str, Any]]
) -> tuple[str | None, str | None, list[dict[str, Any]]]:
    if repo_root is not None:
        for rel_ds_dir in ("tests/eval/datasets", "eval/datasets"):
            ds_dir = repo_root / rel_ds_dir
            if ds_dir.is_dir():
                candidates = sorted(ds_dir.glob("*.json"))
                if len(candidates) == 1:
                    ds_file = candidates[0]
                    try:
                        raw = json.loads(ds_file.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        raw = None
                    rows: list[dict[str, Any]] = []
                    if isinstance(raw, Mapping):
                        ec = raw.get("eval_cases") or raw.get("cases")
                        if isinstance(ec, list):
                            rows = [dict(r) for r in ec if isinstance(r, Mapping)]
                    elif isinstance(raw, list):
                        rows = [dict(r) for r in raw if isinstance(r, Mapping)]
                    if not existing_rows or len(rows) == len(existing_rows):
                        return ds_file.stem, ds_file.stem, rows
    return None, None, []


def _mtime_iso(path: Path) -> str | None:
    try:
        ts = path.stat().st_mtime
    except OSError:
        return None
    return datetime.datetime.fromtimestamp(ts, tz=datetime.UTC).isoformat()


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _as_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


__all__ = [
    "list_eval_runs",
    "normalize_legacy_result_file",
    "show_eval_run",
    "show_eval_trajectory",
    "summarize_eval_runs",
]
