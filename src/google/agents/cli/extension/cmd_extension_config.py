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

"""`agents-cli extension config` commands."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import click

from google.agents.cli._click import LazyGroup, directory_option
from google.agents.cli._output import emit
from google.agents.cli.extension._settings import (
    EXTENSION_SETTINGS_SCHEMA,
    SETTING_SCOPES,
    SettingError,
    SettingValidationError,
    get_extension_setting,
    list_extension_settings,
    set_extension_setting,
)


@click.group("config", cls=LazyGroup)
def config_group():
    """Manage scoped settings for installed extensions.

    \b
    Subcommands:
      list    List resolved settings for an installed extension
      get     Get the effective value of one extension setting
      set     Set or unset a scoped setting for an installed extension
    """


config_group.add_lazy_command(
    "list",
    "google.agents.cli.extension.cmd_extension_config:cmd_config_list",
    "List resolved settings for an installed extension.",
)
config_group.add_lazy_command(
    "get",
    "google.agents.cli.extension.cmd_extension_config:cmd_config_get",
    "Get the effective value of one extension setting.",
)
config_group.add_lazy_command(
    "set",
    "google.agents.cli.extension.cmd_extension_config:cmd_config_set",
    "Set or unset a scoped setting for an installed extension.",
)


@click.command("list")
@click.argument("extension")
@directory_option(help="Project directory (defaults to the current directory).")
@click.option("--agent", default=None, help="Resolve settings for this agent.")
@click.option("--fleet", default=None, help="Include overrides for this fleet.")
@click.option("--json", "as_json", is_flag=True, help="Output machine-readable JSON.")
def cmd_config_list(
    extension: str,
    *,
    directory: Path | None = None,
    agent: str | None = None,
    fleet: str | None = None,
    as_json: bool = False,
) -> None:
    """List resolved settings for an installed extension."""
    try:
        result = list_extension_settings(
            extension, agent=agent, fleet=fleet, project_dir=directory
        )
    except SettingValidationError as e:
        raise click.UsageError(str(e)) from e
    except SettingError as e:
        raise click.ClickException(str(e)) from e

    if as_json:
        emit(result.document())
        return

    if not result.settings:
        click.echo(f"No settings declared or configured for {result.extension}.")
    else:
        click.echo(f"Settings for {result.extension}:")
        for item in result.settings:
            click.echo(
                f"  {item.spec.id} = {_format_value(item.value)} "
                f"(source: {item.effective_from}, type: {item.spec.type})"
            )
    for note in result.notes:
        click.echo(f"Note: {note}")


@click.command("get")
@click.argument("extension")
@click.argument("key")
@directory_option(help="Project directory (defaults to the current directory).")
@click.option("--agent", default=None, help="Resolve setting for this agent.")
@click.option("--fleet", default=None, help="Include overrides for this fleet.")
@click.option("--json", "as_json", is_flag=True, help="Output machine-readable JSON.")
def cmd_config_get(
    extension: str,
    key: str,
    *,
    directory: Path | None = None,
    agent: str | None = None,
    fleet: str | None = None,
    as_json: bool = False,
) -> None:
    """Get the effective value of one extension setting."""
    try:
        resolved, notes = get_extension_setting(
            extension, key, agent=agent, fleet=fleet, project_dir=directory
        )
    except SettingValidationError as e:
        raise click.UsageError(str(e)) from e
    except SettingError as e:
        raise click.ClickException(str(e)) from e

    if resolved is None:
        if notes:
            raise click.ClickException(notes[-1])
        raise click.ClickException(
            f"Setting {key!r} is not declared or set for extension {extension!r}."
        )

    if as_json:
        emit(
            {
                "schema": EXTENSION_SETTINGS_SCHEMA,
                "extension": extension,
                **resolved.wire(),
                "notes": list(notes),
            }
        )
        return

    click.echo(f"{_format_value(resolved.value)} ({resolved.effective_from})")
    for note in notes:
        click.echo(f"Note: {note}")


@click.command("set")
@click.argument("extension")
@click.argument("key")
@click.argument("value", required=False, default=None)
@directory_option(help="Project directory (defaults to the current directory).")
@click.option(
    "--project",
    "is_project",
    is_flag=True,
    help="Write to the project's .agents/extension_settings.yaml.",
)
@click.option("--agent", default=None, help="Write an agent-scoped override.")
@click.option("--fleet", default=None, help="Write a fleet-scoped override.")
@click.option(
    "--scope",
    "explicit_scope",
    type=click.Choice(SETTING_SCOPES),
    default=None,
    help="Target scope (user, project, agent, or fleet).",
)
@click.option("--unset", is_flag=True, help="Remove the override from the target scope.")
@click.option(
    "--value-json",
    "value_json",
    default=None,
    hidden=True,
    help="JSON-encoded value payload for programmatic callers.",
)
@click.option("--json", "as_json", is_flag=True, help="Output machine-readable JSON.")
def cmd_config_set(
    extension: str,
    key: str,
    value: str | None,
    *,
    directory: Path | None = None,
    is_project: bool = False,
    agent: str | None = None,
    fleet: str | None = None,
    explicit_scope: str | None = None,
    unset: bool = False,
    value_json: str | None = None,
    as_json: bool = False,
) -> None:
    """Set or unset a scoped setting for an installed extension."""
    scope = _resolve_target_scope(
        is_project=is_project,
        agent=agent,
        fleet=fleet,
        explicit_scope=explicit_scope,
    )
    parsed_value, from_cli_text = _parse_set_value(
        value=value, value_json=value_json, unset=unset
    )

    try:
        result = set_extension_setting(
            extension,
            key,
            scope=scope,
            value=parsed_value,
            unset=unset,
            from_cli_text=from_cli_text,
            agent=agent,
            fleet=fleet,
            project_dir=directory,
        )
    except SettingValidationError as e:
        raise click.UsageError(str(e)) from e
    except SettingError as e:
        raise click.ClickException(str(e)) from e

    if as_json:
        emit(result.document())
        return

    target = scope
    if agent is not None:
        target = f"agent:{agent}"
    elif fleet is not None:
        target = f"fleet:{fleet}"
    if unset:
        click.echo(f"Unset {extension}.{key} ({target}).")
    else:
        resolved = result.find(key)
        effective = resolved.value if resolved is not None else parsed_value
        click.echo(
            f"Saved {extension}.{key} at {target} scope "
            f"(effective: {_format_value(effective)})."
        )


def _resolve_target_scope(
    *,
    is_project: bool,
    agent: str | None,
    fleet: str | None,
    explicit_scope: str | None,
) -> str:
    chosen = sum(
        bool(flag) for flag in (is_project, agent is not None, fleet is not None)
    )
    if chosen > 1:
        raise click.UsageError("Choose only one of --project, --agent, or --fleet.")
    if explicit_scope is not None:
        if is_project and explicit_scope != "project":
            raise click.UsageError(f"--project conflicts with --scope {explicit_scope}.")
        if agent is not None and explicit_scope != "agent":
            raise click.UsageError(f"--agent conflicts with --scope {explicit_scope}.")
        if fleet is not None and explicit_scope != "fleet":
            raise click.UsageError(f"--fleet conflicts with --scope {explicit_scope}.")
        scope = explicit_scope
    elif is_project:
        scope = "project"
    elif agent is not None:
        scope = "agent"
    elif fleet is not None:
        scope = "fleet"
    else:
        scope = "user"
    if scope == "agent" and not agent:
        raise click.UsageError("agent scope requires --agent NAME.")
    return scope


def _parse_set_value(
    *,
    value: str | None,
    value_json: str | None,
    unset: bool,
) -> tuple[Any, bool]:
    if unset:
        if value is not None or value_json is not None:
            raise click.UsageError("Cannot provide a value together with --unset.")
        return None, False
    if value is not None and value_json is not None:
        raise click.UsageError("Provide either VALUE or --value-json, not both.")
    if value_json is not None:
        try:
            loaded = json.loads(value_json)
        except ValueError as e:
            raise click.UsageError(f"Invalid --value-json payload: {e}.") from e
        if loaded is None:
            raise click.UsageError("Pass --unset instead of a null value.")
        return loaded, False
    if value is None:
        raise click.UsageError("Missing argument 'VALUE' (or pass --unset).")
    return value, True


def _format_value(value: Any) -> str:
    if value is None:
        return "(unset)"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return ", ".join(str(item) for item in value) if value else "(empty)"
    return str(value)
