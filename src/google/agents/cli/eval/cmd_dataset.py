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

"""agents-cli eval dataset commands — synthesize evaluation traces."""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
from importlib import resources
from pathlib import Path
from typing import Any

import click

from google.agents.cli._click import (
    LazyGroup,
    directory_option,
    directory_option_with_legacy_path,
)
from google.agents.cli._json_output import (
    OutputMode,
    emit_result,
    json_output,
    output_mode,
)
from google.agents.cli._output import Console
from google.agents.cli._project import (
    ProjectConfig,
    read_project_config,
    require_agent_directory,
    require_project_root,
)
from google.agents.cli._runner import run
from google.agents.cli._uv_index import sync_failure_message, uv_index_env
from google.agents.cli.eval import _config, _paths
from google.agents.cli.eval.eval_utils import require_adk_project
from google.agents.cli.scaffold.utils.language import dispatch_language

_SYNTHESIZE_TIMEOUT = 600  # 10 minutes

# Name of the runner script shipped as package data alongside this module.
# It's copied into a hidden `.agents-cli-scripts/` directory under the
# user's project root and executed via `uv run python` so that it runs
# inside the user's project venv. The staged file is overwritten
# on each run and removed.
_SYNTHESIZE_RUNNER = "_synthesize_runner.py"
_SYNTHESIZE_STAGE_DIR = ".agents-cli-scripts"


def _stage_synthesize_runner(dest_dir: Path) -> Path:
    """Copy the synthesize runner script into ``dest_dir``.

    Loads the script via :mod:`importlib.resources` so it works whether
    agents-cli is installed normally, in editable mode, or as a wheel.

    Args:
        dest_dir: Existing directory to copy the script into.

    Returns:
        Absolute path to the copied script inside ``dest_dir``.
    """
    pkg = resources.files("google.agents.cli.eval")
    src = pkg.joinpath(_SYNTHESIZE_RUNNER)
    dest = dest_dir / _SYNTHESIZE_RUNNER
    with resources.as_file(src) as src_path:
        shutil.copyfile(src_path, dest)
    return dest


@click.group("dataset", cls=LazyGroup)
def dataset_group():
    """List, inspect, create, and update evaluation datasets."""
    pass


@click.command("synthesize", deprecated=True)
@directory_option(help="Agent project directory (defaults to current directory).")
@click.option(
    "--count",
    "-n",
    default=3,
    type=click.IntRange(min=1),
    show_default=True,
    help="Number of conversation scenarios to generate.",
)
@click.option(
    "--instruction",
    default=None,
    help=(
        "Natural-language instruction guiding scenario generation. "
        "Example: 'Generate scenarios where the user changes their mind.'"
    ),
)
@click.option(
    "--environment-context",
    default=None,
    help=(
        "Environment context injected into each scenario. "
        "Example: 'Today is Monday. Flights to Paris are available.'"
    ),
)
@click.option(
    "--model",
    default=None,
    help="Optional. Custom model used for scenario generation. Example: gemini-4-hydrogen.",
)
@click.option(
    "--max-turns",
    default=5,
    type=click.IntRange(min=1),
    show_default=True,
    help="Maximum conversation turns per scenario during user simulation.",
)
@click.option(
    "--output",
    "-o",
    default=None,
    help=(
        "Output path for the synthesized traces. If an existing directory "
        "is given, a timestamped file is written inside it; otherwise the "
        "value is treated as a file path. Defaults to a timestamped file "
        f"under '{_paths.ARTIFACTS_DIR}/{_paths.TRACES_SUBDIR}/' so that "
        "`agents-cli eval grade` can consume it directly."
    ),
)
def cmd_synthesize(
    count: int,
    instruction: str | None,
    environment_context: str | None,
    *,
    directory: Path | None = None,
    max_turns: int,
    model: str | None,
    output: str | None,
):
    """Synthesize evaluation traces (eval cases with full agent runs).

    Generates synthetic multi-turn conversations by inspecting the project's
    ADK agent (read from `agent_directory` in agents-cli-manifest.yaml) and running it
    with a model-based user simulator.

    \b
    Examples:
      # Basic — synthesize 3 scenarios with up to 5 turns each:
      agents-cli eval dataset synthesize

      # Custom count, turns, and instruction:
      agents-cli eval dataset synthesize -n 10 --max-turns 8 \\
        --instruction "Scenarios where users change destination"

    \b
    Requires:
      - A local ADK Python agent project with agents-cli-manifest.yaml
        (other languages aren't supported yet)
      - Google Cloud authentication (`agents-cli login`)
    """
    project_root = (
        require_project_root(directory)
        if directory is not None
        else require_project_root()
    )
    cfg = read_project_config(str(project_root))
    require_adk_project("eval dataset synthesize", cfg=cfg)
    handler = dispatch_language(
        "eval dataset synthesize", LANGUAGE_HANDLERS, cfg.language
    )
    handler(
        project_root=project_root,
        cfg=cfg,
        count=count,
        instruction=instruction,
        environment_context=environment_context,
        max_turns=max_turns,
        model=model,
        output=output,
        output_anchor=Path.cwd() if directory is not None else project_root,
    )


def _synthesize_python(
    *,
    project_root: Path,
    cfg: ProjectConfig,
    count: int,
    instruction: str | None,
    environment_context: str | None,
    max_turns: int,
    model: str | None,
    output: str | None,
    output_anchor: Path | None = None,
) -> None:
    """Synthesize traces by running the ADK Python runner in the project's venv."""
    console = Console()
    require_agent_directory(cfg, project_root)
    agent_path = str((project_root / cfg.agent_directory).resolve())

    config: dict[str, Any] = {"count": count}
    if instruction:
        config["generation_instruction"] = instruction
    if environment_context:
        config["environment_context"] = environment_context
    if model:
        config["model_name"] = model

    output_path = _paths.resolve_output_path(
        output_anchor if output_anchor is not None else project_root,
        output,
        default_dir=project_root / _paths.ARTIFACTS_DIR / _paths.TRACES_SUBDIR,
        prefix=_paths.TRACES_FILE_PREFIX,
    )

    console.print("[bold]Syncing eval dependencies...[/bold]")
    uv_env = uv_index_env(project_root)
    run(
        ["uv", "sync", "--dev", "--extra", "eval"],
        cwd=str(project_root),
        env=uv_env,
        check_err_msg=sync_failure_message("Failed to sync eval dependencies", uv_env),
    )

    config_json = json.dumps(config)
    stage_dir = project_root / _SYNTHESIZE_STAGE_DIR
    stage_dir_existed = stage_dir.exists()
    stage_dir.mkdir(exist_ok=True)
    script_path = _stage_synthesize_runner(stage_dir)
    try:
        console.print(
            f"[bold]Synthesizing[/bold] [cyan]{count}[/cyan] scenarios with "
            f"[cyan]{max_turns}[/cyan]-turn user simulation..."
        )
        console.print(f"[bold]Using agent:[/bold] [cyan]{cfg.agent_directory}[/cyan]")
        if instruction:
            console.print(f"[bold]Instruction:[/bold] [cyan]{instruction}[/cyan]")

        try:
            run(
                [
                    "uv",
                    "run",
                    "python",
                    "-u",
                    str(script_path),
                    agent_path,
                    config_json,
                    str(output_path),
                    str(max_turns),
                ],
                cwd=str(project_root),
                env=uv_env,
                check_err_msg="Trace synthesis failed",
                timeout=_SYNTHESIZE_TIMEOUT,
            )
        except subprocess.TimeoutExpired as exc:
            raise click.ClickException(
                f"Trace synthesis timed out after {_SYNTHESIZE_TIMEOUT}s. "
                "The Gemini platform call may be hanging; check "
                "GOOGLE_CLOUD_LOCATION in your .env."
            ) from exc
    finally:
        if not stage_dir_existed:
            try:
                shutil.rmtree(stage_dir)
            except OSError as exc:
                logging.warning("Could not clean up stage dir %s: %s", stage_dir, exc)
        else:
            try:
                script_path.unlink()
            except OSError as exc:
                logging.warning("Could not remove staged script %s: %s", script_path, exc)

    console.print(f"[bold green]Traces saved to:[/bold green] {output_path}")


# The runner loads the agent with ADK Python, so other languages aren't supported yet.
LANGUAGE_HANDLERS = {
    "python": _synthesize_python,
    "go": None,
    "java": None,
    "typescript": None,
    "kotlin": None,
}


@click.command("list")
@json_output
@click.option("--agent", default=None, help="Agent name to inspect.")
@directory_option_with_legacy_path("repo_path", help="Local agent repository path.")
@click.option(
    "--dataset-dir",
    "dataset_dirs",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    multiple=True,
    help=(
        "Additional directory to scan recursively for *.json evaluation datasets "
        "(repeatable; relative paths are resolved against the current working "
        "directory)."
    ),
)
@_config.log_level_option
def cmd_dataset_list(
    *,
    agent: str | None,
    repo_path: Path | None,
    dataset_dirs: tuple[Path, ...],
    log_level: str | None,
) -> None:
    """List evaluation datasets in the project.

    \b
    Discovery rules (default):
      - All *.json files recursively under tests/eval/datasets/ and eval/datasets/
      - Nested dataset *.json files recursively under evals/ and eval/
        (for example evals/<agent>/dataset.json; non-dataset JSON configs such
        as test_config.json are ignored)
      - All *.evalset.json and *.test.json files at repo root and recursively
        under <agent_directory>/, tests/, eval/, evals/, eval_sets/, test_files/
      - Custom directories configured in .agents-cli/manifest.yaml under
        eval.dataset_dirs (or [tool.agents-cli.eval] dataset_dirs in
        pyproject.toml), plus any --dataset-dir passed on the command line
    """
    _config.apply_log_level(log_level)
    from google.agents.cli.eval._datasets import list_eval_datasets

    doc = list_eval_datasets(
        agent=agent, repo_path=repo_path, extra_dataset_dirs=dataset_dirs
    )
    if output_mode() is OutputMode.JSON:
        emit_result(doc)
        return

    console = Console()
    if not doc["datasets"]:
        console.print("No evaluation datasets found.", markup=False)
    for ds in doc["datasets"]:
        console.print(
            f"{ds['id']}  [{ds['format']}]  cases={ds['case_count']}  path={ds['path']}",
            markup=False,
        )
    for note in doc["notes"]:
        console.print(f"Note: {note}", markup=False)


@click.command("show")
@json_output
@click.argument("dataset_id_or_path")
@click.option("--agent", default=None, help="Agent name to inspect.")
@directory_option_with_legacy_path("repo_path", help="Local agent repository path.")
@click.option(
    "--dataset-dir",
    "dataset_dirs",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    multiple=True,
    help=(
        "Additional directory to scan recursively for *.json evaluation datasets "
        "(repeatable; relative paths are resolved against the current working "
        "directory)."
    ),
)
@_config.log_level_option
def cmd_dataset_show(
    dataset_id_or_path: str,
    *,
    agent: str | None,
    repo_path: Path | None,
    dataset_dirs: tuple[Path, ...],
    log_level: str | None,
) -> None:
    """Show a normalized evaluation dataset and its cases."""
    _config.apply_log_level(log_level)
    from google.agents.cli.eval._datasets import show_eval_dataset

    doc = show_eval_dataset(
        dataset_id_or_path,
        agent=agent,
        repo_path=repo_path,
        extra_dataset_dirs=dataset_dirs,
    )
    if output_mode() is OutputMode.JSON:
        emit_result(doc)
        return

    console = Console()
    ds = doc["dataset"]
    console.print(
        f"Dataset: {ds['id']} ({ds['format']}, version={ds['version']})",
        markup=False,
    )
    console.print(f"Path:    {ds['path']}", markup=False)
    console.print(f"Cases:   {ds['case_count']}", markup=False)
    for case in ds["cases"]:
        prompt_preview = (case.get("prompt") or "")[:60]
        console.print(
            f"  - {case['eval_case_id']}: {prompt_preview}",
            markup=False,
        )
    for note in doc["notes"]:
        console.print(f"Note: {note}", markup=False)


@click.command("create")
@json_output
@click.argument("dataset_id_or_path")
@click.option(
    "--format",
    "dataset_format",
    type=click.Choice(["agents-cli", "adk-evalset"], case_sensitive=False),
    default=None,
    help=(
        "Dataset JSON format (`agents-cli` or `adk-evalset`). Defaults to "
        "`adk-evalset` for bare ADK folders / `*.evalset.json` paths and "
        "`agents-cli` for manifested projects."
    ),
)
@click.option("--name", default=None, help="Optional human-readable display name.")
@click.option("--description", default=None, help="Optional dataset description.")
@click.option(
    "--overwrite",
    is_flag=True,
    default=False,
    help="Overwrite an existing dataset file at the target path.",
)
@click.option("--agent", default=None, help="Agent name in the local workspace.")
@directory_option_with_legacy_path("repo_path", help="Local agent repository path.")
@_config.log_level_option
def cmd_dataset_create(
    dataset_id_or_path: str,
    *,
    dataset_format: str | None,
    name: str | None,
    description: str | None,
    overwrite: bool,
    agent: str | None,
    repo_path: Path | None,
    log_level: str | None,
) -> None:
    """Create a new empty evaluation dataset file.

    \b
    Examples:
      agents-cli eval dataset create smoke
      agents-cli eval dataset create weather --format adk-evalset -C ./my_agent
    """
    _config.apply_log_level(log_level)
    from typing import cast

    from google.agents.cli.eval._dataset_writer import (
        DatasetWriteFormat,
        create_eval_dataset,
    )

    fmt = (
        cast(DatasetWriteFormat, dataset_format.lower())
        if dataset_format is not None
        else None
    )
    doc = create_eval_dataset(
        dataset_id_or_path,
        fmt=fmt,
        name=name,
        description=description,
        agent=agent,
        repo_path=repo_path,
        overwrite=overwrite,
    )
    if output_mode() is OutputMode.JSON:
        emit_result(doc)
        return

    console = Console()
    ds = doc["dataset"]
    console.print(
        f"Created dataset '{ds['id']}' [{ds['format']}] at {ds['path']}",
        markup=False,
    )
    for note in doc["notes"]:
        console.print(f"Note: {note}", markup=False)


@click.command("add-case")
@json_output
@click.argument("dataset_id_or_path")
@click.option(
    "--session",
    "session_id",
    default=None,
    help=(
        "Session ID to save as an eval case (or `latest` for the newest local/remote "
        "session). Reads `<repo>/artifacts/sessions.db` and `artifacts/agent_events/` "
        "by default, or fetches via HTTP when `--url` is passed."
    ),
)
@click.option(
    "--session-file",
    type=click.Path(path_type=Path),
    default=None,
    help=(
        "Path to an exported ADK Session JSON, ADK Event list JSON, or ATIF "
        "trajectory JSON file."
    ),
)
@click.option(
    "--session-db",
    type=click.Path(path_type=Path),
    default=None,
    help="Override path to an ADK SQLite sessions database (`sessions.db`).",
)
@click.option(
    "--url",
    default=None,
    help="Base URL of a running ADK server (e.g. http://127.0.0.1:8000) to fetch `--session` from.",
)
@click.option(
    "--prompt",
    default=None,
    help="User prompt text for a manual single-turn eval case (mutually exclusive with --session / --session-file / --url).",
)
@click.option(
    "--expected-response",
    default=None,
    help="Optional expected agent response text when using `--prompt`.",
)
@click.option(
    "--scenarios-file",
    type=click.Path(path_type=Path),
    default=None,
    help=(
        'Path to an ADK `ConversationScenarios` JSON file (`{"scenarios": [...]}`) '
        "to add dynamic scenario eval cases with 8-char SHA-256 deduplication."
    ),
)
@click.option(
    "--session-input-file",
    type=click.Path(path_type=Path),
    default=None,
    help=(
        "Path to an ADK `SessionInput` JSON file (`app_name`, `user_id`, `state`) "
        "used with `--scenarios-file` or `--prompt`."
    ),
)
@click.option(
    "--app",
    "app_name",
    default=None,
    help="ADK app name when disambiguating `--session` in SQLite or fetching from `--url`.",
)
@click.option(
    "--user-id",
    default=None,
    help="User ID when disambiguating `--session` in SQLite or fetching from `--url` (HTTP default: `user`).",
)
@click.option(
    "--case-id",
    default=None,
    help="Eval case ID to write (defaults to a sanitized ID derived from the session).",
)
@click.option(
    "--turn",
    "turns",
    type=click.IntRange(min=0),
    multiple=True,
    help="0-based turn index to include (repeatable; defaults to all turns in the session).",
)
@click.option(
    "--tag",
    "tags",
    multiple=True,
    help="Metadata tag to attach on `agents-cli` cases (repeatable).",
)
@click.option(
    "--create",
    is_flag=True,
    default=False,
    help="Create the target dataset file automatically if it does not exist yet.",
)
@click.option(
    "--format",
    "dataset_format",
    type=click.Choice(["agents-cli", "adk-evalset"], case_sensitive=False),
    default=None,
    help="Format to use when `--create` creates a new dataset file.",
)
@click.option(
    "--overwrite",
    is_flag=True,
    default=False,
    help="Replace an existing eval case with the same `--case-id`.",
)
@click.option("--agent", default=None, help="Agent name in the local workspace.")
@directory_option_with_legacy_path("repo_path", help="Local agent repository path.")
@_config.log_level_option
def cmd_dataset_add_case(
    dataset_id_or_path: str,
    *,
    session_id: str | None,
    session_file: Path | None,
    session_db: Path | None,
    url: str | None,
    prompt: str | None,
    expected_response: str | None,
    scenarios_file: Path | None,
    session_input_file: Path | None,
    app_name: str | None,
    user_id: str | None,
    case_id: str | None,
    turns: tuple[int, ...],
    tags: tuple[str, ...],
    create: bool,
    dataset_format: str | None,
    overwrite: bool,
    agent: str | None,
    repo_path: Path | None,
    log_level: str | None,
) -> None:
    """Save an eval case from a local/remote session or trajectory into a dataset.

    Preserves the target file's existing format (`adk-evalset` or `agents-cli`)
    when appending to an existing dataset. Also accepts `--scenarios-file` (and
    optional `--session-input-file`) for ADK `ConversationScenarios` parity.

    \b
    Examples:
      # Save the latest local Playground session into a dataset (creating if needed):
      agents-cli eval dataset add-case smoke --session latest --create

      # Save a specific turn from a session into an ADK evalset:
      agents-cli eval dataset add-case ./my_agent/basic.evalset.json \\
        --session sess-123 --turn 0 --case-id weather_tokyo

      # Add ADK conversation scenarios into an eval set:
      agents-cli eval dataset add-case ./my_agent/scenarios.evalset.json \\
        --scenarios-file scenarios.json --session-input-file session_input.json --create

      # Fetch a session from a running `adk api_server` / `adk web`:
      agents-cli eval dataset add-case smoke --session sess-123 \\
        --url http://127.0.0.1:8000 --user-id user --create
    """
    _config.apply_log_level(log_level)
    from typing import cast

    from google.agents.cli.eval._dataset_writer import (
        DatasetWriteFormat,
        add_case_to_dataset,
    )

    fmt = (
        cast(DatasetWriteFormat, dataset_format.lower())
        if dataset_format is not None
        else None
    )
    doc = add_case_to_dataset(
        dataset_id_or_path,
        session_id=session_id,
        session_file=session_file,
        session_db=session_db,
        url=url,
        prompt=prompt,
        expected_response=expected_response,
        scenarios_file=scenarios_file,
        session_input_file=session_input_file,
        app_name=app_name,
        user_id=user_id,
        case_id=case_id,
        turns=turns,
        tags=tags,
        create=create,
        fmt=fmt,
        overwrite=overwrite,
        agent=agent,
        repo_path=repo_path,
    )
    if output_mode() is OutputMode.JSON:
        emit_result(doc)
        return

    console = Console()
    ds = doc["dataset"]
    if "cases" in doc:
        console.print(
            f"Updated dataset '{ds['id']}' [{ds['format']}] ({ds['path']}, total={ds['case_count']}): "
            f"added={doc['added_count']}, replaced={doc['replaced_count']}, skipped={doc['skipped_count']}",
            markup=False,
        )
        for item in doc["cases"]:
            verb = "Replaced" if item["replaced"] else "Added"
            console.print(
                f"  - {verb} scenario case '{item['eval_case_id']}'", markup=False
            )
        for skipped_id in doc["skipped_case_ids"]:
            console.print(f"  - Skipped existing case '{skipped_id}'", markup=False)
    else:
        case = doc["case"]
        action = "Updated" if case["replaced"] else "Added"
        console.print(
            f"{action} case '{case['eval_case_id']}' "
            f"({case['turn_count']} turn(s), {case['tool_call_count']} tool call(s)) "
            f"in dataset '{ds['id']}' [{ds['format']}] ({ds['path']}, total={ds['case_count']})",
            markup=False,
        )
    for note in doc["notes"]:
        console.print(f"Note: {note}", markup=False)


@click.command("generate-cases")
@json_output
@click.argument("dataset_id_or_path")
@click.option(
    "--config-file",
    "--user-simulation-config-file",
    "config_file",
    type=click.Path(path_type=Path),
    default=None,
    help=(
        "Path to a JSON/YAML `ConversationGenerationConfig` file (`count`, "
        "`generation_instruction`, `environment_context`, `model_name`)."
    ),
)
@click.option(
    "--count",
    "-n",
    type=click.IntRange(min=1),
    default=None,
    help="Number of conversation scenarios to generate (overrides config; default: 3).",
)
@click.option(
    "--instruction",
    default=None,
    help="Natural-language instruction guiding scenario generation (overrides config).",
)
@click.option(
    "--environment-context",
    default=None,
    help="Environment context describing backend state/data accessible to tools (overrides config).",
)
@click.option(
    "--model",
    "model_name",
    default=None,
    help="Optional Gemini model name for scenario generation (overrides config).",
)
@click.option(
    "--session-input-file",
    type=click.Path(path_type=Path),
    default=None,
    help="Optional ADK `SessionInput` JSON file (`app_name`, `user_id`, `state`) attached to generated cases.",
)
@click.option(
    "--url",
    default=None,
    help="Base URL of a running ADK server to inspect via `/apps/{app}/app-info` (auto-boots locally if omitted).",
)
@click.option(
    "-H",
    "--header",
    "custom_headers",
    multiple=True,
    help="Extra HTTP header (`Key: Value`) sent when fetching `/app-info` from `--url`.",
)
@click.option(
    "--app",
    "app_name",
    default=None,
    help="ADK app name on the target server (inferred automatically if omitted).",
)
@click.option(
    "--user-id",
    default=None,
    help="Default `user_id` written into each generated case's `session_input` (default: `test_user_id`).",
)
@click.option(
    "--project",
    default=None,
    help="Google Cloud project ID for Vertex scenario generation (defaults to `GOOGLE_CLOUD_PROJECT`).",
)
@click.option(
    "--region",
    "location",
    default=None,
    help="Google Cloud region for Vertex scenario generation (defaults to `GOOGLE_CLOUD_LOCATION`).",
)
@click.option(
    "--format",
    "dataset_format",
    type=click.Choice(["agents-cli", "adk-evalset"], case_sensitive=False),
    default=None,
    help="Format to use when creating a new dataset file (existing datasets preserve their format).",
)
@click.option(
    "--tag",
    "tags",
    multiple=True,
    help="Metadata tag to attach on `agents-cli` cases (repeatable).",
)
@click.option(
    "--overwrite",
    is_flag=True,
    default=False,
    help="Replace existing scenario cases with matching IDs instead of skipping them.",
)
@click.option("--agent", default=None, help="Agent name in the local workspace.")
@directory_option_with_legacy_path("repo_path", help="Local agent repository path.")
@_config.log_level_option
def cmd_dataset_generate_cases(
    dataset_id_or_path: str,
    *,
    config_file: Path | None,
    count: int | None,
    instruction: str | None,
    environment_context: str | None,
    model_name: str | None,
    session_input_file: Path | None,
    url: str | None,
    custom_headers: tuple[str, ...],
    app_name: str | None,
    user_id: str | None,
    project: str | None,
    location: str | None,
    dataset_format: str | None,
    tags: tuple[str, ...],
    overwrite: bool,
    agent: str | None,
    repo_path: Path | None,
    log_level: str | None,
) -> None:
    """Generate synthetic conversation-scenario eval cases for an agent.

    Inspects the agent via ADK's HTTP `/apps/{app}/app-info` endpoint (works
    across Python, Go, TypeScript, and Java servers without importing
    `google-adk`), calls Vertex scenario generation, and writes deduplicated
    scenario cases into `<DATASET>` (auto-creating the dataset if absent).

    \b
    Examples:
      # Generate 5 synthetic scenarios into a dataset (auto-creates if missing):
      agents-cli eval dataset generate-cases smoke -n 5

      # ADK `eval_set generate_eval_cases` parity using a config file:
      agents-cli eval dataset generate-cases ./my_agent/scenarios.evalset.json \\
        --user-simulation-config-file gen_config.json -C ./my_agent
    """
    _config.apply_log_level(log_level)
    from typing import cast

    from google.agents.cli.eval._dataset_writer import DatasetWriteFormat
    from google.agents.cli.eval._scenario_generator import generate_cases_for_dataset

    fmt = (
        cast(DatasetWriteFormat, dataset_format.lower())
        if dataset_format is not None
        else None
    )
    doc = generate_cases_for_dataset(
        dataset_id_or_path,
        config_file=config_file,
        count=count,
        instruction=instruction,
        environment_context=environment_context,
        model_name=model_name,
        session_input_file=session_input_file,
        url=url,
        custom_headers=custom_headers,
        app_name=app_name,
        user_id=user_id,
        project=project,
        location=location,
        fmt=fmt,
        tags=tags,
        overwrite=overwrite,
        agent=agent,
        repo_path=repo_path,
    )
    if output_mode() is OutputMode.JSON:
        emit_result(doc)
        return

    console = Console()
    ds = doc["dataset"]
    gen = doc["generation"]
    console.print(
        f"Generated {gen['count_generated']} scenario(s) for app '{gen['app_name']}' "
        f"-> dataset '{ds['id']}' [{ds['format']}] ({ds['path']}, total={ds['case_count']}; "
        f"added={doc['added_count']}, replaced={doc['replaced_count']}, skipped={doc['skipped_count']})",
        markup=False,
    )
    for item in doc["cases"]:
        verb = "Replaced" if item["replaced"] else "Added"
        console.print(f"  - {verb} scenario case '{item['eval_case_id']}'", markup=False)
    for skipped_id in doc["skipped_case_ids"]:
        console.print(f"  - Skipped existing case '{skipped_id}'", markup=False)
    for note in doc["notes"]:
        console.print(f"Note: {note}", markup=False)


@click.command("remove-case")
@json_output
@click.argument("dataset_id_or_path")
@click.argument("case_id")
@click.option("--agent", default=None, help="Agent name in the local workspace.")
@directory_option_with_legacy_path("repo_path", help="Local agent repository path.")
@_config.log_level_option
def cmd_dataset_remove_case(
    dataset_id_or_path: str,
    case_id: str,
    *,
    agent: str | None,
    repo_path: Path | None,
    log_level: str | None,
) -> None:
    """Remove an eval case from an existing dataset file.

    \b
    Examples:
      agents-cli eval dataset remove-case smoke weather_tokyo
      agents-cli eval dataset remove-case ./my_agent/basic.evalset.json case_1
    """
    _config.apply_log_level(log_level)
    from google.agents.cli.eval._dataset_writer import remove_case_from_dataset

    doc = remove_case_from_dataset(
        dataset_id_or_path,
        case_id,
        agent=agent,
        repo_path=repo_path,
    )
    if output_mode() is OutputMode.JSON:
        emit_result(doc)
        return

    console = Console()
    ds = doc["dataset"]
    console.print(
        f"Removed case '{doc['removed_case_id']}' from dataset '{ds['id']}' "
        f"[{ds['format']}] ({ds['path']}, total={ds['case_count']})",
        markup=False,
    )
    for note in doc["notes"]:
        console.print(f"Note: {note}", markup=False)


dataset_group.add_lazy_command(
    "synthesize",
    "google.agents.cli.eval.cmd_dataset:cmd_synthesize",
    "(Deprecated) Synthesize evaluation traces (eval cases with full agent runs).",
)
dataset_group.add_lazy_command(
    "list",
    "google.agents.cli.eval.cmd_dataset:cmd_dataset_list",
    "List evaluation datasets in the project.",
)
dataset_group.add_lazy_command(
    "show",
    "google.agents.cli.eval.cmd_dataset:cmd_dataset_show",
    "Show a normalized evaluation dataset and its cases.",
)
dataset_group.add_lazy_command(
    "create",
    "google.agents.cli.eval.cmd_dataset:cmd_dataset_create",
    "Create a new empty evaluation dataset file.",
)
dataset_group.add_lazy_command(
    "add-case",
    "google.agents.cli.eval.cmd_dataset:cmd_dataset_add_case",
    "Save an eval case from a local/remote session or trajectory into a dataset.",
)
dataset_group.add_lazy_command(
    "remove-case",
    "google.agents.cli.eval.cmd_dataset:cmd_dataset_remove_case",
    "Remove an eval case from an existing dataset file.",
)
dataset_group.add_lazy_command(
    "generate-cases",
    "google.agents.cli.eval.cmd_dataset:cmd_dataset_generate_cases",
    "Generate synthetic conversation-scenario eval cases for an agent.",
)
