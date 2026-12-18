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

"""agents-cli usage telemetry.

Every `agents-cli <cmd>` invocation can emit one structured usage signal
(command path, exit code, error class, duration): an OTLP log record POSTed to
the Telemetry API (``telemetry.googleapis.com/v1/logs``).

Each signal is written as a log entry to the caller's GCP project
(``GOOGLE_CLOUD_PROJECT``, else the ADC default project), queryable at
``logName=projects/<id>/logs/agents-cli``, where they can analyze their own
agents-cli usage. The request headers also carry tokens for agents-cli usage
analytics, which help improve the CLI experience. The tokens hold only CLI
metadata: the CLI and Python versions, the OS and its release, the CPU
architecture, the command path and a random per-invocation id, plus
``environment/acc`` when Agent Command Center ran the command.

The ACC hub runs many commands for its pages, mostly in process or in children
with telemetry off, so it records them itself (``hub/usage.py``): one signal per
command path a page request read, sent through :func:`record_batch`, which
starts one child per batch instead of one per command.

``record_invocation()`` runs as the command exits. For a recorded invocation it
spawns a detached child process (``python -P .../_telemetry_worker.py``) with
the signal as an argument; the CLI exits without waiting. The child
resolves the caller's project and credentials and passes the signal to a
``deliver`` callable, which POSTs it.

Telemetry prints nothing: the child's output goes to the null device and it
configures no logging, so its failures are dropped.

Consent resolution order (highest precedence first):
1. ``DO_NOT_TRACK`` (any non-empty value) -> disabled.
2. ``AGENTS_CLI_TELEMETRY`` (``0/false/no/off`` -> disabled; ``1/true/yes/on`` -> enabled).
3. Persistent user config (``~/.config/agents-cli/config.json`` on Linux/macOS,
   ``%APPDATA%\\agents-cli\\config.json`` on Windows) holding ``{"telemetry": true|false}``.
4. Read-only ADK opt-out fallback: ``~/.adk/config.json`` holding ``{"telemetry": false}``
   disables reporting unless overridden by (2) or (3).
5. Default: enabled.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import platform
import sys
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import click

from google.agents.cli._click import (
    COMMAND_INVOKED_META_KEY,
    COMMAND_PATH_META_KEY,
    EXTENSION_PATH_SEPARATOR,
)

UI_ENTRY_EVENT = "ui_entry"
UI_ENTRIES = ("agents-cli", "alias", "adk-web")

DO_NOT_TRACK_ENV = "DO_NOT_TRACK"
TELEMETRY_ENV = "AGENTS_CLI_TELEMETRY"
CONFIG_FILENAME = "config.json"
ADK_CONFIG_DIRNAME = ".adk"
TELEMETRY_CONFIG_KEY = "telemetry"
TELEMETRY_STATUS_SCHEMA = "telemetry-status/v1"

SOURCE_DO_NOT_TRACK = "do_not_track"
SOURCE_ENV = "env"
SOURCE_CONFIG = "config"
SOURCE_ADK_CONFIG = "adk_config"
SOURCE_DEFAULT = "default"

_OFF_VALUES = frozenset({"0", "false", "no", "off"})
_ON_VALUES = frozenset({"1", "true", "yes", "on"})


class TelemetryConfigError(Exception):
    """Raised when persistent telemetry consent config cannot be read or written."""


@dataclass(frozen=True)
class TelemetryStatus:
    """Resolved CLI usage telemetry consent state and provenance."""

    enabled: bool
    source: str
    config_path: Path
    config_value: bool | None
    adk_config_path: Path
    adk_config_value: bool | None
    env_override: str | None = None
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema": TELEMETRY_STATUS_SCHEMA,
            "enabled": self.enabled,
            "source": self.source,
            "config_path": str(self.config_path),
            "config_value": self.config_value,
            "adk_config_path": str(self.adk_config_path),
            "adk_config_value": self.adk_config_value,
            "env_override": self.env_override,
        }
        if self.warnings:
            payload["warnings"] = list(self.warnings)
        return payload


@dataclass(frozen=True)
class _Signal:
    """One invocation's outcome, passed to the child and then to ``deliver``."""

    command_path: str
    exit_code: int
    duration_ms: int
    error_class: str | None
    invocation_id: str
    event: str | None = None
    attributes: dict[str, str | int] | None = None
    # "acc" when Agent Command Center ran the command; else None.
    environment: str | None = None
    # Project config layout at invocation time: "dotdir", "legacy", or "none".
    config_layout: str | None = None


# The only environment a record names: `AGENTS_CLI_CALLER=acc` marks a hub child.
# Sent as the `environment/` token, which Google's API usage pipeline keeps for
# agents-cli (as `sdk_environment`, beside `command/` as `sdk_command`); a token
# it does not know is dropped there.
ENVIRONMENT_ACC = "acc"
_CALLER_ENV = "AGENTS_CLI_CALLER"
# Fallback destination project preserved when `hub/ensure.py` scrubs
# `GOOGLE_CLOUD_PROJECT` so the hub stays project-neutral for fleet reads.
TELEMETRY_PROJECT_ENV = "AGENTS_CLI_TELEMETRY_PROJECT"
# Optional `(event, attributes)` attached by a command so `record_invocation()`
# carries it in the single exit signal instead of emitting a second request.
_INVOCATION_EVENT_META_KEY = "agents_cli.telemetry_event"

# Telemetry (OTLP) API logs endpoint. OTLP/HTTP with JSON encoding.
_TELEMETRY_LOGS_URL = "https://telemetry.googleapis.com/v1/logs"
# Log id: entries land at logName=projects/<project>/logs/agents-cli.
_LOG_ID = "agents-cli"
# Commands we never emit signals for, matched as path prefixes: "login" also
# covers its subcommands and an extension's override of it ("login~ext").
_SKIP_COMMANDS = frozenset({"login", "setup", "telemetry"})

# Script the detached child runs.
_CHILD_SCRIPT = str(Path(__file__).with_name("_telemetry_worker.py"))
# The child gives up after this long, so a hung credential lookup or request
# can't keep it running. A cold run, including a gcloud project lookup, takes a
# few seconds.
_CHILD_DEADLINE_S = 10.0
# A batch (see `record_batch`) gets this much more per extra signal, and holds
# at most `MAX_BATCH` signals, so its argument stays far below the OS limit.
_PER_SIGNAL_S = 0.5
MAX_BATCH = 50
# Bounds on the POST, within the child's deadline.
_CONNECT_TIMEOUT_S = 3.0
_READ_TIMEOUT_S = 5.0


def user_config_path() -> Path:
    """Return the path to the persistent agents-cli user config file."""
    # Mirrors extension._paths.user_config_root() without importing extension/
    # at CLI startup (main.py imports _telemetry at module scope).
    if sys.platform == "win32":
        base = os.environ.get("APPDATA")
        root = (
            Path(base) / "agents-cli"
            if base
            else Path.home() / "AppData" / "Roaming" / "agents-cli"
        )
    else:
        root = Path.home() / ".config" / "agents-cli"
    return root / CONFIG_FILENAME


def adk_config_path() -> Path:
    """Return the path to the ADK user config file (read-only fallback)."""
    return Path.home() / ADK_CONFIG_DIRNAME / CONFIG_FILENAME


def is_telemetry_enabled() -> bool:
    """True if telemetry is configured to emit (not opted out).

    This reflects *configuration*, not whether a given invocation will actually
    deliver — emission additionally requires resolvable credentials and a
    project at runtime (checked in the child process).
    """
    env_override, _ = _env_telemetry_override()
    if env_override is not None:
        return env_override[0]
    config_value, _ = _read_telemetry_setting(user_config_path())
    if config_value is not None:
        return config_value
    adk_value, _ = _read_telemetry_setting(adk_config_path())
    return adk_value is not False


def get_telemetry_status(
    *,
    config_path: Path | None = None,
    adk_path: Path | None = None,
) -> TelemetryStatus:
    """Resolve effective telemetry consent state, provenance, and any config warnings."""
    resolved_config = config_path if config_path is not None else user_config_path()
    resolved_adk = adk_path if adk_path is not None else adk_config_path()

    config_value, config_warning = _read_telemetry_setting(resolved_config)
    adk_value, adk_warning = _read_telemetry_setting(resolved_adk)
    env_override, env_warning = _env_telemetry_override()
    warnings = tuple(
        w for w in (env_warning, config_warning, adk_warning) if w is not None
    )

    if env_override is not None:
        enabled, source, override_desc = env_override
    elif config_value is not None:
        enabled, source, override_desc = config_value, SOURCE_CONFIG, None
    elif adk_value is False:
        enabled, source, override_desc = False, SOURCE_ADK_CONFIG, None
    else:
        enabled, source, override_desc = True, SOURCE_DEFAULT, None

    return TelemetryStatus(
        enabled=enabled,
        source=source,
        config_path=resolved_config,
        config_value=config_value,
        adk_config_path=resolved_adk,
        adk_config_value=adk_value,
        env_override=override_desc,
        warnings=warnings,
    )


def write_telemetry_consent(
    enabled: bool,
    *,
    config_path: Path | None = None,
) -> Path:
    """Persist ``{"telemetry": enabled}`` to the agents-cli user config file.

    Preserves unrelated keys in ``config.json`` and writes atomically. Never
    modifies ``~/.adk/config.json``.
    """
    path = config_path if config_path is not None else user_config_path()
    data = _load_config_object(path)
    data[TELEMETRY_CONFIG_KEY] = enabled
    _atomic_write_json(path, data)
    return path


def _env_telemetry_override() -> tuple[tuple[bool, str, str] | None, str | None]:
    """Return ``(override, warning)`` from telemetry env vars."""
    # DO_NOT_TRACK: any non-empty value always disables telemetry.
    if os.environ.get(DO_NOT_TRACK_ENV):
        return (False, SOURCE_DO_NOT_TRACK, DO_NOT_TRACK_ENV), None
    raw = os.environ.get(TELEMETRY_ENV)
    if raw is None:
        return None, None
    normalized = raw.strip().lower()
    if not normalized:
        return None, None
    if normalized in _OFF_VALUES:
        return (False, SOURCE_ENV, f"{TELEMETRY_ENV}={raw}"), None
    if normalized in _ON_VALUES:
        return (True, SOURCE_ENV, f"{TELEMETRY_ENV}={raw}"), None
    logging.debug("Ignoring unrecognized %s value %r", TELEMETRY_ENV, raw)
    return (
        None,
        f"Ignoring unrecognized {TELEMETRY_ENV}={raw!r} "
        "(expected 0/false/no/off or 1/true/yes/on).",
    )


def _read_telemetry_setting(path: Path) -> tuple[bool | None, str | None]:
    """Read boolean ``telemetry`` key from a JSON config file without raising."""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, None
    except (OSError, UnicodeDecodeError) as exc:
        logging.debug("Failed to read telemetry config %s: %s", path, exc)
        return None, f"Could not read {path}: {exc}"
    if not raw.strip():
        return None, None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        logging.debug("Failed to parse telemetry config %s: %s", path, exc)
        return None, f"Ignoring invalid JSON in {path}: {exc.msg}."
    if not isinstance(parsed, dict):
        logging.debug("Telemetry config %s is not a JSON object", path)
        return None, f"Ignoring {path}: expected a JSON object."
    val = parsed.get(TELEMETRY_CONFIG_KEY)
    if val is None:
        return None, None
    if isinstance(val, bool):
        return val, None
    logging.debug("Ignoring non-boolean %r value in %s", TELEMETRY_CONFIG_KEY, path)
    return (
        None,
        f"Ignoring non-boolean '{TELEMETRY_CONFIG_KEY}' value in {path} "
        "(expected true or false).",
    )


def _load_config_object(path: Path) -> dict[str, Any]:
    """Read an existing JSON object from ``path``, or return ``{}`` if absent/empty."""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as exc:
        raise TelemetryConfigError(
            f"Could not read {path}: {exc}. Fix or remove the file and try again."
        ) from exc
    if not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise TelemetryConfigError(
            f"Could not parse {path}: {exc.msg}. Fix or remove the file and try again."
        ) from exc
    if not isinstance(parsed, dict):
        raise TelemetryConfigError(
            f"Invalid config in {path}: expected a JSON object. "
            "Fix or remove the file and try again."
        )
    return dict(parsed)


def _atomic_write_json(path: Path, data: Mapping[str, Any]) -> None:
    """Write ``data`` as formatted JSON via a sibling temp file and atomic replace."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise TelemetryConfigError(
            f"Could not create directory {path.parent}: {exc}"
        ) from exc
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    content = json.dumps(dict(data), indent=2, sort_keys=True) + "\n"
    try:
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise TelemetryConfigError(f"Could not write {path}: {exc}") from exc


def error_class_of(exc: BaseException) -> str:
    """The ``error_class`` recorded for ``exc``, e.g. ``ClickException/CalledProcessError``.

    Commands wrap most failures as ``raise click.ClickException(...) from e``, so
    the class alone would rarely tell failures apart; the direct cause's class
    is appended when there is one.
    """
    name = type(exc).__name__
    if exc.__cause__ is not None:
        return f"{name}/{type(exc.__cause__).__name__}"
    return name


def _command_path(ctx: click.Context) -> str | None:
    """Return the dotted subcommand path for the current invocation.

    ``agents-cli scaffold create --name x`` -> ``"scaffold.create"``. The chain
    is recorded on ``ctx.meta`` by ``LazyGroup.resolve_command`` as Click dispatches
    each level (see ``COMMAND_PATH_META_KEY``), so this is just a read — no argv
    parsing. Returns ``None`` when no subcommand resolved (``agents-cli``,
    ``agents-cli --help``, an unknown command).

    Segments served by an extension carry ``EXTENSION_PATH_MARKER``: an
    overridden built-in reads ``eval.generate~ext``, and a command an extension
    adds reads ``eval.~ext``, never its name.

    Dots keep the path a single token with no spaces, as the ``command/<path>``
    header token requires.
    """
    parts = ctx.meta.get(COMMAND_PATH_META_KEY)
    return ".".join(parts) if parts else None


def _environment() -> str | None:
    """``ENVIRONMENT_ACC`` when this process is a hub child, else None."""
    return ENVIRONMENT_ACC if os.environ.get(_CALLER_ENV) == ENVIRONMENT_ACC else None


def command_path_of(root: click.Command, args: Sequence[str]) -> str | None:
    """The dotted command path ``agents-cli <args>`` would record, or None.

    Resolves only command names against ``root``, the way Click dispatches them,
    so positional values (a trace id, a dataset id) are never part of the path,
    and extension-served segments carry ``EXTENSION_PATH_MARKER`` as in
    :func:`_command_path`. Unknown names end the path. Never raises.
    """
    try:
        ctx = click.Context(root, info_name="agents-cli", resilient_parsing=True)
        cmd: click.Command = root
        rest = list(args)
        while isinstance(cmd, click.Group) and rest and not rest[0].startswith("-"):
            _, found, rest = cmd.resolve_command(ctx, rest)
            if found is None:
                break
            cmd = found
        return _command_path(ctx)
    except Exception:
        return None


def _is_skipped(command_path: str) -> bool:
    """True if ``command_path`` is, or is under, one of ``_SKIP_COMMANDS``.

    Segments are compared without the extension that serves them, so an
    extension's override of a skipped command is skipped too.
    """
    segments = [s.partition(EXTENSION_PATH_SEPARATOR)[0] for s in command_path.split(".")]
    for skip in _SKIP_COMMANDS:
        prefix = skip.split(".")
        if segments[: len(prefix)] == prefix:
            return True
    return False


def _python_version() -> str:
    return f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"


def _cli_version() -> str:
    # __init__ is cheap (no rich); version.py would pull rich in via its module
    # top-level Console, so don't import get_current_version here.
    from google.agents.cli import __version__

    return __version__


def _build_request_headers(signal: _Signal) -> dict[str, str]:
    cli_version = _cli_version()
    py = _python_version()
    system = platform.system().lower()
    release = platform.release()
    arch = platform.machine().lower()

    shared_tokens = (
        f"google-agents-cli/{cli_version} "
        f"command/{signal.command_path} "
        f"invocation-id/{signal.invocation_id} "
        f"python/{py}"
    )
    if signal.environment:
        shared_tokens += f" environment/{signal.environment}"

    user_agent_os_tokens = (
        f"client-os/{system.upper()} client-os-ver/{release} client-pltf-arch/{arch}"
    )
    x_goog_api_client_os_token = f"{system}/{release}"

    user_agent = f"{user_agent_os_tokens} {shared_tokens}"
    x_goog_api_client = f"gl-python/{py} {x_goog_api_client_os_token} {shared_tokens}"

    return {
        "Content-Type": "application/json",
        "User-Agent": user_agent,
        "X-Goog-Api-Client": x_goog_api_client,
    }


def _any_value(value: str | int) -> dict:
    """Wrap a scalar as an OTLP AnyValue (int64 as a string, per proto3 JSON)."""
    if isinstance(value, int):
        return {"intValue": str(value)}
    return {"stringValue": value}


def _build_log_body(signal: _Signal) -> dict:
    """The invocation fields as an OTLP kvlist body.

    The Telemetry API turns a kvlist body into the entry's ``jsonPayload``
    (a string body would become ``textPayload``, and record attributes become
    string-only ``labels``). ``message`` gives Logs Explorer a readable summary
    line.
    """
    if signal.event:
        attrs = " ".join(f"{k}={v}" for k, v in (signal.attributes or {}).items())
        message = f"agents-cli {signal.event}" + (f" ({attrs})" if attrs else "")
    else:
        message = (
            f"agents-cli {signal.command_path} exited {signal.exit_code}"
            f" in {signal.duration_ms}ms"
        )
        if signal.error_class:
            message += f" ({signal.error_class})"
    fields: dict[str, str | int] = {
        "message": message,
        "command": signal.command_path,
        "exit_code": signal.exit_code,
        "duration_ms": signal.duration_ms,
        "agents_cli_version": _cli_version(),
        "python_version": _python_version(),
        "os": sys.platform,
        "invocation_id": signal.invocation_id,
    }
    if signal.event:
        fields["event"] = signal.event
    if signal.environment:
        fields["environment"] = signal.environment
    if signal.config_layout:
        fields["config_layout"] = signal.config_layout
    if signal.attributes:
        fields.update(signal.attributes)
    if signal.error_class:
        fields["error_class"] = signal.error_class
    return {
        "kvlistValue": {
            "values": [{"key": k, "value": _any_value(v)} for k, v in fields.items()]
        }
    }


def _build_otlp_logs(project: str, signal: _Signal) -> dict:
    """OTLP/HTTP JSON body for ``telemetry.googleapis.com/v1/logs``.

    One ``LogRecord`` whose body carries the invocation fields.
    ``severityNumber`` 9 is INFO in the OTLP severity scale.
    """
    now_ns = str(time.time_ns())
    return {
        "resourceLogs": [
            {
                "resource": {
                    "attributes": [
                        # Required by the Telemetry API: the destination project
                        # (distinct from the X-Goog-User-Project quota header).
                        {"key": "gcp.project_id", "value": {"stringValue": project}},
                        {"key": "service.name", "value": {"stringValue": _LOG_ID}},
                        {
                            "key": "service.version",
                            "value": {"stringValue": _cli_version()},
                        },
                    ]
                },
                "scopeLogs": [
                    {
                        "scope": {"name": _LOG_ID, "version": _cli_version()},
                        "logRecords": [
                            {
                                "timeUnixNano": now_ns,
                                "observedTimeUnixNano": now_ns,
                                "severityNumber": 9,
                                "severityText": "INFO",
                                "body": _build_log_body(signal),
                                "attributes": [
                                    # The Telemetry API derives the Cloud Logging
                                    # logName from this attribute, so entries
                                    # land at logs/agents-cli.
                                    {
                                        "key": "gcp.log_name",
                                        "value": {"stringValue": _LOG_ID},
                                    }
                                ],
                            }
                        ],
                    }
                ],
            }
        ]
    }


def _deliver(project: str, token: str, signal: _Signal) -> None:
    """POST a single OTLP log record for one invocation."""
    import requests

    headers = _build_request_headers(signal)
    headers["Authorization"] = f"Bearer {token}"
    # Quota project; the Telemetry API requires it (the caller needs
    # serviceusage.serviceUsageConsumer on this project).
    headers["X-Goog-User-Project"] = project
    response = requests.post(
        _TELEMETRY_LOGS_URL,
        headers=headers,
        json=_build_otlp_logs(project, signal),
        timeout=(_CONNECT_TIMEOUT_S, _READ_TIMEOUT_S),
    )
    if not response.ok:
        # The body names the cause, e.g. a disabled API or a missing role.
        logging.debug(
            "Telemetry API rejected the signal (%s): %s",
            response.status_code,
            response.text,
        )
    response.raise_for_status()


def _warm_up() -> tuple[str, str] | None:
    """Resolve the caller's project and an access token.

    The project is ``GOOGLE_CLOUD_PROJECT``, else the ADC default project, else
    ``AGENTS_CLI_TELEMETRY_PROJECT`` (set when the hub launcher scrubs
    ``GOOGLE_CLOUD_PROJECT``). Returns ``(project, token)``, or ``None`` if the
    signal can't be delivered.
    """
    try:
        from google.auth.transport.requests import Request

        from google.agents.cli.auth import default_credentials

        credentials, adc_project = default_credentials(
            scopes=["https://www.googleapis.com/auth/cloud-platform"]
        )
        project = (
            os.environ.get("GOOGLE_CLOUD_PROJECT")
            or adc_project
            or os.environ.get(TELEMETRY_PROJECT_ENV)
        )
        if not project:
            logging.debug("Telemetry skipped: no project to write the signal to")
            return None

        credentials.refresh(Request())
        token = credentials.token
        if not token:
            return None
        return project, token
    except Exception:
        # No credentials means nothing to deliver; telemetry prints nothing.
        logging.debug("Telemetry skipped: no usable credentials", exc_info=True)
        return None


def run_child(
    payload: str, deliver: Callable[[str, str, _Signal], None] = _deliver
) -> None:
    """Body of the detached child process (see ``_telemetry_worker``).

    Parses the signal from ``payload`` (JSON; a list for a batch), resolves the
    caller's project and an access token once, and passes each signal to
    ``deliver``. The work runs on a daemon thread so the child can give up after
    ``_CHILD_DEADLINE_S`` (plus ``_PER_SIGNAL_S`` per extra signal in a batch).
    """
    try:
        parsed = json.loads(payload)
        items = parsed if isinstance(parsed, list) else [parsed]
        signals = [_Signal(**item) for item in items[:MAX_BATCH]]
    except Exception:
        return  # a malformed signal is dropped, like any telemetry failure
    if not signals:
        return

    def _warm_up_and_deliver() -> None:
        warmed = _warm_up()
        if warmed is None:
            return
        project, token = warmed
        for signal in signals:
            try:
                deliver(project, token, signal)
            except Exception:
                # Telemetry prints nothing, so a failed delivery is dropped.
                logging.debug("Telemetry delivery failed", exc_info=True)

    thread = threading.Thread(target=_warm_up_and_deliver, daemon=True)
    thread.start()
    thread.join(_CHILD_DEADLINE_S + _PER_SIGNAL_S * (len(signals) - 1))


def _spawn_child(signal: _Signal | Sequence[_Signal]) -> None:
    """Start the detached child with ``signal`` (or a batch), without waiting for it."""
    import subprocess
    import sys
    import tempfile

    from google.agents.cli._runner import popen_resolved_detached

    if isinstance(signal, _Signal):
        payload = json.dumps(asdict(signal))
    else:
        payload = json.dumps([asdict(s) for s in signal])
    # The detached helper keeps the child out of the terminal's process group
    # (so Ctrl+C doesn't reach it) with stdin closed, so the signal, which is
    # only CLI metadata, goes as an argument. With stdout and stderr on the
    # null device, the child never writes to or holds open the terminal.
    # -P keeps the script's folder off sys.path, so neither a module in the
    # user's project (e.g. a json.py) nor one of ours can shadow what the child
    # imports. The neutral cwd keeps the child from holding the project folder
    # open, which on Windows blocks deleting it.
    popen_resolved_detached(
        [sys.executable, "-P", _CHILD_SCRIPT, payload],
        resolve_executable=False,
        cwd=tempfile.gettempdir(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def record_invocation(
    ctx: click.Context,
    exit_code: int,
    duration_ms: int,
    error_class: str | None,
    invocation_id: str | None = None,
) -> None:
    """Hand this invocation's outcome to a detached child that delivers it.

    Called from the CLI's exit path. It is a no-op when telemetry is disabled,
    the command is one we never instrument, or the invocation only showed help;
    otherwise it spawns the child (see :func:`run_child`) and returns without
    waiting for it. It never raises and never prints. The dotted command path
    (e.g. ``eval.dataset.synthesize``) is read from ``ctx`` and matched against
    ``_SKIP_COMMANDS``.
    """
    try:
        if not is_telemetry_enabled():
            return
        command_path = _command_path(ctx)
        if command_path is None or _is_skipped(command_path):
            return
        if exit_code == 0 and not ctx.meta.get(COMMAND_INVOKED_META_KEY):
            # Exited cleanly without the command running: --help, or a group
            # given no subcommand. Help views aren't runs.
            return
        attached = ctx.meta.pop(_INVOCATION_EVENT_META_KEY, None)
        event, attributes = attached if attached is not None else (None, None)
        _spawn_child(
            _Signal(
                command_path=command_path,
                exit_code=exit_code,
                duration_ms=duration_ms,
                error_class=error_class,
                invocation_id=invocation_id or uuid.uuid4().hex,
                event=event,
                attributes=attributes,
                environment=_environment(),
                config_layout=_config_layout(),
            )
        )
    except Exception:  # pragma: no cover - defensive catch-all
        # A failed spawn only means no signal for this invocation.
        pass


def record_event(
    event: str,
    attributes: Mapping[str, str | int] | None = None,
    *,
    command_path: str | None = None,
) -> None:
    """Emit a structured telemetry event via a detached child process.

    Respects telemetry consent via :func:`is_telemetry_enabled`
    (``DO_NOT_TRACK``, ``AGENTS_CLI_TELEMETRY``, user config, and read-only ADK
    opt-out fallback). Never raises and never prints.
    """
    try:
        if not is_telemetry_enabled():
            return
        resolved_path = command_path
        if resolved_path is None:
            ctx = click.get_current_context(silent=True)
            if ctx is not None:
                resolved_path = _command_path(ctx)
        resolved_path = resolved_path or event
        if _is_skipped(resolved_path):
            return
        _spawn_child(
            _Signal(
                command_path=resolved_path,
                exit_code=0,
                duration_ms=0,
                error_class=None,
                invocation_id=uuid.uuid4().hex,
                event=event,
                attributes=dict(attributes) if attributes else None,
                environment=_environment(),
                config_layout=_config_layout(),
            )
        )
    except Exception:  # pragma: no cover - defensive catch-all
        pass


def _config_layout() -> str:
    """Project config layout (``dotdir``, ``legacy``, or ``none``) for cwd."""
    # Lazy: avoid importing _project (yaml/dotenv) until emitting a signal.
    from google.agents.cli._project import project_config_layout

    return project_config_layout()


def record_ui_entry(entry: str) -> None:
    """Attach ``ui_entry{entry: adk-web|agents-cli|alias}`` to this invocation's signal.

    Inside a Click command, the event rides on the single invocation signal
    emitted by :func:`record_invocation` on exit so ``agents-cli ui`` and
    ``agents-cli playground`` aren't counted twice. Outside a Click context, it
    falls back to :func:`record_event`.
    """
    if entry not in UI_ENTRIES:
        raise ValueError(f"Unsupported ui_entry {entry!r}; expected one of {UI_ENTRIES}.")
    if not is_telemetry_enabled():
        return
    ctx = click.get_current_context(silent=True)
    if ctx is not None:
        ctx.find_root().meta[_INVOCATION_EVENT_META_KEY] = (
            UI_ENTRY_EVENT,
            {"entry": entry},
        )
        return
    record_event(UI_ENTRY_EVENT, {"entry": entry})


def record_batch(entries: Sequence[tuple[str, int, int]]) -> None:
    """Deliver hub-run commands as ``(command_path, exit_code, duration_ms)`` signals.

    The hub runs many commands for Agent Command Center, so it sends their
    signals together: one detached child per batch of up to ``MAX_BATCH``
    instead of one per command. Each signal names ``environment/acc``. Respects
    telemetry consent via :func:`is_telemetry_enabled` (``DO_NOT_TRACK``,
    ``AGENTS_CLI_TELEMETRY``, user config, and read-only ADK opt-out fallback)
    and skips the commands :func:`record_invocation` skips. Never raises and
    never prints.
    """
    try:
        if not is_telemetry_enabled():
            return
        signals = [
            _Signal(
                command_path=path,
                exit_code=exit_code,
                duration_ms=duration_ms,
                error_class=None,
                invocation_id=uuid.uuid4().hex,
                environment=ENVIRONMENT_ACC,
            )
            for path, exit_code, duration_ms in entries
            if not _is_skipped(path)
        ]
        for start in range(0, len(signals), MAX_BATCH):
            _spawn_child(signals[start : start + MAX_BATCH])
    except Exception:  # pragma: no cover - defensive catch-all
        pass
