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

"""Where the person's browser is, relative to this process (#900).

Read by the auto-start hook, `agents-cli ui` and the hub's Host rule.
"""

from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import sys
import webbrowser
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from google.agents.cli._runner import popen_resolved

# A DNS name only: `WEB_HOST` ends up in an allowed `Host` value.
_WEB_HOST = re.compile(r"[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?")
HUB_PORT_HINT = 8090
CONTAINER_MARKERS = (Path("/.dockerenv"), Path("/run/.containerenv"))
PROC_VERSION = Path("/proc/version")


def workstation_host() -> str | None:
    """Cloud Workstations' `$WEB_HOST` (lowercase), or None when unset or not a DNS name."""
    value = os.environ.get("WEB_HOST", "").strip().lower()
    return value if _WEB_HOST.fullmatch(value) else None


def workstation_host_for(port: int, host: str | None = None) -> str | None:
    """The `Host` Cloud Workstations sends for `port`: `<port>-$WEB_HOST`."""
    host = host or workstation_host()
    return f"{port}-{host}" if host else None


def over_ssh() -> bool:
    return bool(os.environ.get("SSH_CONNECTION"))


def in_dev_container() -> bool:
    # The Dev Containers extension sets REMOTE_CONTAINERS=true and VSCODE_REMOTE_CONTAINERS_SESSION
    # in the terminals and processes it starts.
    return os.environ.get("REMOTE_CONTAINERS") == "true" or bool(
        os.environ.get("VSCODE_REMOTE_CONTAINERS_SESSION")
    )


def in_wsl() -> bool:
    if os.environ.get("WSL_DISTRO_NAME"):
        return True
    try:
        return "microsoft" in PROC_VERSION.read_text(encoding="utf-8").lower()
    except OSError:
        return False


def in_plain_container() -> bool:
    """A container that is not a dev container (or a Cloud Workstation, which is one too)."""
    return (
        any(p.exists() for p in CONTAINER_MARKERS)
        and not in_dev_container()
        and workstation_host() is None
    )


def browser_is_elsewhere() -> bool:
    """A browser opened here would open on the wrong machine."""
    return over_ssh() or in_dev_container() or workstation_host() is not None


def browser_url(url: str) -> str:
    """The hub URL as the person's browser reaches it: the Cloud Workstations one there."""
    host = workstation_host()
    parts = urlsplit(url)
    if host is None or parts.port is None:
        return url
    netloc = workstation_host_for(parts.port, host)
    return urlunsplit(parts._replace(scheme="https", netloc=netloc or parts.netloc))


def remote_hint(port: int = HUB_PORT_HINT) -> str | None:
    """The line telling the person how to reach the hub from their laptop, if they need it."""
    if in_dev_container():
        return "VS Code forwards the port; run `agents-cli ui --no-open` for the URL."
    if over_ssh():
        return (
            f"On your laptop: `ssh -L {port}:localhost:{port} {socket.gethostname()}`, "
            "then `agents-cli ui --no-open` for the URL."
        )
    return None


def open_url(url: str) -> bool:
    """Open `url` in the person's browser; False when none opened."""
    if not in_wsl():
        return webbrowser.open(url)
    # A Linux browser, if any, is not the person's: hand the URL to Windows.
    launcher = shutil.which("wslview") or shutil.which("explorer.exe")
    if not launcher:
        return False
    # explorer.exe exits 1 even when it opened the URL, so don't wait or read the status.
    popen_resolved(
        [launcher, url],
        resolve_executable=False,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return True


def native_windows() -> bool:
    return sys.platform == "win32"
