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

"""Append ``cli-activity/v1`` records to the local activity feed.

The leaf command wrapper writes a ``start`` record before the command runs and
``_MainGroup.invoke`` an ``end`` record after. Both go to
``user_cache_root()/hub/activity.jsonl``, whether or not a hub runs. This is
independent of telemetry (``DO_NOT_TRACK`` does not apply: nothing leaves the
machine).
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import UTC, datetime
from pathlib import Path

import click

from google.agents.cli._click import (
    ACTIVITY_STARTED_META_KEY,
    ARGV_META_KEY,
    COMMAND_NAMES_META_KEY,
    COMMAND_PATH_META_KEY,
    EXTENSION_NAME_META_KEY,
    INVOCATION_ID_META_KEY,
)
from google.agents.cli._text import PROJECT_ID

logger = logging.getLogger(__name__)

ACTIVITY_FILE = "activity.jsonl"
JOB_ID_ENV = "AGENTS_CLI_JOB_ID"
MAX_JOB_ID_CHARS = 128
MAX_RECORD_BYTES = 4000  # under 4 KB so one O_APPEND write stays atomic on POSIX
MAX_COMMAND_CHARS = 1024

# The one allowlist (#898): flag -> shape of the values kept in the logged
# command line. Each is an enum or a resource name; never free text, a path, a
# URL or a secret. Any other flag, or a value off its shape, keeps only its name.
_REGION = re.compile(r"[a-z]+-[a-z]+[0-9]+|global")
_TARGET = re.compile(r"[a-z][a-z0-9_]{0,31}")
_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,63}")
_EXTENSION = re.compile(r"[a-z][a-z0-9_-]{0,63}")
VALUE_FLAGS = {
    "--deployment-target": _TARGET,
    "-d": _TARGET,
    "--agent": _NAME,
    "--target": _NAME,
    "--region": _REGION,
    "--project": PROJECT_ID,
    "--dev-project": PROJECT_ID,
    "--staging-project": PROJECT_ID,
    "--prod-project": PROJECT_ID,
    "--extension": _EXTENSION,
    "--eval-set": _NAME,
    "--evalset": _NAME,
}
# A flag with one of these name segments never keeps a value.
_SECRET_SEGMENTS = frozenset({"token", "secret", "key", "password", "pat", "credential"})
# Credential look-alikes that could fit a name shape.
_SECRET_VALUE = re.compile(
    r"gh[pousr]_|glpat-|sk-|sk_live_|hf_|npm_|GOCSPX-|AIza|ya29\.|xox[a-z]-|AKIA"
)
_FLAG_RE = re.compile(r"-{1,2}[A-Za-z0-9][A-Za-z0-9_.-]*")
_WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")

_OFF = frozenset({"0", "false", "no", "off"})
_ON = frozenset({"1", "true", "yes", "on"})


def acc_enabled() -> bool:
    """Whether ACC's local features (activity records, auto-start) are on.

    ``AGENTS_CLI_ACC`` off values switch them off and on values switch them on
    even when ``acc_auto_start: false`` is in ``hub.yaml``; unset defers to the
    key; the default is on.
    """
    value = os.environ.get("AGENTS_CLI_ACC", "").strip().lower()
    if value in _OFF:
        return False
    if value in _ON:
        return True
    try:
        from google.agents.cli.extension._paths import user_config_root

        return acc_auto_start_in(user_config_root())
    except Exception:
        return True


def acc_explicitly_enabled() -> bool:
    """Whether ``AGENTS_CLI_ACC`` is set to an on value."""
    return os.environ.get("AGENTS_CLI_ACC", "").strip().lower() in _ON


def acc_auto_start_in(config_dir: Path) -> bool:
    """False only when ``acc_auto_start: false`` is in ``<config_dir>/hub.yaml``."""
    from google.agents.cli._local_repos import read_hub_config

    return read_hub_config(config_dir, []).acc_auto_start


def redact_command(names: list[str], argv: list[str], cmd: click.Command | None) -> str:
    """The command line by allowlist: names, flag names, and `VALUE_FLAGS` values."""
    takes_value: dict[str, bool] = {}
    for param in getattr(cmd, "params", []):
        if isinstance(param, click.Option):
            is_value = not (param.is_flag or param.count)
            for opt in (*param.opts, *param.secondary_opts):
                takes_value[opt] = is_value
    parts = [n for n in names if _WORD_RE.fullmatch(n)]
    i = 0
    while i < len(argv):
        token = argv[i]
        i += 1
        if token == "--":
            break
        if not token.startswith("-") or token == "-":
            continue  # positional
        value: str | None = None
        if token in takes_value or token.startswith("--"):
            orig, eq, value = (
                token.partition("=") if token.startswith("--") else (token, "", None)
            )
            value = value if eq else None
        else:
            # An undeclared short flag longer than two characters carries its
            # value attached (`-dfoo`, `-d=foo`); it never consumes the next token.
            orig = token[:2]
        if not _FLAG_RE.fullmatch(orig):
            continue
        name = orig.replace("_", "-")
        shape = VALUE_FLAGS.get(name)
        if _SECRET_SEGMENTS & set(name.lstrip("-").split("-")):
            shape = None
        attached = token != orig and value is None
        if value is None and not attached:
            # An undeclared flag (extension passthrough) takes the next token as
            # a value only when it is not itself a flag.
            nxt_is_value = i < len(argv) and not argv[i].startswith("-")
            if takes_value.get(orig, shape is not None and nxt_is_value):
                value = argv[i] if i < len(argv) else ""
                i += 1
            elif orig not in takes_value and i < len(argv) and argv[i].startswith("--"):
                # After an undeclared flag, an unknown `--word` may be its value.
                follower = argv[i].partition("=")[0].replace("_", "-")
                if follower not in takes_value and follower not in VALUE_FLAGS:
                    i += 1
        if (
            shape is not None
            and value is not None
            and shape.fullmatch(value)
            and not _SECRET_VALUE.match(value)
        ):
            parts.append(f"{name}={value}")
        else:
            parts.append(name)
    return " ".join(parts)[:MAX_COMMAND_CHARS]


def _is_agent_folder(folder: Path) -> bool:
    """An ADK agent folder: `agent.py` or `root_agent.yaml`, or an `__init__.py` naming `root_agent`."""
    try:
        if any((folder / m).is_file() for m in ("agent.py", "root_agent.yaml")):
            return True
        init = folder / "__init__.py"
        return init.is_file() and b"root_agent" in init.read_bytes()[:65536]
    except OSError:
        return False


def resolve_agent(cwd: Path) -> tuple[Path | None, str | None]:
    """The agent folder and name for `cwd`, as `agents-cli ui` resolves them.

    Walks up only: the manifest root, else `cwd` or its parent when that is an
    ADK agent folder. Writes no files and runs no language check.
    """
    from google.agents.cli._project import find_project_root, read_project_config

    root = find_project_root(cwd)
    if root is not None:
        try:
            name = read_project_config(str(root)).project_name
        except Exception:  # a malformed manifest still gets a record
            name = None
        return root, name or root.name
    home = Path.home()
    for folder in (cwd, cwd.parent):
        if folder != home and _is_agent_folder(folder):
            return folder, folder.name
    return None, None


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _append(record: dict) -> bool:
    """Append one line, shrinking it under the 4 KB limit; False when not written."""
    from google.agents.cli.extension._paths import user_cache_root

    def dump() -> bytes:
        return (
            json.dumps(record, ensure_ascii=True, separators=(",", ":")) + "\n"
        ).encode()

    line = dump()
    if len(line) > MAX_RECORD_BYTES and "command" in record:
        record["command"] = record["command"][:200]
        line = dump()
    if len(line) > MAX_RECORD_BYTES and "repo" in record:
        record["repo"] = record["cwd"] = None
        line = dump()
    if len(line) > MAX_RECORD_BYTES:
        return False
    path = user_cache_root() / "hub" / ACTIVITY_FILE
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        if os.name != "nt":
            os.fchmod(fd, 0o600)  # a file made earlier by something else
        os.write(fd, line)
    finally:
        os.close(fd)
    return True


def record_start(ctx: click.Context, cmd: click.Command) -> None:
    """Append the start record for the leaf command `cmd`. Never raises."""
    try:
        # The hub never ends, so its own start record would be a permanent "Now" row.
        if ctx.meta.get(COMMAND_PATH_META_KEY) == ["hub", "serve"] or not acc_enabled():
            return
        from google.agents.cli import __version__
        from google.agents.cli._coding_agent import coding_agent_name

        cwd = Path.cwd()
        repo, agent = resolve_agent(cwd)
        record = {
            "type": "start",
            "invocation_id": ctx.meta[INVOCATION_ID_META_KEY],
            "ts": _now(),
            "command": redact_command(
                ctx.meta.get(COMMAND_NAMES_META_KEY, []),
                ctx.meta.get(ARGV_META_KEY, []),
                cmd,
            ),
            "command_path": ".".join(ctx.meta.get(COMMAND_PATH_META_KEY) or []) or None,
            "repo": str(repo) if repo else None,
            "cwd": (os.path.relpath(cwd, repo) if repo else None),
            "agent": agent,
            "extension": ctx.meta.get(EXTENSION_NAME_META_KEY),
            "caller": coding_agent_name(),
            "pid": os.getpid(),
            "agents_cli_version": __version__,
        }
        job_id = os.environ.get(JOB_ID_ENV, "").strip()
        if 1 <= len(job_id) <= MAX_JOB_ID_CHARS:
            record["job_id"] = job_id
        if _append(record):
            ctx.meta[ACTIVITY_STARTED_META_KEY] = True
    except Exception:
        logger.debug("Could not write the activity start record", exc_info=True)


def record_end(
    ctx: click.Context, exit_code: int, duration_ms: int, error_class: str | None
) -> None:
    """Append the end record, only when a start record was written. Never raises."""
    try:
        if not ctx.meta.get(ACTIVITY_STARTED_META_KEY):
            return
        _append(
            {
                "type": "end",
                "invocation_id": ctx.meta[INVOCATION_ID_META_KEY],
                "ts": _now(),
                "exit_code": exit_code,
                "error_class": error_class,
                "duration_ms": duration_ms,
            }
        )
    except Exception:
        logger.debug("Could not write the activity end record", exc_info=True)
