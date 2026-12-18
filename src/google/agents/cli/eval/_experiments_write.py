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

"""Write operations for saved evaluation experiments (local + home catalog sync)."""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from google.agents.cli._gcp_client import GcpClient, catalog_bucket_name
from google.agents.cli._json_output import CommandError
from google.agents.cli._project import ProjectConfig
from google.agents.cli.eval import _paths
from google.agents.cli.eval._datasets import resolve_local_eval_repo
from google.agents.cli.eval._experiments_gcs import (
    _delete_catalog_only_experiment,
    _delete_experiment_from_catalog,
    _emit_experiment_warning,
    _is_newer_experiment,
    _pick_newer_record,
    _read_write_home_experiment,
    _sync_experiment_to_catalog,
)
from google.agents.cli.hub import records as hub_records


def _write_managed_experiment(
    *,
    target: Path,
    existing: Mapping[str, Any],
    experiment_id: str,
    display_name: str,
    description: str | None = None,
    dataset_id: str,
    dataset_version: str | None,
    baseline_run_id: str | None,
    run_ids: list[str],
    repo_root: Path,
    agent_name: str | None,
    config: ProjectConfig,
    store: hub_records.CatalogStore | None = None,
    catalog_project: str | None = None,
    no_publish: bool = False,
    pre_read_error: str | None = None,
) -> dict[str, Any]:
    from google.agents.cli.eval import _experiments

    raw_created_at = existing.get("created_at")
    existing_created_at = (
        raw_created_at
        if isinstance(raw_created_at, str) and raw_created_at.strip()
        else None
    )
    now_iso = _experiments._now_iso()
    managed: dict[str, Any] = {
        "experiment_id": experiment_id,
        "display_name": display_name,
        "description": description,
        "dataset_id": dataset_id,
        "dataset_version": dataset_version,
        "baseline_run_id": baseline_run_id,
        "run_ids": run_ids,
        "created_at": existing_created_at or now_iso,
        "updated_at": now_iso,
    }
    on_disk: dict[str, Any] = dict(existing)
    on_disk.pop("schema", None)
    on_disk.update(managed)
    if description is None:
        on_disk.pop("description", None)
    _experiments._atomic_write_json(target, on_disk)
    sync_failed = _sync_experiment_to_catalog(
        agent_name=agent_name,
        repo_root=repo_root,
        config=config,
        experiment_id=experiment_id,
        payload=on_disk,
        store=store,
        catalog_project=catalog_project,
        no_publish=no_publish,
    )
    if pre_read_error is not None and not sync_failed:
        _emit_experiment_warning(pre_read_error)
    return {
        "schema": _experiments.EVAL_EXPERIMENT_SCHEMA,
        **managed,
    }


def _load_existing_experiment_for_write(
    *,
    repo_root: Path,
    agent_name: str | None,
    config: ProjectConfig,
    experiment_id: str,
    client: GcpClient | None = None,
    store: hub_records.CatalogStore | None = None,
    catalog_project: str | None = None,
    no_publish: bool = False,
) -> tuple[Path, dict[str, Any], dict[str, Any], str | None]:
    """Load the newer of local and write-home catalog copies to base a mutation on."""
    from google.agents.cli.eval import _experiments

    clean_id = _experiments.validate_existing_experiment_id(experiment_id)
    _experiments._check_experiments_parent_dirs(
        repo_root, action="write", require_dir=False
    )

    local_target: Path | None = None
    local_raw: dict[str, Any] | None = None
    local_record: dict[str, Any] | None = None
    try:
        local_target, local_raw, local_record = _experiments._load_existing_experiment(
            repo_root, clean_id
        )
    except CommandError as exc:
        if exc.code != "not_found":
            raise

    _, catalog_raw, catalog_record, read_error = _read_write_home_experiment(
        agent_name=agent_name,
        repo_root=repo_root,
        config=config,
        experiment_id=clean_id,
        client=client,
        store=store,
        catalog_project=catalog_project,
        no_publish=no_publish,
    )

    if local_record is None and catalog_record is None:
        raise CommandError("not_found", f"Experiment '{clean_id}' was not found.")

    if local_record is None:
        assert catalog_raw is not None and catalog_record is not None
        experiments_dir = _experiments._ensure_safe_experiments_dir(repo_root)
        target = _experiments._safe_experiment_target(experiments_dir, clean_id)
        return target, catalog_raw, catalog_record, read_error

    assert local_target is not None and local_raw is not None
    if catalog_record is not None and _is_newer_experiment(catalog_record, local_record):
        assert catalog_raw is not None
        return local_target, catalog_raw, catalog_record, read_error
    return local_target, local_raw, local_record, read_error


def save_eval_experiment(
    *,
    display_name: str,
    run_ids: Sequence[str],
    experiment_id: str | None = None,
    description: str | None = None,
    baseline_run_id: str | None = None,
    agent: str | None = None,
    repo_path: Path | None = None,
    force: bool = False,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
    include_acc_url: bool = False,
    client: GcpClient | None = None,
    store: hub_records.CatalogStore | None = None,
    catalog_project: str | None = None,
    no_publish: bool = False,
) -> dict[str, Any]:
    """Validate runs, write `<repo>/artifacts/experiments/<id>.json`, and mirror to catalog."""
    from google.agents.cli.eval import _experiments

    clean_name = display_name.strip()
    if not clean_name:
        raise CommandError("bad_param", "Experiment name must not be empty.")
    resolved_id = (
        _experiments.validate_experiment_id(experiment_id)
        if experiment_id is not None
        else _experiments.slugify_experiment_name(clean_name)
    )

    deduped = _experiments._dedupe_nonempty_run_ids(run_ids, label="--run ID")
    seen = set(deduped)

    baseline: str | None = None
    if baseline_run_id is not None:
        baseline = baseline_run_id.strip()
        if not baseline:
            raise CommandError("bad_param", "--baseline must not be empty.")
        if baseline not in seen:
            raise CommandError(
                "bad_param",
                f"Baseline run '{baseline}' must be included in --run.",
            )

    repo_root, agent_name, cfg = _experiments._resolve_repo_or_raise(
        agent=agent,
        repo_path=repo_path,
        cwd=cwd,
        user_config_dir=user_config_dir,
    )
    runs_by_id = _experiments._load_runs_by_id(
        repo_root=repo_root,
        agent_name=agent_name,
        cwd=cwd,
        user_config_dir=user_config_dir,
        client=client,
        required_run_ids=deduped,
    )

    dataset_id, dataset_version = _experiments._validate_runs_dataset_consistency(
        deduped,
        runs_by_id,
        agent_name or repo_root.name,
        repo_root=repo_root,
    )

    experiments_dir = _experiments._ensure_safe_experiments_dir(repo_root)
    target = _experiments._safe_experiment_target(experiments_dir, resolved_id)

    local_exists = os.path.lexists(target)
    if local_exists:
        if not force:
            raise CommandError(
                "already_exists",
                f"Experiment '{resolved_id}' already exists. Pass --force to overwrite.",
            )
        if not target.is_file():
            raise CommandError(
                "invalid_path", f"Existing path {target} is not a regular file."
            )

    write_home, catalog_raw, catalog_record, read_error = _read_write_home_experiment(
        agent_name=agent_name,
        repo_root=repo_root,
        config=cfg,
        experiment_id=resolved_id,
        client=client,
        store=store,
        catalog_project=catalog_project,
        no_publish=no_publish,
    )
    if not force and catalog_record is not None:
        bucket_ref = (
            f"gs://{catalog_bucket_name(write_home)}"
            if write_home
            else "the home catalog"
        )
        raise CommandError(
            "already_exists",
            f"Experiment '{resolved_id}' already exists in {bucket_ref}. "
            "Pass --force to overwrite.",
        )

    existing: dict[str, Any] = {}
    local_raw = _experiments._read_existing_record(target) if local_exists else None
    if local_raw is not None and catalog_raw is not None and catalog_record is not None:
        local_norm, _ = _experiments._normalize_experiment_record(local_raw)
        if local_norm is None or _is_newer_experiment(catalog_record, local_norm):
            existing = catalog_raw
        else:
            existing = local_raw
    elif local_raw is not None:
        existing = local_raw
    elif catalog_raw is not None:
        existing = catalog_raw

    resolved_description: str | None
    if description is not None:
        resolved_description = description.strip() or None
    else:
        raw_desc = existing.get("description")
        resolved_description = (
            raw_desc.strip() or None if isinstance(raw_desc, str) else None
        )

    doc = _write_managed_experiment(
        target=target,
        existing=existing,
        experiment_id=resolved_id,
        display_name=clean_name,
        description=resolved_description,
        dataset_id=dataset_id,
        dataset_version=dataset_version,
        baseline_run_id=baseline,
        run_ids=deduped,
        repo_root=repo_root,
        agent_name=agent_name,
        config=cfg,
        store=store,
        catalog_project=catalog_project,
        no_publish=no_publish,
        pre_read_error=read_error,
    )
    if include_acc_url:
        ordered_runs = [runs_by_id[rid] for rid in deduped]
        if _experiments.can_build_eval_link():
            link = _experiments.build_compare_link_for_runs(
                repo_root,
                ordered_runs,
                baseline_run_id=baseline,
                dataset_id=dataset_id,
                dataset_version=dataset_version,
            )
            if link:
                doc["acc_url"] = link
        hub_url = _experiments._resolve_experiment_hub_url(repo_root)
        if hub_url:
            team_link = _experiments.build_team_compare_link_for_runs(
                repo_root,
                ordered_runs,
                hub_url=hub_url,
                agent_name=agent_name,
                baseline_run_id=baseline,
                dataset_id=dataset_id,
                dataset_version=dataset_version,
            )
            if team_link:
                doc["team_url"] = team_link
    return doc


def update_eval_experiment(
    experiment_id: str,
    *,
    display_name: str | None = None,
    description: str | None = None,
    clear_description: bool = False,
    run_ids: Sequence[str] | None = None,
    baseline_run_id: str | None = None,
    clear_baseline: bool = False,
    agent: str | None = None,
    repo_path: Path | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
    client: GcpClient | None = None,
    store: hub_records.CatalogStore | None = None,
) -> dict[str, Any]:
    """Update metadata, pinned runs, or baseline on an existing saved experiment."""
    from google.agents.cli.eval import _experiments

    if clear_description and description is not None:
        raise CommandError(
            "bad_param",
            "Specify either --description or --clear-description, not both.",
        )
    if clear_baseline and baseline_run_id is not None:
        raise CommandError(
            "bad_param",
            "Specify either --baseline or --clear-baseline, not both.",
        )
    if (
        display_name is None
        and description is None
        and not clear_description
        and run_ids is None
        and baseline_run_id is None
        and not clear_baseline
    ):
        raise CommandError(
            "bad_param",
            "Specify at least one field to update (--name, --description, "
            "--clear-description, --run, --baseline, or --clear-baseline).",
        )

    clean_name: str | None = None
    if display_name is not None:
        clean_name = display_name.strip()
        if not clean_name:
            raise CommandError("bad_param", "Experiment name must not be empty.")

    clean_description: str | None = None
    if description is not None:
        clean_description = description.strip()
        if not clean_description:
            raise CommandError(
                "bad_param",
                "--description must not be empty. Pass --clear-description to remove it.",
            )

    replacement_runs: list[str] | None = None
    if run_ids is not None:
        replacement_runs = _experiments._dedupe_nonempty_run_ids(
            run_ids, label="--run ID"
        )

    clean_baseline: str | None = None
    if baseline_run_id is not None:
        clean_baseline = baseline_run_id.strip()
        if not clean_baseline:
            raise CommandError(
                "bad_param",
                "--baseline must not be empty. Pass --clear-baseline to remove it.",
            )

    repo_root, agent_name, cfg = _experiments._resolve_repo_or_raise(
        agent=agent,
        repo_path=repo_path,
        cwd=cwd,
        user_config_dir=user_config_dir,
    )
    target, existing, record, read_error = _load_existing_experiment_for_write(
        repo_root=repo_root,
        agent_name=agent_name,
        config=cfg,
        experiment_id=experiment_id,
        client=client,
        store=store,
    )

    dataset_id = record["dataset_id"]
    if replacement_runs is not None:
        dataset_version: str | None = _experiments._require_dataset_version(record)
        runs_by_id = _experiments._load_runs_by_id(
            repo_root=repo_root,
            agent_name=agent_name,
            cwd=cwd,
            user_config_dir=user_config_dir,
            client=client,
            required_run_ids=replacement_runs,
        )
        _experiments._validate_runs_dataset_consistency(
            replacement_runs,
            runs_by_id,
            agent_name or repo_root.name,
            expected_dataset_id=dataset_id,
            expected_dataset_version=dataset_version,
            repo_root=repo_root,
        )
        final_runs = replacement_runs
    else:
        final_runs = _experiments._dedupe_nonempty_run_ids(record["run_ids"])
        dataset_version = record["dataset_version"]

    if clear_baseline:
        final_baseline: str | None = None
    elif clean_baseline is not None:
        if clean_baseline not in final_runs:
            raise CommandError(
                "bad_param",
                f"Baseline run '{clean_baseline}' is not in experiment "
                f"'{record['experiment_id']}' runs.",
            )
        final_baseline = clean_baseline
    elif replacement_runs is not None:
        existing_baseline = record["baseline_run_id"]
        final_baseline = existing_baseline if existing_baseline in final_runs else None
    else:
        final_baseline = record["baseline_run_id"]

    if clear_description:
        final_description: str | None = None
    elif clean_description is not None:
        final_description = clean_description
    else:
        final_description = record["description"]

    final_name = (
        clean_name
        if clean_name is not None
        else (record["display_name"] or record["experiment_id"])
    )

    return _write_managed_experiment(
        target=target,
        existing=existing,
        experiment_id=record["experiment_id"],
        display_name=final_name,
        description=final_description,
        dataset_id=dataset_id,
        dataset_version=dataset_version,
        baseline_run_id=final_baseline,
        run_ids=final_runs,
        repo_root=repo_root,
        agent_name=agent_name,
        config=cfg,
        store=store,
        pre_read_error=read_error,
    )


def delete_eval_experiment(
    experiment_id: str,
    *,
    agent: str | None = None,
    repo_path: Path | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
    store: hub_records.CatalogStore | None = None,
) -> dict[str, Any]:
    """Delete `<repo>/artifacts/experiments/<experiment_id>.json` and its catalog mirror.

    Also deletes a catalog-only copy in the resolved write home when no local
    file exists. Never touches Run Bundles or labels.
    """
    from google.agents.cli.eval import _experiments

    clean_id = _experiments.validate_existing_experiment_id(experiment_id)
    repo_root, agent_name, cfg = _experiments._resolve_repo_or_raise(
        agent=agent,
        repo_path=repo_path,
        cwd=cwd,
        user_config_dir=user_config_dir,
    )
    experiments_dir = _experiments._check_experiments_parent_dirs(
        repo_root, action="delete", require_dir=False
    )
    local_deleted = False
    if experiments_dir.is_dir():
        target = _experiments._safe_experiment_target(experiments_dir, clean_id)
        if os.path.lexists(target):
            if not target.is_file():
                raise CommandError(
                    "invalid_path", f"Existing path {target} is not a regular file."
                )
            try:
                target.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise CommandError(
                    "failed", f"Could not delete saved experiment {target}: {exc}"
                ) from exc
            else:
                local_deleted = True

    if local_deleted:
        _delete_experiment_from_catalog(
            agent_name=agent_name,
            repo_root=repo_root,
            config=cfg,
            experiment_id=clean_id,
            store=store,
        )
        return {
            "schema": _experiments.EVAL_EXPERIMENT_DELETE_SCHEMA,
            "experiment_id": clean_id,
            "deleted": True,
        }

    # No local file: delete a catalog-only copy when publishing is enabled and a home resolves.
    deleted_remote = _delete_catalog_only_experiment(
        agent_name=agent_name,
        repo_root=repo_root,
        config=cfg,
        experiment_id=clean_id,
        store=store,
    )
    if not deleted_remote:
        raise CommandError("not_found", f"Experiment '{clean_id}' was not found.")
    return {
        "schema": _experiments.EVAL_EXPERIMENT_DELETE_SCHEMA,
        "experiment_id": clean_id,
        "deleted": True,
    }


def add_runs_to_experiment(
    experiment_id: str,
    run_ids: Sequence[str],
    *,
    agent: str | None = None,
    repo_path: Path | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
    client: GcpClient | None = None,
    store: hub_records.CatalogStore | None = None,
    catalog_project: str | None = None,
    no_publish: bool = False,
) -> dict[str, Any]:
    """Append one or more runs on the same dataset version to an existing experiment."""
    from google.agents.cli.eval import _experiments

    to_add = _experiments._dedupe_nonempty_run_ids(run_ids, label="run ID")
    repo_root, agent_name, cfg = _experiments._resolve_repo_or_raise(
        agent=agent,
        repo_path=repo_path,
        cwd=cwd,
        user_config_dir=user_config_dir,
    )
    target, existing, record, read_error = _load_existing_experiment_for_write(
        repo_root=repo_root,
        agent_name=agent_name,
        config=cfg,
        experiment_id=experiment_id,
        client=client,
        store=store,
        catalog_project=catalog_project,
        no_publish=no_publish,
    )
    dataset_id = record["dataset_id"]
    dataset_version = _experiments._require_dataset_version(record)

    runs_by_id = _experiments._load_runs_by_id(
        repo_root=repo_root,
        agent_name=agent_name,
        cwd=cwd,
        user_config_dir=user_config_dir,
        client=client,
        required_run_ids=to_add,
    )
    _experiments._validate_runs_dataset_consistency(
        to_add,
        runs_by_id,
        agent_name or repo_root.name,
        expected_dataset_id=dataset_id,
        expected_dataset_version=dataset_version,
        repo_root=repo_root,
    )

    merged = _experiments._dedupe_nonempty_run_ids([*record["run_ids"], *to_add])
    display_name = record["display_name"] or record["experiment_id"]
    return _write_managed_experiment(
        target=target,
        existing=existing,
        experiment_id=record["experiment_id"],
        display_name=display_name,
        description=record["description"],
        dataset_id=dataset_id,
        dataset_version=dataset_version,
        baseline_run_id=record["baseline_run_id"],
        run_ids=merged,
        repo_root=repo_root,
        agent_name=agent_name,
        config=cfg,
        store=store,
        catalog_project=catalog_project,
        no_publish=no_publish,
        pre_read_error=read_error,
    )


def remove_runs_from_experiment(
    experiment_id: str,
    run_ids: Sequence[str],
    *,
    agent: str | None = None,
    repo_path: Path | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
    client: GcpClient | None = None,
    store: hub_records.CatalogStore | None = None,
) -> dict[str, Any]:
    """Remove one or more runs from an existing experiment (leaving at least one)."""
    from google.agents.cli.eval import _experiments

    to_remove = _experiments._dedupe_nonempty_run_ids(run_ids, label="run ID")
    repo_root, agent_name, cfg = _experiments._resolve_repo_or_raise(
        agent=agent,
        repo_path=repo_path,
        cwd=cwd,
        user_config_dir=user_config_dir,
    )
    target, existing, record, read_error = _load_existing_experiment_for_write(
        repo_root=repo_root,
        agent_name=agent_name,
        config=cfg,
        experiment_id=experiment_id,
        client=client,
        store=store,
    )
    current_runs = _experiments._dedupe_nonempty_run_ids(record["run_ids"])
    current_set = set(current_runs)
    for rid in to_remove:
        if rid not in current_set:
            raise CommandError(
                "not_found",
                f"Run '{rid}' is not in experiment '{record['experiment_id']}'.",
            )

    remove_set = set(to_remove)
    remaining = [rid for rid in current_runs if rid not in remove_set]
    if not remaining:
        raise CommandError(
            "bad_param",
            f"Cannot remove all runs from experiment '{record['experiment_id']}'; "
            "an experiment must pin at least one run.",
        )

    dataset_version = _experiments._require_dataset_version(record)

    baseline = record["baseline_run_id"]
    if baseline in remove_set:
        baseline = None

    display_name = record["display_name"] or record["experiment_id"]
    return _write_managed_experiment(
        target=target,
        existing=existing,
        experiment_id=record["experiment_id"],
        display_name=display_name,
        description=record["description"],
        dataset_id=record["dataset_id"],
        dataset_version=dataset_version,
        baseline_run_id=baseline,
        run_ids=remaining,
        repo_root=repo_root,
        agent_name=agent_name,
        config=cfg,
        store=store,
        pre_read_error=read_error,
    )


def set_experiment_baseline(
    experiment_id: str,
    baseline_run_id: str | None = None,
    *,
    clear: bool = False,
    agent: str | None = None,
    repo_path: Path | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
    client: GcpClient | None = None,
    store: hub_records.CatalogStore | None = None,
) -> dict[str, Any]:
    """Set or clear `baseline_run_id` on an existing saved experiment."""
    from google.agents.cli.eval import _experiments

    if clear and baseline_run_id is not None:
        raise CommandError(
            "bad_param", "Specify either a baseline RUN_ID or --clear, not both."
        )
    if not clear and baseline_run_id is None:
        raise CommandError("bad_param", "Specify a baseline RUN_ID or pass --clear.")

    cleaned_baseline: str | None = None
    if not clear:
        assert baseline_run_id is not None
        cleaned_baseline = baseline_run_id.strip()
        if not cleaned_baseline:
            raise CommandError("bad_param", "Baseline run ID must not be empty.")

    repo_root, agent_name, cfg = _experiments._resolve_repo_or_raise(
        agent=agent,
        repo_path=repo_path,
        cwd=cwd,
        user_config_dir=user_config_dir,
    )
    target, existing, record, read_error = _load_existing_experiment_for_write(
        repo_root=repo_root,
        agent_name=agent_name,
        config=cfg,
        experiment_id=experiment_id,
        client=client,
        store=store,
    )
    current_runs = _experiments._dedupe_nonempty_run_ids(record["run_ids"])
    if cleaned_baseline is not None and cleaned_baseline not in current_runs:
        raise CommandError(
            "bad_param",
            f"Run '{cleaned_baseline}' is not in experiment "
            f"'{record['experiment_id']}'. Add it first with "
            "`agents-cli eval experiment add-run`.",
        )

    dataset_version = _experiments._require_dataset_version(record)

    display_name = record["display_name"] or record["experiment_id"]
    return _write_managed_experiment(
        target=target,
        existing=existing,
        experiment_id=record["experiment_id"],
        display_name=display_name,
        description=record["description"],
        dataset_id=record["dataset_id"],
        dataset_version=dataset_version,
        baseline_run_id=cleaned_baseline,
        run_ids=current_runs,
        repo_root=repo_root,
        agent_name=agent_name,
        config=cfg,
        store=store,
        pre_read_error=read_error,
    )


def prevalidate_experiment_target(
    experiment_ref: str,
    *,
    dataset_id: str,
    dataset_version: str,
    repo_path: Path,
    client: GcpClient | None = None,
    store: hub_records.CatalogStore | None = None,
    catalog_project: str | None = None,
    no_publish: bool = False,
) -> str:
    """Validate `--experiment` target before running inference (fail fast).

    Checks that `experiment_ref` slugifies cleanly, that `artifacts/experiments`
    contains no symlink escapes, and that if `<id>.json` already exists locally
    or in the write home catalog its `(dataset_id, dataset_version)` matches
    the dataset being executed.
    """
    from google.agents.cli.eval import _experiments

    experiment_id = _experiments.slugify_experiment_name(experiment_ref)
    experiments_dir = _experiments._check_experiments_parent_dirs(repo_path)

    local_record: dict[str, Any] | None = None
    if experiments_dir.exists():
        target = _experiments._safe_experiment_target(experiments_dir, experiment_id)
        if os.path.lexists(target):
            _, _, local_record = _experiments._load_existing_experiment(
                repo_path, experiment_id
            )

    repo_root, agent_name, cfg = resolve_local_eval_repo(
        agent=None,
        repo_path=repo_path,
        cwd=None,
        user_config_dir=None,
        notes=[],
    )
    eff_root = repo_root or repo_path
    _, _, catalog_record, read_error = _read_write_home_experiment(
        agent_name=agent_name,
        repo_root=eff_root,
        config=cfg,
        experiment_id=experiment_id,
        client=client,
        store=store,
        catalog_project=catalog_project,
        no_publish=no_publish,
    )
    if read_error is not None:
        _emit_experiment_warning(read_error)

    record = _pick_newer_record(local_record, catalog_record)
    if record is None:
        return experiment_id

    existing_version = _experiments._require_dataset_version(record)
    if record["dataset_id"] != dataset_id:
        catalog = _experiments._load_dataset_catalog(repo_path)
        if not (
            existing_version == dataset_version
            and catalog is not None
            and catalog.are_aliases(record["dataset_id"], dataset_id)
        ):
            raise CommandError(
                "bad_param",
                f"Experiment '{experiment_id}' is on dataset '{record['dataset_id']}', "
                f"cannot add a run on dataset '{dataset_id}'.",
            )
    if existing_version != dataset_version:
        raise CommandError(
            "bad_param",
            f"Experiment '{experiment_id}' is on dataset version "
            f"'{existing_version}', cannot add a run on dataset version "
            f"'{dataset_version}'.",
        )
    return experiment_id


def append_run_to_experiment(
    experiment_ref: str,
    run_id: str,
    *,
    repo_path: Path,
    client: GcpClient | None = None,
    store: hub_records.CatalogStore | None = None,
    catalog_project: str | None = None,
    no_publish: bool = False,
) -> tuple[dict[str, Any], bool]:
    """Create or append `run_id` to `artifacts/experiments/<id>.json` (and catalog).

    Returns `(experiment_doc, created)` where `created` is True when a new
    experiment bookmark was created rather than appending to an existing local
    or catalog copy.
    """
    from google.agents.cli.eval import _experiments

    experiment_id = _experiments.slugify_experiment_name(experiment_ref)
    repo_root, agent_name, cfg = _experiments._resolve_repo_or_raise(repo_path=repo_path)
    target = (
        repo_root
        / _paths.ARTIFACTS_DIR
        / _paths.EXPERIMENTS_SUBDIR
        / f"{experiment_id}.json"
    )
    has_local = os.path.lexists(target)
    has_catalog = False
    if not has_local:
        _, _, catalog_record, _ = _read_write_home_experiment(
            agent_name=agent_name,
            repo_root=repo_root,
            config=cfg,
            experiment_id=experiment_id,
            client=client,
            store=store,
            catalog_project=catalog_project,
            no_publish=no_publish,
        )
        has_catalog = catalog_record is not None

    if has_local or has_catalog:
        doc = add_runs_to_experiment(
            experiment_id,
            [run_id],
            repo_path=repo_root,
            client=client,
            store=store,
            catalog_project=catalog_project,
            no_publish=no_publish,
        )
        return doc, False

    doc = save_eval_experiment(
        display_name=experiment_ref.strip(),
        run_ids=[run_id],
        baseline_run_id=None,
        repo_path=repo_root,
        client=client,
        store=store,
        catalog_project=catalog_project,
        no_publish=no_publish,
    )
    return doc, True
