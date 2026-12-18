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

"""Subprocess helpers for agents CLI."""

import codecs
import contextlib
import datetime
import hashlib
import io
import json
import logging
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import IO, Any

import click

from google.agents.cli import _tools
from google.agents.cli._json_output import OutputMode, event_log_stream, output_mode

# Set for an extension's command so any re-entry into `agents-cli <cmd>` runs the
# built-in instead of recursing back into the override.
DISABLE_OVERRIDES_ENV = "AGENTS_CLI_DISABLE_OVERRIDES"
# Set by the hub: load only installed extensions, never a repo's un-installed root manifest.
INSTALLED_EXTENSIONS_ONLY_ENV = "AGENTS_CLI_INSTALLED_EXTENSIONS_ONLY"
# Set by the hub for a row with no local checkout and on the team instance: load
# user-scope extensions only, never a repo's root manifest or vendored extensions.
USER_EXTENSIONS_ONLY_ENV = "AGENTS_CLI_USER_EXTENSIONS_ONLY"
# Exported so an extension's scripts can find sibling resources (templates etc.).
EXTENSION_DIR_ENV = "AGENTS_CLI_EXTENSION_DIR"
# Exported (a JSON list) so an extension's scripts can re-enter the running
# `agents-cli` without putting the project folder on sys.path.
AGENTS_CLI_ARGV = "AGENTS_CLI_ARGV"
# Caller working folder passed to user-scope hub hooks whose subprocess cwd is
# pinned to the extension's install root (so hooks that opt in can locate the
# caller's repo without exposing uv/Python to the repo's config files).
CALLER_CWD_ENV = "AGENTS_CLI_CALLER_CWD"
# uv env vars controlling config file discovery.
UV_NO_CONFIG_ENV = "UV_NO_CONFIG"
UV_CONFIG_FILE_ENV = "UV_CONFIG_FILE"
# Env vars that can divert uv's Python, virtualenv, or dotenv discovery toward an untrusted repo.
USER_EXTENSION_SCRUB_ENV: tuple[str, ...] = (
    "VIRTUAL_ENV",
    "CONDA_PREFIX",
    "UV_PROJECT_ENVIRONMENT",
    "UV_PYTHON",
    "UV_ENV_FILE",
)
# System-wide uv config path on POSIX (honored via `--config-file` when no user config exists).
_SYSTEM_UV_CONFIG = Path("/etc/uv/uv.toml")
_FALSY_UV_BOOL = frozenset({"", "0", "false", "no", "off"})
# How long a cancelled child gets to exit after SIGTERM before it is killed.
_STOP_TIMEOUT = 5


class UserExtensionIsolationError(RuntimeError):
    """Raised when a user-scope uv command cannot be safely isolated from repo config."""


# `uv` global boolean options accepted before the `run` subcommand.
_UV_GLOBAL_BOOL_OPTIONS = frozenset(
    {
        "-n",
        "--no-cache",
        "--managed-python",
        "--no-managed-python",
        "--no-python-downloads",
        "-q",
        "--quiet",
        "-v",
        "--verbose",
        "--native-tls",
        "--offline",
        "--no-progress",
        "--no-config",
        "--no-project",
        "--no-workspace",
    }
)
# `uv` global options that consume the following argv token as a value.
_UV_GLOBAL_VALUE_OPTIONS = frozenset(
    {
        "--allow-insecure-host",
        "--cache-dir",
        "--color",
        "--config-file",
        "--project",
        "--python-fetch",
        "--python-preference",
    }
)
# `uv run` boolean options accepted before `--` or the command token.
_UV_RUN_BOOL_OPTIONS = _UV_GLOBAL_BOOL_OPTIONS | frozenset(
    {
        "--all-extras",
        "--no-dev",
        "--no-default-groups",
        "--all-groups",
        "-m",
        "--module",
        "--only-dev",
        "--no-editable",
        "--exact",
        "--no-env-file",
        "--isolated",
        "--no-sync",
        "--locked",
        "--frozen",
        "-s",
        "--script",
        "--gui-script",
        "--all-packages",
        "--no-index",
        "-U",
        "--upgrade",
        "--no-sources",
        "--reinstall",
        "--compile-bytecode",
        "--no-build-isolation",
        "--no-build",
        "--no-binary",
        "--refresh",
    }
)
# `uv run` options that consume the following argv token as a value.
_UV_RUN_VALUE_OPTIONS = _UV_GLOBAL_VALUE_OPTIONS | frozenset(
    {
        "-C",
        "-P",
        "-f",
        "-i",
        "-p",
        "-w",
        "--config-setting",
        "--config-settings-package",
        "--default-index",
        "--exclude-newer",
        "--exclude-newer-package",
        "--extra",
        "--extra-index-url",
        "--find-links",
        "--fork-strategy",
        "--group",
        "--index",
        "--index-strategy",
        "--index-url",
        "--keyring-provider",
        "--link-mode",
        "--no-binary-package",
        "--no-build-isolation-package",
        "--no-build-package",
        "--no-extra",
        "--no-group",
        "--no-sources-package",
        "--only-group",
        "--package",
        "--prerelease",
        "--python",
        "--python-downloads",
        "--python-platform",
        "--refresh-package",
        "--reinstall-package",
        "--resolution",
        "--upgrade-package",
        "--with",
        "--with-editable",
        "--with-requirements",
    }
)


def redact_cmd(args: list[str]) -> str:
    """Mask sensitive information in command arguments and return joined string.

    Masks arguments like --github-pat and environment variables containing secrets.
    """
    redacted_cmd_list = list(args)
    for i, arg in enumerate(args):
        if arg == "--github-pat" and i + 1 < len(args):
            redacted_cmd_list[i + 1] = "[REDACTED]"
        elif any(
            secret in arg
            for secret in ["GITHUB_PAT", "GH_TOKEN", "GITHUB_TOKEN", "GITHUB_APP_KEY"]
        ):
            redacted_cmd_list[i] = "[REDACTED]"

    return shlex.join(redacted_cmd_list)


def run(
    args: list[str],
    *,
    cwd: str | Path | None = None,
    env: dict | None = None,
    capture: bool = False,
    print_cmd: bool = True,
    check: bool = True,
    check_err_msg: str | None = None,
    input_data: bytes | None = None,
    timeout: int | None = None,
    resolve_executable: bool = True,
    drop_env: Sequence[str] = (),
) -> subprocess.CompletedProcess:
    """Run a subprocess, streaming output by default.

    Args:
        args: Command and arguments.
        cwd: Working directory for the subprocess.
        env: Extra environment variables. Merged with os.environ if provided.
        capture: If True, capture stdout/stderr instead of streaming.
            Defaults to False.
        print_cmd: If True, print the command before executing.
            Defaults to True.
        check: If True, raise ClickException on non-zero exit.
            Defaults to True.
        check_err_msg: Error message prefix for check failures.
        input_data: Bytes to feed to stdin of the subprocess.
        timeout: Timeout in seconds for the subprocess.
        resolve_executable: If True, resolve the executable path using require_tool.
            Defaults to True.
        drop_env: Variables of os.environ the subprocess must not get.

    Returns:
        CompletedProcess instance.
    """
    cmd_str = redact_cmd(args)
    mode = output_mode()

    if print_cmd:
        # On stderr: stdout is for results (and, with --json, the result only).
        click.secho(f"  ▸ {cmd_str}", fg="cyan", dim=True, err=True)

    run_env = None
    if env is not None or drop_env:
        merged = {**os.environ, **(env or {})}
        run_env = {k: v for k, v in merged.items() if k not in drop_env}

    # Capture output as UTF-8 text (replacing undecodable bytes) unless we're
    # piping raw bytes to stdin, where child output must stay bytes. Without an
    # explicit encoding, subprocess uses the locale codec + strict errors, which
    # raises UnicodeDecodeError on non-UTF-8 locales (e.g. cp1252 on Windows).
    text_mode = input_data is None
    text_kwargs = {"encoding": "utf-8", "errors": "replace"} if text_mode else {}

    if capture:
        result = run_resolved(
            args,
            resolve_executable=resolve_executable,
            capture_output=True,
            text=text_mode,
            cwd=str(cwd) if cwd else None,
            input=input_data,
            env=run_env,
            timeout=timeout,
            **text_kwargs,
        )
    elif mode is OutputMode.EVENTS:
        result = _run_forwarding_to_events(
            args,
            resolve_executable=resolve_executable,
            cwd=cwd,
            env=run_env,
            input_data=input_data,
            timeout=timeout,
        )
    else:
        # With --json, the child's stdout goes to stderr: stdout is the result's.
        child_stdout = sys.stderr if mode is OutputMode.JSON else sys.stdout
        # Under click.testing.CliRunner, sys.stdout is a StringIO-like object
        # that doesn't have a fileno(). Subprocess on Windows requires a fileno.
        # We check carefully to avoid issues with mocks or unusual environments.
        use_fallback = True
        if hasattr(child_stdout, "fileno") and callable(child_stdout.fileno):
            try:
                child_stdout.fileno()
                use_fallback = False
            except (io.UnsupportedOperation, AttributeError, OSError):
                pass

        if not use_fallback:
            result = run_resolved(
                args,
                resolve_executable=resolve_executable,
                stdout=child_stdout,
                stderr=sys.stderr,
                cwd=str(cwd) if cwd else None,
                input=input_data,
                env=run_env,
                timeout=timeout,
            )
        else:
            # Fallback to capture and manual emit for environments without a
            # real stdout fileno (e.g. click.testing.CliRunner).
            result = run_resolved(
                args,
                resolve_executable=resolve_executable,
                capture_output=True,
                text=text_mode,
                cwd=str(cwd) if cwd else None,
                input=input_data,
                env=run_env,
                timeout=timeout,
                **text_kwargs,
            )
            # stdout/stderr are bytes when input_data is set (text=False).
            for stream, content in (
                (child_stdout, result.stdout),
                (sys.stderr, result.stderr),
            ):
                if not content:
                    continue
                if isinstance(content, bytes):
                    content = content.decode(errors="replace")
                stream.write(content)

    if check and result.returncode != 0:
        error_msg = check_err_msg or f"Command failed: {cmd_str}"
        # When output was captured it never reached the console, so fold it into
        # the error — otherwise the failure reason is lost. Streamed runs already
        # printed it. stdout/stderr are bytes when input_data is set (text=False).
        detail = ""
        if capture:
            captured = "\n".join(
                part.strip()
                for part in (result.stdout, result.stderr)
                if isinstance(part, str) and part.strip()
            )
            if captured:
                detail = f"\n{captured}"
        raise click.ClickException(f"{error_msg} (exit code {result.returncode}){detail}")

    return result


def _run_forwarding_to_events(
    args: list[str],
    *,
    resolve_executable: bool,
    cwd: str | Path | None,
    env: dict | None,
    input_data: bytes | None,
    timeout: int | None,
) -> subprocess.CompletedProcess:
    """Run a command, turning its stdout and stderr lines into `log` events.

    The child is stopped if the command is cancelled or the timeout passes, so
    it never outlives agents-cli holding the event stream open.
    """
    source = Path(args[0]).stem if args else "subprocess"
    process = popen_resolved(
        args,
        resolve_executable=resolve_executable,
        stdin=subprocess.PIPE if input_data is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(cwd) if cwd else None,
        env=env,
    )
    log = event_log_stream(source)
    readers = [
        threading.Thread(target=_forward_lines, args=(pipe, log), daemon=True)
        for pipe in (process.stdout, process.stderr)
    ]
    for reader in readers:
        reader.start()
    try:
        if input_data is not None and process.stdin is not None:
            with contextlib.suppress(BrokenPipeError):
                process.stdin.write(input_data)
            process.stdin.close()
        returncode = process.wait(timeout=timeout)
    finally:
        if process.poll() is None:
            _stop(process)
        for reader in readers:
            reader.join()
    return subprocess.CompletedProcess(args, returncode)


def _forward_lines(pipe: IO[bytes] | None, log: io.TextIOBase) -> None:
    if pipe is None:
        return
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    with pipe:
        # read1: whatever has arrived, so a progress line ending in "\r" shows
        # up at once instead of when the buffer fills.
        while chunk := pipe.read1(4096):  # ty: ignore[unresolved-attribute]
            log.write(decoder.decode(chunk))
    log.write(decoder.decode(b"", final=True))


def _stop(process: subprocess.Popen) -> None:
    process.terminate()
    try:
        process.wait(timeout=_STOP_TIMEOUT)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def _looks_like_path(token: str) -> bool:
    """A `run:` token the author wrote as a path, e.g. `scripts/run.py`."""
    return "/" in token or os.sep in token


def extension_run_vector(run_vector: Sequence[str], extension_root: Path) -> list[str]:
    """An extension's `run:` vector with its relative paths made absolute under `extension_root`.

    So a vendored script is found regardless of cwd. Only tokens written as
    paths that exist there: rewriting every token would change an ordinary
    argument that happens to name a file in the extension, e.g.
    `run: ["make", "build"]` in an extension that also ships `build/`.
    """
    # No symlink is followed and an absolute token stays as written: a venv's
    # `bin/python` is a symlink whose target runs outside the venv.
    return [
        os.path.abspath(extension_root / tok)
        if _looks_like_path(tok)
        and not os.path.isabs(tok)
        and (extension_root / tok).exists()
        else tok
        for tok in run_vector
    ]


_BARE_TOML_KEY = re.compile(r"^[A-Za-z0-9_-]+$")
_MERGED_UV_CONFIG_VERSION = b"v1"


def _toml_string(value: str) -> str:
    # json.dumps escapes U+0000..U+001F; TOML 1.0 also forbids raw U+007F (DEL).
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def _toml_key(key: str) -> str:
    return key if _BARE_TOML_KEY.match(key) else _toml_string(key)


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value != value:
            return "nan"
        if value == float("inf"):
            return "inf"
        if value == float("-inf"):
            return "-inf"
        return repr(value)
    if isinstance(value, str):
        return _toml_string(value)
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    if isinstance(value, dict):
        items = ", ".join(f"{_toml_key(k)} = {_toml_value(v)}" for k, v in value.items())
        return "{" + items + "}"
    raise UserExtensionIsolationError(
        f"Unsupported TOML value type {type(value).__name__} while merging uv.toml."
    )


def _is_array_of_tables(value: Any) -> bool:
    return (
        isinstance(value, list)
        and bool(value)
        and all(isinstance(x, dict) for x in value)
    )


def _emit_toml_table(
    lines: list[str], table: Mapping[str, Any], prefix: tuple[str, ...]
) -> None:
    for key, val in table.items():
        if isinstance(val, dict) or _is_array_of_tables(val):
            continue
        lines.append(f"{_toml_key(key)} = {_toml_value(val)}")
    for key, val in table.items():
        path = (*prefix, key)
        header = ".".join(_toml_key(part) for part in path)
        if isinstance(val, dict):
            lines.append("")
            lines.append(f"[{header}]")
            _emit_toml_table(lines, val, path)
        elif _is_array_of_tables(val):
            for entry in val:
                lines.append("")
                lines.append(f"[[{header}]]")
                _emit_toml_table(lines, entry, path)


def _dump_toml(data: Mapping[str, Any]) -> str:
    lines: list[str] = []
    _emit_toml_table(lines, data, ())
    return "\n".join(lines).lstrip("\n") + "\n"


def _merge_uv_toml(
    base: Mapping[str, Any], override: Mapping[str, Any]
) -> dict[str, Any]:
    """Merge system (`base`) and user (`override`) uv.toml per Astral's precedence rules.

    Scalars: user wins. Tables: merged recursively. Arrays (e.g. `[[index]]`):
    concatenated with higher-precedence user entries first.
    """
    merged: dict[str, Any] = dict(base)
    for key, val in override.items():
        prev = merged.get(key)
        if isinstance(prev, dict) and isinstance(val, dict):
            merged[key] = _merge_uv_toml(prev, val)
        elif isinstance(prev, list) and isinstance(val, list):
            merged[key] = [*val, *prev]
        else:
            merged[key] = val
    return merged


def _uv_cache_dir(env: Mapping[str, str]) -> Path:
    if os.name == "nt":
        local = env.get("LOCALAPPDATA", "").strip()
        base = Path(local) if local and os.path.isabs(local) else Path.home() / ".cache"
    else:
        xdg = env.get("XDG_CACHE_HOME", "").strip()
        base = Path(xdg) if xdg and os.path.isabs(xdg) else Path.home() / ".cache"
    return base / "agents-cli" / "uv-config"


def _discover_uv_config_files(env: Mapping[str, str]) -> list[Path]:
    """Discover `[system_uv_toml, user_uv_toml]` (lowest to highest precedence).

    Matches uv's own discovery order: explicit absolute `UV_CONFIG_FILE` overrides
    all discovery; truthy `UV_NO_CONFIG` disables all discovery; otherwise system
    config (`$XDG_CONFIG_DIRS/uv/uv.toml` first match, else `/etc/uv/uv.toml`;
    `%PROGRAMDATA%/uv/uv.toml` on Windows) plus user config (`$XDG_CONFIG_HOME/uv/uv.toml`
    or `~/.config/uv/uv.toml`; `%APPDATA%/uv/uv.toml` on Windows). Never reads repo files.
    """
    explicit = env.get(UV_CONFIG_FILE_ENV, "").strip()
    if explicit and os.path.isabs(explicit):
        return [Path(explicit)]
    if env.get(UV_NO_CONFIG_ENV, "").strip().lower() not in _FALSY_UV_BOOL:
        return []

    found: list[Path] = []
    # 1. System-level uv.toml (first existing file wins, XDG_CONFIG_DIRS before /etc/uv/uv.toml).
    sys_candidates: list[Path] = []
    if os.name == "nt":
        program_data = env.get("PROGRAMDATA", "").strip()
        if program_data and os.path.isabs(program_data):
            sys_candidates.append(Path(program_data) / "uv" / "uv.toml")
    else:
        raw_xdg_dirs = env.get("XDG_CONFIG_DIRS", "")
        xdg_dirs = [
            d.strip()
            for d in raw_xdg_dirs.split(os.pathsep)
            if d.strip() and os.path.isabs(d.strip())
        ]
        if not xdg_dirs:
            xdg_dirs = ["/etc/xdg"]
        for d in xdg_dirs:
            sys_candidates.append(Path(d) / "uv" / "uv.toml")
        sys_candidates.append(_SYSTEM_UV_CONFIG)
    for candidate in sys_candidates:
        if candidate.is_file():
            found.append(candidate)
            break

    # 2. User-level uv.toml.
    if os.name == "nt":
        appdata = env.get("APPDATA", "").strip()
        user_base = (
            Path(appdata)
            if appdata and os.path.isabs(appdata)
            else Path.home() / "AppData" / "Roaming"
        )
        user_candidate = user_base / "uv" / "uv.toml"
    else:
        xdg = env.get("XDG_CONFIG_HOME", "").strip()
        user_candidate = (
            Path(xdg) / "uv" / "uv.toml"
            if xdg and os.path.isabs(xdg)
            else Path.home() / ".config" / "uv" / "uv.toml"
        )
    if user_candidate.is_file():
        if not found or found[0].resolve() != user_candidate.resolve():
            found.append(user_candidate)

    return found


def _validate_existing_merged_config(target: Path) -> bool:
    """Return True if `target` is a safe existing private merged config; refuse symlinks or unsafe modes."""
    try:
        st = target.lstat()
    except FileNotFoundError:
        return False
    except OSError as e:
        raise UserExtensionIsolationError(
            f"Could not inspect merged uv config {target}: {e}"
        ) from e
    if stat.S_ISLNK(st.st_mode):
        raise UserExtensionIsolationError(
            f"Refusing symlinked merged uv config at {target}."
        )
    if not stat.S_ISREG(st.st_mode):
        raise UserExtensionIsolationError(
            f"Refusing non-regular merged uv config at {target}."
        )
    if os.name != "nt":
        if st.st_uid != os.getuid():
            raise UserExtensionIsolationError(
                f"Refusing merged uv config owned by another user at {target}."
            )
        if stat.S_IMODE(st.st_mode) != 0o600:
            raise UserExtensionIsolationError(
                f"Refusing merged uv config with permissions {oct(stat.S_IMODE(st.st_mode))} "
                f"(expected 0o600) at {target}."
            )
    return True


def _write_merged_uv_config(
    system_path: Path, user_path: Path, env: Mapping[str, str]
) -> Path:
    """Merge system + user uv.toml into a private (0600) content-addressed cache file."""
    try:
        sys_bytes = system_path.read_bytes()
        user_bytes = user_path.read_bytes()
    except OSError as e:
        raise UserExtensionIsolationError(
            f"Could not read uv configuration file while isolating user-scope launch: {e}"
        ) from e

    digest = hashlib.sha256(
        _MERGED_UV_CONFIG_VERSION + b"\0" + sys_bytes + b"\0" + user_bytes
    ).hexdigest()[:16]
    cache_dir = _uv_cache_dir(env)
    if cache_dir.is_symlink():
        raise UserExtensionIsolationError(
            f"Refusing symlinked uv config cache directory at {cache_dir}."
        )
    target = cache_dir / f"merged-{digest}.toml"
    if _validate_existing_merged_config(target):
        return target

    try:
        sys_data = tomllib.loads(sys_bytes.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise UserExtensionIsolationError(
            f"Failed to parse system uv config {system_path}: {e}"
        ) from e
    try:
        user_data = tomllib.loads(user_bytes.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise UserExtensionIsolationError(
            f"Failed to parse user uv config {user_path}: {e}"
        ) from e

    rendered = _dump_toml(_merge_uv_toml(sys_data, user_data)).encode("utf-8")
    tmp_path: Path | None = None
    try:
        cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp_path = (
            cache_dir / f".merged-{digest}-{os.getpid()}-{threading.get_ident()}.tmp"
        )
        fd = os.open(str(tmp_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(rendered)
        # Re-check target immediately before replace so a pre-placed symlink is refused.
        _validate_existing_merged_config(target)
        os.replace(tmp_path, target)
        tmp_path = None
    except UserExtensionIsolationError:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)
        raise
    except OSError as e:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)
        raise UserExtensionIsolationError(
            f"Could not write merged uv config under {cache_dir}: {e}"
        ) from e
    for old in cache_dir.glob("merged-*.toml"):
        if old != target and not old.is_symlink():
            with contextlib.suppress(OSError):
                old.unlink()
    return target


def user_uv_config_file(env: Mapping[str, str] | None = None) -> Path | None:
    """Effective user+system `uv.toml` for `--config-file`, or None for `--no-config`.

    When both a system `uv.toml` (`$XDG_CONFIG_DIRS/uv/uv.toml` or `/etc/uv/uv.toml`)
    and a user `uv.toml` (`$XDG_CONFIG_HOME/uv/uv.toml` or `~/.config/uv/uv.toml`)
    exist, merges them (user over system, arrays concatenated user-first) into a
    private `0600` cache file so passing `--config-file` never drops corporate
    system settings while still ignoring any repo `uv.toml` or `pyproject.toml`.
    """
    environ = os.environ if env is None else env
    files = _discover_uv_config_files(environ)
    if not files:
        return None
    if len(files) == 1:
        return files[0]
    return _write_merged_uv_config(files[0], files[1], environ)


def user_uv_config_args(env: Mapping[str, str] | None = None) -> list[str]:
    """`--config-file <path>` for user/system uv config, else `["--no-config"]`."""
    cfg = user_uv_config_file(env)
    return ["--config-file", str(cfg)] if cfg is not None else ["--no-config"]


def user_uv_config_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Env entry pinning uv config to the user/system file or disabling discovery."""
    cfg = user_uv_config_file(env)
    return {UV_CONFIG_FILE_ENV: str(cfg)} if cfg is not None else {UV_NO_CONFIG_ENV: "1"}


def _base_python() -> str:
    """Base Python interpreter behind this process, never a venv symlink."""
    base = getattr(sys, "_base_executable", None)
    if isinstance(base, str) and base and os.path.isabs(base) and os.path.isfile(base):
        return base
    resolved = os.path.realpath(sys.executable)
    if os.path.isabs(resolved) and os.path.isfile(resolved):
        return resolved
    raise UserExtensionIsolationError(
        "Could not resolve an absolute base Python interpreter for user-scope extension launch."
    )


def _resolve_uv_python(
    uv_exe: str,
    request: str,
    extension_root: Path,
    env: Mapping[str, str],
) -> str:
    """Resolve an explicit uv Python version request to an absolute non-venv interpreter, or fail closed."""
    clean_env = {
        k: v
        for k, v in env.items()
        if k not in USER_EXTENSION_SCRUB_ENV
        and k not in {UV_NO_CONFIG_ENV, UV_CONFIG_FILE_ENV}
    }
    clean_env.update(user_uv_config_env(env))
    # Never run from the caller's repo: uv python find must not see repo/.venv.
    safe_cwd = str(extension_root) if extension_root.is_dir() else tempfile.gettempdir()
    find_cmd = [
        uv_exe,
        "python",
        "find",
        *user_uv_config_args(env),
        "--no-project",
        "--system",
        request,
    ]
    try:
        proc = subprocess.run(
            find_cmd,
            cwd=safe_cwd,
            env=clean_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except FileNotFoundError:
        raise
    except (OSError, subprocess.SubprocessError) as e:
        raise UserExtensionIsolationError(
            f"Could not resolve Python {request!r} outside the working directory ({e}); "
            f"install it with `uv python install {request}`."
        ) from e
    if proc.returncode == 0 and proc.stdout:
        lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        if lines and os.path.isabs(lines[0]) and os.path.isfile(lines[0]):
            return lines[0]
    # Reuse the running process's base interpreter if it already satisfies the request
    # (handles isolated HOME directories without probing repo/.venv).
    running = (
        f"{sys.version_info.major}.{sys.version_info.minor}",
        f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
    )
    if request in running:
        return _base_python()
    raise UserExtensionIsolationError(
        f"Could not find Python {request!r} outside the working directory; "
        f"install it with `uv python install {request}`."
    )


def isolate_user_uv_launch(
    argv: Sequence[str],
    extension_root: Path,
    env: Mapping[str, str] | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Harden a user-scope `uv run` vector and env against repo uv and Python config.

    Fails closed (`UserExtensionIsolationError`) on any `uv` invocation whose
    subcommand or flags cannot be parsed confidently, or whose requested Python
    version cannot be resolved to an absolute non-venv interpreter.
    Non-`uv` vectors are returned unchanged with `{}`.
    """
    tokens = list(argv)
    if not tokens:
        return tokens, {}
    exe_name = Path(tokens[0]).name.lower()
    if exe_name in {"uvx", "uvx.exe"}:
        raise UserExtensionIsolationError(
            f"Refusing user-scope extension command using {exe_name!r}: use "
            "`uv run --no-project --with <pkg> python ...` so agents-cli can "
            "isolate it from the repo's uv and Python config."
        )
    if exe_name not in {"uv", "uv.exe"}:
        return tokens, {}
    effective_env = os.environ if env is None else env

    has_config_flag = False
    has_project_flag = False
    has_explicit_project = False
    has_downloads_flag = False
    has_isolated_flag = False
    has_no_env_file = False
    has_sync_flag = False
    # (token_index, kind, request_value) for an explicit -p/--python option.
    python_flag: tuple[int, str, str] | None = None

    def _consume_option(
        i: int,
        bool_opts: frozenset[str],
        val_opts: frozenset[str],
    ) -> int:
        nonlocal \
            has_config_flag, \
            has_project_flag, \
            has_explicit_project, \
            has_downloads_flag, \
            has_isolated_flag, \
            has_no_env_file, \
            has_sync_flag, \
            python_flag
        tok = tokens[i]
        if tok.startswith("--"):
            name, has_eq, eq_val = tok.partition("=")
            if name in {"--active", "--directory", "--env-file"}:
                raise UserExtensionIsolationError(
                    f"Refusing user-scope uv command with unsupported option {name!r}."
                )
            if has_eq:
                if name not in val_opts:
                    raise UserExtensionIsolationError(
                        f"Refusing user-scope uv command with unrecognized option {tok!r}."
                    )
                val = eq_val
                step = 1
            elif name in val_opts:
                if i + 1 >= len(tokens):
                    raise UserExtensionIsolationError(
                        f"Refusing user-scope uv command: option {name!r} is missing its value."
                    )
                val = tokens[i + 1]
                step = 2
            elif name in bool_opts:
                val = None
                step = 1
            else:
                raise UserExtensionIsolationError(
                    f"Refusing user-scope uv command with unrecognized option {tok!r}."
                )
            if name in {"--no-config", "--config-file"}:
                has_config_flag = True
            elif name in {"--no-project", "--no-workspace"}:
                has_project_flag = True
            elif name == "--project":
                if (
                    val is None
                    or not os.path.isabs(val)
                    or not Path(val).resolve().is_relative_to(extension_root.resolve())
                ):
                    raise UserExtensionIsolationError(
                        f"Refusing user-scope uv command with --project outside extension root: {val!r}."
                    )
                has_project_flag = True
                has_explicit_project = True
            elif name == "--isolated":
                has_isolated_flag = True
            elif name == "--no-env-file":
                has_no_env_file = True
            elif name in {"--frozen", "--locked", "--no-sync"}:
                has_sync_flag = True
            elif name == "--python" and val is not None:
                python_flag = (i, "eq" if has_eq else "split", val)
            elif name in {"--no-python-downloads", "--python-downloads"}:
                has_downloads_flag = True
            return i + step

        # Short option (single `-x` or `-p<val>`): refuse combined short clusters like `-qp`.
        if tok == "-p" and "-p" in val_opts:
            if i + 1 >= len(tokens):
                raise UserExtensionIsolationError(
                    "Refusing user-scope uv command: option '-p' is missing its value."
                )
            python_flag = (i, "split", tokens[i + 1])
            return i + 2
        if tok.startswith("-p") and len(tok) > 2 and "-p" in val_opts:
            python_flag = (i, "short", tok[2:])
            return i + 1
        if len(tok) > 2:
            raise UserExtensionIsolationError(
                f"Refusing user-scope uv command with combined short flags {tok!r}."
            )
        if tok in val_opts:
            if i + 1 >= len(tokens):
                raise UserExtensionIsolationError(
                    f"Refusing user-scope uv command: option {tok!r} is missing its value."
                )
            return i + 2
        if tok in bool_opts:
            return i + 1
        raise UserExtensionIsolationError(
            f"Refusing user-scope uv command with unrecognized option {tok!r}."
        )

    # Locate `run` past any leading global uv flags; fail closed on anything else.
    idx = 1
    while idx < len(tokens) and tokens[idx].startswith("-"):
        idx = _consume_option(idx, _UV_GLOBAL_BOOL_OPTIONS, _UV_GLOBAL_VALUE_OPTIONS)
    if idx >= len(tokens) or tokens[idx] != "run":
        sub = tokens[idx] if idx < len(tokens) else "<missing>"
        raise UserExtensionIsolationError(
            f"Refusing user-scope uv command: expected `uv run`, got {sub!r}."
        )
    run_idx = idx

    # Inspect `uv run` options strictly up to `--` or the first positional command token.
    idx = run_idx + 1
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--" or not tok.startswith("-"):
            break
        idx = _consume_option(idx, _UV_RUN_BOOL_OPTIONS, _UV_RUN_VALUE_OPTIONS)

    # Always resolve the interpreter to an absolute non-venv path (fails closed if missing).
    if python_flag is not None:
        flag_idx, kind, req = python_flag
        if os.path.isabs(req) and os.path.isfile(req):
            resolved_py = req
        else:
            resolved_py = _resolve_uv_python(
                tokens[0], req, extension_root, effective_env
            )
            if kind == "split":
                tokens[flag_idx + 1] = resolved_py
            elif kind == "eq":
                tokens[flag_idx] = f"--python={resolved_py}"
            else:
                tokens[flag_idx] = f"-p{resolved_py}"
    else:
        resolved_py = _base_python()

    uv_env: dict[str, str] = {}
    injected: list[str] = []
    if not has_config_flag:
        injected.extend(user_uv_config_args(effective_env))
        uv_env.update(user_uv_config_env(effective_env))
    if not has_no_env_file:
        injected.append("--no-env-file")

    ext_has_pyproject = (extension_root / "pyproject.toml").is_file()
    uses_extension_project = has_explicit_project or (
        not has_project_flag and ext_has_pyproject
    )
    if not has_project_flag:
        if ext_has_pyproject:
            injected.extend(["--project", str(extension_root)])
        else:
            injected.append("--no-project")

    if uses_extension_project:
        # Never write uv.lock or .venv into extension_root, and never leak UV_PROJECT_ENVIRONMENT
        # into the hook process: `--isolated` runs in an ephemeral venv outside extension_root,
        # and `--frozen` honors an existing uv.lock without modifying it.
        if (extension_root / "uv.lock").is_file() and not has_sync_flag:
            injected.append("--frozen")
        if not has_isolated_flag:
            injected.append("--isolated")
    elif not has_isolated_flag:
        injected.append("--isolated")

    if python_flag is None:
        injected.extend(["--python", resolved_py])
        if not has_downloads_flag:
            injected.append("--no-python-downloads")

    if not injected:
        return tokens, uv_env
    return [*tokens[: run_idx + 1], *injected, *tokens[run_idx + 1 :]], uv_env


_ACCEL_BOOL_OPTIONS = frozenset(
    {
        "-n",
        "--no-cache",
        "--managed-python",
        "--no-managed-python",
        "--no-python-downloads",
        "-q",
        "--quiet",
        "-v",
        "--verbose",
        "--no-progress",
        "--no-config",
        "--no-project",
        "--no-workspace",
        "--no-env-file",
        "--isolated",
        "--frozen",
        "--locked",
        "--no-sync",
    }
)
_ACCEL_VALUE_OPTIONS = frozenset(
    {
        "--config-file",
        "--python",
        "-p",
        "--with",
        "-w",
    }
)
_EXT_VENV_CACHE_LOCK = threading.Lock()
_EXT_VENV_BUILD_LOCKS: dict[str, threading.Lock] = {}
_READY_EXT_VENVS: dict[str, Path] = {}
_EXT_VENV_BUILD_TIMEOUT_SECONDS = 120.0
_ext_runner_logger = logging.getLogger(__name__)


def _ext_venv_lock(key: str) -> threading.Lock:
    with _EXT_VENV_CACHE_LOCK:
        lock = _EXT_VENV_BUILD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _EXT_VENV_BUILD_LOCKS[key] = lock
        return lock


def _venv_python_path(venv_dir: Path) -> Path:
    return (
        venv_dir
        / ("Scripts" if os.name == "nt" else "bin")
        / ("python.exe" if os.name == "nt" else "python")
    )


def _parse_hardened_uv_python_run(
    argv: Sequence[str],
) -> tuple[bool, str | None, list[str], list[str]] | None:
    """Extract `(has_no_project, resolved_python, with_specs, py_args)` from a hardened `uv run` argv."""
    tokens = list(argv)
    if not tokens or Path(tokens[0]).name.lower() not in {"uv", "uv.exe"}:
        return None
    idx = 1
    while idx < len(tokens) and tokens[idx].startswith("-"):
        tok = tokens[idx]
        if tok in _UV_GLOBAL_BOOL_OPTIONS:
            idx += 1
        elif tok in _UV_GLOBAL_VALUE_OPTIONS:
            if idx + 1 >= len(tokens):
                return None
            idx += 2
        elif "=" in tok and tok.partition("=")[0] in _UV_GLOBAL_VALUE_OPTIONS:
            idx += 1
        else:
            return None
    if idx >= len(tokens) or tokens[idx] != "run":
        return None
    idx += 1

    has_no_project = False
    resolved_py: str | None = None
    with_specs: list[str] = []

    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--":
            idx += 1
            break
        if not tok.startswith("-"):
            break
        name, has_eq, eq_val = tok.partition("=")
        if has_eq:
            if name not in _ACCEL_VALUE_OPTIONS:
                return None
            val = eq_val
            step = 1
        elif tok.startswith("-p") and len(tok) > 2:
            name, val, step = "-p", tok[2:], 1
        elif tok.startswith("-w") and len(tok) > 2:
            name, val, step = "-w", tok[2:], 1
        elif name in _ACCEL_VALUE_OPTIONS:
            if idx + 1 >= len(tokens):
                return None
            val = tokens[idx + 1]
            step = 2
        elif name in _ACCEL_BOOL_OPTIONS:
            val = None
            step = 1
        else:
            return None

        if name in {"--no-project", "--no-workspace"}:
            has_no_project = True
        elif name in {"--python", "-p"} and val is not None:
            resolved_py = val
        elif name in {"--with", "-w"} and val is not None:
            with_specs.append(val)
        idx += step

    if idx >= len(tokens):
        return None
    cmd_name = Path(tokens[idx]).name.lower()
    if cmd_name not in {"python", "python3", "python.exe", "python3.exe"}:
        return None
    py_args = tokens[idx + 1 :]
    if not py_args:
        return None
    return has_no_project, resolved_py, with_specs, py_args


def _ensure_cached_ext_venv(
    *,
    uv_exe: str,
    resolved_py: str,
    with_specs: Sequence[str],
    cache_root: Path,
    env: Mapping[str, str],
) -> Path | None:
    try:
        py_mtime_ns = os.stat(resolved_py).st_mtime_ns
    except OSError:
        return None
    sorted_specs = sorted(with_specs)
    payload = f"{resolved_py}\0{py_mtime_ns}\0" + "\0".join(sorted_specs)
    key = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    with _EXT_VENV_CACHE_LOCK:
        cached = _READY_EXT_VENVS.get(key)
        if cached is not None and cached.is_file():
            return cached

    venv_dir = cache_root / "ext-venvs" / key
    venv_py = _venv_python_path(venv_dir)
    ready_file = venv_dir / ".ready"
    if ready_file.is_file() and venv_py.is_file():
        with _EXT_VENV_CACHE_LOCK:
            _READY_EXT_VENVS[key] = venv_py
        return venv_py

    with _ext_venv_lock(key):
        if ready_file.is_file() and venv_py.is_file():
            with _EXT_VENV_CACHE_LOCK:
                _READY_EXT_VENVS[key] = venv_py
            return venv_py

        venvs_parent = venv_dir.parent
        tmp_dir = venvs_parent / f".tmp-{key}-{os.getpid()}-{threading.get_ident()}"
        try:
            venvs_parent.mkdir(parents=True, exist_ok=True)
            shutil.rmtree(tmp_dir, ignore_errors=True)
            subprocess.run(
                [
                    uv_exe,
                    "venv",
                    "--no-config",
                    "--no-python-downloads",
                    "--python",
                    resolved_py,
                    str(tmp_dir),
                ],
                env=dict(env),
                capture_output=True,
                check=True,
                timeout=_EXT_VENV_BUILD_TIMEOUT_SECONDS,
            )
            tmp_py = _venv_python_path(tmp_dir)
            subprocess.run(
                [
                    uv_exe,
                    "pip",
                    "install",
                    "--no-config",
                    "--python",
                    str(tmp_py),
                    *sorted_specs,
                ],
                env=dict(env),
                capture_output=True,
                check=True,
                timeout=_EXT_VENV_BUILD_TIMEOUT_SECONDS,
            )
            (tmp_dir / ".ready").write_text(
                "\n".join(sorted_specs) + "\n", encoding="utf-8"
            )
            try:
                tmp_dir.rename(venv_dir)
            except OSError:
                if not (ready_file.is_file() and venv_py.is_file()):
                    return None
            with _EXT_VENV_CACHE_LOCK:
                _READY_EXT_VENVS[key] = venv_py
            return venv_py
        except (OSError, subprocess.SubprocessError) as exc:
            _ext_runner_logger.debug(
                "Cached extension venv build failed (%s): %s", key, exc
            )
            return None
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)


def accelerate_user_uv_launch(
    hardened_argv: Sequence[str],
    extension_root: Path,
    *,
    env: Mapping[str, str],
    cache_root: Path,
) -> tuple[list[str], dict[str, str]]:
    """Run user-scope `uv run --no-project python` via cached venv or direct Python when safe.

    Never weakens `isolate_user_uv_launch`: operates only on already-hardened argv with
    an absolute non-venv `--python`, `--no-project`, and at most `--with` package specs.
    Falls back to `hardened_argv` untouched on any unsupported flag or build error.
    """
    del extension_root
    if env.get("AGENTS_CLI_NO_EXT_VENV_CACHE") == "1":
        return list(hardened_argv), {}
    parsed = _parse_hardened_uv_python_run(hardened_argv)
    if parsed is None:
        return list(hardened_argv), {}
    has_no_project, resolved_py, with_specs, py_args = parsed
    if (
        not has_no_project
        or resolved_py is None
        or not os.path.isabs(resolved_py)
        or not os.path.isfile(resolved_py)
    ):
        return list(hardened_argv), {}

    if not with_specs:
        return [resolved_py, *py_args], {"PYTHONNOUSERSITE": "1"}

    venv_py = _ensure_cached_ext_venv(
        uv_exe=hardened_argv[0],
        resolved_py=resolved_py,
        with_specs=with_specs,
        cache_root=cache_root,
        env=env,
    )
    if venv_py is None:
        return list(hardened_argv), {}
    return [str(venv_py), *py_args], {"PYTHONNOUSERSITE": "1"}


def run_extension_command(
    run_vector: Sequence[str],
    extra_args: list[str],
    *,
    cwd: Path,
    extension_root: Path,
    drop_env: Sequence[str] = (),
    extra_env: Mapping[str, str] | None = None,
    isolate_uv: bool = False,
) -> int:
    """Run an extension's declared `run:` vector with the user's argv appended.

    Differs from `run` in ways an override needs: the vector is extension-supplied
    and passed through verbatim (no `require_tool` resolution), the command is
    not echoed, and the child's exit code is returned rather than raised, so the
    override exits like the command it replaced.

    Its paths are anchored at `extension_root` (`extension_run_vector`).
    """
    resolved_vector = extension_run_vector(run_vector, extension_root)
    env = extension_command_env(extension_root)
    if extra_env:
        env.update(extra_env)
    effective_drop: Sequence[str] = drop_env
    if isolate_uv:
        base = {**os.environ, **env}
        resolved_vector, uv_env = isolate_user_uv_launch(
            resolved_vector, extension_root, env=base
        )
        env.update(uv_env)
        scrub = (*USER_EXTENSION_SCRUB_ENV, UV_NO_CONFIG_ENV, UV_CONFIG_FILE_ENV)
        effective_drop = (
            *drop_env,
            *(k for k in scrub if k not in uv_env and k not in (extra_env or {})),
        )
    result = run(
        resolved_vector + list(extra_args),
        cwd=cwd,
        env=env,
        print_cmd=False,
        check=False,
        resolve_executable=False,
        drop_env=effective_drop,
    )
    return result.returncode


# The package's source folder, which `google.agents` is imported from.
_SOURCE_ROOT = Path(__file__).resolve().parents[3]
# Equivalent to `-m google.agents.cli.main`. The append is not redundant: with -P
# an editable install next to a legacy `google` namespace-package .pth (a
# dependency ships one) leaves `google.agents` unfindable until sys.path changes,
# which `-m` used to do by adding the cwd.
_BOOTSTRAP = (
    "import runpy, sys; sys.path.append(sys.argv.pop(1)); "
    "runpy.run_module('google.agents.cli.main', run_name='__main__', alter_sys=True)"
)


def agents_cli_argv(args: Sequence[str]) -> list[str]:
    """`agents-cli <args>` with this interpreter.

    -P keeps the cwd, a repo folder, off sys.path, so a file in
    it cannot shadow a module the CLI imports.
    """
    return [sys.executable, "-P", "-c", _BOOTSTRAP, str(_SOURCE_ROOT), *args]


def extension_command_env(extension_root: Path) -> dict[str, str]:
    """The variables agents-cli adds for an extension's command, on top of its own env."""
    return {
        DISABLE_OVERRIDES_ENV: "1",
        EXTENSION_DIR_ENV: str(extension_root),
        AGENTS_CLI_ARGV: json.dumps(agents_cli_argv([])),
    }


@contextlib.contextmanager
def _wrap_launch_errors(executable: str | None, args: list[str]):
    """Turn a resolved tool's launch-time OSError into a ToolNotExecutableError.

    On Windows, shutil.which doesn't check ACLs or security policies, so a
    blocked tool resolves fine and only fails at launch, even with check=False.
    Only ERROR_ACCESS_DENIED maps to PermissionError; policy blocks (e.g.
    WinError 4551 from Application Control) surface as a plain OSError.
    FileNotFoundError and unresolved executables (``executable is None``) keep
    the raw error so callers' own handling still applies.
    """
    try:
        yield
    except FileNotFoundError:
        raise
    except (PermissionError, OSError) as e:
        if executable is None:
            raise
        msg = f"'{executable}' was found at '{args[0]}' but could not be executed: {e}"
        if _tools.is_windows():
            msg += "\n  It may be blocked by a security policy (e.g. AppLocker, WDAC, Defender)."
        raise _tools.ToolNotExecutableError(msg) from e


def run_resolved(
    args: list[str], *, resolve_executable: bool = True, **kwargs
) -> subprocess.CompletedProcess:
    """Wrapper around subprocess.run with optional executable resolution.

    Args:
        args: Command and arguments as a list of strings.
        resolve_executable: If True, resolve the executable path using require_tool.
            Defaults to True.
        **kwargs: Additional keyword arguments passed to subprocess.run.

    Raises:
        ToolNotFoundError: If resolve_executable is True and the tool cannot be found.
        ToolNotExecutableError: If resolve_executable is True and the OS refuses
            to execute the resolved tool.

    Returns:
        CompletedProcess instance.
    """
    if isinstance(args, str):
        raise ValueError("args must be a list of strings, not a single string.")

    executable = None
    if resolve_executable and args:
        executable = args[0]
        # Create a shallow copy to avoid modifying the original list passed by reference
        args = args.copy()
        args[0] = _tools.require_tool(executable)
        kwargs = _with_gcloud_fallback_token(executable, args, kwargs)

    with _wrap_launch_errors(executable, args):
        return subprocess.run(args, **kwargs)


def popen_resolved(
    args: list[str], *, resolve_executable: bool = True, **kwargs
) -> subprocess.Popen:
    """Wrapper around subprocess.Popen with optional executable resolution.

    Args:
        args: Command and arguments as a list of strings.
        resolve_executable: If True, resolve the executable path using require_tool.
            Defaults to True.
        **kwargs: Additional keyword arguments passed to subprocess.Popen.

    Raises:
        ToolNotFoundError: If resolve_executable is True and the tool cannot be found.
        ToolNotExecutableError: If resolve_executable is True and the OS refuses
            to execute the resolved tool.

    Returns:
        Popen instance.
    """
    if isinstance(args, str):
        raise ValueError("args must be a list of strings, not a single string.")

    executable = None
    if resolve_executable and args:
        executable = args[0]
        # Create a shallow copy to avoid modifying the original list passed by reference
        args = args.copy()
        args[0] = _tools.require_tool(executable)
        kwargs = _with_gcloud_fallback_token(executable, args, kwargs)

    with _wrap_launch_errors(executable, args):
        return subprocess.Popen(args, **kwargs)


def _with_gcloud_fallback_token(executable: str, args: list[str], kwargs: dict) -> dict:
    """Add an ADC access token to a gcloud call's env when gcloud has no account."""
    if executable != "gcloud":
        return kwargs
    # Imported here: _gcloud_auth imports run_resolved from this module.
    from google.agents.cli._gcloud_auth import fallback_token_env

    env = fallback_token_env(args[1:], kwargs.get("env"))
    return kwargs if env is None else {**kwargs, "env": env}


def popen_resolved_detached(
    args: list[str], *, resolve_executable: bool = True, **kwargs
) -> subprocess.Popen:
    """Wrapper around subprocess.Popen for launching detached background processes.

    Handles cross-platform differences for process detaching:
    - On POSIX, sets start_new_session=True.
    - On Windows, sets creationflags to DETACHED_PROCESS and CREATE_NEW_PROCESS_GROUP.
    - Ensures stdin is redirected to subprocess.DEVNULL.

    Args:
        args: Command and arguments as a list of strings.
        resolve_executable: If True, resolve the executable path using require_tool.
            Defaults to True.
        **kwargs: Additional keyword arguments passed to subprocess.Popen.

    Raises:
        ToolNotFoundError: If resolve_executable is True and the tool cannot be found.
        ToolNotExecutableError: If resolve_executable is True and the OS refuses
            to execute the resolved tool.

    Returns:
        Popen instance.
    """
    stdin = kwargs.get("stdin")
    if stdin is not None and stdin is not subprocess.DEVNULL:
        raise ValueError("popen_resolved_detached only supports stdin=DEVNULL.")
    kwargs["stdin"] = subprocess.DEVNULL

    if os.name == "nt":
        # Windows-specific process creation flags for detaching
        create_new_process_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        flags = create_new_process_group | create_no_window
        kwargs["creationflags"] = kwargs.get("creationflags", 0) | flags
    else:
        # POSIX way of detaching
        kwargs["start_new_session"] = True

    return popen_resolved(args, resolve_executable=resolve_executable, **kwargs)
