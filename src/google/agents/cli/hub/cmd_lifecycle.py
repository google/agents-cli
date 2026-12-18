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

"""agents-cli hub start, stop, restart and logs (#894); `hub status` is in cmd_status."""

from __future__ import annotations

import contextlib
import os
import sys
import time
from collections.abc import Callable
from pathlib import Path

import click

from google.agents.cli.hub import ensure


def _detail(hub: ensure.Hub) -> str:
    return f"{hub.url} (v{hub.version}, pid {hub.pid})"


def _start() -> ensure.Hub:
    """Start or reuse the hub and print the outcome; a hub that does not answer is an error."""
    hub = ensure.ensure_hub(backoff=False, wait=ensure.COLD_START_SECONDS)
    if hub.notice:
        click.echo(hub.notice, err=True)
    if not hub.running:
        raise click.ClickException(
            hub.message or "The hub is not running; see `agents-cli hub logs`."
        )
    verb = "started" if hub.state == ensure.STARTED else "already running"
    click.echo(f"Hub {verb} at {_detail(hub)}.")
    return hub


def _stop() -> None:
    result = ensure.stop_hub()
    click.echo(result.message, err=not result.ok)
    if not result.ok:
        raise SystemExit(1)


@click.command("start")
def cmd_start() -> None:
    """Start the hub in the background and print its URL.

    Safe to repeat: with a hub running it prints the URL and exits 0.
    """
    _start()


@click.command("stop")
def cmd_stop() -> None:
    """Stop the background hub."""
    _stop()


@click.command("restart")
def cmd_restart() -> None:
    """Stop the hub, then start it. Open tabs reconnect on their own."""
    _stop()
    _start()


def _write(chunk: bytes) -> None:
    sys.stdout.buffer.write(chunk)
    sys.stdout.buffer.flush()


def _follow(
    path: Path, sleep: Callable[[float], None] = time.sleep, interval: float = 0.25
) -> None:
    """Print `path` as it grows until interrupted. A new file or a smaller one is a new run: start over."""
    pos, ident = 0, None
    while True:
        try:
            with path.open("rb") as f:
                stat = os.fstat(f.fileno())
                if (ident is not None and stat.st_ino != ident) or stat.st_size < pos:
                    pos = 0
                ident = stat.st_ino
                f.seek(pos)
                chunk = f.read()
                pos = f.tell()
        except OSError:
            chunk = b""
        if chunk:
            _write(chunk)
        sleep(interval)


@click.command("logs")
@click.option(
    "-f",
    "--follow",
    "follow",
    is_flag=True,
    help="Keep printing new lines; Ctrl-C stops.",
)
def cmd_logs(follow: bool) -> None:
    """Print the background hub's log; -f follows it."""
    path = ensure.hub_log_path()
    if not path.is_file():
        raise click.ClickException(
            f"No hub log at {path}. The hub has not run in the background yet: `agents-cli hub start`."
        )
    try:
        if follow:
            _follow(path)
        else:
            _write(path.read_bytes())
    except KeyboardInterrupt:
        pass
    except BrokenPipeError:
        # Stdout closed (`| head`): point it at devnull so exit does not flush into the dead pipe.
        with contextlib.suppress(OSError, ValueError):
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
