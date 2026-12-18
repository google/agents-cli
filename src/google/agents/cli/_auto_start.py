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

"""The auto-start hook (#896): ensure the local hub before a leaf command runs."""

from __future__ import annotations

import contextlib
import logging
import os
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

import click

from google.agents.cli import _where
from google.agents.cli._click import EXTENSION_PATH_SEPARATOR
from google.agents.cli._landing import (
    format_landing_url,
    resolve_agent_landing,
    resolve_home_landing,
)
from google.agents.cli._project import (
    is_local_runtime_supported,
    read_project_config,
    validate_hub_url,
)

logger = logging.getLogger(__name__)

HUB_URL_ENV = "AGENTS_CLI_HUB_URL"

# Don't hold the command up while the hub boots: check if it answers at once.
HOOK_WAIT_SECONDS = 0.3
# A busy port 8090 or an unrecorded hub is the same on every command: say so once in a while.
NOTICE_SECONDS = 600.0

# `ui` and `playground` ensure the hub themselves; `hub ...` manages it; the rest
# are recovery commands that must work when the hub is the problem (#891 Q55).
_SKIP_COMMANDS = frozenset(
    {"ui", "playground", "hub", "setup", "extension", "info", "telemetry"}
)
# Commands that create a new project folder run the hook themselves once the
# folder exists, so the printed link lands on the new agent instead of Home (#2060).
_DEFERRED_COMMANDS = frozenset({("scaffold", "create"), ("create",)})


def _is_deferred(names: Sequence[str], command_path: str | None) -> bool:
    if tuple(names) not in _DEFERRED_COMMANDS:
        return False
    # An extension overriding `create` may not call the built-in post-create hook.
    return not (command_path and EXTENSION_PATH_SEPARATOR in command_path)


def _should_run(names: Sequence[str]) -> bool:
    return _acc_env_allowed(names) and _has_interactive_caller()


def _resolve_agent_dir(project_dir: Path | None) -> tuple[Path | None, str | None]:
    if project_dir is None:
        from google.agents.cli._activity import resolve_agent

        repo, agent = resolve_agent(Path.cwd())
    else:
        from google.agents.cli.dev.cmd_playground import _find_agent

        repo, agent = _find_agent(project_dir)
    return (repo.resolve() if repo is not None else None), agent


def _format_deep_link(
    url: str,
    command_path: str | None,
    *,
    repo: Path | None,
    agent: str | None,
) -> str:
    if agent:
        local_supported = True
        if repo is not None:
            with contextlib.suppress(Exception):
                local_supported = is_local_runtime_supported(
                    read_project_config(str(repo)).language
                )
        target = resolve_agent_landing(
            agent,
            repo=repo,
            command_path=command_path,
            local_runtime_supported=local_supported,
        )
    else:
        target = resolve_home_landing(command_path=command_path)
    return format_landing_url(url, target)


def _deep_link(
    url: str,
    command_path: str | None,
    *,
    project_dir: Path | None = None,
) -> str:
    repo, agent = _resolve_agent_dir(project_dir)
    return _format_deep_link(url, command_path, repo=repo, agent=agent)


def _trouble(hub) -> str:
    if hub.state == "failed":
        return "couldn't start the hub; see `agents-cli hub logs`."
    if hub.state == "port_busy":
        from google.agents.cli.hub.ensure import DEFAULT_PORT, env_port

        port = env_port() or DEFAULT_PORT
        return (
            f"something else holds port {port}; stop it, or run ACC on another "
            "port with `agents-cli hub serve --port N` in a terminal."
        )
    message = hub.message or f"the hub is {hub.state}."
    return message[:1].lower() + message[1:]


def _notice_due(state: str) -> bool:
    """True at most once per NOTICE_SECONDS for a state: a stamp file's mtime remembers the last line."""
    from google.agents.cli.hub.ensure import hub_dir

    stamp = hub_dir() / f"{state}-notice"
    try:
        if time.time() - stamp.stat().st_mtime < NOTICE_SECONDS:
            return False
    except OSError:
        pass
    try:
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.touch()
    except OSError:
        pass
    return True


def _port(url: str) -> int:
    return urlsplit(url).port or _where.HUB_PORT_HINT


def _finish_hub_hook(
    hub: Any,
    build_target: Callable[[str], str],
    *,
    only_on_spawn: bool,
) -> str | None:
    """Emit notice/trouble/`ACC:`/remote-hint lines for a hub result (never opens a browser)."""
    from google.agents.cli.hub import ensure

    if hub.notice:
        click.echo(hub.notice, err=True)
    if hub.state in (ensure.FAILED, ensure.PORT_BUSY, ensure.UNRECORDED):
        if hub.state == ensure.FAILED or _notice_due(hub.state):
            click.echo(f"ACC: {_trouble(hub)}", err=True)
        return None
    spawned = hub.state == ensure.STARTED or (
        hub.state == ensure.STARTING and hub.spawned
    )
    if only_on_spawn:
        if not spawned:
            if hub.state != ensure.RUNNING:
                logger.debug("ACC hub not started: %s %s", hub.state, hub.message)
            return None
    elif not hub.url or hub.state not in (
        ensure.RUNNING,
        ensure.STARTED,
        ensure.STARTING,
    ):
        logger.debug("ACC hub not started: %s %s", hub.state, hub.message)
        return None
    assert hub.url
    target = build_target(_where.browser_url(hub.url))
    click.echo(f"ACC: {target}", err=True)
    hint = _where.remote_hint(_port(hub.url))
    if hint:
        click.echo(hint, err=True)
    return target


def run_hook(names: list[str], command_path: str | None) -> None:
    """Start the hub when the rules allow, and print the ACC link. Never opens a browser or raises."""
    try:
        if _is_deferred(names, command_path) or not _should_run(names):
            return
        from google.agents.cli.hub import ensure

        hub = ensure.ensure_hub(wait=HOOK_WAIT_SECONDS)
        _finish_hub_hook(
            hub,
            lambda base: _deep_link(base, command_path),
            only_on_spawn=True,
        )
    except Exception:
        logger.debug("The ACC auto-start hook failed", exc_info=True)


def notify_created_agent(
    project_dir: Path,
    *,
    names: Sequence[str] = ("scaffold", "create"),
    command_path: str | None = "scaffold.create",
) -> str | None:
    """Register a created project, ensure the hub, and print its ACC link.

    Called by `scaffold create` once the project exists on disk (#2060).
    Never opens a browser. Returns the printed ACC URL when available, or None. Never raises.
    """
    try:
        if not _acc_env_allowed(names):
            return None
        from google.agents.cli._local_repos import register_launch_repo
        from google.agents.cli.hub import ensure

        repo, agent = _resolve_agent_dir(project_dir)
        if repo is not None:
            with contextlib.suppress(OSError):
                register_launch_repo(repo)
        if not _has_interactive_caller():
            return None

        hub = ensure.ensure_hub(wait=HOOK_WAIT_SECONDS)
        return _finish_hub_hook(
            hub,
            lambda base: _format_deep_link(base, command_path, repo=repo, agent=agent),
            only_on_spawn=False,
        )
    except Exception:
        logger.debug("Could not print ACC link for created agent", exc_info=True)
        return None


def agent_link(project_root: Path, *, command_path: str | None = None) -> str | None:
    """ACC's page for `project_root`, starting the hub when the rules allow; None otherwise."""
    try:
        cmd_head = (command_path or "").split(".", 1)[0]
        if not _should_run([cmd_head] if cmd_head else []):
            return None
        from google.agents.cli._local_repos import register_launch_repo
        from google.agents.cli.hub import ensure

        repo, agent = _resolve_agent_dir(project_root)
        if repo is None or not agent:
            return None
        with contextlib.suppress(OSError):
            register_launch_repo(repo)
        hub = ensure.ensure_hub(wait=HOOK_WAIT_SECONDS)
        if not hub.url or hub.state not in (
            ensure.RUNNING,
            ensure.STARTED,
            ensure.STARTING,
        ):
            return None
        return _format_deep_link(
            _where.browser_url(hub.url), command_path, repo=repo, agent=agent
        )
    except Exception:
        logger.debug("Could not build the ACC agent link", exc_info=True)
        return None


def can_build_eval_link() -> bool:
    """Whether the current caller and environment allow building an ACC eval link."""
    try:
        if not _acc_env_allowed(["eval"]):
            return False
        from google.agents.cli._activity import acc_explicitly_enabled

        return _has_interactive_caller() or acc_explicitly_enabled()
    except Exception:
        logger.debug("Could not check ACC eval link eligibility", exc_info=True)
        return False


def _format_eval_runs_url(base_url: str, agent: str, params: Mapping[str, str]) -> str:
    query = urlencode(params)
    return f"{base_url.rstrip('/')}/#/agents/{quote(agent, safe='')}/eval-runs?{query}"


def _compare_params(
    run_identities: Sequence[str],
    *,
    baseline: str | None = None,
    dataset_name: str | None = None,
    headline: str | None = None,
) -> dict[str, str] | None:
    ordered: list[str] = []
    seen: set[str] = set()
    for raw in run_identities:
        if raw and raw not in seen:
            seen.add(raw)
            ordered.append(raw)
    if not ordered:
        return None
    base_id = baseline if baseline and baseline in seen else ordered[0]
    ordered = [base_id, *(rid for rid in ordered if rid != base_id)]
    params: dict[str, str] = {}
    if dataset_name:
        params["datasetName"] = dataset_name
    if headline:
        params["headline"] = headline
    params["exp"] = ",".join(ordered)
    params["base"] = base_id
    return params


def resolve_hub_url(
    project_root: Path | None,
    environ: Mapping[str, str] | None = None,
) -> str | None:
    """Resolve the team ACC hub URL (`AGENTS_CLI_HUB_URL` > manifest `create_params.hub_url`)."""
    env = os.environ if environ is None else environ
    env_raw = env.get(HUB_URL_ENV)
    if env_raw:
        return validate_hub_url(env_raw, source=HUB_URL_ENV)
    if project_root is None:
        return None
    cfg = read_project_config(str(project_root))
    return cfg.hub_url or None


def team_eval_run_link(hub_url: str, agent: str, run_id: str) -> str | None:
    """Team ACC link for one published eval run (no `repo=`, no hub start)."""
    base = validate_hub_url(hub_url, source="hub_url") if hub_url else ""
    clean_agent = agent.strip()
    clean_run_id = run_id.strip()
    if not base or not clean_agent or not clean_run_id:
        return None
    return _format_eval_runs_url(base, clean_agent, {"run": clean_run_id})


def team_eval_compare_link(
    hub_url: str,
    agent: str,
    run_identities: Sequence[str],
    *,
    baseline: str | None = None,
    dataset_name: str | None = None,
    headline: str | None = None,
) -> str | None:
    """Team ACC Compare link for published eval runs (no `repo=`, no hub start)."""
    base = validate_hub_url(hub_url, source="hub_url") if hub_url else ""
    clean_agent = agent.strip()
    if not base or not clean_agent:
        return None
    params = _compare_params(
        run_identities,
        baseline=baseline,
        dataset_name=dataset_name,
        headline=headline,
    )
    if params is None:
        return None
    return _format_eval_runs_url(base, clean_agent, params)


def _eval_runs_link(project_root: Path, params: Mapping[str, str]) -> str | None:
    """ACC's eval-runs page for `project_root` with query `params`; None when unavailable."""
    try:
        if not _acc_env_allowed(["eval"]):
            return None
        from google.agents.cli._activity import acc_explicitly_enabled

        should_spawn = _has_interactive_caller()
        if not should_spawn and not acc_explicitly_enabled():
            return None
        from google.agents.cli._local_repos import register_launch_repo
        from google.agents.cli.dev.cmd_playground import _find_agent
        from google.agents.cli.hub import ensure

        # The agent folder and name the hub's catalog lists, as `agents-cli ui` finds them.
        repo, agent = _find_agent(project_root)
        if repo is None or not agent:
            return None
        repo = repo.resolve()
        if should_spawn:
            # The hub finds runs only for repos it knows; `-C` from elsewhere records none.
            register_launch_repo(repo)
            hub = ensure.ensure_hub(wait=HOOK_WAIT_SECONDS)
            valid_states = (ensure.RUNNING, ensure.STARTED, ensure.STARTING)
        else:
            hub = ensure.find_hub()
            valid_states = (ensure.RUNNING,)
            if hub.url and hub.state in valid_states:
                register_launch_repo(repo)
        if not hub.url or hub.state not in valid_states:
            return None
        return _format_eval_runs_url(
            _where.browser_url(hub.url), agent, {"repo": str(repo), **params}
        )
    except Exception:
        logger.debug("Could not build the ACC eval runs link", exc_info=True)
        return None


def eval_run_link(project_root: Path, run_id: str) -> str | None:
    """ACC's page for one eval run, starting the hub when the rules allow; None otherwise."""
    return _eval_runs_link(project_root, {"run": run_id})


def eval_compare_link(
    project_root: Path,
    run_identities: Sequence[str],
    *,
    baseline: str | None = None,
    dataset_name: str | None = None,
    headline: str | None = None,
) -> str | None:
    """ACC's Compare page for UI run identities (`<job>@<fingerprint>@<dataset>`)."""
    params = _compare_params(
        run_identities,
        baseline=baseline,
        dataset_name=dataset_name,
        headline=headline,
    )
    if params is None:
        return None
    return _eval_runs_link(project_root, params)


def _has_interactive_caller() -> bool:
    from google.agents.cli._coding_agent import coding_agent_name

    return sys.stdout.isatty() or coding_agent_name() != "unknown-agent"


def _acc_env_allowed(names: Sequence[str]) -> bool:
    from google.agents.cli._activity import acc_enabled
    from google.agents.cli._coding_agent import coding_agent_name, is_ci

    if (names[:1] or [""])[0] in _SKIP_COMMANDS:
        return False
    # Windows has no `hub stop` yet (#900); a plain container has nobody at a browser.
    if _where.native_windows() or _where.in_plain_container():
        return False
    if os.environ.get("ACC_HOST", "").lower() == "remote" or is_ci():
        return False
    if not acc_enabled():
        return False
    return coding_agent_name() != "acc"  # a job child of the hub
