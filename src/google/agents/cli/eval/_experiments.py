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

"""Read and write saved evaluation experiments (local `artifacts/experiments/*.json`, home catalog, and remote GCS `<eval_source_prefix>/experiments/*.json`)."""

from __future__ import annotations

import datetime
import json
import logging
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import click

from google.agents.cli._auto_start import (
    can_build_eval_link,
    eval_compare_link,
    resolve_hub_url,
    team_eval_compare_link,
)
from google.agents.cli._gcp_client import GcpClient
from google.agents.cli._json_output import CommandError
from google.agents.cli._project import ProjectConfig
from google.agents.cli._text import CONTROL_CHARS
from google.agents.cli.deployments._gcp import configured_catalog_projects
from google.agents.cli.eval import _paths
from google.agents.cli.eval._bundles import list_eval_runs, show_eval_run
from google.agents.cli.eval._datasets import resolve_local_eval_repo
from google.agents.cli.eval._experiments_gcs import (
    _discover_remote_experiment_locations,
    _experiment_freshness,
    _is_newer_experiment,
    _load_gcs_experiments,
    _read_catalog_experiment_one,
    _read_catalog_experiments,
    _resolve_experiment_homes,
    _show_gcs_experiment,
)
from google.agents.cli.eval._experiments_write import (
    add_runs_to_experiment as add_runs_to_experiment,
)
from google.agents.cli.eval._experiments_write import (
    append_run_to_experiment as append_run_to_experiment,
)
from google.agents.cli.eval._experiments_write import (
    delete_eval_experiment as delete_eval_experiment,
)
from google.agents.cli.eval._experiments_write import (
    prevalidate_experiment_target as prevalidate_experiment_target,
)
from google.agents.cli.eval._experiments_write import (
    remove_runs_from_experiment as remove_runs_from_experiment,
)
from google.agents.cli.eval._experiments_write import (
    save_eval_experiment as save_eval_experiment,
)
from google.agents.cli.eval._experiments_write import (
    set_experiment_baseline as set_experiment_baseline,
)
from google.agents.cli.eval._experiments_write import (
    update_eval_experiment as update_eval_experiment,
)
from google.agents.cli.eval._publish import is_run_published
from google.agents.cli.eval._run_model import eval_ui_run_id
from google.agents.cli.hub import records as hub_records
from google.agents.cli.hub.local_store import is_team_host

logger = logging.getLogger(__name__)

EVAL_EXPERIMENTS_LIST_SCHEMA = "eval-experiments-list/v1"
EVAL_EXPERIMENT_SCHEMA = "eval-experiment/v1"
EVAL_EXPERIMENT_DELETE_SCHEMA = "eval-experiment-delete/v1"

MAX_EXPERIMENT_BYTES = 256 * 1024
MAX_EXPERIMENT_FILES = 500

# Strict slug for new saves (`save --id`, Hub `POST /evals/run` `experiment`); matches `slugify_experiment_name`.
EXPERIMENT_ID_RE = re.compile(r"^(?=.{1,64}\Z)[a-z0-9]+(?:-[a-z0-9]+)*\Z")
# Permissive slug for reading/updating/deleting existing saved experiments (legacy `--id` files).
LEGACY_EXPERIMENT_ID_RE = re.compile(r"^[a-z0-9-]{1,64}\Z")
_NO_LOCAL_REPO = (
    "Could not locate local agent repository for saved experiments. "
    "Run inside an agent project or pass -C."
)


def slugify_experiment_name(name: str) -> str:
    """Derive a lowercase single-hyphen slug (1-64 ASCII letters, digits, or single hyphens) from a display name."""
    cleaned = name.strip()
    if not cleaned:
        raise CommandError("bad_param", "Experiment name must not be empty.")
    slug = re.sub(r"[^a-z0-9]+", "-", cleaned.lower()).strip("-")
    slug = slug[:64].rstrip("-")
    if not slug or not EXPERIMENT_ID_RE.fullmatch(slug):
        raise CommandError(
            "bad_param",
            "Experiment name must contain at least one ASCII letter or digit.",
        )
    return slug


def list_eval_experiments(
    *,
    agent: str | None = None,
    project: str | None = None,
    catalog_project: str | None = None,
    repo_path: Path | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
    client: GcpClient | None = None,
) -> dict[str, Any]:
    """List saved experiments from local disk, home catalogs, and remote GCS eval sources.

    Merges local `<repo>/artifacts/experiments/*.json` with home-catalog copies
    under `gs://<home>-agents-cli/evals/<agent>/experiments/*.json` across
    `configured_catalog_projects` (newer `updated_at` wins; ties keep local),
    then appends experiments from remote GCS `<eval_source_prefix>/experiments/*.json`
    whose `experiment_id` is not already present locally or in the home catalog.
    """
    notes: list[str] = []
    repo_root, agent_name, _ = resolve_local_eval_repo(
        agent=agent,
        repo_path=repo_path,
        cwd=cwd,
        user_config_dir=user_config_dir,
        notes=notes,
    )
    local_records = (
        _read_local_experiments(repo_root, notes) if repo_root is not None else []
    )

    eff_agent = agent_name or agent
    homes = _resolve_experiment_homes(
        agent=eff_agent,
        project=project,
        catalog_project=catalog_project,
        user_config_dir=user_config_dir,
        notes=notes,
    )
    catalog_records = (
        _read_catalog_experiments(
            agent=eff_agent,
            homes=homes,
            client=client,
            notes=notes,
        )
        if homes and eff_agent
        else []
    )

    merged_by_id: dict[str, dict[str, Any]] = {}
    for record in local_records:
        merged_by_id[record["experiment_id"]] = record
    for record in catalog_records:
        exp_id = record["experiment_id"]
        existing = merged_by_id.get(exp_id)
        if existing is None or _is_newer_experiment(record, existing):
            merged_by_id[exp_id] = record

    remote_notes: list[str] = []
    remote_locations, had_remote_source = _discover_remote_experiment_locations(
        repo_root=repo_root,
        agent_name=eff_agent,
        project=project,
        catalog_project=catalog_project,
        user_config_dir=user_config_dir,
        client=client,
        notes=remote_notes,
    )
    notes.extend(n for n in remote_notes if n not in notes)

    if remote_locations:
        eff_client = client or GcpClient()
        for loc in remote_locations:
            for record in _load_gcs_experiments(
                eff_client, loc, set(merged_by_id), notes
            ):
                merged_by_id.setdefault(record["experiment_id"], record)

    if repo_root is None and not is_team_host() and not homes and not had_remote_source:
        notes.append(_NO_LOCAL_REPO)

    records = sorted(
        merged_by_id.values(),
        key=lambda item: (
            _experiment_freshness(item),
            item.get("experiment_id") or "",
        ),
        reverse=True,
    )
    return {
        "schema": EVAL_EXPERIMENTS_LIST_SCHEMA,
        "agent": eff_agent,
        "experiments": records,
        "notes": notes,
    }


def _read_local_experiments(repo_root: Path, notes: list[str]) -> list[dict[str, Any]]:
    artifacts_dir = repo_root / _paths.ARTIFACTS_DIR
    experiments_dir = artifacts_dir / _paths.EXPERIMENTS_SUBDIR
    if artifacts_dir.is_symlink():
        notes.append(f"Skipped saved experiments: {artifacts_dir} is a symlink.")
        return []
    if experiments_dir.is_symlink():
        notes.append(f"Skipped saved experiments: {experiments_dir} is a symlink.")
        return []
    if not experiments_dir.is_dir():
        return []

    experiments_dir_resolved = experiments_dir.resolve()
    candidates = sorted(
        (p for p in experiments_dir.iterdir() if p.name.endswith(".json")),
        key=lambda p: p.name,
    )
    if len(candidates) > MAX_EXPERIMENT_FILES:
        notes.append(
            f"Found {len(candidates)} experiment files; reading the first "
            f"{MAX_EXPERIMENT_FILES}."
        )
        candidates = candidates[:MAX_EXPERIMENT_FILES]

    records: list[dict[str, Any]] = []
    for path in candidates:
        if path.is_symlink():
            notes.append(f"Skipped {path.name}: symlinks are not allowed.")
            continue
        if not path.is_file():
            continue
        resolved = path.resolve()
        if resolved.parent != experiments_dir_resolved:
            notes.append(f"Skipped {path.name}: resolved path escapes {experiments_dir}.")
            continue
        try:
            size = path.stat().st_size
        except OSError as exc:
            notes.append(f"Skipped {path.name}: could not stat ({exc}).")
            continue
        if size > MAX_EXPERIMENT_BYTES:
            notes.append(
                f"Skipped {path.name}: file exceeds {MAX_EXPERIMENT_BYTES} bytes."
            )
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            notes.append(f"Skipped {path.name}: invalid JSON ({exc}).")
            continue
        record, err = _normalize_experiment_record(raw)
        if record is None:
            notes.append(f"Skipped {path.name}: {err}.")
            continue
        if record["experiment_id"] != path.stem:
            notes.append(
                f"Skipped {path.name}: experiment_id '{record['experiment_id']}' "
                f"does not match filename stem '{path.stem}'."
            )
            continue
        records.append(record)
    return records


def show_eval_experiment(
    experiment_id: str,
    *,
    agent: str | None = None,
    project: str | None = None,
    catalog_project: str | None = None,
    repo_path: Path | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
    include_acc_url: bool = False,
    client: GcpClient | None = None,
) -> dict[str, Any]:
    """Load one saved experiment from local disk, home catalogs, or remote GCS eval sources.

    When both local and home-catalog copies exist, the one with the newer
    `updated_at` wins (ties keep local). Remote GCS `<eval_source_prefix>/experiments/`
    is consulted when neither local disk nor the home catalog contains the ID.
    """
    clean_id = validate_existing_experiment_id(experiment_id)
    notes: list[str] = []
    repo_root, agent_name, _ = resolve_local_eval_repo(
        agent=agent,
        repo_path=repo_path,
        cwd=cwd,
        user_config_dir=user_config_dir,
        notes=notes,
    )

    best: dict[str, Any] | None = None
    if repo_root is not None:
        try:
            _, _, best = _load_existing_experiment(repo_root, clean_id)
        except CommandError as exc:
            if exc.code != "not_found":
                raise

    eff_agent = agent_name or agent
    homes = _resolve_experiment_homes(
        agent=eff_agent,
        project=project,
        catalog_project=catalog_project,
        user_config_dir=user_config_dir,
        notes=notes,
    )
    home_errors: list[str] = []
    if homes and eff_agent:
        catalog_record = _read_catalog_experiment_one(
            agent=eff_agent,
            experiment_id=clean_id,
            homes=homes,
            client=client,
            notes=home_errors,
        )
        if catalog_record is not None and (
            best is None or _is_newer_experiment(catalog_record, best)
        ):
            best = catalog_record

    remote_notes: list[str] = []
    had_remote_source = False
    if best is None:
        remote_locations, had_remote_source = _discover_remote_experiment_locations(
            repo_root=repo_root,
            agent_name=eff_agent,
            project=project,
            catalog_project=catalog_project,
            user_config_dir=user_config_dir,
            client=client,
            notes=remote_notes,
        )
        if remote_locations:
            eff_client = client or GcpClient()
            best = _show_gcs_experiment(eff_client, remote_locations, clean_id)
        elif had_remote_source and remote_notes:
            raise CommandError("failed", " ".join(remote_notes))

    if best is None:
        if (
            repo_root is None
            and not is_team_host()
            and not homes
            and not had_remote_source
        ):
            if remote_notes:
                raise CommandError("failed", " ".join(remote_notes))
            raise CommandError("not_found", _NO_LOCAL_REPO)
        detail_parts = [*home_errors, *remote_notes]
        detail = f" ({'; '.join(detail_parts)})" if detail_parts else ""
        raise CommandError("not_found", f"Experiment '{clean_id}' was not found.{detail}")

    best["run_ids"] = _dedupe_nonempty_run_ids(best["run_ids"])
    doc: dict[str, Any] = {
        "schema": EVAL_EXPERIMENT_SCHEMA,
        **best,
    }
    if include_acc_url:
        want_local = repo_root is not None and can_build_eval_link()
        hub_url = _resolve_experiment_hub_url(repo_root)
        if want_local or hub_url:
            try:
                runs_by_id = _load_runs_by_id(
                    repo_root=repo_root,
                    agent_name=eff_agent,
                    project=project,
                    catalog_project=catalog_project,
                    cwd=cwd,
                    user_config_dir=user_config_dir,
                    client=client,
                    required_run_ids=best["run_ids"],
                )
            except Exception:
                logger.debug("Could not load runs for ACC experiment link", exc_info=True)
                runs_by_id = {}
            raw_ids = best["run_ids"]
            matched = [
                runs_by_id[rid]
                for rid in raw_ids
                if isinstance(rid, str) and rid in runs_by_id
            ]
            if len(matched) == len(raw_ids):
                if want_local:
                    link = build_compare_link_for_runs(
                        repo_root,
                        matched,
                        baseline_run_id=best.get("baseline_run_id"),
                        dataset_id=best.get("dataset_id"),
                        dataset_version=best.get("dataset_version"),
                    )
                    if link:
                        doc["acc_url"] = link
                if hub_url:
                    team_link = build_team_compare_link_for_runs(
                        repo_root,
                        matched,
                        hub_url=hub_url,
                        agent_name=eff_agent,
                        baseline_run_id=best.get("baseline_run_id"),
                        dataset_id=best.get("dataset_id"),
                        dataset_version=best.get("dataset_version"),
                    )
                    if team_link:
                        doc["team_url"] = team_link
    return doc


def _resolve_repo_or_raise(
    *,
    agent: str | None = None,
    repo_path: Path | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
) -> tuple[Path, str | None, ProjectConfig]:
    notes: list[str] = []
    repo_root, agent_name, cfg = resolve_local_eval_repo(
        agent=agent,
        repo_path=repo_path,
        cwd=cwd,
        user_config_dir=user_config_dir,
        notes=notes,
    )
    if repo_root is None:
        raise CommandError("not_found", _NO_LOCAL_REPO)
    return repo_root, agent_name, cfg


def _load_runs_by_id(
    *,
    repo_root: Path | None,
    agent_name: str | None,
    project: str | None = None,
    catalog_project: str | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
    client: GcpClient | None = None,
    required_run_ids: Sequence[str] = (),
) -> dict[str, Mapping[str, Any]]:
    # Skip scanning the full published-run window when specific run IDs are known:
    # local runs resolve without GCS, and missing IDs fall back to `show_eval_run`.
    list_kwargs: dict[str, Any] = {
        "agent": agent_name,
        "project": project,
        "catalog_project": catalog_project,
        "repo_path": repo_root,
        "cwd": cwd,
        "user_config_dir": user_config_dir,
        "client": client,
    }
    if required_run_ids:
        list_kwargs["published_limit"] = 0
    runs_doc = list_eval_runs(**list_kwargs)
    by_id: dict[str, Mapping[str, Any]] = {
        run["run_id"]: run
        for run in runs_doc.get("runs", [])
        if isinstance(run, Mapping) and isinstance(run.get("run_id"), str)
    }
    missing = [
        rid for rid in required_run_ids if rid not in by_id and hub_records.is_name(rid)
    ]
    if missing and configured_catalog_projects(
        explicit_catalog_project=catalog_project,
        target_project=project,
        user_config_dir=user_config_dir,
    ):
        for rid in missing:
            try:
                shown = show_eval_run(
                    rid,
                    agent=agent_name,
                    project=project,
                    catalog_project=catalog_project,
                    repo_path=repo_root,
                    cwd=cwd,
                    user_config_dir=user_config_dir,
                    client=client,
                )
            except click.ClickException:
                continue
            run = shown.get("run")
            if isinstance(run, Mapping) and isinstance(run.get("run_id"), str):
                by_id[run["run_id"]] = run
    return by_id


def _safe_experiment_target(experiments_dir: Path, experiment_id: str) -> Path:
    experiments_dir_resolved = experiments_dir.resolve()
    target = experiments_dir / f"{experiment_id}.json"
    if target.is_symlink():
        raise CommandError(
            "invalid_path", f"Refusing to access symlink experiment: {target}"
        )
    resolved_target = target.resolve(strict=False)
    if resolved_target.parent != experiments_dir_resolved:
        raise CommandError(
            "invalid_path",
            f"Target path {target} escapes {experiments_dir}.",
        )
    return target


def _load_existing_experiment(
    repo_root: Path, experiment_id: str
) -> tuple[Path, dict[str, Any], dict[str, Any]]:
    clean_id = validate_existing_experiment_id(experiment_id)
    experiments_dir = _check_experiments_parent_dirs(
        repo_root, action="read", require_dir=False
    )
    if not experiments_dir.is_dir():
        raise CommandError("not_found", f"Experiment '{clean_id}' was not found.")

    target = _safe_experiment_target(experiments_dir, clean_id)
    if not os.path.lexists(target):
        raise CommandError("not_found", f"Experiment '{clean_id}' was not found.")
    if not target.is_file():
        raise CommandError(
            "invalid_path", f"Existing path {target} is not a regular file."
        )
    try:
        size = target.stat().st_size
    except OSError as exc:
        raise CommandError(
            "failed", f"Could not inspect experiment '{clean_id}': {exc}"
        ) from exc
    if size > MAX_EXPERIMENT_BYTES:
        raise CommandError(
            "bad_param",
            f"Experiment '{clean_id}' exceeds {MAX_EXPERIMENT_BYTES} bytes.",
        )
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise CommandError(
            "bad_param", f"Experiment '{clean_id}' contains invalid JSON: {exc}"
        ) from exc
    record, err = _normalize_experiment_record(raw)
    if record is None:
        raise CommandError("bad_param", f"Experiment '{clean_id}' is invalid: {err}.")
    if record["experiment_id"] != clean_id:
        raise CommandError(
            "bad_param",
            f"Experiment file '{target.name}' has mismatched experiment_id "
            f"'{record['experiment_id']}'.",
        )
    assert isinstance(raw, Mapping)
    return target, dict(raw), record


def _load_dataset_catalog(repo_root: Path | None):
    if repo_root is None or not repo_root.is_dir():
        return None
    from google.agents.cli.eval._dataset_catalog import DatasetCatalog

    return DatasetCatalog.for_repo(repo_root)


def _resolve_experiment_hub_url(repo_root: Path | None) -> str | None:
    try:
        return resolve_hub_url(repo_root)
    except click.ClickException as exc:
        logger.warning("%s", exc.message)
        return None


def _common_published_agent(
    runs: Sequence[Mapping[str, Any]],
    *,
    fallback_agent: str | None = None,
) -> str | None:
    agents: set[str] = set()
    for run in runs:
        raw_agent = run.get("agent")
        name = raw_agent.get("name") if isinstance(raw_agent, Mapping) else None
        if isinstance(name, str) and name.strip():
            agents.add(name.strip())
    if len(agents) > 1:
        return None
    if len(agents) == 1:
        return next(iter(agents))
    if fallback_agent and fallback_agent.strip():
        return fallback_agent.strip()
    return None


def _resolve_compare_link_inputs(
    repo_root: Path | None,
    runs: Sequence[Mapping[str, Any]],
    *,
    baseline_run_id: str | None = None,
    dataset_id: str | None = None,
    dataset_version: str | None = None,
) -> tuple[list[str], str | None, str] | None:
    if not runs:
        return None
    expected_ds_id: str | None = (
        dataset_id if isinstance(dataset_id, str) and dataset_id else None
    )
    expected_ver: str | None = (
        dataset_version if isinstance(dataset_version, str) and dataset_version else None
    )
    catalog = None
    catalog_loaded = False
    ui_ids: list[str] = []
    ui_by_run_id: dict[str, str] = {}

    for run in runs:
        raw_ds = run.get("dataset")
        ds = raw_ds if isinstance(raw_ds, Mapping) else {}
        run_ds_id = ds.get("id")
        if not isinstance(run_ds_id, str) or not run_ds_id:
            return None
        raw_ver = ds.get("version")
        run_ver = raw_ver if isinstance(raw_ver, str) and raw_ver else None

        if expected_ds_id is None:
            expected_ds_id = run_ds_id
            if expected_ver is None and run_ver is not None:
                expected_ver = run_ver
        elif run_ds_id != expected_ds_id:
            if not catalog_loaded:
                catalog = _load_dataset_catalog(repo_root)
                catalog_loaded = True
            if not (
                expected_ver is not None
                and run_ver is not None
                and run_ver == expected_ver
                and catalog is not None
                and catalog.are_aliases(run_ds_id, expected_ds_id)
            ):
                return None
        elif expected_ver is not None and run_ver is not None and run_ver != expected_ver:
            return None

        ui_id = eval_ui_run_id(run)
        if not ui_id:
            return None
        ui_ids.append(ui_id)
        rid = run.get("run_id")
        if isinstance(rid, str) and rid:
            ui_by_run_id[rid] = ui_id

    assert expected_ds_id is not None
    if not catalog_loaded:
        catalog = _load_dataset_catalog(repo_root)
    canonical_dataset_id = (
        catalog.canonical_id(expected_ds_id) if catalog is not None else expected_ds_id
    )
    base_ui_id = (
        ui_by_run_id.get(baseline_run_id) if isinstance(baseline_run_id, str) else None
    )
    return ui_ids, base_ui_id, canonical_dataset_id


def build_compare_link_for_runs(
    repo_root: Path | None,
    runs: Sequence[Mapping[str, Any]],
    *,
    baseline_run_id: str | None = None,
    dataset_id: str | None = None,
    dataset_version: str | None = None,
) -> str | None:
    """Build the ACC Compare link for already-loaded normalized run records.

    Validates that every run resolves to a UI run identity (`eval_ui_run_id`),
    belongs to one dataset (accepting canonical repo aliases when versions
    match), and has a compatible dataset version. Returns None when `repo_root`
    is missing, link building fails, or any run is incompatible.
    """
    if repo_root is None or not runs:
        return None
    try:
        inputs = _resolve_compare_link_inputs(
            repo_root,
            runs,
            baseline_run_id=baseline_run_id,
            dataset_id=dataset_id,
            dataset_version=dataset_version,
        )
        if inputs is None:
            return None
        ui_ids, base_ui_id, canonical_dataset_id = inputs
        return eval_compare_link(
            repo_root,
            ui_ids,
            baseline=base_ui_id,
            dataset_name=canonical_dataset_id,
        )
    except Exception:
        logger.debug("Could not build ACC compare link", exc_info=True)
        return None


def build_team_compare_link_for_runs(
    repo_root: Path | None,
    runs: Sequence[Mapping[str, Any]],
    *,
    hub_url: str,
    agent_name: str | None = None,
    baseline_run_id: str | None = None,
    dataset_id: str | None = None,
    dataset_version: str | None = None,
) -> str | None:
    """Build the team ACC Compare link when every run is published and `hub_url` is set."""
    if not runs or not hub_url:
        return None
    if not all(is_run_published(run, repo_root=repo_root) for run in runs):
        return None
    agent = _common_published_agent(runs, fallback_agent=agent_name)
    if not agent:
        return None
    try:
        inputs = _resolve_compare_link_inputs(
            repo_root,
            runs,
            baseline_run_id=baseline_run_id,
            dataset_id=dataset_id,
            dataset_version=dataset_version,
        )
        if inputs is None:
            return None
        ui_ids, base_ui_id, canonical_dataset_id = inputs
        return team_eval_compare_link(
            hub_url,
            agent,
            ui_ids,
            baseline=base_ui_id,
            dataset_name=canonical_dataset_id,
        )
    except Exception:
        logger.debug("Could not build team ACC compare link", exc_info=True)
        return None


def _validate_runs_dataset_consistency(
    run_ids: Sequence[str],
    runs_by_id: Mapping[str, Mapping[str, Any]],
    agent_label: str,
    *,
    expected_dataset_id: str | None = None,
    expected_dataset_version: str | None = None,
    repo_root: Path | None = None,
) -> tuple[str, str]:
    catalog = None
    catalog_loaded = False
    for rid in run_ids:
        run = runs_by_id.get(rid)
        if run is None:
            raise CommandError(
                "bad_param",
                f"Run '{rid}' was not found for agent '{agent_label}'.",
            )
        dataset = run.get("dataset")
        ds_id = dataset.get("id") if isinstance(dataset, Mapping) else None
        ds_version = dataset.get("version") if isinstance(dataset, Mapping) else None
        if not isinstance(ds_id, str) or not ds_id.strip():
            raise CommandError("bad_param", f"Run '{rid}' records no dataset id.")
        if not isinstance(ds_version, str) or not ds_version.strip():
            raise CommandError(
                "bad_param",
                f"Run '{rid}' records no dataset version; saved experiments "
                "require a non-null dataset version.",
            )
        if expected_dataset_id is None:
            expected_dataset_id = ds_id
            expected_dataset_version = ds_version
            continue
        if ds_id != expected_dataset_id:
            if not catalog_loaded:
                catalog = _load_dataset_catalog(repo_root)
                catalog_loaded = True
            if not (
                ds_version == expected_dataset_version
                and catalog is not None
                and catalog.are_aliases(ds_id, expected_dataset_id)
            ):
                raise CommandError(
                    "bad_param",
                    f"Run '{rid}' is on dataset '{ds_id}', expected "
                    f"'{expected_dataset_id}'.",
                )
        if ds_version != expected_dataset_version:
            raise CommandError(
                "bad_param",
                f"Run '{rid}' is on dataset version '{ds_version}', expected "
                f"'{expected_dataset_version}'.",
            )

    assert expected_dataset_id is not None and expected_dataset_version is not None
    return expected_dataset_id, expected_dataset_version


def _ensure_safe_experiments_dir(repo_root: Path) -> Path:
    experiments_dir = _check_experiments_parent_dirs(repo_root)
    experiments_dir.mkdir(parents=True, exist_ok=True)
    artifacts_dir = repo_root / _paths.ARTIFACTS_DIR
    if artifacts_dir.is_symlink() or experiments_dir.is_symlink():
        raise CommandError(
            "invalid_path", f"Refusing to write through symlink: {experiments_dir}"
        )
    return experiments_dir


def _check_experiments_parent_dirs(
    repo_root: Path, *, action: str = "write", require_dir: bool = True
) -> Path:
    artifacts_dir = repo_root / _paths.ARTIFACTS_DIR
    if artifacts_dir.is_symlink():
        raise CommandError(
            "invalid_path", f"Refusing to {action} through symlink: {artifacts_dir}"
        )
    if require_dir and artifacts_dir.exists() and not artifacts_dir.is_dir():
        raise CommandError("invalid_path", f"Expected directory at {artifacts_dir}.")

    experiments_dir = artifacts_dir / _paths.EXPERIMENTS_SUBDIR
    if experiments_dir.is_symlink():
        raise CommandError(
            "invalid_path", f"Refusing to {action} through symlink: {experiments_dir}"
        )
    if require_dir and experiments_dir.exists() and not experiments_dir.is_dir():
        raise CommandError("invalid_path", f"Expected directory at {experiments_dir}.")
    return experiments_dir


def validate_experiment_id(experiment_id: str) -> str:
    """Validate a new experiment ID slug (1-64 lowercase ASCII letters, digits, or single hyphens)."""
    cleaned = experiment_id.strip()
    if CONTROL_CHARS.search(experiment_id) or not EXPERIMENT_ID_RE.fullmatch(cleaned):
        raise CommandError(
            "bad_param",
            f"Invalid experiment ID {experiment_id!r}. "
            "Expected 1-64 lowercase ASCII letters, digits, or single hyphens between them.",
        )
    return cleaned


def validate_existing_experiment_id(experiment_id: str) -> str:
    """Validate an existing experiment ID slug (permissive `[a-z0-9-]{1,64}` for legacy files)."""
    cleaned = experiment_id.strip()
    if CONTROL_CHARS.search(experiment_id) or not LEGACY_EXPERIMENT_ID_RE.fullmatch(
        cleaned
    ):
        raise CommandError(
            "bad_param",
            f"Invalid experiment ID {experiment_id!r}. "
            "Expected 1-64 lowercase ASCII letters, digits, or hyphens.",
        )
    return cleaned


def _dedupe_nonempty_run_ids(
    run_ids: Sequence[str], *, label: str = "run ID"
) -> list[str]:
    deduped: list[str] = []
    seen: set[str] = set()
    for raw_id in run_ids:
        rid = raw_id.strip()
        if not rid:
            raise CommandError("bad_param", f"Each {label} must be non-empty.")
        if rid not in seen:
            seen.add(rid)
            deduped.append(rid)
    if not deduped:
        raise CommandError("bad_param", f"At least one {label} is required.")
    return deduped


def _require_dataset_version(record: Mapping[str, Any]) -> str:
    dataset_version = record.get("dataset_version")
    if not isinstance(dataset_version, str) or not dataset_version.strip():
        raise CommandError(
            "bad_param",
            f"Experiment '{record['experiment_id']}' records no dataset version; "
            "saved experiments require a non-null dataset version.",
        )
    return dataset_version


def _now_iso() -> str:
    return (
        datetime.datetime.now(datetime.UTC)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _read_existing_record(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return {}
    return dict(raw) if isinstance(raw, Mapping) else {}


def _atomic_write_json(target: Path, payload: Mapping[str, Any]) -> None:
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.stem}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            json.dump(payload, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except OSError as exc:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise CommandError(
            "failed", f"Could not write saved experiment {target}: {exc}"
        ) from exc


def _normalize_experiment_record(raw: Any) -> tuple[dict[str, Any] | None, str]:
    if not isinstance(raw, Mapping):
        return None, "expected JSON object"

    experiment_id = raw.get("experiment_id")
    if not isinstance(experiment_id, str) or not LEGACY_EXPERIMENT_ID_RE.fullmatch(
        experiment_id
    ):
        return None, "missing or invalid experiment_id"

    dataset_id = raw.get("dataset_id")
    if not isinstance(dataset_id, str) or not dataset_id.strip():
        return None, "missing or invalid dataset_id"

    dataset_version = raw.get("dataset_version")
    if dataset_version is not None and (
        not isinstance(dataset_version, str) or not dataset_version.strip()
    ):
        return None, "invalid dataset_version"

    raw_run_ids = raw.get("run_ids")
    if (
        not isinstance(raw_run_ids, list)
        or not raw_run_ids
        or any(not isinstance(r, str) or not r.strip() for r in raw_run_ids)
    ):
        return None, "missing or invalid run_ids"

    display_name = raw.get("display_name")
    if display_name is not None and not isinstance(display_name, str):
        return None, "invalid display_name"
    if isinstance(display_name, str):
        display_name = display_name.strip() or None

    description = raw.get("description")
    if description is not None and not isinstance(description, str):
        return None, "invalid description"
    if isinstance(description, str):
        description = description.strip() or None

    baseline_run_id = raw.get("baseline_run_id")
    if baseline_run_id is not None and (
        not isinstance(baseline_run_id, str) or not baseline_run_id.strip()
    ):
        return None, "invalid baseline_run_id"

    created_at = raw.get("created_at")
    if created_at is not None and not isinstance(created_at, str):
        return None, "invalid created_at"
    if isinstance(created_at, str):
        created_at = created_at.strip() or None

    updated_at = raw.get("updated_at")
    if updated_at is not None and not isinstance(updated_at, str):
        return None, "invalid updated_at"
    if isinstance(updated_at, str):
        updated_at = updated_at.strip() or None

    return (
        {
            "experiment_id": experiment_id,
            "display_name": display_name,
            "description": description,
            "dataset_id": dataset_id,
            "dataset_version": dataset_version,
            "baseline_run_id": baseline_run_id,
            "run_ids": list(raw_run_ids),
            "created_at": created_at,
            "updated_at": updated_at,
        },
        "",
    )
