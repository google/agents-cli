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

"""Manage CLI usage telemetry consent."""

from __future__ import annotations

import logging

import click

from google.agents.cli import _telemetry
from google.agents.cli._click import LazyGroup
from google.agents.cli._json_output import (
    OutputMode,
    emit_result,
    json_output,
    output_mode,
)


@click.group("telemetry", cls=LazyGroup)
def telemetry_group() -> None:
    """Manage CLI usage telemetry consent.

    \b
    Subcommands:
      enable   Enable CLI usage telemetry
      disable  Disable CLI usage telemetry
      status   Show CLI usage telemetry status
    """


@click.command("enable")
@json_output
def cmd_telemetry_enable() -> None:
    r"""Enable CLI usage telemetry.

    Saves ``"telemetry": true`` in the user config file
    (``~/.config/agents-cli/config.json`` on Linux/macOS,
    ``%APPDATA%\agents-cli\config.json`` on Windows). Overrides a read-only
    ``~/.adk/config.json`` opt-out, while ``DO_NOT_TRACK`` and
    ``AGENTS_CLI_TELEMETRY=0`` still take precedence in the current shell.
    """
    _set_telemetry_consent(True)


@click.command("disable")
@json_output
def cmd_telemetry_disable() -> None:
    r"""Disable CLI usage telemetry.

    Saves ``"telemetry": false`` in the user config file
    (``~/.config/agents-cli/config.json`` on Linux/macOS,
    ``%APPDATA%\agents-cli\config.json`` on Windows). Does not modify
    ``~/.adk/config.json``.
    """
    _set_telemetry_consent(False)


@click.command("status")
@json_output
def cmd_telemetry_status() -> None:
    """Show CLI usage telemetry status."""
    status = _telemetry.get_telemetry_status()
    if output_mode() is not OutputMode.HUMAN:
        emit_result(status.to_dict())
        return
    for warning in status.warnings:
        logging.warning("%s", warning)
    state = "enabled" if status.enabled else "disabled"
    click.echo(f"Telemetry:    {state}")
    click.echo(f"Source:       {_format_source(status)}")
    click.echo(f"Config file:  {_format_config_file(status)}")
    if status.adk_config_value is False and status.source != _telemetry.SOURCE_ADK_CONFIG:
        click.echo(f"ADK config:   {status.adk_config_path} (disabled; read-only)")


def _set_telemetry_consent(enabled: bool) -> None:
    try:
        _telemetry.write_telemetry_consent(enabled)
    except _telemetry.TelemetryConfigError as err:
        raise click.ClickException(str(err)) from err
    status = _telemetry.get_telemetry_status()
    if output_mode() is not OutputMode.HUMAN:
        emit_result(status.to_dict())
        return
    verb = "enabled" if enabled else "disabled"
    click.echo(f"CLI usage telemetry {verb} (saved to {status.config_path}).")
    for warning in status.warnings:
        logging.warning("%s", warning)
    if status.enabled != enabled and status.env_override:
        effective = "enabled" if status.enabled else "disabled"
        logging.warning(
            "Telemetry is currently %s in this shell by %s; "
            "unset it for the saved setting to take effect.",
            effective,
            status.env_override,
        )


def _format_source(status: _telemetry.TelemetryStatus) -> str:
    if status.source == _telemetry.SOURCE_DO_NOT_TRACK:
        return f"{_telemetry.DO_NOT_TRACK_ENV} environment variable"
    if status.source == _telemetry.SOURCE_ENV:
        return f"{_telemetry.TELEMETRY_ENV} environment variable ({status.env_override})"
    if status.source == _telemetry.SOURCE_CONFIG:
        return f"user config ({status.config_path})"
    if status.source == _telemetry.SOURCE_ADK_CONFIG:
        return f"ADK opt-out fallback ({status.adk_config_path}, read-only)"
    return "default (enabled; no preference saved)"


def _format_config_file(status: _telemetry.TelemetryStatus) -> str:
    if status.config_value is True:
        return f"{status.config_path} (enabled)"
    if status.config_value is False:
        return f"{status.config_path} (disabled)"
    return f"{status.config_path} (not set)"


telemetry_group.add_lazy_command(
    "enable",
    "google.agents.cli.telemetry.cmd_telemetry:cmd_telemetry_enable",
    "Enable CLI usage telemetry.",
)
telemetry_group.add_lazy_command(
    "disable",
    "google.agents.cli.telemetry.cmd_telemetry:cmd_telemetry_disable",
    "Disable CLI usage telemetry.",
)
telemetry_group.add_lazy_command(
    "status",
    "google.agents.cli.telemetry.cmd_telemetry:cmd_telemetry_status",
    "Show CLI usage telemetry status.",
)
# Transitional hidden subcommand kept until `agents-cli observability` replaces it.
telemetry_group.add_lazy_command(
    "setup",
    "google.agents.cli.deploy.cmd_telemetry:cmd_telemetry_setup",
    "Create the BigQuery telemetry objects of an agent.",
    hidden=True,
)
