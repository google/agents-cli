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

"""agents-cli extension command group."""

from pathlib import Path

import click

from google.agents.cli._click import LazyGroup
from google.agents.cli._project import MANIFEST_RELPATH, find_project_root


def require_project_root_for_directory(
    directory: Path | None, *, action: str
) -> Path | None:
    """Resolve the project root for ``directory``, failing if an explicit ``-C`` has no manifest."""
    project_root = find_project_root(directory)
    if directory is not None and project_root is None:
        expected = directory / MANIFEST_RELPATH
        raise click.ClickException(
            f"No project manifest found at {expected}. Pass a project directory "
            f"to -C/--directory, or run without -C/--directory to {action}."
        )
    return project_root


@click.group("extension", cls=LazyGroup)
def extension_group():
    """Manage agents-cli extensions (experimental).

    Experimental: the manifest schema and the command surface may still change
    in a breaking way. Pin the CLI version if you depend on either.

    \b
    Subcommands:
      add     Add an extension from git, a local path, or PyPI
      check   Validate an extension manifest and its hub hook declarations
      list    List active extensions and the commands they contribute
      sync    Restore pinned extensions and reinstall their skills
      update  Advance extension pins and replace their skills
      remove  Remove an installed extension
      config  Manage scoped settings for installed extensions
    """


extension_group.add_lazy_command(
    "add",
    "google.agents.cli.extension.cmd_extension_add:cmd_add",
    "Add an extension from git, a local path, or PyPI.",
)
extension_group.add_lazy_command(
    "check",
    "google.agents.cli.extension.cmd_extension_check:cmd_check",
    "Validate an extension manifest and its hub hook declarations.",
)
extension_group.add_lazy_command(
    "list",
    "google.agents.cli.extension.cmd_extension_list:cmd_list",
    "List active extensions and the commands they contribute.",
)
extension_group.add_lazy_command(
    "sync",
    "google.agents.cli.extension.cmd_extension_sync:cmd_sync",
    "Restore pinned extensions and reinstall their skills.",
)
extension_group.add_lazy_command(
    "update",
    "google.agents.cli.extension.cmd_extension_update:cmd_update",
    "Advance extension pins and replace their skills.",
)
extension_group.add_lazy_command(
    "remove",
    "google.agents.cli.extension.cmd_extension_remove:cmd_remove",
    "Remove an installed extension (project scope first, then user scope).",
)
extension_group.add_lazy_command(
    "config",
    "google.agents.cli.extension.cmd_extension_config:config_group",
    "Manage scoped settings for installed extensions.",
)
