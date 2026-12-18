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

"""Generate synthetic conversation-scenario eval cases via HTTP `/app-info` and Vertex."""

from __future__ import annotations

import contextlib
import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import click
import yaml

from google.agents.cli._adk_client import fetch_app_info
from google.agents.cli._agent_platform import AgentPlatformClient
from google.agents.cli._agent_platform_types import types
from google.agents.cli._json_output import CommandError, ErrorCode
from google.agents.cli._project import (
    ProjectConfig,
    find_project_root,
    require_agent_directory,
)
from google.agents.cli._remote import build_remote_headers, resolve_agent_endpoints
from google.agents.cli.eval import _bundle_writer
from google.agents.cli.eval._dataset_catalog import infer_repo_root_for_dataset_path
from google.agents.cli.eval._dataset_writer import (
    EVAL_DATASET_GENERATE_CASES_SCHEMA,
    DatasetWriteFormat,
    ExtractedScenario,
    ExtractedSessionInput,
    add_scenarios_to_dataset,
    load_session_input_from_file,
)
from google.agents.cli.eval._datasets import resolve_local_eval_repo
from google.agents.cli.eval.eval_utils import load_eval_dotenv, require_adk_project
from google.agents.cli.run._local_server import ensure_server, stop_server

_DEFAULT_SCENARIO_COUNT = 3
_DEFAULT_SCENARIO_USER_ID = "test_user_id"

_CONFIG_KEY_MAP: dict[str, str] = {
    "count": "count",
    "generation_instruction": "generation_instruction",
    "generationInstruction": "generation_instruction",
    "environment_context": "environment_context",
    "environmentContext": "environment_context",
    "model_name": "model_name",
    "modelName": "model_name",
}


def load_generation_config(config_file: Path) -> dict[str, Any]:
    """Load an ADK `ConversationGenerationConfig` JSON or YAML file."""
    resolved = config_file.expanduser().resolve()
    if not resolved.is_file():
        raise CommandError(
            ErrorCode.NOT_FOUND,
            f"Scenario generation config file not found: {config_file}",
        )
    try:
        text = resolved.read_text(encoding="utf-8")
        if resolved.suffix.lower() in (".yaml", ".yml"):
            raw = yaml.safe_load(text)
        else:
            try:
                raw = json.loads(text)
            except ValueError:
                raw = yaml.safe_load(text)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise click.UsageError(
            f"Config file {config_file} is not valid JSON/YAML: {exc}"
        ) from exc

    if not isinstance(raw, Mapping):
        raise click.UsageError(f"Config file {config_file} must be a JSON/YAML object.")

    unknown = sorted(str(k) for k in raw if str(k) not in _CONFIG_KEY_MAP)
    if unknown:
        raise click.UsageError(
            f"Unknown key(s) in {config_file}: {', '.join(unknown)}. "
            "Supported keys: count, generation_instruction, environment_context, model_name."
        )

    parsed: dict[str, Any] = {}
    for raw_key, value in raw.items():
        if value is None:
            continue
        canonical = _CONFIG_KEY_MAP[str(raw_key)]
        if canonical == "count":
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise click.UsageError(
                    f"'count' in {config_file} must be a positive integer."
                )
            parsed["count"] = value
        else:
            if not isinstance(value, str):
                raise click.UsageError(f"'{raw_key}' in {config_file} must be a string.")
            stripped = value.strip()
            if stripped:
                parsed[canonical] = stripped
    return parsed


def build_agent_info_from_app_info(
    *,
    app_name: str,
    root_agent_name: str | None,
    raw_agents: Mapping[str, Any],
) -> Any:
    """Convert an ADK `/apps/{app}/app-info` payload into `types.evals.AgentInfo`."""
    if not raw_agents:
        raise click.ClickException(
            f"Agent server returned no agent definitions from /apps/{app_name}/app-info. "
            "Verify the server exposes ADK's app-info endpoint and the app name is correct."
        )

    agents_map: dict[str, Any] = {}
    for agent_id, raw_info in raw_agents.items():
        if not isinstance(raw_info, Mapping):
            continue
        agents_map[str(agent_id)] = types.evals.AgentConfig(
            agent_id=str(agent_id),
            agent_type="LlmAgent",
            description=raw_info.get("description"),
            instruction=raw_info.get("instruction"),
            tools=raw_info.get("tools"),
            sub_agents=raw_info.get("sub_agents", raw_info.get("subAgents")),
        )

    if not agents_map:
        raise click.ClickException(
            f"No valid agent entries found in /apps/{app_name}/app-info."
        )

    resolved_root = (
        root_agent_name
        if root_agent_name and root_agent_name in agents_map
        else next(iter(agents_map))
    )
    return types.evals.AgentInfo(
        name=app_name,
        root_agent_id=resolved_root,
        agents=agents_map,
    )


def _fetch_agent_info_over_http(
    *,
    workspace_root: Path,
    cfg: ProjectConfig,
    url: str | None,
    custom_headers: tuple[str, ...],
    explicit_app_name: str | None,
) -> tuple[Any, str]:
    """Fetch `AgentInfo` from `--url` or an auto-booted local ADK server."""
    with contextlib.ExitStack() as stack:
        headers: dict[str, str] = {}
        if url:
            target_url = resolve_agent_endpoints(url).http_base
            headers = build_remote_headers(custom_headers, target_url)
            resolved_app = explicit_app_name
            if not resolved_app:
                apps = _bundle_writer.fetch_remote_apps(
                    target_url, custom_headers=custom_headers
                )
                if apps and len(apps) == 1:
                    resolved_app = apps[0]
                elif apps and len(apps) > 1:
                    raise click.UsageError(
                        f"Server at {target_url} hosts multiple apps: "
                        f"{', '.join(apps)}. Pass --app <name> to select one."
                    )
                else:
                    resolved_app = (
                        cfg.agent_directory
                        if cfg.agent_directory not in ("", ".")
                        else _bundle_writer.DEFAULT_APP_NAME
                    )
        else:
            project_root = find_project_root(workspace_root)
            if project_root is None and _bundle_writer.is_bare_adk_agent_dir(
                workspace_root
            ):
                target_url, booted_app = stack.enter_context(
                    _bundle_writer.temporary_adk_api_server(workspace_root)
                )
                resolved_app = explicit_app_name or booted_app
            elif project_root is not None:
                require_agent_directory(cfg, project_root)
                server_info = ensure_server(
                    project_root,
                    cfg.agent_directory,
                    language=cfg.language,
                    use_in_memory_session=True,
                )
                target_url = f"http://127.0.0.1:{server_info.port}"
                if server_info.started:
                    stack.callback(stop_server, project_root, pid=server_info.pid)
                resolved_app = explicit_app_name or cfg.agent_directory
            else:
                raise click.ClickException(
                    "Could not find a local agent project (no agents-cli-manifest.yaml, "
                    "pyproject.toml, or standalone ADK agent.py). Pass -C <agent_dir> or --url."
                )

        try:
            root_agent_name, raw_agents = fetch_app_info(
                base_url=target_url,
                app_name=resolved_app,
                headers=headers,
            )
        except Exception as exc:
            raise click.ClickException(
                f"Failed to fetch agent metadata from {target_url}/apps/{resolved_app}/app-info: "
                f"{type(exc).__name__}: {exc}"
            ) from exc

    agent_info = build_agent_info_from_app_info(
        app_name=resolved_app,
        root_agent_name=root_agent_name,
        raw_agents=raw_agents,
    )
    return agent_info, resolved_app


def _extract_generated_scenarios(eval_dataset: Any) -> list[ExtractedScenario]:
    raw_cases = getattr(eval_dataset, "eval_cases", None) or []
    scenarios: list[ExtractedScenario] = []
    for case in raw_cases:
        user_scenario = getattr(case, "user_scenario", None)
        if user_scenario is None:
            continue
        starting_prompt = getattr(user_scenario, "starting_prompt", None)
        conversation_plan = getattr(user_scenario, "conversation_plan", None)
        if not isinstance(starting_prompt, str) or not starting_prompt.strip():
            continue
        if not isinstance(conversation_plan, str) or not conversation_plan.strip():
            continue
        scenarios.append(
            ExtractedScenario(
                starting_prompt=starting_prompt.strip(),
                conversation_plan=conversation_plan.strip(),
            )
        )
    return scenarios


def generate_cases_for_dataset(
    dataset_id_or_path: str,
    *,
    config_file: Path | None = None,
    count: int | None = None,
    instruction: str | None = None,
    environment_context: str | None = None,
    model_name: str | None = None,
    session_input_file: Path | None = None,
    url: str | None = None,
    custom_headers: tuple[str, ...] = (),
    app_name: str | None = None,
    user_id: str | None = None,
    project: str | None = None,
    location: str | None = None,
    fmt: DatasetWriteFormat | None = None,
    tags: Sequence[str] = (),
    overwrite: bool = False,
    agent: str | None = None,
    repo_path: Path | None = None,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
) -> dict[str, Any]:
    """Generate synthetic conversation scenarios for an agent and save to a dataset."""
    notes: list[str] = []
    eff_cwd = (cwd or Path.cwd()).resolve()
    expanded_ref = Path(dataset_id_or_path).expanduser()
    if repo_path is None and agent is None and expanded_ref.is_absolute():
        eff_root, cfg = infer_repo_root_for_dataset_path(expanded_ref)
    else:
        repo_root, _, cfg = resolve_local_eval_repo(
            agent=agent,
            repo_path=repo_path,
            cwd=eff_cwd,
            user_config_dir=user_config_dir,
            notes=notes,
        )
        eff_root = repo_root or eff_cwd

    if not url:
        require_adk_project("eval dataset generate-cases", cfg=cfg, python_only=False)

    load_eval_dotenv(eff_root)

    file_cfg = load_generation_config(config_file) if config_file is not None else {}
    eff_count = (
        count
        if count is not None
        else int(file_cfg.get("count", _DEFAULT_SCENARIO_COUNT))
    )
    eff_instruction = (
        instruction.strip()
        if instruction is not None and instruction.strip()
        else file_cfg.get("generation_instruction")
    )
    eff_env_context = (
        environment_context.strip()
        if environment_context is not None and environment_context.strip()
        else file_cfg.get("environment_context")
    )
    eff_model = (
        model_name.strip()
        if model_name is not None and model_name.strip()
        else file_cfg.get("model_name")
    )

    eff_project = (
        (project.strip() if project else None)
        or os.environ.get("GOOGLE_CLOUD_PROJECT")
        or None
    )
    eff_location = (
        (location.strip() if location else None)
        or os.environ.get("GOOGLE_CLOUD_LOCATION")
        or None
    )
    missing_gcp: list[str] = []
    if not eff_project:
        missing_gcp.append("GOOGLE_CLOUD_PROJECT (or --project)")
    if not eff_location:
        missing_gcp.append("GOOGLE_CLOUD_LOCATION (or --region)")
    if missing_gcp:
        raise click.UsageError(
            "Scenario generation requires Google Cloud credentials and "
            + " and ".join(missing_gcp)
            + ". Set them in your environment or .env file."
        )

    loaded_session_input = (
        load_session_input_from_file(session_input_file)
        if session_input_file is not None
        else None
    )

    agent_info, resolved_app = _fetch_agent_info_over_http(
        workspace_root=eff_root,
        cfg=cfg,
        url=url,
        custom_headers=custom_headers,
        explicit_app_name=app_name,
    )

    gen_config_kwargs: dict[str, Any] = {"count": eff_count}
    if eff_instruction:
        gen_config_kwargs["generation_instruction"] = eff_instruction
    if eff_env_context:
        gen_config_kwargs["environment_context"] = eff_env_context
    if eff_model:
        gen_config_kwargs["model_name"] = eff_model
    vertex_config = types.evals.UserScenarioGenerationConfig(**gen_config_kwargs)

    client = AgentPlatformClient(project=eff_project, location=eff_location)
    try:
        eval_dataset = client.evals.generate_conversation_scenarios(
            agent_info=agent_info,
            config=vertex_config,
            allow_cross_region_model=True,
        )
    except Exception as exc:
        raise click.ClickException(
            f"Scenario generation failed: {type(exc).__name__}: {exc}"
        ) from exc

    scenarios = _extract_generated_scenarios(eval_dataset)
    if not scenarios:
        raise click.ClickException(
            "Scenario generator returned 0 valid conversation scenarios."
        )

    if loaded_session_input is not None:
        eff_session_input = ExtractedSessionInput(
            app_name=app_name or loaded_session_input.app_name or resolved_app,
            user_id=user_id or loaded_session_input.user_id,
            state=loaded_session_input.state,
        )
    else:
        eff_session_input = ExtractedSessionInput(
            app_name=resolved_app,
            user_id=user_id or _DEFAULT_SCENARIO_USER_ID,
            state={},
        )

    doc = add_scenarios_to_dataset(
        dataset_id_or_path,
        scenarios,
        session_input=eff_session_input,
        tags=tags,
        create=True,
        fmt=fmt,
        overwrite=overwrite,
        schema=EVAL_DATASET_GENERATE_CASES_SCHEMA,
        source_kind="generate-cases",
        source_ref=f"vertex:{eff_project}/{eff_location}",
        agent=agent,
        repo_path=repo_path,
        cwd=cwd,
        user_config_dir=user_config_dir,
    )
    if notes:
        doc["notes"] = [*notes, *doc.get("notes", [])]
    doc["generation"] = {
        "count_requested": eff_count,
        "count_generated": len(scenarios),
        "model_name": eff_model,
        "project": eff_project,
        "location": eff_location,
        "app_name": resolved_app,
    }
    return doc
