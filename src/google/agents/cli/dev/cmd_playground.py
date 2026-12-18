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

"""agents-cli ui and playground commands: open local Agent Command Center."""

from __future__ import annotations

import contextlib
import logging
import os
import shlex
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import click
from rich.panel import Panel

from google.agents.cli import _local_auth_check, _telemetry, _where
from google.agents.cli._activity import resolve_agent
from google.agents.cli._click import (
    directory_option,
    is_set_on_command_line,
    preserve_cwd,
)
from google.agents.cli._coding_agent import coding_agent_name, is_ci
from google.agents.cli._go_mod import ADK_GO_HOST_FLAG_SINCE, adk_go_version_at_least
from google.agents.cli._landing import (
    format_landing_url,
    resolve_agent_landing,
    resolve_home_landing,
)
from google.agents.cli._local_build import (
    GRADLE_LANGUAGES,
    gradle_install_dist,
    normalize_java_vertex_env,
    npm_build,
)
from google.agents.cli._local_repos import (
    discover_adk_agents,
    find_sub_manifest_roots,
    read_hub_config,
    recent_repo_for_dir,
    register_launch_repo,
)
from google.agents.cli._output import Console
from google.agents.cli._project import (
    SUPPORTED_LOCAL_RUNTIME_LANGUAGES,
    ProjectConfig,
    agents_root,
    chdir_project_root,
    is_local_runtime_supported,
    read_nearest_dotenv,
    read_project_config,
    require_agent_directory,
)
from google.agents.cli._runner import run
from google.agents.cli._tools import is_windows
from google.agents.cli._uv_index import uv_index_env
from google.agents.cli.extension._paths import user_config_root
from google.agents.cli.hub import ensure
from google.agents.cli.hub.runtime.local.manager import (
    missing_internal_runtime_notice,
)
from google.agents.cli.scaffold.utils.language import dispatch_language

logger = logging.getLogger(__name__)
_console = Console()


def _build_python_playground(
    *,
    cfg: ProjectConfig,
    browser_host: str,
    host: str,
    port: int,
    reload_agents: bool,
    otel_to_cloud: bool,
) -> tuple[str, list[str]]:
    """Build the (banner URL, command) for a Python (adk web) playground."""
    url = f"http://{browser_host}:{port}/dev-ui/?app={cfg.app_name}"
    args = [
        "uv",
        "run",
        "adk",
        "web",
        agents_root(cfg.agent_directory),
        "--host",
        host,
        "--port",
        str(port),
    ]
    if not is_windows():
        args.extend(["--allow_origins", "*"])
    if reload_agents:
        args.append("--reload_agents")
    if otel_to_cloud:
        args.append("--otel_to_cloud")
    return url, args


def _build_go_playground(
    *,
    browser_host: str,
    host: str,
    port: int,
    reload_agents: bool,
    otel_to_cloud: bool,
    **_kwargs: Any,
) -> tuple[str, list[str]]:
    """Build the (banner URL, command) for a Go (adk-go web) playground."""
    args = ["go", "run", ".", "web"]
    url_host = "127.0.0.1"
    if adk_go_version_at_least(Path.cwd() / "go.mod", ADK_GO_HOST_FLAG_SINCE):
        args += ["--host", host]
        url_host = browser_host
    elif is_set_on_command_line("host"):
        # Older `adk-go web` always binds ":port" (all interfaces) and rejects
        # -host, so warn only when the user actually asked for what we drop.
        logging.warning(
            "--host needs ADK Go %s or later; this project's `adk-go web` always "
            "binds all interfaces, so ignoring it.",
            ADK_GO_HOST_FLAG_SINCE,
        )
    _warn_ignored_flags("`adk-go web`", reload_agents=reload_agents)

    url = f"http://{url_host}:{port}/ui/"
    args += ["--port", str(port)]
    if otel_to_cloud:
        args.append("--otel_to_cloud")
    args += [
        "api",
        "-path_prefix",
        "/",
        "webui",
        "--api_server_address=",
    ]
    return url, args


def _build_java_playground(
    *,
    cfg: ProjectConfig,
    browser_host: str,
    host: str,
    port: int,
    reload_agents: bool,
    otel_to_cloud: bool,
) -> tuple[str, list[str]]:
    """Build the (banner URL, command) for a Java playground (``AdkWebServer`` dev UI)."""
    _warn_ignored_flags(
        "Java agents", reload_agents=reload_agents, otel_to_cloud=otel_to_cloud
    )
    script = gradle_install_dist(Path.cwd())
    url = f"http://{browser_host}:{port}/dev-ui/?app={cfg.app_name}"
    args = [
        str(script),
        f"--server.port={port}",
        f"--server.address={host}",
        "--logging.level.root=WARN",
        "--logging.level.com.google.adk=INFO",
    ]
    return url, args


def _build_kotlin_playground(
    *,
    cfg: ProjectConfig,
    browser_host: str,
    port: int,
    reload_agents: bool,
    otel_to_cloud: bool,
    **_kwargs: Any,
) -> tuple[str, list[str]]:
    """Build the (banner URL, command) for a Kotlin playground (``AdkDevServer``)."""
    _warn_ignored_flags(
        "Kotlin agents", reload_agents=reload_agents, otel_to_cloud=otel_to_cloud
    )
    script = gradle_install_dist(Path.cwd())
    url = f"http://{browser_host}:{port}/dev-ui/?app={cfg.app_name}"
    return url, [str(script), "--dev"]


def _build_typescript_playground(
    *,
    cfg: ProjectConfig,
    browser_host: str,
    host: str,
    port: int,
    reload_agents: bool,
    otel_to_cloud: bool,
) -> tuple[str, list[str]]:
    """Build the (banner URL, command) for a TypeScript (``adk-devtools web``) playground."""
    _warn_ignored_flags(
        "TypeScript agents", reload_agents=reload_agents, otel_to_cloud=otel_to_cloud
    )
    npm_build(Path.cwd())
    url = f"http://{browser_host}:{port}/dev-ui/?app={cfg.app_name}"
    args = [
        "npx",
        "@google/adk-devtools",
        "web",
        "dist",
        "--host",
        host,
        "--port",
        str(port),
    ]
    return url, args


def _warn_ignored_flags(
    target: str, *, reload_agents: bool, otel_to_cloud: bool = False
) -> None:
    """Warn once about the flags ``target`` can't honor; reload's default stays quiet."""
    flags = ["--otel-to-cloud"] if otel_to_cloud else []
    if reload_agents and is_set_on_command_line("reload_agents"):
        flags.append("--reload-agents")
    if flags:
        logging.warning("Ignoring %s: not supported by %s.", " and ".join(flags), target)


FALLBACK_LANGUAGE_HANDLERS = {
    "python": _build_python_playground,
    "go": _build_go_playground,
    "java": _build_java_playground,
    "typescript": _build_typescript_playground,
    "kotlin": _build_kotlin_playground,
}

# `None` = not supported yet; dispatch_language raises a clear error.
LANGUAGE_HANDLERS = FALLBACK_LANGUAGE_HANDLERS

# Languages ACC's local runtime serves; others fall back to standalone playground.
_ACC_LOCAL_RUNTIME_LANGUAGES = SUPPORTED_LOCAL_RUNTIME_LANGUAGES


def _print_fallback_banner(url: str, cmd_args: list[str]) -> None:
    """Print a styled banner with a clickable URL pointing at the agent."""
    cmd_str = shlex.join(cmd_args)
    body = (
        "[bold cyan]Starting your agent playground...[/]\n"
        "\n"
        f"[bold]Running command:[/]       {cmd_str}\n"
        f"[bold]Will be available at:[/]  [green underline]{url}[/]"
    )
    _console.print(Panel(body, border_style="cyan"))


def _display_exists() -> bool:
    if _where.browser_is_elsewhere():
        return False
    if sys.platform.startswith("linux") and not _where.in_wsl():
        return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    return True


def _should_open(explicit: bool | None) -> bool:
    if explicit is not None:
        return explicit
    # Open automatically only for a person at a terminal; a coding agent, pipe,
    # cron, CI or hub job child gets the URL printed instead (pass --open to force).
    if coding_agent_name() != "person" or is_ci():
        return False
    return _display_exists()


def _find_agent(cwd: Path) -> tuple[Path | None, str | None]:
    """`resolve_agent`, else the one agent or sub-manifest folder a folder of agents holds."""
    root, name = resolve_agent(cwd)
    if root is not None or cwd.resolve() == Path.home().resolve():
        return root, name
    discovered = discover_adk_agents(cwd)
    subs = find_sub_manifest_roots(cwd)
    if len(discovered) == 1 and not subs:
        # The catalog lists and keys the row by display_root, so the link and recent.json use it too.
        return discovered[0].display_root.resolve(), discovered[0].agent
    if len(subs) == 1 and not discovered:
        try:
            name = read_project_config(str(subs[0])).project_name
        except Exception:  # a malformed manifest still names the folder
            name = None
        return subs[0], name or subs[0].name
    return None, None


def _has_local_agents_in(cwd: Path) -> bool:
    if cwd.resolve() == Path.home().resolve():
        return False
    return bool(discover_adk_agents(cwd) or find_sub_manifest_roots(cwd))


def _has_connected_cloud_project() -> bool:
    with contextlib.suppress(Exception):
        return bool(read_hub_config(user_config_root(), []).projects)
    return False


def _ui_options(default_entry: str):
    """Shared CLI options for `agents-cli ui` and `agents-cli playground`."""

    def decorator(fn: Any) -> Any:
        options = [
            click.argument(
                "agents_dir",
                required=False,
                type=click.Path(exists=True, file_okay=False, path_type=Path),
            ),
            directory_option(
                help="Agent directory (defaults to current directory). Cannot be combined with AGENTS_DIR.",
            ),
            click.option(
                "--port",
                type=click.IntRange(1, 65535),
                default=None,
                help="Port adk web listens on (--fallback only, 8080 by default). "
                "To run the hub on another port: `agents-cli hub serve --port N`.",
            ),
            click.option(
                "--open/--no-open",
                "open_",
                default=None,
                help="Open ACC in the browser. On when a display exists for a person at a terminal; "
                "otherwise (coding agent, pipe, cron, SSH) the URL is printed instead.",
            ),
            click.option(
                "--browser/--no-browser",
                "browser",
                default=None,
                hidden=True,
            ),
            click.option(
                "--host",
                default="127.0.0.1",
                show_default=True,
                help="Host adk web binds (--fallback only).",
            ),
            click.option(
                "--reload-agents/--no-reload-agents",
                default=True,
                help="Live reload when agent code changes (--fallback only).",
            ),
            click.option(
                "--otel-to-cloud",
                "otel_to_cloud",
                is_flag=True,
                default=False,
                help="Export OpenTelemetry traces and logs to Google Cloud (--fallback only).",
            ),
            click.option(
                "--fallback",
                "--legacy",
                "fallback",
                is_flag=True,
                default=False,
                envvar="AGENTS_CLI_PLAYGROUND_LEGACY",
                help="Fall back to the legacy adk web / go run . web playground instead of ACC.",
            ),
            click.option(
                "--entry",
                type=click.Choice(list(_telemetry.UI_ENTRIES)),
                default=default_entry,
                hidden=True,
                help="Telemetry entry source for the ACC launch.",
            ),
        ]
        for opt in reversed(options):
            fn = opt(fn)
        return fn

    return decorator


def _run_fallback(
    *,
    port: int | None,
    host: str,
    reload_agents: bool,
    otel_to_cloud: bool,
) -> None:
    chdir_project_root()
    cfg = read_project_config()
    require_agent_directory(cfg)
    agent_dir = Path.cwd() / cfg.agent_directory
    _local_auth_check.warn_if_model_auth_broken(agent_dir)
    effective_port = port or 8080
    browser_host = "127.0.0.1" if host == "0.0.0.0" else host
    build = dispatch_language("playground", FALLBACK_LANGUAGE_HANDLERS, cfg.language)
    url, args = build(
        cfg=cfg,
        browser_host=browser_host,
        host=host,
        port=effective_port,
        reload_agents=reload_agents,
        otel_to_cloud=otel_to_cloud,
    )
    _print_fallback_banner(url, args)
    env = uv_index_env(Path.cwd()) if cfg.language == "python" else None
    if cfg.language in GRADLE_LANGUAGES:
        env = {
            **read_nearest_dotenv(agent_dir),
            **os.environ,
            "HOST": host,
            "PORT": str(effective_port),
            "APP_URL": f"http://{browser_host}:{effective_port}",
        }
        if cfg.language == "java":
            normalize_java_vertex_env(env, inherited_env=env)
    run(args, print_cmd=False, env=env, check_err_msg="Failed to start playground")


def _run_acc_ui(
    *,
    agents_dir: Path | None,
    directory: Path | None = None,
    port: int | None,
    host: str,
    reload_agents: bool,
    otel_to_cloud: bool,
    open_: bool | None,
    fallback: bool,
    entry: str,
    require_agent: bool,
    playground: bool = False,
) -> None:
    if directory is not None and agents_dir is not None:
        raise click.UsageError(
            "Pass either -C/--directory or a positional AGENTS_DIR, not both."
        )
    target_dir = directory if directory is not None else agents_dir
    with preserve_cwd():
        _run_acc_ui_in_cwd(
            target_dir=target_dir,
            port=port,
            host=host,
            reload_agents=reload_agents,
            otel_to_cloud=otel_to_cloud,
            open_=open_,
            fallback=fallback,
            entry=entry,
            require_agent=require_agent,
            playground=playground,
        )


def _run_acc_ui_in_cwd(
    *,
    target_dir: Path | None,
    port: int | None,
    host: str,
    reload_agents: bool,
    otel_to_cloud: bool,
    open_: bool | None,
    fallback: bool,
    entry: str,
    require_agent: bool,
    playground: bool = False,
) -> None:
    if target_dir is not None:
        os.chdir(target_dir)
    if fallback:
        _run_fallback(
            port=port, host=host, reload_agents=reload_agents, otel_to_cloud=otel_to_cloud
        )
        return

    open_playground = playground or entry in ("alias", "adk-web")
    cwd = Path.cwd()
    root, name = _find_agent(cwd)
    cfg: ProjectConfig | None = None
    if root is not None:
        with contextlib.suppress(Exception):
            cfg = read_project_config(str(root))
    if (
        open_playground
        and root is not None
        and cfg is not None
        and cfg.language not in _ACC_LOCAL_RUNTIME_LANGUAGES
    ):
        logger.info(
            "ACC local playground does not support %s yet; starting standalone playground.",
            cfg.language,
        )
        os.chdir(root)
        _run_fallback(
            port=port, host=host, reload_agents=reload_agents, otel_to_cloud=otel_to_cloud
        )
        return

    if port is not None:
        raise click.UsageError(
            "--port applies only with --fallback. "
            "To run the hub on another port: `agents-cli hub serve --port N`."
        )
    for option, flag in (
        ("host", "--host"),
        ("otel_to_cloud", "--otel-to-cloud"),
        ("reload_agents", "--reload-agents" if reload_agents else "--no-reload-agents"),
    ):
        if is_set_on_command_line(option):
            logger.warning("%s applies only with --fallback; ignoring it.", flag)

    if root is None and require_agent:
        chdir_project_root()  # raises the "no project here" error
    if root is None and playground:
        raise click.ClickException(
            "No agent project found in the current directory (or multiple agents exist); "
            "`--playground` requires a single agent.\n"
            "  Run from an agent directory, pass its path (`agents-cli ui --playground <dir>`), "
            "or run `agents-cli ui` to open ACC home."
        )

    if cfg is not None and name is not None:
        with contextlib.suppress(Exception):
            fallback_notice = missing_internal_runtime_notice(name, cfg)
            if fallback_notice:
                click.echo(f"Note: {fallback_notice}", err=True)

    recent_root = root if root is not None else recent_repo_for_dir(cwd)
    if recent_root is not None:
        # Register before ensuring the hub so both a running hub and a newly spawned one see it.
        with contextlib.suppress(OSError):
            register_launch_repo(recent_root)

    force_playground = open_playground
    local_runtime_supported = is_local_runtime_supported(
        cfg.language if cfg is not None else None
    )
    landing = (
        resolve_agent_landing(
            name,
            repo=root,
            force_playground=force_playground,
            local_runtime_supported=local_runtime_supported,
            pin=True,
        )
        if root is not None and name is not None
        else resolve_home_landing(
            has_local_agents=_has_local_agents_in(cwd),
            has_cloud_project=_has_connected_cloud_project(),
        )
    )

    def target_at(base: str) -> str:
        return format_landing_url(base, landing)

    # A hub this call spawns opens the page itself once it listens, so a slow start never holds
    # `ui` up; without a browser to open, `ui` waits so it can print the link.
    want_open = _should_open(open_)
    hub = ensure.ensure_hub(
        backoff=False,
        open_path=target_at("") if want_open else None,
        wait=ensure.START_WAIT_SECONDS if want_open else ensure.COLD_START_SECONDS,
    )
    if hub.state == ensure.STARTING and not hub.spawned:
        # An earlier command's hub won't open this page: wait for it, then open it here. If it died
        # meanwhile, this call spawns one (`spawned`) that opens the page.
        hub = ensure.ensure_hub(
            backoff=False,
            open_path=target_at("") if want_open else None,
            wait=ensure.COLD_START_SECONDS,
        )
    if not hub.running and hub.state != ensure.STARTING:
        message = hub.message or "Could not start the hub."
        if hub.state == ensure.PORT_BUSY:
            message += (
                " Run `agents-cli hub serve --port-fallback` by hand to use a free port."
            )
        raise click.ClickException(message)
    if hub.notice:
        click.echo(hub.notice, err=True)
    if hub.message and hub.state != ensure.STARTING:
        click.echo(hub.message, err=True)
    if hub.state == ensure.STARTING and not (want_open and hub.spawned):
        raise click.ClickException(hub.message or "The hub is still starting.")

    assert hub.url is not None
    target = target_at(_where.browser_url(hub.url))

    _telemetry.record_ui_entry(entry)

    if want_open and (hub.spawned or hub.state == ensure.STARTED):
        click.echo(target)
        # The hub's own open can fail (logged to hub.log), and we can't see it.
        rerun = "agents-cli ui --playground" if force_playground else "agents-cli ui"
        click.echo(f"If no browser opened, run `{rerun}` again.", err=True)
        return
    if want_open and _where.open_url(target):
        click.echo(target)
        return
    if open_:
        logger.warning("Could not open a browser for %s", target)
    click.echo(target)
    hint = _where.remote_hint(urlsplit(hub.url).port or _where.HUB_PORT_HINT)
    if hint and open_ is not False:
        click.echo(hint, err=True)


def _resolve_open(open_: bool | None, browser: bool | None) -> bool | None:
    return open_ if open_ is not None else browser


@click.command("ui")
@click.option(
    "--playground",
    is_flag=True,
    default=False,
    help="Open directly on the agent's Playground (chat) view (the default for supported local runtimes).",
)
@_ui_options(default_entry="agents-cli")
def cmd_ui(
    *,
    browser: bool | None,
    open_: bool | None,
    playground: bool,
    **kwargs: Any,
) -> None:
    """Open Agent Command Center.

    Opens the agent's Playground (chat) view by default when its local runtime
    is supported, or Overview otherwise; pass --playground to force Playground.
    """
    _run_acc_ui(
        open_=_resolve_open(open_, browser),
        require_agent=False,
        playground=playground,
        **kwargs,
    )


@click.command("playground", deprecated=True)
@_ui_options(default_entry="alias")
def cmd_playground(*, browser: bool | None, open_: bool | None, **kwargs: Any) -> None:
    """Start the local agent playground (use `agents-cli ui --playground`)."""
    _run_acc_ui(open_=_resolve_open(open_, browser), require_agent=True, **kwargs)
