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

"""agents-cli extension sync command."""

from __future__ import annotations

from pathlib import Path

import click

from google.agents.cli._click import directory_option
from google.agents.cli._json_output import (
    OutputMode,
    emit_result,
    json_output,
    output_mode,
)
from google.agents.cli.extension._sync import sync_extensions_detailed
from google.agents.cli.extension.cmd_extension_group import (
    require_project_root_for_directory,
)

EXTENSION_SYNC_SCHEMA = "extension-sync/v1"


@click.command("sync")
@directory_option(help="Project directory (defaults to the current directory).")
@json_output
def cmd_sync(directory: Path | None = None) -> None:
    """Restore pinned extensions and reinstall their skills."""
    project_root = require_project_root_for_directory(
        directory, action="sync user-scope extensions only"
    )
    result = sync_extensions_detailed(project_root)
    has_failures = bool(result.failed or result.errors)
    if output_mode() is not OutputMode.HUMAN:
        emit_result(
            {
                "schema": EXTENSION_SYNC_SCHEMA,
                "project_root": project_root,
                "restored": result.restored,
                "failed": result.failed,
                "stale": result.stale,
                "errors": result.errors,
                "skills_changed": result.skills_changed,
            }
        )
        if has_failures:
            raise click.exceptions.Exit(1)
        return
    if has_failures:
        if result.failed:
            raise click.ClickException(
                "One or more extensions could not be synced; see warnings above."
            )
        raise click.ClickException(
            "Extension sync finished with errors; see warnings above."
        )
    if not result.restored and not result.skills_changed and not result.stale:
        click.echo("Extensions are in sync.")
