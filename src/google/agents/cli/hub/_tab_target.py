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

"""Where an agent's tabs come from: the active extensions and its target and driver."""

from __future__ import annotations

from pathlib import Path

from google.agents.cli._local_repos import scan_local_workspace
from google.agents.cli._project import find_project_root
from google.agents.cli.extension._loader import ExtensionSet
from google.agents.cli.extension._paths import user_config_root
from google.agents.cli.extension._shared_sets import extension_set


def load_specs(*, cwd: Path | None = None) -> ExtensionSet:
    """The extensions active in ``cwd`` (or the current folder)."""
    return extension_set(
        find_project_root(cwd if cwd is not None else Path.cwd()), user_config_root()
    )


def target_and_driver(
    agent: str,
    target: str | None,
    driver: str | None,
    *,
    cwd: Path | None = None,
    user_config_dir: Path | None = None,
) -> tuple[str | None, str | None]:
    """The agent's catalog target and driver: as given, else from its local repo."""
    if target and driver:
        return target, driver
    found = scan_local_workspace(
        Path.cwd() if cwd is None else cwd,
        user_config_root() if user_config_dir is None else user_config_dir,
    ).find(agent)
    if found is None:
        return target, driver
    return target or "local", driver or found.config.framework
