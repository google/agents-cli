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

"""Read Eval RFC datasets, stage-1 datasets, and ADK Python `*.evalset.json`."""

from __future__ import annotations

import datetime
import hashlib
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, cast

import click

from google.agents.cli._json_output import CommandError, ErrorCode
from google.agents.cli._local_repos import (
    discover_adk_agents,
    find_sub_manifest_roots,
    scan_local_workspace,
)
from google.agents.cli._project import (
    ProjectConfig,
    find_project_root,
    read_project_config,
)
from google.agents.cli.eval._dataset_catalog import (
    DatasetCatalog,
    InvalidDatasetJsonError,
    ResolvedDataset,
    infer_repo_root_for_dataset_path,
    normalize_adk_list_cases,
    normalize_case_session,
    project_config_for_repo_root,
    resolve_dataset_file,
)
from google.agents.cli.eval._shared_reads import shared
from google.agents.cli.hub.fleet_snapshot import (
    current_fleet_snapshot,
    current_workspace_loader,
)
from google.agents.cli.hub.local_store import is_team_host

EVAL_DATASET_LIST_SCHEMA = "eval-dataset-list/v1"
EVAL_DATASET_SHOW_SCHEMA = "eval-dataset-show/v1"
_NO_LOCAL_REPO = (
    "Could not locate local agent repository for dataset inspection. "
    "Run inside an agent project or pass -C/--directory."
)

_KNOWN_ADK_CASE_KEYS = frozenset(
    {
        "eval_id",
        "evalId",
        "conversation",
        "conversation_scenario",
        "conversationScenario",
        "session",
        "session_input",
        "sessionInput",
        "session_id",
        "sessionId",
        "initial_state",
        "initialState",
        "rubrics",
        "final_session_state",
        "finalSessionState",
    }
)


def _extract_raw_cases(
    raw: Any, *, is_adk: bool, dataset_path: Path | None = None
) -> list[Any]:
    if isinstance(raw, list):
        if is_adk and dataset_path is not None:
            try:
                return list(normalize_adk_list_cases(raw, dataset_path=dataset_path))
            except click.ClickException:
                return raw
        return raw
    if not isinstance(raw, Mapping):
        return []
    if is_adk:
        raw_cases = raw.get("eval_cases")
        if raw_cases is None:
            raw_cases = raw.get("evalCases")
        return raw_cases if isinstance(raw_cases, list) else []
    raw_cases = raw.get("cases")
    if raw_cases is None:
        raw_cases = raw.get("eval_cases")
    return raw_cases if isinstance(raw_cases, list) else []


def _extract_summary_description(raw: Any, *, is_adk: bool) -> str | None:
    if not isinstance(raw, Mapping):
        return None
    if is_adk:
        raw_desc = raw.get("description")
        return raw_desc if isinstance(raw_desc, str) and raw_desc else None
    raw_meta = raw.get("metadata")
    meta_desc = raw_meta.get("description") if isinstance(raw_meta, Mapping) else None
    if isinstance(meta_desc, str):
        return meta_desc if meta_desc else None
    raw_desc = raw.get("description")
    return raw_desc if isinstance(raw_desc, str) and raw_desc else None


def _summarize_resolved_dataset(resolved: ResolvedDataset) -> dict[str, Any]:
    """Build one `eval-dataset-list/v1` summary directly from `ResolvedDataset`."""
    is_adk = resolved.format == "adk-evalset"
    raw_cases = _extract_raw_cases(
        resolved.raw, is_adk=is_adk, dataset_path=resolved.path
    )
    tags_set: set[str] = set()
    case_count = 0
    for item in raw_cases:
        if not isinstance(item, Mapping):
            continue
        case_count += 1
        if is_adk:
            continue
        raw_meta = item.get("metadata")
        if isinstance(raw_meta, Mapping) and "tags" in raw_meta:
            c_tags = raw_meta.get("tags")
        elif isinstance(item.get("tags"), list):
            c_tags = item.get("tags")
        else:
            c_tags = None
        if isinstance(c_tags, list):
            tags_set.update(t for t in c_tags if isinstance(t, str) and t)

    summary: dict[str, Any] = {
        "id": resolved.dataset_id,
        "name": resolved.display_name,
        "format": resolved.format,
        "path": resolved.rel_path,
        "version": resolved.dataset_version,
        "case_count": case_count,
        "description": _extract_summary_description(resolved.raw, is_adk=is_adk),
        "tags": sorted(tags_set),
        "updated_at": _file_mtime_iso(resolved.path),
    }
    if resolved.aliases:
        summary["aliases"] = list(resolved.aliases)
    return summary


def list_eval_datasets(
    *,
    agent: str | None = None,
    repo_path: Path | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
    extra_dataset_dirs: Sequence[Path] = (),
) -> dict[str, Any]:
    """List datasets (RFC, stage-1 `EvaluationDataset`, and ADK `*.evalset.json`)."""
    notes: list[str] = []
    repo_root, agent_name, cfg = resolve_local_eval_repo(
        agent=agent,
        repo_path=repo_path,
        cwd=cwd,
        user_config_dir=user_config_dir,
        notes=notes,
    )
    if repo_root is None:
        return {
            "schema": EVAL_DATASET_LIST_SCHEMA,
            "agent": agent,
            "datasets": [],
            "notes": [*notes, _NO_LOCAL_REPO],
        }

    catalog = DatasetCatalog.for_repo(
        repo_root, cfg=cfg, extra_dataset_dirs=extra_dataset_dirs
    )
    notes.extend(catalog.skip_notes)
    summaries: list[dict[str, Any]] = []
    for entry in catalog.entries:
        resolved = resolve_dataset_file(entry.path, catalog=catalog)
        if resolved.invalid_id_note:
            notes.append(resolved.invalid_id_note)
        summaries.append(_summarize_resolved_dataset(resolved))

    notes.extend(catalog.notes)
    summaries.sort(key=lambda d: (d["format"], d["id"], d["path"]))
    return {
        "schema": EVAL_DATASET_LIST_SCHEMA,
        "agent": agent_name,
        "datasets": summaries,
        "notes": notes,
    }


def _build_dataset_detail(
    resolved: ResolvedDataset,
    *,
    notes: list[str],
    include_case_note: bool,
) -> dict[str, Any]:
    if resolved.invalid_id_note:
        notes.append(resolved.invalid_id_note)
    if resolved.format == "adk-evalset":
        detail = _normalize_adk_evalset(
            resolved,
            notes=notes,
            include_case_note=include_case_note,
        )
    else:
        detail = _normalize_cli_or_rfc_dataset(
            resolved,
            notes=notes,
            include_case_note=include_case_note,
        )
    if resolved.aliases:
        detail["aliases"] = list(resolved.aliases)
    return detail


def _resolve_for_show(
    path: Path, *, catalog: DatasetCatalog | None = None
) -> ResolvedDataset:
    try:
        return resolve_dataset_file(path, catalog=catalog)
    except InvalidDatasetJsonError as exc:
        raise click.ClickException(
            f"Invalid dataset JSON in {exc.resolved}: {exc.cause}"
        ) from exc


def show_eval_dataset(
    dataset_id_or_path: str,
    *,
    agent: str | None = None,
    repo_path: Path | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
    extra_dataset_dirs: Sequence[Path] = (),
) -> dict[str, Any]:
    """Read and normalize one dataset into `eval-dataset-show/v1`."""
    notes: list[str] = []
    candidate_path = Path(dataset_id_or_path).expanduser()
    if candidate_path.is_file() and (
        candidate_path.is_absolute() or (repo_path is None and agent is None)
    ):
        resolved_file = candidate_path.resolve()
        _, cfg = infer_repo_root_for_dataset_path(resolved_file)
        eff_agent = agent or cfg.project_name or None
        resolved = _resolve_for_show(resolved_file)
        detail = _build_dataset_detail(resolved, notes=notes, include_case_note=True)
        return {
            "schema": EVAL_DATASET_SHOW_SCHEMA,
            "agent": eff_agent,
            "dataset": detail,
            "notes": notes,
        }

    repo_root, agent_name, cfg = _resolve_dataset_repo(
        agent=agent,
        repo_path=repo_path,
        cwd=cwd,
        user_config_dir=user_config_dir,
        notes=notes,
    )
    catalog = DatasetCatalog.for_repo(
        repo_root, cfg=cfg, extra_dataset_dirs=extra_dataset_dirs
    )
    rel_candidate = (repo_root / dataset_id_or_path).resolve()
    if rel_candidate.is_file() and _is_within(rel_candidate, repo_root):
        resolved = _resolve_for_show(rel_candidate, catalog=catalog)
        detail = _build_dataset_detail(resolved, notes=notes, include_case_note=True)
        return {
            "schema": EVAL_DATASET_SHOW_SCHEMA,
            "agent": agent_name,
            "dataset": detail,
            "notes": notes,
        }

    entry = catalog.find(dataset_id_or_path)
    if entry is not None:
        resolved = _resolve_for_show(entry.path, catalog=catalog)
        detail = _build_dataset_detail(resolved, notes=notes, include_case_note=True)
        return {
            "schema": EVAL_DATASET_SHOW_SCHEMA,
            "agent": agent_name,
            "dataset": detail,
            "notes": notes,
        }

    if not candidate_path.is_absolute() and candidate_path.is_file():
        resolved = _resolve_for_show(candidate_path.resolve(), catalog=catalog)
        detail = _build_dataset_detail(resolved, notes=notes, include_case_note=True)
        return {
            "schema": EVAL_DATASET_SHOW_SCHEMA,
            "agent": agent_name,
            "dataset": detail,
            "notes": notes,
        }

    raise CommandError(
        ErrorCode.NOT_FOUND,
        f"Dataset '{dataset_id_or_path}' not found in {repo_root}. "
        "Run `agents-cli eval dataset list` to see available datasets.",
    )


def resolve_eval_workspace_root(
    project_root: Path | None,
    start: Path,
) -> Path:
    """Canonical workspace root for eval reads and writes.

    When `start` is the parent directory of a single unmanifested ADK agent
    folder (`<workspace>/<agent>/agent.py`), narrow to its `display_root` so
    eval CLI commands, `recent_repo_for_dir`, and Hub discovery use the same
    `artifacts/` location.
    """
    if project_root is not None:
        return project_root.resolve()
    resolved = start.resolve()
    if resolved != Path.home().resolve() and not find_sub_manifest_roots(resolved):
        discovered = discover_adk_agents(resolved, allow_parent=False)
        if len(discovered) == 1:
            return discovered[0].display_root.resolve()
    return resolved


def resolve_local_eval_repo(
    *,
    agent: str | None,
    repo_path: Path | None,
    cwd: Path | None,
    user_config_dir: Path | None,
    notes: list[str],
) -> tuple[Path | None, str | None, ProjectConfig]:
    """Locate a local repository when available, returning `(None, agent, cfg)` if absent."""
    if repo_path is not None:
        resolved = repo_path.expanduser().resolve()
        if not resolved.is_dir():
            raise CommandError(
                ErrorCode.NOT_FOUND,
                f"Repository path '{repo_path}' does not exist.",
            )
        root = resolve_eval_workspace_root(find_project_root(resolved), resolved)
        cfg = project_config_for_repo_root(root)
        return root, (agent or cfg.project_name or root.name), cfg

    start = cwd or Path.cwd()
    if repo_path is None and is_team_host():
        return None, agent, ProjectConfig()

    start_key = str(start.resolve())
    current = shared(("project_root", start_key), lambda: find_project_root(start))
    current_cfg: ProjectConfig | None = None
    current_name: str | None = None
    if current is not None:
        current_cfg = shared(
            ("project_config", str(current)),
            lambda c=current: read_project_config(str(c)),
        )
        current_name = current_cfg.project_name or current.name
        if agent is None or current_name == agent:
            return current, current_name, current_cfg

    if agent:
        ws_key = (
            "local_workspace",
            start_key,
            str(user_config_dir) if user_config_dir is not None else None,
        )
        active = current_fleet_snapshot()
        if active is not None:
            cached = active.find_cached_local_repo(agent, cwd=start)
            if cached is not None:
                matched, config_notes = cached
                notes.extend(config_notes)
                return matched.repo_folder, matched.agent, matched.config
            workspace = shared(
                ws_key,
                lambda: active.local_workspace(
                    start,
                    user_config_dir,
                    loader=lambda: scan_local_workspace(start, user_config_dir),
                ),
            )
        else:
            ws_loader = current_workspace_loader()
            workspace = shared(
                ws_key,
                (
                    (lambda: ws_loader(start, user_config_dir))
                    if ws_loader is not None
                    else (lambda: scan_local_workspace(start, user_config_dir))
                ),
            )
        notes.extend(workspace.config_notes)
        matched = workspace.find(agent, start_key)
        if matched is not None:
            return matched.repo_folder, matched.agent, matched.config
    elif start.resolve() != Path.home().resolve():
        discovered = discover_adk_agents(start)
        if len(discovered) == 1:
            item = discovered[0]
            cfg = ProjectConfig(
                project_name=item.agent,
                agent_directory=item.agent_directory,
                raw_language=item.language,
                framework=item.framework,
            )
            return item.display_root.resolve(), item.agent, cfg
    return None, agent, ProjectConfig()


def _resolve_dataset_repo(
    *,
    agent: str | None,
    repo_path: Path | None,
    cwd: Path | None,
    user_config_dir: Path | None,
    notes: list[str],
) -> tuple[Path, str | None, ProjectConfig]:
    root, agent_name, cfg = resolve_local_eval_repo(
        agent=agent,
        repo_path=repo_path,
        cwd=cwd,
        user_config_dir=user_config_dir,
        notes=notes,
    )
    if root is None:
        raise CommandError(ErrorCode.NOT_FOUND, _NO_LOCAL_REPO)
    return root, agent_name, cfg


def _normalize_adk_evalset(
    resolved: ResolvedDataset,
    *,
    notes: list[str],
    include_case_note: bool,
) -> dict[str, Any]:
    raw = resolved.raw
    set_id, set_name = resolved.dataset_id, resolved.display_name
    metadata: dict[str, Any]
    if isinstance(raw, list):
        try:
            raw_cases: Sequence[Any] = normalize_adk_list_cases(
                raw, dataset_path=resolved.path
            )
        except click.ClickException:
            raw_cases = raw
        metadata = {"format_version": 1, "name": set_name}
    elif isinstance(raw, Mapping):
        metadata = {"format_version": 1, "name": set_name}
        raw_desc = raw.get("description")
        if isinstance(raw_desc, str) and raw_desc:
            metadata["description"] = raw_desc
        created_ts = raw.get("creation_timestamp") or raw.get("creationTimestamp")
        if isinstance(created_ts, (int, float)) and created_ts > 0:
            metadata["adk_creation_timestamp"] = float(created_ts)
        raw_cases_val = raw.get("eval_cases")
        if raw_cases_val is None:
            raw_cases_val = raw.get("evalCases")
        if not isinstance(raw_cases_val, list):
            raise click.ClickException(
                f"Expected 'eval_cases' list in ADK eval set {resolved.path}."
            )
        raw_cases = raw_cases_val
    else:
        raise click.ClickException(f"Expected object or list in {resolved.path}.")

    mapping_items = [item for item in raw_cases if isinstance(item, Mapping)]
    use_canonical_cases = len(resolved.case_versions) == len(mapping_items)
    cases: list[dict[str, Any]] = []
    synthesized_ids = 0
    for idx, item in enumerate(mapping_items):
        canonical_cv = resolved.case_versions[idx] if use_canonical_cases else None
        norm_case, generated = _normalize_adk_case(item, case_version=canonical_cv)
        if generated:
            synthesized_ids += 1
        cases.append(norm_case)

    if synthesized_ids and include_case_note:
        notes.append(
            f"Generated deterministic case-<hash> IDs for {synthesized_ids} case(s) "
            f"in {resolved.rel_path} without eval_id."
        )

    version = (
        resolved.dataset_version
        if resolved.dataset_version is not None
        else compute_dataset_version(
            {c["eval_case_id"]: c["case_version"] for c in cases}
        )
    )
    return {
        "id": set_id,
        "name": set_name,
        "format": "adk-evalset",
        "path": resolved.rel_path,
        "version": version,
        "case_count": len(cases),
        "metadata": metadata,
        "cases": cases,
    }


def _normalize_adk_case(
    item: Mapping[str, Any],
    *,
    case_version: str | None = None,
) -> tuple[dict[str, Any], bool]:
    raw_conv = item.get("conversation")
    invocations = (
        [inv for inv in raw_conv if isinstance(inv, Mapping)]
        if isinstance(raw_conv, list)
        else []
    )

    turns_ref: list[dict[str, Any]] = []
    adk_invocations_meta: list[dict[str, Any]] = []
    for inv in invocations:
        user_content = inv.get("user_content") or inv.get("userContent")
        final_resp = inv.get("final_response") or inv.get("finalResponse")
        inter = inv.get("intermediate_data") or inv.get("intermediateData")
        user_text = _extract_content_text(user_content) or ""
        resp_text = _extract_content_text(final_resp)
        tool_calls = _extract_adk_tool_calls(inter)

        turn_entry: dict[str, Any] = {"user": user_text}
        if resp_text is not None:
            turn_entry["response"] = resp_text
        if inter is not None:
            # Preserve empty list vs absent per Eval RFC A.3.1 (`[]` means none expected).
            turn_entry["tool_calls"] = tool_calls
        raw_turn_rubrics = inv.get("rubrics")
        if isinstance(raw_turn_rubrics, list):
            turn_entry["rubrics"] = [
                dict(r) for r in raw_turn_rubrics if isinstance(r, Mapping)
            ]
        turns_ref.append(turn_entry)

        inv_extra: dict[str, Any] = {}
        for k in (
            "invocation_id",
            "invocationId",
            "creation_timestamp",
            "creationTimestamp",
            "duration",
            "model_duration",
            "tool_duration",
            "app_details",
            "appDetails",
        ):
            if k in inv and inv[k] not in (None, "", 0, 0.0):
                inv_extra[k] = inv[k]
        if isinstance(inter, Mapping):
            for ik in (
                "tool_responses",
                "toolResponses",
                "intermediate_responses",
                "intermediateResponses",
            ):
                if inter.get(ik):
                    inv_extra[ik] = inter[ik]
        if inv_extra:
            adk_invocations_meta.append(inv_extra)

    prompt: str | None = None
    agent_data: dict[str, Any] | None = None
    reference: dict[str, Any] = {}

    if len(turns_ref) == 1:
        prompt = turns_ref[0]["user"]
        if "response" in turns_ref[0]:
            reference["response"] = turns_ref[0]["response"]
        if "tool_calls" in turns_ref[0]:
            reference["tool_calls"] = turns_ref[0]["tool_calls"]
        reference["turns"] = turns_ref
    elif len(turns_ref) > 1:
        prompt = turns_ref[0]["user"]
        last_turn = turns_ref[-1]
        if "response" in last_turn:
            reference["response"] = last_turn["response"]
        if "tool_calls" in last_turn:
            reference["tool_calls"] = last_turn["tool_calls"]
        reference["turns"] = turns_ref
        agent_data = {
            "turns": [
                {
                    "turn_index": idx,
                    "user": t["user"],
                    **(
                        {"expected_response": t["response"]}
                        if t.get("response") is not None
                        else {}
                    ),
                }
                for idx, t in enumerate(turns_ref)
            ]
        }

    final_state = item.get("final_session_state")
    if final_state is None:
        final_state = item.get("finalSessionState")
    if isinstance(final_state, Mapping) and final_state:
        reference["final_state"] = dict(final_state)

    raw_case_id = item.get("eval_id") or item.get("evalId")
    case_label = (
        raw_case_id.strip()
        if isinstance(raw_case_id, str) and raw_case_id.strip()
        else "<unnamed>"
    )
    session_obj = normalize_case_session(item, case_id=case_label)

    scenario_obj: dict[str, Any] | None = None
    raw_scen = item.get("conversation_scenario") or item.get("conversationScenario")
    if isinstance(raw_scen, Mapping):
        scenario_obj = dict(raw_scen)
        if prompt is None:
            sp = scenario_obj.get("starting_prompt") or scenario_obj.get("startingPrompt")
            if isinstance(sp, str):
                prompt = sp

    rubric_groups: dict[str, Any] = {}
    raw_rubrics = item.get("rubrics")
    if isinstance(raw_rubrics, list) and raw_rubrics:
        rubric_groups["default"] = [
            dict(r) for r in raw_rubrics if isinstance(r, Mapping)
        ]

    adk_extra: dict[str, Any] = {
        k: v for k, v in item.items() if k not in _KNOWN_ADK_CASE_KEYS
    }
    if adk_invocations_meta:
        adk_extra["invocations"] = adk_invocations_meta

    raw_case_id = item.get("eval_id") or item.get("evalId")
    generated_id = False
    if isinstance(raw_case_id, str) and raw_case_id.strip():
        case_id = raw_case_id.strip()
    else:
        generated_id = True
        case_id = deterministic_case_id(
            {
                "prompt": prompt,
                "agent_data": agent_data,
                "reference": reference,
                "session": session_obj,
                "user_scenario": scenario_obj,
            }
        )

    case_body: dict[str, Any] = {
        "eval_case_id": case_id,
        "prompt": prompt,
        "agent_data": agent_data,
        "reference": reference,
        "rubric_groups": rubric_groups,
        "session": session_obj,
        "user_scenario": scenario_obj,
    }
    eff_case_version = (
        case_version if case_version is not None else compute_case_version(case_body)
    )

    case_meta: dict[str, Any] = {
        "tags": [],
        "source": "adk-evalset",
    }
    if adk_extra:
        case_meta["adk"] = adk_extra

    return {
        **case_body,
        "case_version": eff_case_version,
        "metadata": case_meta,
    }, generated_id


def _normalize_cli_or_rfc_dataset(
    resolved: ResolvedDataset,
    *,
    notes: list[str],
    include_case_note: bool,
) -> dict[str, Any]:
    raw = resolved.raw
    ds_id, ds_name = resolved.dataset_id, resolved.display_name
    metadata: dict[str, Any] = {"format_version": 1}

    if isinstance(raw, list):
        raw_cases = raw
        metadata["name"] = ds_name
    elif isinstance(raw, Mapping):
        raw_meta = raw.get("metadata")
        if isinstance(raw_meta, Mapping):
            metadata.update(raw_meta)
        raw_desc = raw.get("description")
        if (
            isinstance(raw_desc, str)
            and raw_desc
            and not isinstance(metadata.get("description"), str)
        ):
            metadata["description"] = raw_desc
        metadata["name"] = ds_name

        raw_cases_val = raw.get("cases")
        if raw_cases_val is None:
            raw_cases_val = raw.get("eval_cases")
        if not isinstance(raw_cases_val, list):
            raise click.ClickException(
                f"Expected 'eval_cases' or 'cases' list in {resolved.path}."
            )
        raw_cases = raw_cases_val
    else:
        raise click.ClickException(f"Expected JSON object or list in {resolved.path}.")

    mapping_items = [item for item in raw_cases if isinstance(item, Mapping)]
    use_canonical_cases = len(resolved.case_versions) == len(mapping_items)
    cases: list[dict[str, Any]] = []
    synthesized_ids = 0
    for idx, item in enumerate(mapping_items):
        canonical_cv = resolved.case_versions[idx] if use_canonical_cases else None
        norm_case, generated = _normalize_rfc_or_stage1_case(
            item, case_version=canonical_cv
        )
        if generated:
            synthesized_ids += 1
        cases.append(norm_case)

    if synthesized_ids and include_case_note:
        notes.append(
            f"Generated deterministic case-<hash> IDs for {synthesized_ids} case(s) "
            f"in {resolved.rel_path} without eval_case_id; run `eval dataset ids --write` "
            "once available to persist stable IDs."
        )

    version = (
        resolved.dataset_version
        if resolved.dataset_version is not None
        else compute_dataset_version(
            {c["eval_case_id"]: c["case_version"] for c in cases}
        )
    )
    return {
        "id": ds_id,
        "name": ds_name,
        "format": resolved.format,
        "path": resolved.rel_path,
        "version": version,
        "case_count": len(cases),
        "metadata": metadata,
        "cases": cases,
    }


def _normalize_rfc_or_stage1_case(
    item: Mapping[str, Any],
    *,
    case_version: str | None = None,
) -> tuple[dict[str, Any], bool]:
    prompt_raw = item.get("prompt")
    prompt = _extract_content_text(prompt_raw)

    raw_agent_data = item.get("agent_data")
    agent_data = dict(raw_agent_data) if isinstance(raw_agent_data, Mapping) else None

    reference = _normalize_reference_field(item.get("reference"), agent_data=agent_data)
    raw_rubrics = item.get("rubric_groups")
    rubric_groups = dict(raw_rubrics) if isinstance(raw_rubrics, Mapping) else {}
    raw_id = item.get("eval_case_id") or item.get("id")
    case_label = (
        raw_id.strip() if isinstance(raw_id, str) and raw_id.strip() else "<unnamed>"
    )
    session = normalize_case_session(item, case_id=case_label)
    raw_scenario = item.get("user_scenario")
    user_scenario = dict(raw_scenario) if isinstance(raw_scenario, Mapping) else None
    if prompt is None and isinstance(user_scenario, Mapping):
        sp = user_scenario.get("starting_prompt") or user_scenario.get("startingPrompt")
        if isinstance(sp, str):
            prompt = sp

    raw_id = item.get("eval_case_id") or item.get("id")
    generated = False
    if isinstance(raw_id, str) and raw_id.strip():
        case_id = raw_id.strip()
    else:
        generated = True
        case_id = deterministic_case_id(
            {
                "prompt": prompt,
                "agent_data": agent_data,
                "reference": reference,
                "session": session,
                "user_scenario": user_scenario,
            }
        )

    case_body: dict[str, Any] = {
        "eval_case_id": case_id,
        "prompt": prompt,
        "agent_data": agent_data,
        "reference": reference,
        "rubric_groups": rubric_groups,
        "session": session,
        "user_scenario": user_scenario,
    }
    eff_case_version = (
        case_version if case_version is not None else compute_case_version(case_body)
    )

    raw_meta = item.get("metadata")
    case_meta: dict[str, Any] = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
    top_tags = item.get("tags")
    if isinstance(top_tags, list) and "tags" not in case_meta:
        case_meta["tags"] = [str(t) for t in top_tags if isinstance(t, str)]
    elif not isinstance(case_meta.get("tags"), list):
        case_meta["tags"] = []
    if "source" not in case_meta:
        case_meta["source"] = "manual"

    return {
        **case_body,
        "case_version": eff_case_version,
        "metadata": case_meta,
    }, generated


def _normalize_reference_field(
    raw_ref: Any, *, agent_data: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    if raw_ref is None:
        return {}
    if isinstance(raw_ref, str):
        return {"response": raw_ref}
    if isinstance(raw_ref, Mapping):
        if "parts" in raw_ref:
            txt = _extract_content_text(raw_ref)
            return {"response": txt} if txt is not None else {}
        out: dict[str, Any] = {}
        if "response" in raw_ref:
            out["response"] = _extract_content_text(raw_ref.get("response"))
        raw_tc = raw_ref.get("tool_calls")
        if isinstance(raw_tc, list):
            out["tool_calls"] = _normalize_tool_call_list(raw_tc)
        raw_turns = raw_ref.get("turns")
        if isinstance(raw_turns, list):
            agent_users = _agent_data_turn_users(agent_data)
            norm_turns: list[dict[str, Any]] = []
            for idx, raw_t in enumerate(raw_turns):
                if not isinstance(raw_t, Mapping):
                    continue
                t = cast(Mapping[str, Any], raw_t)
                t_user = _extract_content_text(t.get("user")) or (
                    agent_users[idx] if idx < len(agent_users) else ""
                )
                t_out: dict[str, Any] = {"user": t_user}
                if "response" in t:
                    t_out["response"] = _extract_content_text(t.get("response"))
                t_tc = t.get("tool_calls")
                if isinstance(t_tc, list):
                    t_out["tool_calls"] = _normalize_tool_call_list(t_tc)
                t_rub = t.get("rubrics")
                if isinstance(t_rub, list):
                    t_out["rubrics"] = [dict(r) for r in t_rub if isinstance(r, Mapping)]
                norm_turns.append(t_out)
            out["turns"] = norm_turns
        raw_fs = raw_ref.get("final_state")
        if isinstance(raw_fs, Mapping):
            out["final_state"] = dict(raw_fs)
        return out
    return {}


def _agent_data_turn_users(agent_data: Mapping[str, Any] | None) -> list[str]:
    # Same pick as `TestCase.user_messages()`, so turn i lines up with what `eval run` sends.
    if not isinstance(agent_data, Mapping):
        return []
    raw_turns: Any = agent_data.get("turns")
    if not isinstance(raw_turns, list):
        return []
    indexed: list[tuple[int, int, Mapping[str, Any]]] = []
    for idx, raw_turn in enumerate(raw_turns):
        if not isinstance(raw_turn, Mapping):
            continue
        turn = cast(Mapping[str, Any], raw_turn)
        raw_index = turn.get("turn_index")
        sort_idx = raw_index if isinstance(raw_index, int) else idx
        indexed.append((sort_idx, idx, turn))
    indexed.sort(key=lambda pair: (pair[0], pair[1]))
    users: list[str] = []
    for _, _, turn in indexed:
        raw_events: Any = turn.get("events")
        events: list[Mapping[str, Any]] = (
            [cast(Mapping[str, Any], e) for e in raw_events if isinstance(e, Mapping)]
            if isinstance(raw_events, list)
            else []
        )
        user_events = [e for e in events if e.get("author") in (None, "user")]
        first = (user_events or events or [None])[0]
        users.append(
            (_extract_content_text(first.get("content")) if first else None) or ""
        )
    return users


def _extract_content_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        parts = value.get("parts")
        if isinstance(parts, list):
            chunks: list[str] = []
            for part in parts:
                if not isinstance(part, Mapping):
                    continue
                if part.get("thought") is True:
                    continue
                txt = part.get("text")
                if isinstance(txt, str):
                    chunks.append(txt)
            joined = "".join(chunks).strip()
            return joined if joined else None
        txt_direct = value.get("text")
        if isinstance(txt_direct, str):
            return txt_direct
    return None


def _extract_adk_tool_calls(inter: Any) -> list[dict[str, Any]]:
    if not isinstance(inter, Mapping):
        return []
    raw_uses = inter.get("tool_uses")
    if raw_uses is None:
        raw_uses = inter.get("toolUses")
    if isinstance(raw_uses, list) and raw_uses:
        return _normalize_tool_call_list(raw_uses)

    raw_events = inter.get("invocation_events")
    if raw_events is None:
        raw_events = inter.get("invocationEvents")
    if not isinstance(raw_events, list):
        return []
    calls: list[dict[str, Any]] = []
    for ev in raw_events:
        if not isinstance(ev, Mapping):
            continue
        content = ev.get("content")
        parts = content.get("parts") if isinstance(content, Mapping) else None
        if not isinstance(parts, list):
            continue
        for part in parts:
            if not isinstance(part, Mapping):
                continue
            fc = part.get("function_call") or part.get("functionCall")
            if isinstance(fc, Mapping):
                norm = _normalize_single_tool_call(fc)
                if norm is not None:
                    calls.append(norm)
    return calls


def _normalize_tool_call_list(items: Sequence[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in items:
        if isinstance(item, Mapping):
            norm = _normalize_single_tool_call(item)
            if norm is not None:
                out.append(norm)
    return out


def _normalize_single_tool_call(fc: Mapping[str, Any]) -> dict[str, Any] | None:
    name = fc.get("name")
    if not isinstance(name, str) or not name:
        return None
    raw_args = fc.get("args")
    args = dict(raw_args) if isinstance(raw_args, Mapping) else {}
    return {"name": name, "args": args}


def deterministic_case_id(payload: Any) -> str:
    """Compute deterministic `case-<12-hex-sha256>` when `eval_case_id` is absent."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]
    return f"case-{digest}"


def compute_case_version(case_without_metadata: Mapping[str, Any]) -> str:
    """Compute canonical `sha256:<64-hex>` version of case content excluding `metadata`."""
    from google.agent_eval import ids

    try:
        return ids.case_version(case_without_metadata)
    except ValueError:
        cleaned = json.loads(
            json.dumps(case_without_metadata, sort_keys=True, default=str)
        )
        return ids.case_version(cleaned)


def compute_dataset_version(case_versions: Any) -> str:
    """Compute canonical `sha256:<64-hex>` dataset version via `google.agent_eval.ids`."""
    from google.agent_eval import ids

    if isinstance(case_versions, Mapping):
        return ids.dataset_version({str(k): str(v) for k, v in case_versions.items()})
    ordered = sorted(str(v) for v in case_versions)
    return ids.sha256_digest(ids.canonical_json(ordered))


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _file_mtime_iso(path: Path) -> str | None:
    try:
        ts = path.stat().st_mtime
    except OSError:
        return None
    return datetime.datetime.fromtimestamp(ts, tz=datetime.UTC).isoformat()
