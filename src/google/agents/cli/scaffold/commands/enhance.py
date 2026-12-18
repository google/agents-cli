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

import ast
import logging
import os
import pathlib
import re
import shlex
import subprocess
import sys
import tomllib
from typing import Any

import click
import yaml
from click.core import ParameterSource
from rich.prompt import IntPrompt, Prompt

from google.agents.cli._click import RemovedOption, directory_option, preserve_cwd
from google.agents.cli._output import Console, configure_logging
from google.agents.cli._project import (
    DEFAULT_BASE_TEMPLATE,
    DEFAULT_FRAMEWORK,
    ProjectConfig,
    find_project_config,
    has_manifest,
    manifest_relpath_for_project,
    manifest_write_path,
    resolve_manifest_path,
)
from google.agents.cli._runner import run_resolved
from google.agents.cli._tools import ToolNotFoundError, require_tool
from google.agents.cli.deploy._bq_telemetry import uses_legacy_bq_analytics
from google.agents.cli.extension._deprecation import (
    move_template_if_deprecated,
    moved_template_spec,
    warn_template_moved,
)

from ..utils import _remote_git, adk_shortcut, remote_template
from ..utils._remote_git import supports_sha_pin
from ..utils.backup import make_backup_pre_apply_hook
from ..utils.cli_options import InteractionMode, shared_template_options
from ..utils.generation_metadata import metadata_to_cli_args, with_bq_writer
from ..utils.language import (
    LANGUAGE_CONFIGS,
    NON_AGENT_DIRS,
    DetectedProject,
    detect_project,
    find_agent_file,
    get_agent_file_hint,
    get_language_config,
    validate_agent_file,
)
from ..utils.logging import display_welcome_banner
from ..utils.merge import MergeResult, run_three_way_merge
from ..utils.template import (
    get_available_agents,
    get_available_base_templates,
    get_deployment_targets,
    load_template_config,
    prompt_cicd_runner_selection,
    prompt_deployment_target,
    prompt_session_type_selection,
    resolve_agent_alias,
    resolve_agent_dir,
    validate_agent_directory_name,
    validate_base_template,
)
from ..utils.upgrade import update_acli_metadata
from ..utils.version import get_current_version
from .create import create, fallback_project_name

console = Console()

# Environment variable names for saved config handling
_ENV_USING_SAVED_CONFIG = "_ACLI_USING_SAVED_CONFIG"
_ENV_SKIP_VERSION_LOCK = "ACLI_SKIP_VERSION_LOCK"


def _should_skip_config_value(value: Any) -> bool:
    """Check if a config value should be skipped (empty, none, skip, etc.)."""
    return value is None or value is False or str(value).lower() in ("none", "skip", "")


def build_args_from_config(
    project_config: ProjectConfig,
    auto_approve: bool = False,
    cli_overrides: dict[str, Any] | None = None,
    *,
    target_version: str | None,
    force: bool,
    dry_run: bool,
) -> list[str]:
    """Build CLI arguments from project config.

    Args:
        project_config: The ProjectConfig object
        auto_approve: If True, add --auto-approve to args
        cli_overrides: Additional CLI args to merge (e.g., from original command)
        target_version: The agents-cli release that will run these args, or
            None for the current one.

    Returns:
        List of CLI arguments to pass to enhance command
    """
    # --skip-deps is added because dependencies were already installed on first run
    # --skip-welcome avoids showing the banner twice
    args = ["scaffold", "enhance", "--skip-deps", "--skip-welcome"]

    # Pass through auto-approve if it was set on the original command
    if auto_approve:
        args.append("--auto-approve")

    # Add saved config options (single source of truth for how to convert them)
    args.extend(
        metadata_to_cli_args(
            project_config, for_enhance=True, target_version=target_version
        )
    )

    # Merge CLI overrides (these take precedence over saved config)
    # This ensures user-provided args like --cicd-runner are passed through
    if cli_overrides:
        for arg_name, value in cli_overrides.items():
            # Convert to CLI format
            cli_arg = f"--{arg_name.replace('_', '-')}"
            # Remove existing arg if present (to override)
            # Find and remove any existing occurrence
            i = 0
            while i < len(args):
                if args[i] == cli_arg:
                    # Remove the arg and its value if present
                    args.pop(i)
                    if i < len(args) and not args[i].startswith("--"):
                        args.pop(i)
                else:
                    i += 1
            # Add the override
            if value is True:
                args.append(cli_arg)
            elif value is not False and value is not None:
                args.extend([cli_arg, str(value)])

    if force:
        args.append("--force")
    if dry_run:
        args.append("--dry-run")

    return args


def get_display_params_from_config(project_config: ProjectConfig) -> dict[str, Any]:
    """Extract display-worthy parameters from project config.

    Args:
        project_config: The ProjectConfig object

    Returns:
        Dict of parameter names to values for display
    """
    display_params: dict[str, Any] = {}

    # Add top-level config values
    base_template = project_config.base_template
    if base_template:
        display_params["base_template"] = base_template

    agent_directory = project_config.agent_directory
    if agent_directory:
        display_params["agent_directory"] = agent_directory

    acli_version = project_config.acli_version
    if acli_version:
        display_params["acli_version"] = acli_version

    # Add create_params
    create_params = project_config.create_params
    for key, value in create_params.items():
        # `framework` is recorded by whoever owns `scaffold create`; it is not a
        # value enhance can re-apply, so showing it as saved config is noise.
        if _should_skip_config_value(value):
            continue
        display_params[key] = value

    return display_params


def _display_saved_config(
    display_params: dict[str, Any],
    project_version: str | None,
    current_version: str,
    use_different_version: bool,
) -> None:
    """Display detected saved configuration to the user."""
    console.print()
    console.print("📋 [bold]Detected saved configuration from previous setup:[/bold]")
    console.print()
    for key, value in display_params.items():
        display_key = key.replace("_", " ").title()
        console.print(f"   • {display_key}: [cyan]{value}[/cyan]")

    if use_different_version and project_version:
        console.print()
        console.print(
            f"   • Version: [cyan]{project_version}[/cyan] (current: {current_version})"
        )
    console.print()


def _should_use_different_version(
    project_version: str | None, current_version: str
) -> bool:
    """Determine if we need to switch to a different ACLI version."""
    skip_version_lock = os.environ.get(_ENV_SKIP_VERSION_LOCK) == "1"
    return (
        not skip_version_lock
        and bool(project_version)
        and current_version != "0.0.0"
        and project_version != current_version
    )


def check_and_execute_with_saved_config(
    *,
    project_dir: pathlib.Path,
    mode: InteractionMode,
    cli_overrides: dict[str, Any] | None = None,
    force: bool = False,
    dry_run: bool = False,
    migrated_base_template: str | None = None,
) -> bool | dict[str, Any]:
    """Check for saved config and offer to reuse it.

    If config is found, displays it to the user and asks whether to use it.
    If yes, executes enhance with the saved parameters.
    If user chooses "customize", returns interactive overrides dict.

    Args:
        project_dir: Path to the project directory
        mode: Interaction mode; ``interactive`` shows the customize prompts,
            ``auto_approve`` reuses saved config non-interactively.
        cli_overrides: CLI args to pass through (e.g., cicd_runner from original command)
        force: If True, include --force in subprocess args
        dry_run: If True, include --dry-run in subprocess args
        migrated_base_template: Resolved ``adk@<name>`` URL or moved template spec,
            recorded before the subprocess

    Returns:
        True if config was used and executed successfully.
        False if no saved config found or execution failed.
        dict if user chose "customize" — contains only the changed parameters.
    """
    # Skip if already executing with saved config (prevents infinite loop)
    if os.environ.get(_ENV_USING_SAVED_CONFIG) == "1":
        return False

    project_config = find_project_config(project_dir)
    if not project_config:
        return False

    current_version = get_current_version()
    project_version = project_config.acli_version
    use_different_version = _should_use_different_version(
        project_version, current_version
    )
    # Stay on the current CLI so releases without SHA pinning don't ignore the pin.
    if (
        _remote_git.ENFORCE_SHA_PIN
        and use_different_version
        and project_config.base_template_sha
        and project_version
        and not supports_sha_pin(project_version)
    ):
        use_different_version = False
    # The subprocess runs the project's own CLI, which renders from the template
    # the project was made from, as upgrade's old snapshot does: the moved one may
    # need a newer CLI. Interactive mode renders here, so it keeps the moved one.
    recorded = project_config.base_template
    moved_template = _moved_recorded_template(recorded)
    deferred_migration: str | None = None
    if recorded and moved_template and migrated_base_template == moved_template:
        if not mode.interactive and use_different_version:
            logging.info(
                "agents-cli %s renders from the recorded base_template %s, which "
                "is left as is.",
                project_version,
                recorded,
            )
            deferred_migration = migrated_base_template
            migrated_base_template = None
        else:
            warn_template_moved(recorded, moved_template)
    if migrated_base_template:
        project_config.base_template = migrated_base_template
        project_config.base_template_sha = ""

    display_params = get_display_params_from_config(project_config)
    if not display_params:
        return False

    # Show detected configuration
    _display_saved_config(
        display_params, project_version, current_version, use_different_version
    )

    if mode.interactive:
        # Always go through interactive customization so the user can
        # configure params they haven't set yet (e.g., cicd_runner).
        # Pressing Enter on every prompt keeps current values.
        return _prompt_customize_overrides(project_config)

    # non-interactive mode: use saved config as-is via subprocess
    if migrated_base_template:
        adk_shortcut.record_migrated_base_template(project_dir, migrated_base_template)

    if use_different_version and project_version:
        locked_args = build_args_from_config(
            project_config,
            mode.auto_approve,
            cli_overrides,
            target_version=project_version,
            force=force,
            dry_run=dry_run,
        )
        if _run_locked_version_replay(locked_args, project_version):
            return True
        if not _remote_git.ENFORCE_SHA_PIN or not project_config.base_template_sha:
            return False
        # Pinned projects retry on the current CLI rather than returning False
        # and falling through to an unpinned path.
        if deferred_migration:
            if recorded:
                warn_template_moved(recorded, deferred_migration)
            project_config.base_template = deferred_migration
            project_config.base_template_sha = ""
            adk_shortcut.record_migrated_base_template(project_dir, deferred_migration)

    current_args = build_args_from_config(
        project_config,
        mode.auto_approve,
        cli_overrides,
        target_version=None,
        force=force,
        dry_run=dry_run,
    )
    _run_current_cli_replay(current_args)
    return True


def _prompt_customize_overrides(project_config: ProjectConfig) -> dict[str, Any]:
    """Prompt user to customize project settings interactively.

    Uses the same rich numbered menus as the create command. Shows each
    configurable parameter with the current saved value as the default
    selection. Only shows options that are valid for the selected agent's
    template (e.g., Go agents don't have session_type).

    Args:
        project_config: The saved ProjectConfig object

    Returns:
        Dict of only the changed parameter names to new values
    """
    overrides: dict[str, Any] = {}

    # 1. Agent selection
    base_template = project_config.base_template
    new_agent = display_base_template_selection(base_template)
    if new_agent != base_template:
        overrides["base_template"] = new_agent
    effective_agent = new_agent

    # Re-load template config for the (potentially new) agent
    available_targets = get_deployment_targets(effective_agent)
    requires_session = False
    try:
        template_path = resolve_agent_dir(effective_agent) / ".template"
        template_config = load_template_config(template_path)
        requires_session = template_config.get("settings", {}).get(
            "requires_session", False
        )
    except Exception:
        pass

    # 2. Deployment target
    current_deployment = project_config.deployment_target or "cloud_run"
    if available_targets and len(available_targets) > 1:
        new_deployment = prompt_deployment_target(
            effective_agent, default_value=current_deployment
        )
        if new_deployment != current_deployment:
            overrides["deployment_target"] = new_deployment
    elif available_targets and len(available_targets) == 1:
        new_deployment = available_targets[0]
        if new_deployment != current_deployment:
            overrides["deployment_target"] = new_deployment
    else:
        new_deployment = current_deployment

    # 3. Session type — only for cloud_run AND agents that support sessions
    effective_deployment = overrides.get("deployment_target", current_deployment)
    if effective_deployment == "cloud_run" and requires_session:
        current_session = project_config.session_type or "in_memory"
        new_session = prompt_session_type_selection(default_value=current_session)
        if new_session != current_session:
            overrides["session_type"] = new_session

    # 4. CI/CD runner
    current_cicd = project_config.cicd_runner or "skip"
    new_cicd = prompt_cicd_runner_selection(default_value=current_cicd)
    if new_cicd != current_cicd:
        overrides["cicd_runner"] = new_cicd

    console.print()
    return overrides


def _run_locked_version_replay(args: list[str], project_version: str) -> bool:
    """Return False on subprocess failure; missing uvx raises ClickException."""
    console.print(
        f"📦 Using agents-cli version {project_version}...",
        style="dim",
    )
    _ensure_uvx_available(project_version)
    cmd = ["uvx", f"google-agents-cli@{project_version}", *args]
    try:
        _run_saved_config_subprocess(cmd)
        return True
    except subprocess.CalledProcessError as e:
        logging.warning(
            "Failed to execute with locked version %s: %s. "
            "Continuing with current version, but compatibility is not guaranteed.",
            project_version,
            str(e).rstrip("."),
        )
        return False


def _ensure_uvx_available(project_version: str) -> None:
    """Ensure uvx is installed, raise with install instructions if not."""
    try:
        require_tool("uvx")
    except ToolNotFoundError as e:
        raise click.ClickException(
            f"Project requires agents-cli version {project_version}, "
            "but 'uvx' is not installed.\n"
            "Install uv to use version-locked projects:\n"
            "   curl -LsSf https://astral.sh/uv/install.sh | sh\n"
            "   OR visit: https://docs.astral.sh/uv/getting-started/installation/"
        ) from e


def _run_current_cli_replay(args: list[str]) -> None:
    """Exit with the child's status if the replay subprocess fails."""
    console.print("✅ Using saved configuration", style="dim")
    # Reinvoke ourselves via the module entry point: always importable when
    # the CLI is installed, regardless of how it was originally launched.
    cmd = [sys.executable, "-m", "google.agents.cli.main", *args]
    try:
        _run_saved_config_subprocess(cmd)
    except subprocess.CalledProcessError as e:
        raise click.exceptions.Exit(e.returncode) from e


def _run_saved_config_subprocess(cmd: list[str]) -> None:
    logging.debug("Executing command: %s", shlex.join(cmd))
    # Prevent infinite recursion when the child enhance command checks saved config.
    env = os.environ.copy()
    env[_ENV_USING_SAVED_CONFIG] = "1"
    run_resolved(cmd, check=True, env=env)


def display_base_template_selection(current_base: str) -> str:
    """Display available base templates and prompt for selection."""
    agents = get_available_agents()

    if not agents:
        raise click.ClickException("No base templates available")

    console.print()
    console.print("🔧 [bold]Base Template Selection[/bold]")
    console.print()
    console.print(f"Your project currently inherits from: [cyan]{current_base}[/cyan]")
    console.print("Available base templates:")

    # Create a mapping of choices to agent names
    template_choices = {}
    choice_num = 1
    current_choice = None

    for agent in agents.values():
        template_choices[choice_num] = agent["name"]
        if agent["name"] == current_base:
            console.print(
                f"  {choice_num}. [bold cyan]{agent['name']}[/]"
                f" [dim]{agent['description']}[/]"
                "  [dim cyan](current)[/]"
            )
            current_choice = choice_num
        else:
            console.print(
                f"  [dim]{choice_num}. {agent['name']} - {agent['description']}[/]"
            )
        choice_num += 1

    if current_choice is None:
        current_choice = 1

    console.print()
    choice = IntPrompt.ask(
        "Select base template", default=current_choice, show_default=True
    )

    if choice in template_choices:
        return template_choices[choice]
    else:
        raise ValueError(f"Invalid base template selection: {choice}")


def display_agent_directory_selection(
    current_dir: pathlib.Path,
    detected_directory: str,
    language: str,
) -> str:
    """Display available directories and prompt for agent directory selection."""
    while True:
        agent_file_hint = get_language_config(language).get("agent_file")
        console.print()
        console.print("📁 [bold]Agent Directory Selection[/bold]")
        console.print()
        console.print("Your project needs an agent directory containing:")
        console.print(
            f"  • [cyan]{agent_file_hint}[/cyan] file with root agent defined, or"
        )
        console.print("  • [cyan]root_agent.yaml[/cyan] (YAML config agent)")
        console.print()
        console.print("Choose where your agent code is located:")

        # Get all directories in the current path (excluding hidden and common non-agent dirs)
        available_dirs = [
            item.name
            for item in current_dir.iterdir()
            if (
                item.is_dir()
                and not item.name.startswith(".")
                and item.name not in NON_AGENT_DIRS
            )
        ]

        # Sort directories and create choices
        available_dirs.sort()

        directory_choices = {}
        choice_num = 1
        default_choice = None

        # Only include the detected directory if it actually exists
        if detected_directory in available_dirs:
            directory_choices[choice_num] = detected_directory
            current_indicator = (
                " (detected)" if detected_directory != "app" else " (default)"
            )
            console.print(
                f"  {choice_num}. [bold]{detected_directory}[/]{current_indicator}"
            )
            default_choice = choice_num
            choice_num += 1
            # Remove from available_dirs to avoid duplication
            available_dirs.remove(detected_directory)

        # Add other available directories
        for dir_name in available_dirs:
            directory_choices[choice_num] = dir_name
            # Check if this directory might contain agent code
            hint = get_agent_file_hint(current_dir / dir_name)
            console.print(f"  {choice_num}. [bold]{dir_name}[/]{hint}")
            if (
                default_choice is None
            ):  # If no detected directory exists, use first available as default
                default_choice = choice_num
            choice_num += 1

        # Add option for custom directory
        custom_choice = choice_num
        directory_choices[custom_choice] = "__custom__"
        console.print(f"  {custom_choice}. [bold]Enter custom directory name[/]")

        # If no directories found and no default set, default to custom option
        if default_choice is None:
            default_choice = custom_choice

        console.print()
        choice = IntPrompt.ask(
            "Select agent directory", default=default_choice, show_default=True
        )

        if choice in directory_choices:
            selected = directory_choices[choice]
            if selected == "__custom__":
                console.print()
                while True:
                    custom_dir = Prompt.ask(
                        "Enter custom agent directory name", default=detected_directory
                    )
                    try:
                        validate_agent_directory_name(custom_dir, language=language)
                        return custom_dir
                    except ValueError as e:
                        console.print(f"[bold red]Error:[/] {e}", style="bold red")
                        console.print("Please try again with a valid directory name.")
            else:
                # Validate existing directory selection as well
                try:
                    validate_agent_directory_name(selected, language=language)
                    return selected
                except ValueError as e:
                    console.print(f"[bold red]Error:[/] {e}", style="bold red")
                    console.print(
                        "This directory cannot be used as an agent directory. Please select another option."
                    )
                    console.print()
                    # Continue the loop to re-prompt without recursion
                    continue
        else:
            console.print(
                f"[bold red]Error:[/] Invalid selection: {choice}", style="bold red"
            )
            console.print("Please choose a valid option from the list.")
            console.print()
            # Continue the loop to re-prompt without recursion
            continue


def _build_enhance_create_args(
    project_config: ProjectConfig,
    cli_overrides: dict[str, Any] | None = None,
) -> list[str]:
    """Build CLI args for create command from project config and enhance overrides.

    Merges saved metadata with any CLI overrides provided by the user.

    Args:
        project_config: The saved ProjectConfig object
        cli_overrides: CLI args from the enhance command to merge in

    Returns:
        List of CLI arguments for the create command
    """
    # Start with metadata-based args
    args = metadata_to_cli_args(project_config)

    if not cli_overrides:
        return args

    # Merge CLI overrides (these take precedence over saved config).
    # ``deployment_target`` is exempt from the skip-sentinel check because
    # users legitimately switch targets via ``enhance --deployment-target X``
    # and the value happens to share a name with sentinel-skip patterns
    # used elsewhere (e.g. "none", "skip"). ``agent_gateway`` is exempt
    # because it is tri-state: False means "turn it off", not "unset".
    for key, value in cli_overrides.items():
        if (
            key != "deployment_target"
            and key != "agent_gateway"
            and _should_skip_config_value(value)
        ):
            continue

        # base_template maps to --template in the create command
        if key == "base_template":
            arg_name = "--template"
        else:
            arg_name = f"--{key.replace('_', '-')}"

        # Remove existing arg if present (to override)
        while arg_name in args:
            i = args.index(arg_name)
            # Remove the arg name
            args.pop(i)
            # If it had a value (i.e., the next item is not a flag), remove that too
            if i < len(args) and not args[i].startswith("--"):
                args.pop(i)

        # Add the override
        if value is True:
            args.append(arg_name)
        elif value is False:
            # Only reachable for tri-state flags, which all declare a --no- form.
            args.append(f"--no-{key.replace('_', '-')}")
        elif value is not None:
            args.extend([arg_name, str(value)])

    return args


def _stale_manifest_keys_for_target(
    cli_overrides: dict[str, Any],
    project_config: ProjectConfig,
    rendered_session_type: str | None,
) -> list[str]:
    """Return manifest keys that should be removed for the resolved target.

    agent_runtime handles sessions through Gemini platform internally unless the
    template opted into ``agent_runtime_session_types`` (in which case the new
    template's manifest records a concrete session type). cloud_run and gke
    both consume session_type in their templates, so the value must carry
    through for them.
    """
    effective_deployment = cli_overrides.get(
        "deployment_target",
        project_config.deployment_target,
    )
    if effective_deployment == "agent_runtime" and rendered_session_type in (
        None,
        "none",
    ):
        return ["session_type"]
    return []


def _backfill_create_params_from_config(
    current_dir: pathlib.Path,
    cli_params: dict[str, Any],
) -> dict[str, Any]:
    """Merge CLI create_params with saved project config, filling in gaps.

    Args:
        current_dir: Project directory to read config from
        cli_params: Create param names to CLI-provided values (None if not provided)

    Returns:
        Dict with None values filled from saved create_params. CLI values
        always take precedence.
    """
    config = find_project_config(current_dir)
    if not config:
        return cli_params

    saved = config.create_params
    if not saved:
        return cli_params

    result = cli_params.copy()
    for key in result:
        if result[key] is None and key in saved and saved[key] is not None:
            # "none"/"skip" are sentinel values, except for deployment_target
            if key != "deployment_target" and _should_skip_config_value(saved[key]):
                continue
            result[key] = saved[key]

    return result


def _run_smart_merge(
    *,
    project_dir: pathlib.Path,
    project_config: ProjectConfig,
    cli_overrides: dict[str, Any] | None,
    mode: InteractionMode,
    dry_run: bool,
    prefer_new: bool = False,
    migrated_base_template: str | None = None,
) -> bool:
    """Run smart-merge using 3-way comparison.

    Generates the "old" template (what was originally generated) and the "new"
    template (with enhance params), then does a 3-way comparison to only
    overwrite files the user hasn't modified.

    Args:
        project_dir: Path to the current project
        project_config: Saved ProjectConfig object from metadata
        cli_overrides: CLI arguments from the enhance command
        mode: Interaction mode controlling backup, confirm and conflict prompts
        dry_run: If True, preview changes without applying
        prefer_new: If True, resolve conflicts in favor of new template
        migrated_base_template: Resolved ``adk@<name>`` URL or moved template spec
            to record once applied

    Returns:
        True if smart-merge completed successfully, False otherwise
    """
    project_name = project_config.project_name or fallback_project_name(project_dir)
    agent_directory_override = (
        cli_overrides.get("agent_directory") if cli_overrides else None
    )
    agent_directory = agent_directory_override or project_config.agent_directory
    language = project_config.language

    # Build args for the "old" template (original generation params)
    old_args = with_bq_writer(
        metadata_to_cli_args(project_config), project_dir, agent_directory
    )

    # Build args for the "new" template (with enhance overrides merged)
    new_args = with_bq_writer(
        _build_enhance_create_args(project_config, cli_overrides),
        project_dir,
        agent_directory,
    )

    has_remote_template = bool(
        project_config.base_template
        and remote_template.parse_agent_spec(project_config.base_template)
    )
    old_pinned_sha = (
        project_config.base_template_sha or None
        if _remote_git.ENFORCE_SHA_PIN and has_remote_template
        else None
    )
    template_overridden = bool(
        cli_overrides
        and cli_overrides.get("base_template")
        and cli_overrides["base_template"] != project_config.base_template
    )
    new_pinned_sha = None if template_overridden else old_pinned_sha

    # -- Pre-apply hook: back up the project before writing changes ----------
    backup_hook = make_backup_pre_apply_hook(
        console=console,
        mode=mode,
    )

    rendered_session_type: str | None = None
    rendered_base_template_sha: str | None = None

    def _capture_rendered_manifest(new_template_dir: pathlib.Path) -> None:
        nonlocal rendered_session_type, rendered_base_template_sha
        if not has_manifest(new_template_dir):
            return
        rendered = find_project_config(new_template_dir)
        if rendered is not None:
            rendered_session_type = rendered.session_type
            rendered_base_template_sha = rendered.base_template_sha

    # -- Post-apply hook: update manifest with new config --------------------
    def _update_metadata(
        proj_dir: pathlib.Path, lang: str, *, stamp_version: bool = True
    ) -> None:
        metadata_updates: dict[str, Any] = {}
        stale_keys: list[str] = []
        # Without overrides only a migrated base_template is recorded; target-
        # derived stale keys would otherwise rewrite every agent_runtime manifest.
        if cli_overrides:
            metadata_updates = _metadata_updates_from_overrides(cli_overrides)
            effective_deployment = cli_overrides.get(
                "deployment_target", project_config.deployment_target
            )
            keeps_session_type = effective_deployment in ("cloud_run", "gke") or (
                effective_deployment == "agent_runtime"
                and rendered_session_type not in (None, "none")
            )
            if "session_type" in metadata_updates and not keeps_session_type:
                # create renders in-memory sessions outside cloud_run/gke; record
                # that so later runs don't replay (and re-warn about) the ignored value.
                metadata_updates["session_type"] = "in_memory"
            stale_keys = _stale_manifest_keys_for_target(
                cli_overrides,
                project_config,
                rendered_session_type=rendered_session_type,
            )
        region = cli_overrides.get("region") if cli_overrides else None
        base_template_override = (
            cli_overrides.get("base_template") if cli_overrides else None
        )
        base_template_update = (
            base_template_override
            if base_template_override
            and base_template_override != project_config.base_template
            else migrated_base_template
        )
        if migrated_base_template or template_overridden:
            # Clear any on-disk SHA; migration cleared base_template_sha in memory.
            sha_update: str | None = rendered_base_template_sha or (
                "" if project_config.base_template_sha or migrated_base_template else None
            )
        else:
            sha_update = (
                rendered_base_template_sha
                if rendered_base_template_sha
                and rendered_base_template_sha != project_config.base_template_sha
                else None
            )
        if not (
            metadata_updates
            or stale_keys
            or agent_directory_override
            or base_template_update
            or region
            or sha_update is not None
        ):
            return
        if update_acli_metadata(
            proj_dir,
            metadata_updates,
            acli_version=get_current_version() if stamp_version else None,
            remove_keys=stale_keys or None,
            agent_directory=agent_directory_override,
            base_template=base_template_update,
            base_template_sha=sha_update,
            region=region,
        ):
            console.print(
                f"Recorded changes to {manifest_relpath_for_project(proj_dir)}."
            )

    def _update_metadata_only(proj_dir: pathlib.Path, lang: str) -> None:
        _update_metadata(proj_dir, lang, stamp_version=False)

    result = run_three_way_merge(
        project_dir=project_dir,
        project_name=project_name,
        agent_directory=agent_directory,
        language=language,
        old_args=old_args,
        new_args=new_args,
        old_pinned_sha=old_pinned_sha,
        new_pinned_sha=new_pinned_sha,
        mode=mode,
        dry_run=dry_run,
        prefer_new=prefer_new,
        operation_label="enhancement",
        pre_apply_hook=backup_hook,
        post_apply_hook=_update_metadata,
        post_apply_no_changes_hook=_update_metadata_only,
        rendered_manifest_hook=_capture_rendered_manifest,
    )
    return result is MergeResult.DONE


def _reject_legacy_name_short_flag(
    ctx: click.Context, _param: click.Parameter, value: str | None
) -> None:
    if value is not None:
        raise click.UsageError(
            "`-n` was removed from `scaffold enhance --name` "
            "(`-n` is reserved for counts). Use `--name` instead.",
            ctx=ctx,
        )


@click.command()
@click.pass_context
@click.argument(
    "template_path",
    type=click.Path(path_type=pathlib.Path),
    default=".",
    required=False,
)
@directory_option(
    help="Target project directory to enhance (defaults to current directory)."
)
@click.option(
    "--name",
    help="Project name for templating (defaults to current directory name)",
)
@click.option(
    "-n",
    "legacy_name_short",
    cls=RemovedOption,
    default=None,
    hidden=True,
    expose_value=False,
    callback=_reject_legacy_name_short_flag,
    help="Removed: use --name instead.",
)
@shared_template_options
@click.option(
    "--adk",
    is_flag=True,
    help="Shortcut for --base-template adk_python",
    default=False,
)
@click.option(
    "--force",
    is_flag=True,
    help="Force overwrite all files (skip smart-merge comparison)",
    default=False,
)
@click.option(
    "--dry-run",
    "--dryrun",
    is_flag=True,
    help="Preview changes without applying them (requires saved metadata)",
    default=False,
)
@click.option(
    "--prefer-new",
    is_flag=True,
    help="Resolve conflicts in favor of the new template version",
    default=False,
)
@click.option(
    "--from-adk-project",
    is_flag=True,
    help=(
        "Only write agents-cli-manifest.yaml for an existing ADK project, "
        "detecting its name, language and agent directory; renders no template"
    ),
    default=False,
)
@click.option(
    "--skip-welcome",
    is_flag=True,
    hidden=True,
    help="Skip the welcome banner (used by nested commands)",
    default=False,
)
def enhance(
    ctx: click.Context,
    template_path: pathlib.Path,
    *,
    directory: pathlib.Path | None = None,
    name: str | None,
    deployment_target: str | None,
    cicd_runner: str | None,
    prototype: bool,
    session_type: str | None,
    debug: bool,
    auto_approve: bool,
    interactive: bool,
    region: str,
    skip_checks: bool,
    skip_deps: bool,
    agent_garden: bool,
    base_template: str | None,
    adk: bool,
    force: bool,
    dry_run: bool,
    prefer_new: bool,
    from_adk_project: bool,
    agent_directory: str | None,
    skip_welcome: bool = False,
    bq_analytics: bool | None = None,
    memory_bank: bool = False,
    agent_gateway: bool | None = None,
    agent_runtime_identity_default: str | None = None,
    cloud_run_identity_default: str | None = None,
    agent_guidance_filename: str = "GEMINI.md",
) -> None:
    """Enhance your existing project with deployment, CI/CD, or RAG scaffolding.

    Applies a template in-place, adding infrastructure files without touching
    your agent logic. Enhances the current directory unless -C/--directory is
    passed.

    TEMPLATE_PATH says which template to apply, not which project to enhance.
    It defaults to the current directory, which re-renders the scaffolding from
    the base template and puts your files back on top.

    If the project has an agents-cli-manifest.yaml, the template recorded there
    is re-applied and TEMPLATE_PATH is ignored. Pass a local directory or a
    remote spec (org/repo@tag) for a project agents-cli did not create. Your
    files the template replaces, such as pyproject.toml, are moved to
    .agents-cli-original/ so you can port them; the rest stay where they are.

    --base-template is separate. It names a base template this CLI ships, which
    sits underneath whatever TEMPLATE_PATH supplies.

    --from-adk-project renders nothing: it only writes a minimal
    agents-cli-manifest.yaml for an ADK project agents-cli did not create, so
    commands like eval and info can find it. Add deployment later with
    --deployment-target.

    Use --dry-run to preview changes before applying them.
    """
    with preserve_cwd() as caller_cwd:
        if directory is not None:
            # Resolve a local positional TEMPLATE_PATH relative to the caller's cwd
            # before changing into the target project directory.
            if template_path != pathlib.Path(".") and not template_path.is_absolute():
                caller_template = caller_cwd / template_path
                if caller_template.is_dir():
                    template_path = caller_template.resolve()
            os.chdir(directory.resolve())
        _run_enhance(
            ctx,
            template_path,
            name=name,
            deployment_target=deployment_target,
            cicd_runner=cicd_runner,
            prototype=prototype,
            session_type=session_type,
            debug=debug,
            auto_approve=auto_approve,
            interactive=interactive,
            region=region,
            skip_checks=skip_checks,
            skip_deps=skip_deps,
            agent_garden=agent_garden,
            base_template=base_template,
            adk=adk,
            force=force,
            dry_run=dry_run,
            prefer_new=prefer_new,
            from_adk_project=from_adk_project,
            agent_directory=agent_directory,
            skip_welcome=skip_welcome,
            bq_analytics=bq_analytics,
            memory_bank=memory_bank,
            agent_gateway=agent_gateway,
            agent_runtime_identity_default=agent_runtime_identity_default,
            cloud_run_identity_default=cloud_run_identity_default,
            agent_guidance_filename=agent_guidance_filename,
        )


def _run_enhance(
    ctx: click.Context,
    template_path: pathlib.Path,
    *,
    name: str | None,
    deployment_target: str | None,
    cicd_runner: str | None,
    prototype: bool,
    session_type: str | None,
    debug: bool,
    auto_approve: bool,
    interactive: bool,
    region: str,
    skip_checks: bool,
    skip_deps: bool,
    agent_garden: bool,
    base_template: str | None,
    adk: bool,
    force: bool,
    dry_run: bool,
    prefer_new: bool,
    from_adk_project: bool,
    agent_directory: str | None,
    skip_welcome: bool = False,
    bq_analytics: bool | None = None,
    memory_bank: bool = False,
    agent_gateway: bool | None = None,
    agent_runtime_identity_default: str | None = None,
    cloud_run_identity_default: str | None = None,
    agent_guidance_filename: str = "GEMINI.md",
) -> None:
    # Setup debug logging if enabled
    if debug:
        configure_logging(logging.DEBUG)
        console.print("> Debug mode enabled")
        logging.debug("Starting enhance command in debug mode")

    if dry_run and force:
        raise click.UsageError("--dry-run is not compatible with --force mode.")

    if from_adk_project:
        _enhance_from_adk_project(
            ctx,
            template_path=template_path,
            name=name,
            agent_directory=agent_directory,
            region=region,
            force=force,
            dry_run=dry_run,
            mode=InteractionMode(interactive=interactive, auto_approve=auto_approve),
        )
        return

    # Display welcome banner for enhance command (unless skipped by nested command)
    if not skip_welcome:
        display_welcome_banner(enhance_mode=True, quiet=auto_approve)

    mode = InteractionMode(interactive=interactive, auto_approve=auto_approve)

    # Check for saved config and offer to reuse it
    # This handles both version locking AND reusing previous settings
    current_dir = pathlib.Path.cwd()

    # Build CLI overrides from explicitly provided args to pass through
    cli_override_args: dict[str, Any] = {}
    if cicd_runner:
        cli_override_args["cicd_runner"] = cicd_runner
    if deployment_target:
        cli_override_args["deployment_target"] = deployment_target
    if session_type:
        cli_override_args["session_type"] = session_type
    if base_template:
        cli_override_args["base_template"] = base_template
    if agent_directory:
        cli_override_args["agent_directory"] = agent_directory
    if prototype:
        cli_override_args["prototype"] = prototype
    if agent_guidance_filename != "GEMINI.md":
        cli_override_args["agent_guidance_filename"] = agent_guidance_filename
    if agent_gateway is not None:
        cli_override_args["agent_gateway"] = agent_gateway
    if agent_runtime_identity_default:
        cli_override_args["agent_runtime_identity_default"] = (
            agent_runtime_identity_default
        )
    # --region has a default, so only an explicit one may override the recorded region.
    if ctx.get_parameter_source("region") == ParameterSource.COMMANDLINE:
        cli_override_args["region"] = region
    if cloud_run_identity_default:
        cli_override_args["cloud_run_identity_default"] = cloud_run_identity_default

    # Smart-merge is the default when saved config exists (unless --force).
    # Skip if running in subprocess with saved config (subprocess re-execution
    # replays the same params, so smart-merge would compare identical templates).
    is_saved_config_subprocess = os.environ.get(_ENV_USING_SAVED_CONFIG) == "1"
    has_cli_overrides = any(
        k == "deployment_target"
        or k == "agent_gateway"
        or not _should_skip_config_value(v)
        for k, v in cli_override_args.items()
    )

    # Before the saved-config replay and smart-merge, which re-apply the
    # recorded template and would otherwise ignore a typed adk@ silently.
    template_spec = _template_spec(template_path)
    adk_shortcut.reject_adk_shortcut(template_spec)

    if base_template and not validate_base_template(base_template):
        adk_shortcut.reject_adk_shortcut(base_template)
        hint = (
            f"  To apply a fetched template, pass it positionally: agents-cli scaffold enhance {base_template}"
            if remote_template.is_template_spec(base_template)
            else f"  Available: {', '.join(get_available_base_templates())}"
        )
        raise click.ClickException(
            f"--base-template takes a template this CLI ships, not '{base_template}'.\n{hint}"
        )
    if base_template:
        base_template = resolve_agent_alias(base_template)
        cli_override_args["base_template"] = base_template

    # Resolve a recorded adk@<name>, or a template that moved to the extensions
    # repo, in memory; it reaches the manifest only once applied, or before the
    # saved-config subprocess. Skip it when --force
    # applies a template the user named: the recorded one goes unused and may
    # be a removed recipe.
    replaces_recorded_template = (
        force
        and not is_saved_config_subprocess
        and (template_path != pathlib.Path(".") or bool(base_template) or adk)
    )
    project_config = find_project_config(current_dir)
    recorded_template = project_config.base_template if project_config else None
    migrated_base_template: str | None = None
    moved_template: str | None = None
    if project_config and not replaces_recorded_template:
        resolved_shortcut = adk_shortcut.resolve_recorded_adk_shortcut(
            project_config.base_template
        )
        if not resolved_shortcut:
            moved_template = _moved_recorded_template(project_config.base_template)
        migrated_base_template = resolved_shortcut or moved_template
        if migrated_base_template:
            project_config.base_template = migrated_base_template
            project_config.base_template_sha = ""

    if not force and not is_saved_config_subprocess:
        if project_config:
            # Determine overrides source: CLI flags or interactive customize
            overrides: dict[str, Any] | None = None
            if has_cli_overrides:
                overrides = cli_override_args
            elif interactive:
                # Show saved config, prompt y/customize
                saved_config_result = check_and_execute_with_saved_config(
                    project_dir=current_dir,
                    mode=mode,
                    cli_overrides=cli_override_args,
                    dry_run=dry_run,
                    migrated_base_template=migrated_base_template,
                )
                if saved_config_result is True:
                    return  # "y" → subprocess executed
                elif isinstance(saved_config_result, dict):
                    overrides = saved_config_result
                    # Even if no overrides (user kept all defaults), run
                    # smart-merge so the file comparison is displayed.
                # saved_config_result is False → no saved config (shouldn't happen
                # since we already checked project_config above)
            else:
                # auto_approve with no CLI overrides
                if dry_run:
                    # Can't do anything non-interactively without overrides
                    raise click.UsageError(
                        "--dry-run requires specifying what to change "
                        "(e.g. --deployment-target cloud_run) or interactive customization."
                    )
                # Use saved config subprocess
                if check_and_execute_with_saved_config(
                    project_dir=current_dir,
                    mode=mode,
                    cli_overrides=cli_override_args,
                    migrated_base_template=migrated_base_template,
                ):
                    return

            # Run smart-merge: with overrides if provided, or same-config
            # comparison if user kept all defaults (overrides is empty dict)
            effective_overrides = overrides if overrides else None
            if has_cli_overrides and recorded_template and moved_template:
                # The saved-config step, which warns on its own path, didn't run.
                warn_template_moved(recorded_template, moved_template)
            if _run_smart_merge(
                project_dir=current_dir,
                project_config=project_config,
                cli_overrides=effective_overrides,
                mode=mode,
                dry_run=dry_run,
                prefer_new=prefer_new,
                migrated_base_template=migrated_base_template,
            ):
                return
            # If smart-merge returned False, fall through to brute-force
            logging.warning("Smart-merge failed, falling back to standard mode.")
        elif dry_run:
            raise click.UsageError(
                "--dry-run requires saved project metadata "
                "(agents-cli-manifest.yaml file)."
            )
        elif has_cli_overrides:
            console.print(
                "[dim]No agents-cli manifest found - moving your files the "
                "template replaces to .agents-cli-original/.[/dim]"
            )
    else:
        # --force or subprocess re-execution
        if (
            not is_saved_config_subprocess
            and not replaces_recorded_template
            and not interactive
        ):
            # --force: try saved config subprocess
            if (
                check_and_execute_with_saved_config(
                    project_dir=current_dir,
                    mode=mode,
                    cli_overrides=cli_override_args,
                    force=force,
                    migrated_base_template=migrated_base_template,
                )
                is True
            ):
                return
        elif (
            not is_saved_config_subprocess
            and interactive
            and recorded_template
            and moved_template
        ):
            warn_template_moved(recorded_template, moved_template)
        elif is_saved_config_subprocess and not force:
            # Subprocess re-execution without --force: route through smart-merge
            # so file changes are displayed and confirmation is asked
            if project_config:
                if _run_smart_merge(
                    project_dir=current_dir,
                    project_config=project_config,
                    cli_overrides=None,
                    mode=mode,
                    dry_run=False,
                    prefer_new=prefer_new,
                    migrated_base_template=migrated_base_template,
                ):
                    return

    # Default cicd_runner to "skip" for non-interactive invocation
    if not interactive and not cicd_runner:
        if auto_approve:
            logging.warning(
                "--cicd-runner not specified with --auto-approve. "
                "Defaulting to 'skip'. Use --cicd-runner to configure CI/CD."
            )
        cicd_runner = "skip"

    # Handle --adk shortcut
    if adk:
        if base_template:
            raise click.ClickException(
                "Cannot use --adk with --base-template. Use one or the other."
            )
        base_template = DEFAULT_BASE_TEMPLATE

    # Resolve base template aliases (backwards compatibility)
    base_template = resolve_agent_alias(base_template)

    # Determine project name
    if name:
        project_name = name
    else:
        # Use current directory name as default
        current_dir = pathlib.Path.cwd()
        project_name = fallback_project_name(current_dir)
        console.print(
            f"Using current directory name as project name: {project_name}", style="dim"
        )

    # Show confirmation prompt for enhancement only in interactive mode
    if interactive:
        current_dir = pathlib.Path.cwd()
        console.print()
        console.print(
            "🚀 [blue]Ready to enhance your project with deployment capabilities[/blue]"
        )
        console.print(f"📂 {current_dir}")
        console.print()
        console.print("[bold]What will happen:[/bold]")
        console.print("• New template files will be added to this directory")
        console.print("• Your existing files will be preserved")
        console.print("• A backup will be created in ~/.agents-cli/backups/")
        console.print()

        if not click.confirm(
            f"Continue with enhancement? {click.style('[Y/n]: ', fg='blue', bold=True)}",
            default=True,
            show_default=False,
        ):
            console.print("✋ [yellow]Enhancement cancelled.[/yellow]")
            return
        console.print()

    # Determine agent specification based on template_path
    if template_path == pathlib.Path("."):
        agent_spec = "local@."
    elif template_path.is_dir():
        # Other local directory
        agent_spec = f"local@{template_path.resolve()}"
    else:
        # Assume it's an agent name or remote spec
        agent_spec = template_spec

    # Show base template inheritance info early for local projects
    if agent_spec.startswith("local@"):
        from ..utils.remote_template import (
            get_base_template_name,
            load_remote_template_config,
        )

        # Prepare CLI overrides for base template and agent directory
        cli_overrides: dict[str, Any] = {}
        if base_template:
            cli_overrides["base_template"] = base_template
        if agent_directory:
            cli_overrides["settings"] = cli_overrides.get("settings", {})
            cli_overrides["settings"]["agent_directory"] = agent_directory

        # Inheritance info comes from the template being applied: the current
        # directory for `local@.`, otherwise the template directory.
        template_dir = template_path.resolve()
        source_config = load_remote_template_config(template_dir, cli_overrides)
        original_base_template_name = get_base_template_name(source_config)

        # Interactive base template selection if not provided via CLI and in interactive mode
        if not base_template and interactive:
            selected_base_template = display_base_template_selection(
                original_base_template_name
            )
            # Always set base_template to the selected value (even if unchanged)
            base_template = selected_base_template
            if selected_base_template != original_base_template_name:
                # Update CLI overrides with the selected base template
                cli_overrides["base_template"] = selected_base_template
                # Preserve agent_directory override if it was set
                if agent_directory:
                    cli_overrides["settings"] = cli_overrides.get("settings", {})
                    cli_overrides["settings"]["agent_directory"] = agent_directory
                console.print(
                    f"✅ Selected base template: [cyan]{selected_base_template}[/cyan]"
                )
                console.print()
        elif not base_template and agent_spec == "local@.":
            if remote_template.is_template_spec(original_base_template_name):
                # The manifest records the remote source rather than a bundled
                # base layer, so pick a bundled base for local@. to render offline.
                base_template = _fallback_base_template(project_config, source_config)
                cli_overrides["base_template"] = base_template
            else:
                base_template = original_base_template_name

        # Reload config with potential base template override
        if cli_overrides.get("base_template"):
            source_config = load_remote_template_config(template_dir, cli_overrides)

        base_template_name = get_base_template_name(source_config)

        # Show current inheritance info
        if interactive or base_template or agent_spec != "local@.":
            console.print()
            console.print(
                f"Template inherits from base: [cyan][link=https://github.com/google/agents-cli/tree/main/agents/{base_template_name}]{base_template_name}[/link][/cyan]"
            )
            console.print()

    # Validate project structure when using current directory template
    final_agent_directory = ""
    if agent_spec == "local@.":
        current_dir = pathlib.Path.cwd()

        # load_remote_template_config already rejected supported-language conflicts.
        acli_config = find_project_config(current_dir)
        project_language = (
            acli_config.raw_language if acli_config else None
        ) or _language_from_base_template(base_template)
        if project_language is None:
            if not acli_config:
                console.print(
                    "[dim]No saved metadata found - defaulting to Python as project "
                    "language.[/dim]"
                )
            project_language = "python"

        # Determine agent directory: CLI param > config detection > language default
        detected_agent_directory = get_language_config(project_language)[
            "default_agent_directory"
        ]
        if not agent_directory:  # Only try to detect if not provided via CLI
            # First check .acli.toml/pyproject.toml config
            config_agent_dir = acli_config.agent_directory if acli_config else None

            if config_agent_dir and isinstance(config_agent_dir, str):
                detected_agent_directory = config_agent_dir
            elif project_language == "python":
                # For Python, also try to detect from hatch config
                pyproject_path = current_dir / "pyproject.toml"
                if pyproject_path.exists():
                    try:
                        with open(pyproject_path, "rb") as f:
                            pyproject_data = tomllib.load(f)
                        packages = (
                            pyproject_data.get("tool", {})
                            .get("hatch", {})
                            .get("build", {})
                            .get("targets", {})
                            .get("wheel", {})
                            .get("packages", [])
                        )
                        if packages:
                            # Find the first package that isn't 'frontend'
                            for pkg in packages:
                                if isinstance(pkg, str) and pkg != "frontend":
                                    detected_agent_directory = pkg
                                    break
                    except Exception as e:
                        logging.debug("Could not auto-detect agent directory: %v", e)
                        pass  # Fall back to default

        # Interactive agent directory selection if not provided via CLI and in interactive mode
        if not agent_directory and interactive:
            selection_language = acli_config.language if acli_config else "python"
            selected_agent_directory = display_agent_directory_selection(
                current_dir, detected_agent_directory, selection_language
            )
            final_agent_directory = selected_agent_directory
            console.print(
                f"✅ Selected agent directory: [cyan]{selected_agent_directory}[/cyan]"
            )
            console.print()
        else:
            final_agent_directory = agent_directory or detected_agent_directory

        # Show info about agent directory selection
        if agent_directory:
            console.print(
                f"ℹ️  Using CLI-specified agent directory: [cyan]{agent_directory}[/cyan]"
            )
        elif detected_agent_directory != "app":
            console.print(
                f"ℹ️  Auto-detected agent directory: [cyan]{detected_agent_directory}[/cyan]"
            )

        agent_folder = current_dir / final_agent_directory

        if not agent_folder.exists() or not agent_folder.is_dir():
            console.print()
            console.print(
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
            )
            console.print("⚠️  [bold yellow]PROJECT STRUCTURE WARNING[/bold yellow] ⚠️")
            console.print(
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
            )
            console.print()
            console.print(
                f"❌ [bold red]Missing:[/bold red] agent directory [cyan]{final_agent_directory}/[/cyan] not found in {current_dir}"
            )
            console.print()
            console.print(
                f"The enhance command can still proceed, but for best compatibility"
                f" your agent code should live in {final_agent_directory}/."
            )
            console.print()

            # Ask for confirmation after showing the structure warning
            console.print("💡 Options:")
            console.print(
                f"   • Create {final_agent_directory}/ and move your agent code there"
            )
            if final_agent_directory == "app":
                console.print(
                    "   • Use [cyan]--agent-directory <custom_name>[/cyan] if your agent code is in a different directory"
                )
            else:
                console.print(
                    "   • Use [cyan]--agent-directory <custom_name>[/cyan] to specify your existing agent directory"
                )
            console.print()

            if interactive:
                if not click.confirm(
                    f"Continue with enhancement despite missing {final_agent_directory}/?",
                    default=True,
                ):
                    console.print("✋ [yellow]Enhancement cancelled.[/yellow]")
                    return
        else:
            language = project_language
            lang_config = get_language_config(language)
            required_var = lang_config.get("agent_variable", "root_agent")

            # Find agent file using shared utility
            agent_file = find_agent_file(current_dir, language, final_agent_directory)

            if agent_file and agent_file.name == "root_agent.yaml":
                # YAML config agent detected
                console.print(
                    f"✅ Found [cyan]{agent_file.relative_to(current_dir).as_posix()}[/cyan] (YAML config agent)"
                )
                console.print(
                    "   An agent.py shim will be generated automatically for deployment compatibility."
                )
                console.print(
                    "   📖 Learn more: [cyan][link=https://google.github.io/adk-docs/agents/agent-config/]ADK Agent Config guide[/link][/cyan]"
                )
            elif agent_file:
                # Agent file found
                console.print(
                    f"✅ Found [cyan]{agent_file.relative_to(current_dir).as_posix()}[/cyan]"
                )

                # Validate the agent file contains the required variable
                is_valid, error_msg = validate_agent_file(agent_file, language)
                if is_valid:
                    console.print(
                        f"✅ Found '{required_var}' definition in {agent_file.name}"
                    )
                else:
                    logging.warning("%s", error_msg)
                    console.print(
                        "   This variable should contain your main agent instance for deployment."
                    )
                    console.print(
                        f"   Example: [cyan]{required_var} = YourAgentClass()[/cyan]"
                    )
                    console.print(
                        "   📖 Learn more: [cyan][link=https://google.github.io/adk-docs/get-started/quickstart/#agentpy]ADK agent.py guide[/link][/cyan]"
                    )
                    console.print()
                    if interactive:
                        if not click.confirm(
                            f"Continue enhancement? (You can add '{required_var}' later)",
                            default=True,
                        ):
                            console.print("✋ [yellow]Enhancement cancelled.[/yellow]")
                            return
            else:
                # No agent file found - suggest creating one
                expected_file = lang_config.get("agent_file", "agent.py")
                logging.warning(
                    "%s not found in %s/", expected_file, final_agent_directory
                )
                console.print(
                    f"   Create {final_agent_directory}/{expected_file} with your agent logic"
                )
                if language == "python":
                    console.print(
                        f"   and define: [cyan]{required_var} = your_agent_instance[/cyan]"
                    )
                console.print()
                if interactive:
                    if not click.confirm(
                        f"Continue enhancement? (An example {expected_file} will be created for you)",
                        default=True,
                    ):
                        console.print("✋ [yellow]Enhancement cancelled.[/yellow]")
                        return

    # Prepare CLI overrides to pass to create command
    final_cli_overrides: dict[str, Any] = {}
    if base_template:
        final_cli_overrides["base_template"] = base_template

    # For current directory templates, ensure agent_directory is included in cli_overrides
    # final_agent_directory is set from interactive selection or CLI/detection
    if agent_spec == "local@." and final_agent_directory:
        final_cli_overrides["settings"] = final_cli_overrides.get("settings", {})
        final_cli_overrides["settings"]["agent_directory"] = final_agent_directory

    # Merge CLI params with saved config to avoid resetting params
    # not explicitly passed on the CLI (e.g. --session-type).
    effective_create_params = _backfill_create_params_from_config(
        pathlib.Path.cwd(),
        {
            "deployment_target": deployment_target,
            "cicd_runner": cicd_runner,
            "session_type": session_type,
            "agent_gateway": agent_gateway,
            "agent_runtime_identity_default": agent_runtime_identity_default,
            "cloud_run_identity_default": cloud_run_identity_default,
        },
    )

    # Read before the render: create rewrites the manifest in place.
    existing_config = find_project_config(pathlib.Path.cwd())
    preserved_sha = (
        existing_config.base_template_sha or None
        if existing_config
        and not replaces_recorded_template
        and not migrated_base_template
        else None
    )
    if replaces_recorded_template:
        recorded_base = (
            # create fetches the moved spec, so record that one.
            move_template_if_deprecated(agent_spec)
            if template_path != pathlib.Path(".")
            and remote_template.is_template_spec(agent_spec)
            else base_template
        )
    else:
        recorded_base = migrated_base_template or (
            existing_config.base_template if existing_config else None
        )

    invoke_pinned_sha = (
        preserved_sha
        if _remote_git.ENFORCE_SHA_PIN
        and preserved_sha
        and remote_template.parse_agent_spec(agent_spec)
        else None
    )

    create_agent_directory = (
        final_agent_directory if agent_spec == "local@." else agent_directory
    )

    # Call the create command with in-folder mode enabled
    ctx.invoke(
        create,
        project_name=project_name,
        agent=agent_spec,
        deployment_target=effective_create_params["deployment_target"],
        cicd_runner=effective_create_params["cicd_runner"],
        prototype=prototype,
        session_type=effective_create_params["session_type"],
        debug=debug,
        output_dir=None,  # Use current directory
        auto_approve=auto_approve,
        interactive=interactive,
        region=region,
        skip_checks=skip_checks,
        skip_deps=skip_deps,
        in_folder=True,  # Always use in-folder mode for enhance
        agent_directory=create_agent_directory,
        agent_garden=agent_garden,
        base_template=base_template,
        skip_welcome=True,  # Skip welcome message since enhance shows its own
        cli_overrides=final_cli_overrides if final_cli_overrides else None,
        bq_analytics=(
            bq_analytics
            if bq_analytics is not None
            else uses_legacy_bq_analytics(
                pathlib.Path.cwd() / (create_agent_directory or "app")
            )
        ),
        memory_bank=memory_bank,
        agent_gateway=effective_create_params["agent_gateway"],
        agent_runtime_identity_default=effective_create_params[
            "agent_runtime_identity_default"
        ],
        cloud_run_identity_default=effective_create_params["cloud_run_identity_default"],
        agent_guidance_filename=agent_guidance_filename,
        pinned_sha=invoke_pinned_sha,
    )

    # An in-folder render rewrites the manifest from the template it rendered,
    # which for a fetched template is a synthesized local name. The project came
    # from the recorded spec and still has to re-fetch it next time.
    if recorded_base and remote_template.is_template_spec(recorded_base):
        update_acli_metadata(
            pathlib.Path.cwd(),
            {},
            base_template=recorded_base,
            # local@. copies the old manifest back without fetching; clear the old SHA.
            base_template_sha=(
                "" if migrated_base_template and agent_spec == "local@." else None
            ),
        )
    elif replaces_recorded_template and recorded_base:
        # local@. copies the existing manifest back, so clear the replaced template's SHA.
        update_acli_metadata(
            pathlib.Path.cwd(),
            {},
            base_template=recorded_base,
            base_template_sha="",
        )


# Options that render a template, which --from-adk-project never does, mapped
# to the flag shown in the error.
_TEMPLATE_ONLY_OPTIONS = {
    "template_path": "TEMPLATE_PATH",
    "base_template": "--base-template",
    "adk": "--adk",
    "agent_garden": "--agent-garden",
    "deployment_target": "--deployment-target",
    "session_type": "--session-type",
    "cicd_runner": "--cicd-runner",
    "agent_gateway": "--agent-gateway/--no-agent-gateway",
    "agent_runtime_identity_default": "--agent-runtime-identity-default",
    "cloud_run_identity_default": "--cloud-run-identity-default",
    "prototype": "--prototype",
    "prefer_new": "--prefer-new",
    "agent_guidance_filename": "--agent-guidance-filename",
    "skip_checks": "--skip-checks",
    "skip_deps": "--skip-deps",
}


def _enhance_from_adk_project(
    ctx: click.Context,
    *,
    template_path: pathlib.Path,
    name: str | None,
    agent_directory: str | None,
    region: str,
    force: bool,
    dry_run: bool,
    mode: InteractionMode,
) -> None:
    """Write a minimal manifest for an ADK project agents-cli did not create."""
    rejected = [
        flag
        for param, flag in _TEMPLATE_ONLY_OPTIONS.items()
        if ctx.get_parameter_source(param) == ParameterSource.COMMANDLINE
        # An explicit `.` names the current project, as the docs' examples do.
        and not (param == "template_path" and template_path == pathlib.Path("."))
    ]
    if rejected:
        raise click.UsageError(
            f"--from-adk-project only writes agents-cli-manifest.yaml; it renders "
            f"no template, so {', '.join(rejected)} cannot be used with it.\n"
            "  It accepts --name, --agent-directory, --region, --dry-run, --force "
            "and --yes/--interactive.\n"
            "  Add deployment afterwards with: "
            "agents-cli scaffold enhance --deployment-target <target>"
        )

    project_dir = pathlib.Path.cwd()
    existing_manifest = resolve_manifest_path(project_dir)
    if existing_manifest is not None and not force and not dry_run:
        existing_label = existing_manifest.relative_to(project_dir).as_posix()
        raise click.ClickException(
            f"{existing_label} already exists in '{project_dir}'.\n"
            "  Pass --force to replace it, or run `agents-cli scaffold enhance` "
            "without --from-adk-project to re-apply the recorded template."
        )
    manifest_path = manifest_write_path(project_dir)
    manifest_label = manifest_path.relative_to(project_dir).as_posix()

    detected = detect_project(
        project_dir,
        agent_directory=agent_directory,
        choose_agent_directory=_prompt_agent_directory if mode.interactive else None,
    )
    try:
        validate_agent_directory_name(
            detected.agent_directory, language=detected.language
        )
    except ValueError as e:
        raise click.ClickException(str(e)) from e
    agent_file_display = detected.agent_file.relative_to(project_dir).as_posix()
    logging.info(
        "Detected a %s ADK project: agent in %s",
        get_language_config(detected.language)["display_name"],
        agent_file_display,
    )

    root_agent_name = _read_root_agent_name(detected.agent_file)
    if root_agent_name is None:
        logging.warning(
            "Could not read the root agent's name from %s; it will be derived "
            "from the project name.",
            agent_file_display,
        )
    # --region has a default; only an explicit one is worth recording.
    explicit_region = (
        region
        if ctx.get_parameter_source("region") == ParameterSource.COMMANDLINE
        else None
    )
    manifest = _render_minimal_manifest(
        detected,
        name=name or _detect_project_name(project_dir, detected.language),
        root_agent_name=root_agent_name,
        region=explicit_region,
    )

    console.print()
    console.print(f"[bold]{manifest_label}[/bold]")
    # Not console.print: Rich wraps long lines, which would break copied YAML.
    click.echo(manifest, nl=False)
    console.print()

    if dry_run:
        logging.info("Dry run: nothing written.")
        return

    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(manifest, encoding="utf-8")
    logging.info("Wrote %s", manifest_label)
    console.print()
    console.print("Next steps:")
    console.print("  • agents-cli info")
    console.print(
        "  • agents-cli eval run --dataset <path/to/dataset.json>   "
        "(needs an eval dataset; see the Evaluation guide)"
    )
    console.print(
        "  • agents-cli scaffold enhance --deployment-target <target>  to add deployment"
    )


def _prompt_agent_directory(directories: list[str]) -> str:
    """Ask which of several agent directories holds the root agent."""
    console.print()
    console.print("📁 [bold]Agent Directory Selection[/bold]")
    console.print()
    console.print("Several directories contain an agent. Choose the root agent:")
    for i, directory in enumerate(directories, start=1):
        console.print(f"  {i}. [bold]{directory}[/]")
    console.print()
    while True:
        choice = IntPrompt.ask("Select agent directory", default=1)
        if 1 <= choice <= len(directories):
            return directories[choice - 1]
        console.print(f"[bold red]Error:[/] Invalid selection: {choice}")


def _read_root_agent_name(agent_file: pathlib.Path) -> str | None:
    """The ADK name of the root agent defined in an ``agent.py``, if readable.

    Reads the ``name=`` keyword of the call assigned to ``root_agent``. Anything
    else (a root_agent.yaml, other languages, a name built at runtime, a syntax
    error) yields None, which leaves it out of the manifest so it is derived
    from the project name.
    """
    if agent_file.suffix != ".py":
        return None
    try:
        source = agent_file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        logging.debug("Could not read %s: %s", agent_file, e)
        return None
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError) as e:
        logging.debug("Could not parse %s: %s", agent_file, e)
        return None
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            if not any(
                isinstance(target, ast.Name) and target.id == "root_agent"
                for target in node.targets
            ):
                continue
            call = node.value
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "root_agent"
            and isinstance(node.value, ast.Call)
        ):
            call = node.value
        else:
            continue
        for keyword in call.keywords:
            if keyword.arg == "name" and isinstance(keyword.value, ast.Constant):
                value = keyword.value.value
                return value if isinstance(value, str) and value else None
    return None


def _detect_project_name(project_dir: pathlib.Path, language: str) -> str:
    """``[project].name`` from pyproject.toml for Python, else the directory name."""
    if language != "python":
        return project_dir.name
    pyproject = project_dir / "pyproject.toml"
    if not pyproject.is_file():
        return project_dir.name
    try:
        with open(pyproject, "rb") as f:
            project = tomllib.load(f).get("project")
    except (OSError, tomllib.TOMLDecodeError) as e:
        logging.warning(
            "Could not read %s (%s); using the directory name as the project name. "
            "Pass --name to set it.",
            pyproject,
            e,
        )
        return project_dir.name
    # The file is the user's: [project] may be missing or not a table.
    pyproject_name = project.get("name") if isinstance(project, dict) else None
    if isinstance(pyproject_name, str) and pyproject_name:
        return pyproject_name
    return project_dir.name


def _render_minimal_manifest(
    detected: DetectedProject,
    *,
    name: str,
    root_agent_name: str | None,
    region: str | None,
) -> str:
    """The ``agents-cli-manifest.yaml`` ``--from-adk-project`` writes.

    No deployment target, session type or CI/CD runner is recorded: those come
    with the files ``scaffold enhance --deployment-target ...`` renders, and
    recording them alone would make ``deploy`` fail in confusing ways.
    """
    data: dict[str, Any] = {"name": name, "agent_directory": detected.agent_directory}
    if region is not None:
        data["region"] = region
    data["language"] = detected.language
    # Without it ProjectConfig falls back to adk_python, so a later
    # `scaffold enhance --deployment-target` would render a Go project from
    # the Python template.
    data["base_template"] = _base_template_for_language(detected.language)
    # Assumed from the agent file: this mode only recognises ADK layouts.
    data["framework"] = DEFAULT_FRAMEWORK
    if root_agent_name:
        data["create_params"] = {"root_agent_name": root_agent_name}
    return yaml.safe_dump(data, default_flow_style=False, sort_keys=False)


def _template_spec(template_path: pathlib.Path) -> str:
    """TEMPLATE_PATH as typed.

    pathlib turns ``https://`` into ``https:/``, and ``/`` into ``\\`` on Windows.
    """
    return re.sub(r"^([a-zA-Z][\w+.-]+):/(?!/)", r"\1://", template_path.as_posix())


def _moved_recorded_template(base_template: str | None) -> str | None:
    """The new-repo spec for a recorded template that moved, else None.

    Doesn't warn: a version-locked subprocess may still render from the
    recorded spec, so the warning waits until the moved one is used.
    """
    return moved_template_spec(base_template) if base_template else None


def _fallback_base_template(
    project_config: ProjectConfig | None,
    source_config: dict[str, Any],
) -> str:
    language = (
        project_config.language
        if project_config
        else source_config.get("settings", {}).get("language", "python")
    )
    if project_config and project_config.framework != DEFAULT_FRAMEWORK:
        suffix = get_language_config(language)["base_template_suffix"]
        return "empty_py" if suffix is None else f"empty{suffix}"
    return _base_template_for_language(language)


def _base_template_for_language(language: str) -> str:
    """The bundled ADK base template for ``language`` (adk_python, adk_go, ...)."""
    suffix = get_language_config(language)["base_template_suffix"]
    return DEFAULT_BASE_TEMPLATE if suffix is None else f"adk{suffix}"


def _language_from_base_template(base_template: str | None) -> str | None:
    """Return the language a --base-template name implies, or None if no hint."""
    if not base_template:
        return None
    for language, config in LANGUAGE_CONFIGS.items():
        suffix = config["base_template_suffix"]
        if suffix and base_template.endswith(suffix):
            return language
    return None


_TOP_LEVEL_MANIFEST_KEYS = frozenset({"agent_directory", "base_template", "region"})


def _metadata_updates_from_overrides(cli_overrides: dict[str, Any]) -> dict[str, Any]:
    """Return the create_params values from enhance overrides worth recording."""
    metadata_updates: dict[str, Any] = {
        k: v
        for k, v in cli_overrides.items()
        if k not in _TOP_LEVEL_MANIFEST_KEYS
        and isinstance(v, str)
        and (k == "deployment_target" or not _should_skip_config_value(v))
    }
    # agent_gateway is a bool, so it needs recording separately: the
    # comprehension above only keeps strings (which keeps non-create_params
    # overrides such as ``prototype`` out of the manifest).
    if "agent_gateway" in cli_overrides:
        metadata_updates["agent_gateway"] = cli_overrides["agent_gateway"]
    return metadata_updates
