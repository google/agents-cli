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

"""agents-cli hub tabs start."""

from __future__ import annotations

import json
import os
import shlex
import subprocess

import click

from google.agents.cli._output import emit
from google.agents.cli._runner import (
    INSTALLED_EXTENSIONS_ONLY_ENV,
    USER_EXTENSIONS_ONLY_ENV,
    popen_resolved_detached,
)
from google.agents.cli.extension._hook_dispatch import hook_runner
from google.agents.cli.extension._paths import user_config_root
from google.agents.cli.hub._tab_target import load_specs, target_and_driver
from google.agents.cli.hub.tabs import resolve_agent_tabs

# One state file per started tab, so a second start reuses a running server.
_STATE_DIR = ("hub", "tabs")
_SCOPE_ENV = (INSTALLED_EXTENSIONS_ONLY_ENV, USER_EXTENSIONS_ONLY_ENV)


@click.command("start")
@click.argument("tab")
@click.option("--agent", required=True, help="Agent name, as hub agents list shows it.")
@click.option("--target", default=None, help="The agent's catalog target, if not local.")
@click.option(
    "--driver", default=None, help="The agent's driver, if not in its manifest."
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Output as JSON.")
def cmd_tabs_start(
    tab: str, agent: str, target: str | None, driver: str | None, as_json: bool
) -> None:
    """Start a tab's local server and print its URL.

    TAB is <extension>/<tab id>, as hub tabs lists it. Runs the tab's start
    command once (from the extension's folder, without a shell) and prints
    the tab's URL; a second call while that server runs only prints the URL.
    Local only: the team instance refuses it.

    \b
    Examples:
      agents-cli hub tabs start my-extension/session --agent support-bot
    """
    extension, _, tab_id = tab.partition("/")
    if not extension or not tab_id:
        raise click.UsageError("TAB must be <extension>/<tab id>, as hub tabs lists it.")
    specs = load_specs().extensions
    target, driver = target_and_driver(agent, target, driver)
    entry = resolve_agent_tabs(
        agent,
        specs,
        target,
        driver,
        # Local only, so no hook here gets the person's ID token.
        hook_runner(user_scope=False),
    ).find(extension, tab_id)
    if entry is None:
        raise click.ClickException(
            f"Agent {agent} has no tab {tab}. Run `agents-cli hub tabs --agent {agent}`."
        )
    if entry.url is None:
        raise click.ClickException(
            f"Tab {tab} opens what action {entry.action} returns; run "
            f"`agents-cli hub actions run {entry.action} --agent {agent}`."
        )
    started = False
    if entry.start is not None and not _running(agent, extension, tab_id):
        spec = next(s for s in specs if s.name == extension)
        argv = shlex.split(entry.start, posix=os.name != "nt")
        if not argv:
            raise click.ClickException(f"Tab {tab} has an empty start command.")
        process = popen_resolved_detached(
            argv,
            resolve_executable=False,
            cwd=str(spec.root),
            # The tab's server is not a hub read: it must not inherit the hub's scope.
            env={k: v for k, v in os.environ.items() if k not in _SCOPE_ENV},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        _remember(agent, extension, tab_id, process.pid)
        started = True
    if as_json:
        emit({"tab": tab, "url": entry.url, "started": started})
        return
    click.echo(entry.url)


def _state_file(agent: str, extension: str, tab_id: str):
    return user_config_root().joinpath(*_STATE_DIR, agent, f"{extension}.{tab_id}.json")


def _running(agent: str, extension: str, tab_id: str) -> bool:
    try:
        pid = json.loads(
            _state_file(agent, extension, tab_id).read_text(encoding="utf-8")
        )["pid"]
    except (OSError, ValueError, KeyError, TypeError):
        return False
    if os.name == "nt":
        # No cheap liveness check without extra dependencies: start again.
        return False
    try:
        os.kill(int(pid), 0)
    except (OSError, ValueError):
        return False
    return True


def _remember(agent: str, extension: str, tab_id: str, pid: int) -> None:
    path = _state_file(agent, extension, tab_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"pid": pid}), encoding="utf-8")
