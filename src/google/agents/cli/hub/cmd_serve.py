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

"""agents-cli hub serve."""

from __future__ import annotations

import logging
import os
import signal
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import click

from google.agents.cli import __version__, _where
from google.agents.cli._click import directory_option
from google.agents.cli._credentials import LocalCredentials
from google.agents.cli._internal_loader import load_internal
from google.agents.cli._local_repos import (
    clear_session_repo,
    recent_repo_for_dir,
    register_launch_repo,
)
from google.agents.cli._server_process import TERMINATION_SIGNALS, signals_restored
from google.agents.cli.extension._paths import user_config_root
from google.agents.cli.hub.activity_feed import ActivityFeed, EndedCommand, activity_path
from google.agents.cli.hub.api import API_PREFIX, HubContext
from google.agents.cli.hub.brand import ENV_LOGO, LOGO_HELP, is_url, load_logo
from google.agents.cli.hub.cache import (
    LOCAL_SYNC_INTERVAL_SECONDS,
    REFRESH_MIN_AGE_SECONDS,
    CacheScope,
    DebouncedInvalidator,
    HubCache,
    activity_affects,
    affects_for_scopes,
    hub_job_operation,
    scopes_for_activity_command,
    scopes_for_job_operation,
)
from google.agents.cli.hub.ensure import (
    ENV_PORT,
    _probe,
    env_port,
    hub_log_path,
    record_is_live,
    starting_path,
)
from google.agents.cli.hub.executor import HubExecutor
from google.agents.cli.hub.fleet_runner import InProcessFleet
from google.agents.cli.hub.host_policy import ENV_HOST
from google.agents.cli.hub.instance import (
    claim_instance,
    hub_dir,
    instance_path,
    remove_own_instance,
)
from google.agents.cli.hub.server import INDEX_FILE, HubServer
from google.agents.cli.hub.ui_assets import (
    in_source_checkout,
    no_ui_hint,
    packaged_ui_dir,
)
from google.agents.cli.hub.usage import HubUsage
from google.agents.cli.hub.warmup import RouteWarmer, warm_paths


def _env_nonneg_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value >= 0.0 else default


def find_ui_dir(start: Path) -> Path | None:
    """The built UI to serve.

    An installed package serves its bundled UI. In a source checkout a fresh
    `ui/dist` wins over the bundled copy, which `make ui-fetch` can leave stale.
    """
    packaged = packaged_ui_dir()
    if packaged is not None and not in_source_checkout():
        return packaged
    candidates = [start, *start.parents, *Path(__file__).resolve().parents]
    for base in candidates:
        ui_dir = base / "ui" / "dist"
        if (ui_dir / INDEX_FILE).is_file():
            return ui_dir
    return packaged


logger = logging.getLogger(__name__)
# Derived from declarative `Route(..., warm=True)` flags (kept for callers such as hub_bench).
WARM_PATHS: tuple[str, ...] = warm_paths(host="local")


# The port `agents-cli ui` already uses, so one address per machine.
DEFAULT_PORT = 8090


@click.command("serve")
@click.option(
    "--host",
    "host",
    type=click.Choice(["local", "remote"]),
    default="local",
    show_default=True,
    envvar=ENV_HOST,
    help="local serves one person on 127.0.0.1. remote is the team instance: "
    "it listens on every interface, needs IAP in front, and reads as each "
    "signed-in person.",
)
@click.option(
    "--port",
    type=click.IntRange(0, 65535),
    default=None,
    help=f"Port to listen on. Defaults to {DEFAULT_PORT} (or {ENV_PORT}), so the page keeps its "
    "address (and its saved preferences) across restarts. 0 always picks a free port; with --host remote the "
    "default is the PORT environment variable.",
)
@click.option(
    "--ui-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    envvar="ACC_UI_DIR",
    help="Built ACC UI to serve (a folder with index.html). "
    "Defaults to the UI bundled with agents-cli, else the nearest ui/dist.",
)
@click.option(
    "--port-fallback",
    is_flag=True,
    help="Use a free port when the default is busy (by hand only). Without it "
    "the busy port is the lock: a second hub exits.",
)
@directory_option(
    help="Agent project directory to register with the local hub (defaults to current directory).",
)
@click.option("--logo", "logo_source", default=None, envvar=ENV_LOGO, help=LOGO_HELP)
@click.option(
    "--open",
    "open_path",
    default=None,
    hidden=True,
    callback=lambda ctx, param, value: _same_hub_path(value),
    help="Once listening, open this path (with query and fragment) of this hub in the browser.",
)
def cmd_serve(
    *,
    host: str,
    port: int | None,
    ui_dir: Path | None,
    port_fallback: bool,
    directory: Path | None,
    logo_source: str | None,
    open_path: str | None,
) -> None:
    """Run the hub in the foreground (containers and debugging).

    Serves the built UI at / and JSON routes under /api/v1, on 127.0.0.1 only,
    on port 8090 or --port. A busy port is an error (a hub already runs), unless
    --port-fallback picks a free one.
    Takes no token: any process on this machine can call it, as it could run
    the CLI. A request whose Origin is another site is refused. Runs until
    Ctrl-C.

    ACC_SKIP_ONBOARDING=1 opens the UI in Builder without the welcome steps,
    for a hub shown inside another tool.

    \b
    Examples:
      agents-cli hub serve
      agents-cli hub serve --port 8090
      agents-cli hub serve --logo ./team-logo.svg
      curl -s -H 'X-ACC-Client: 1' http://localhost:8090/api/v1/agents
    """
    if host == "remote" and directory is not None:
        raise click.UsageError("-C/--directory is only supported with --host local.")
    if host == "remote":
        internal = load_internal()
        if internal is None:
            raise click.ClickException(
                "Remote team hosting is not included in this build. "
                "Run locally with `agents-cli hub serve`."
            )
        if logo_source and is_url(logo_source):
            raise click.ClickException(
                "Remote team hosting reads a logo file baked into the container image."
            )
        logo = load_logo(logo_source) if logo_source else None
        internal.serve_team_instance(
            port=port or 0,
            ui_dir=ui_dir,
            logo=logo,
            find_ui_dir=find_ui_dir,
            start_fork_server=_start_fork_server,
        )
        return
    logo = load_logo(logo_source) if logo_source else None
    if ui_dir is not None and not (ui_dir / INDEX_FILE).is_file():
        raise click.ClickException(f"No {INDEX_FILE} in {ui_dir}. {no_ui_hint()}")
    if ui_dir is None:
        ui_dir = find_ui_dir(Path.cwd())
    if port_fallback and port is not None:
        raise click.UsageError("--port-fallback needs the default port: drop --port.")
    if port is None and not port_fallback:
        port = env_port()

    # Never the launch cwd (Q41): a hub run by hand in a repo lists that repo from recent.json.
    neutral = hub_dir()
    neutral.mkdir(parents=True, exist_ok=True)
    launch_dir = directory.resolve() if directory is not None else Path.cwd()
    launch_repo = recent_repo_for_dir(launch_dir)
    if launch_repo is not None:
        register_launch_repo(launch_repo)
    # Its own credentials: the session check's `gcloud` lookup (about a
    # second) must not hold up the first fleet read.
    user_config_dir = user_config_root()
    refresh_min_age_s = _env_nonneg_float(
        "ACC_CACHE_REFRESH_MIN_AGE_SECONDS", REFRESH_MIN_AGE_SECONDS
    )
    sync_interval_s = _env_nonneg_float(
        "ACC_LOCAL_SYNC_INTERVAL_SECONDS", LOCAL_SYNC_INTERVAL_SECONDS
    )
    cache = HubCache(refresh_min_age_seconds=refresh_min_age_s)
    executor = HubExecutor.default(
        user_config_dir=user_config_dir,
        host="local",
        in_process_fleet=InProcessFleet(
            LocalCredentials(), cache=cache, project_dir=neutral
        ),
    )
    usage = HubUsage(
        click.get_current_context().find_root().command,
        user_config_dir=user_config_dir,
    )
    context = HubContext(
        project_dir=neutral,
        user_config_dir=user_config_dir,
        executor=executor,
        cache=cache,
        logo=logo,
        usage=usage,
        sync_interval=sync_interval_s,
    )
    server = _bind_local(context, ui_dir, port, port_fallback)
    server.on_close(executor.close)
    server.on_close(usage.flush)
    _start_fork_server(executor, neutral)

    feed_box: list[ActivityFeed] = []
    invalidator, on_activity_end = _wire_activity_invalidation(context, cache, feed_box)
    server.on_close(invalidator.close)

    feed = ActivityFeed(
        activity_path(),
        server.idle,
        on_command_end=on_activity_end,
        affects_for_command=activity_affects,
    )
    feed_box.append(feed)
    object.__setattr__(context, "activity", feed)  # frozen, like `jobs`
    feed.start()
    server.on_close(feed.stop)

    # Stopping the local runtimes as `with server` exits can take seconds; a
    # second Ctrl-C or signal must not cut it short and leave runtimes running.
    with signals_restored((signal.SIGINT, *TERMINATION_SIGNALS)), server:
        # SIGTERM (`hub stop`) and SIGHUP (the terminal closed) unwind like
        # Ctrl-C, so the record goes in `finally`.
        for sig in TERMINATION_SIGNALS:
            signal.signal(sig, _exit_on_signal)
        record = instance_path()
        holds_record = False
        stop_watching = None
        try:
            # Any local hub claims the record when no live recorded hub holds it,
            # so later commands find a hub started on a custom or fallback port.
            # The default-port hub always takes the record, so it never ends up unrecorded
            # once a custom-port hub that claimed it first exits.
            def holds_it(rec: dict[str, Any]) -> bool:
                if server.port == DEFAULT_PORT and rec.get("port") != DEFAULT_PORT:
                    return False
                return record_is_live(rec)

            try:
                holds_record = claim_instance(
                    record, port=server.port, version=__version__, is_live=holds_it
                )
            except click.ClickException as e:
                if server.port == DEFAULT_PORT:
                    raise
                logger.warning("%s; later commands won't find this hub.", e.message)
            if holds_record:
                _truncate_own_log()
                starting_path().unlink(missing_ok=True)
            click.echo(f"ACC hub: {server.url}")
            click.echo(f"API:     {server.url.rstrip('/')}{API_PREFIX}")
            if ui_dir is None:
                logger.warning("No UI found, so only the API is served. %s", no_ui_hint())
            else:
                click.echo(f"UI from: {ui_dir}")
            if logo is not None:
                click.echo(f"Logo:    {logo_source} ({logo.content_type})")
            click.echo("Press Ctrl-C to stop.")
            _warm_reads(server)
            # Only the hub that holds the record (port 8090) opens: the caller waits on that one.
            if open_path and holds_record:
                threading.Thread(
                    target=_open_in_browser, args=(server, open_path), daemon=True
                ).start()
            # `shutdown` waits for `serve_forever`, so it runs on the watcher's thread.
            stop_watching = server.idle.watch(server.shutdown)
            server.serve_forever()
        except (KeyboardInterrupt, SystemExit):
            click.echo("\nStopped.")
        finally:
            for sig in (signal.SIGINT, *TERMINATION_SIGNALS):
                signal.signal(sig, signal.SIG_IGN)
            if stop_watching is not None:
                stop_watching.set()
            if holds_record:
                remove_own_instance(record)
                clear_session_repo()


def _wire_activity_invalidation(
    context: HubContext,
    cache: HubCache,
    feed_box: list[Any],
    *,
    clock: Callable[[], float] | None = None,
) -> tuple[DebouncedInvalidator, Callable[[EndedCommand], None]]:
    """Wire `HubContext.on_job_end_invalidated` and `ActivityFeed.on_command_end`."""

    def _on_invalidation_flushed(
        flushed_scopes: tuple[CacheScope, ...], agents: tuple[str, ...]
    ) -> None:
        if feed_box:
            feed_box[0].emit_invalidated(
                affects_for_scopes(flushed_scopes), agents=agents
            )

    inv_kwargs: dict[str, Any] = {"on_flush": _on_invalidation_flushed}
    if clock is not None:
        inv_kwargs["clock"] = clock
    invalidator = DebouncedInvalidator(cache.invalidate, **inv_kwargs)
    object.__setattr__(
        context,
        "on_job_end_invalidated",
        lambda scopes, agent: _on_invalidation_flushed(scopes, (agent,) if agent else ()),
    )

    def _on_activity_end(ended: EndedCommand) -> None:
        # Owned hub jobs (`eval.run`, `eval.grade`, `deploy`, `sources.setup`,
        # `deployments.alerts.sync`, `hub.actions.run`) already invalidate and emit
        # `invalidated` via `on_job_end_invalidated`; skip their activity end regardless of
        # order. Unowned ACC hub-job records (orphaned jobs from before a hub restart or
        # sub-commands inheriting another job's `AGENTS_CLI_JOB_ID`) schedule the matching
        # job-operation scopes so orphaned deploys clear the same scopes as owned ones.
        op = hub_job_operation(ended.command_path) if ended.caller == "acc" else None
        if op:
            if context.jobs.owns(ended.job_id, operation=op):
                return
            scopes = scopes_for_job_operation(op)
        else:
            scopes = scopes_for_activity_command(ended.command_path)
        if scopes:
            invalidator.schedule(scopes, agent=ended.agent)

    return invalidator, _on_activity_end


def _same_hub_path(value: str | None) -> str | None:
    """`value` when it is a path on this hub (no scheme, host or backslash), else a usage error."""
    if value is None:
        return None
    parts = urlsplit(value)
    if (
        not value.startswith("/")
        or value.startswith("//")
        or "\\" in value
        or parts.scheme
        or parts.netloc
    ):
        raise click.BadParameter("must be a path on this hub, such as /#/page.")
    return value


def _open_in_browser(server: HubServer, open_path: str) -> None:
    """Open `open_path` of this hub in the browser; a failure only reaches hub.log."""
    try:
        if not _where.open_url(server.url.rstrip("/") + open_path):
            logger.warning("Could not open a browser for %s", server.url)
    except Exception:
        logger.warning("Could not open a browser for %s", server.url, exc_info=True)


def _truncate_own_log() -> None:
    """Empty `hub.log` when it is this process's stdout: the hub that won port 8090 owns it."""
    try:
        sys.stdout.flush()
        sys.stderr.flush()
        if os.path.samestat(os.fstat(1), os.stat(hub_log_path())):
            os.ftruncate(1, 0)
    except (OSError, ValueError):
        pass


def _exit_on_signal(signum: int, frame: Any) -> None:
    raise SystemExit(0)


def _bind_local(
    context: HubContext,
    ui_dir: Path | None,
    port: int | None,
    fallback: bool = False,
) -> HubServer:
    """The local hub on `port`, or DEFAULT_PORT. Busy means another hub holds it: exit.

    Only `--port-fallback` (by hand) tries a free port next.
    """
    try:
        return HubServer(context, ui_dir, port=DEFAULT_PORT if port is None else port)
    except OSError as e:
        if port is not None or not fallback:
            _exit_if_hub_runs(DEFAULT_PORT if port is None else port)
            raise click.ClickException(
                f"Could not listen on port {DEFAULT_PORT if port is None else port}: {e}. "
                "A hub may already run: see `agents-cli hub logs -f` and `hub stop`."
            ) from e
        busy = e
    held_by = _acc_hub_on(DEFAULT_PORT)
    if held_by is not None:
        raise click.ClickException(
            f"An ACC hub (pid {held_by.get('pid')}) holds port {DEFAULT_PORT}; "
            "--port-fallback is for another program on it. Use `agents-cli hub stop`."
        )
    try:
        server = HubServer(context, ui_dir, port=0)
    except OSError as e:
        raise click.ClickException(
            f"Could not listen on port {DEFAULT_PORT}: {busy}"
        ) from e
    click.echo(
        f"Port {DEFAULT_PORT} was busy, so the hub is on port {server.port}. "
        "Preferences saved on port "
        f"{DEFAULT_PORT} won't carry over; use --port to pick another."
    )
    return server


def _acc_hub_on(port: int) -> dict | None:
    """L1's body when an ACC hub answers on `port`, else None."""
    try:
        return _probe(port)
    except TimeoutError:
        return None


def _exit_if_hub_runs(port: int) -> None:
    """An ACC hub already answers on `port`: say where and exit 0, which is not a failure."""
    body = _acc_hub_on(port)
    if body is None:
        return
    click.echo(
        f"Hub already running at http://localhost:{port} (v{body.get('version')}, pid {body.get('pid')}). "
        "Follow logs: `agents-cli hub logs -f`. Stop: `agents-cli hub stop`."
    )
    raise SystemExit(0)


def _start_fork_server(executor: HubExecutor, cwd: Path) -> None:
    """Warm this hub's fork server in the background: commands spawn until it is ready."""
    threading.Thread(
        target=executor.start_fork_server,
        args=(cwd,),
        name="fork-server",
        daemon=True,
    ).start()


def _warm_reads(server: HubServer) -> None:
    """Start the declaratively marked warm reads now, so the page finds them done or joins the run.

    Local only: on a remote host every read is a signed-in person's own.
    """
    RouteWarmer(server.context, routes=server.routes).warm_async()
