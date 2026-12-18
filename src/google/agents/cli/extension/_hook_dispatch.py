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

"""Single extension hook dispatcher for `hub.<extension>` subprocesses.

Both `extension/` (settings) and `hub/` (fleet rows, tabs, actions, panels,
status, bindings, metrics, traces, evals) depend downward on this module.
It owns:

- Hook ownership checks (`hook_owner_problem`, `find_hook_owner`)
- Unified viewer-identity env projection (`build_hook_env`, handling both
  `os.environ` in a CLI child and `current_person()` in-process on the team host)
- Single production dispatch entry point (`dispatch_extension_hook`) combining
  ownership check, env projection, optional `AGENTS_CLI_EXTENSION_SETTINGS`
  injection, and subprocess execution
- Direct launch of an extension's own `hub.<ext>` command (`run_hub_hook`,
  skipping an extra `agents-cli` process while respecting built-in `hub`
  commands, `withheld_env`, `USER_EXTENSIONS_ONLY_ENV`, and `direct_only`)
- Timeout, process-group kill, pipe drain, optional `reap`, and timing hooks
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from google.agents.cli._credentials import (
    ACCESS_EMAIL_ENV,
    ACCESS_TOKEN_ENV,
    HOME_PROJECTS_ENV,
    ID_TOKEN_ENV,
    ID_TOKEN_EXTENSIONS_ENV,
    current_person,
)
from google.agents.cli._project import find_project_root
from google.agents.cli._runner import (
    CALLER_CWD_ENV,
    DISABLE_OVERRIDES_ENV,
    INSTALLED_EXTENSIONS_ONLY_ENV,
    USER_EXTENSION_SCRUB_ENV,
    USER_EXTENSIONS_ONLY_ENV,
    UV_CONFIG_FILE_ENV,
    UV_NO_CONFIG_ENV,
    UserExtensionIsolationError,
    accelerate_user_uv_launch,
    agents_cli_argv,
    extension_command_env,
    extension_run_vector,
    isolate_user_uv_launch,
    popen_resolved,
    user_uv_config_env,
)
from google.agents.cli._skills_check import NO_UPDATE_CHECK_ENV
from google.agents.cli.extension._hub_hooks import hub_hook_name
from google.agents.cli.extension._loader import ExtensionSet, ResolvedCommand
from google.agents.cli.extension._overrides import withheld_env
from google.agents.cli.extension._paths import user_config_root
from google.agents.cli.extension._reserved import (
    is_builtin_eval_subcommand,
    is_reserved_hub_subcommand,
)
from google.agents.cli.extension._shared_sets import extension_set
from google.agents.cli.extension._spec import ExtensionSpec

if TYPE_CHECKING:
    from subprocess import Popen

# A hook gets this long before its process group is killed.
HOOK_TIMEOUT_SECONDS: float = 20
# How long a killed hook's pipes may stay open before they are closed.
_DRAIN_SECONDS = 2
EXTENSION_SETTINGS_ENV = "AGENTS_CLI_EXTENSION_SETTINGS"
ACTION_INPUT_ENV = "ACC_ACTION_INPUT"
HOST_ENV = "ACC_HOST"
PROJECTS_ENV = "ACC_PROJECTS"
TIMING_FILE_ENV = "ACC_TIMING_FILE"
PANEL_CAPABILITIES_ENV = "ACC_PANEL_CAPABILITIES"
PANEL_CAPABILITIES = (
    "segmented-scorecards,sortable-tables,expandable-tables,row-meters-2col,"
    "panel-range-charts,panel-chart-customize,panel-range-pills,"
    "notice-items,scorecard-comparison"
)
_DISPATCHABLE_GROUPS: frozenset[str] = frozenset({"hub", "eval"})

# Runs one extension hook (`agents-cli <args>`): parsed JSON, or an error sentence.
HookRunner = Callable[[Sequence[str]], "Any | str"]

_timing_hooks: (
    tuple[
        Callable[
            [],
            contextlib.AbstractContextManager[tuple[dict[str, str], Callable[[], str]]],
        ],
        Callable[[str, float, float, str], None],
        str,
    ]
    | None
) = None
_default_settings_cache: Any = None


class HookTimeout(str):
    """The sentence returned when a hook ran out of time."""


class HookNotOwned(str):
    """The sentence returned when the extension does not own the hook at the requested scope."""


def register_timing_hooks(
    open_file: Callable[
        [],
        contextlib.AbstractContextManager[tuple[dict[str, str], Callable[[], str]]],
    ],
    record: Callable[[str, float, float, str], None],
    timing_file_env: str = TIMING_FILE_ENV,
) -> None:
    """Register hook timing capture (called by `hub/timing.py` without circular imports)."""
    global _timing_hooks
    _timing_hooks = (open_file, record, timing_file_env)


def id_token_extensions() -> frozenset[str]:
    """The extensions `hub deploy --pass-id-token` lets have the person's ID token."""
    listed = os.environ.get(ID_TOKEN_EXTENSIONS_ENV, "")
    return frozenset(name.strip() for name in listed.split(",") if name.strip())


def find_hook_owner(
    ext_set: ExtensionSet, extension: str, hook: tuple[str, ...]
) -> tuple[ExtensionSpec | None, ResolvedCommand | None]:
    """Return `(declaring_spec, hub_command)` for `extension`'s `hub.<ext>.<hook>`."""
    hook_name = hub_hook_name(extension, hook)
    matching_specs = [
        s
        for s in ext_set.extensions
        if s.name == extension and any(c.name == hook_name for c in s.commands)
    ]
    if not matching_specs:
        return None, None
    return matching_specs[-1], ext_set.commands.get(f"hub.{extension}")


def hook_owner_problem(
    extension: str,
    *,
    user_scope: bool,
    user_config_dir: Path | None = None,
    group: str = "hub",
    cwd: Path | None = None,
) -> str | None:
    """Why `<group> <extension>` must not run as that extension's hook, or None.

    The command must be the extension's own `add` contribution (the loader drops
    another's for `hub`, and for `eval` we enforce the same owner check), not a
    built-in subcommand of `group`, not blocked by version compatibility, and at
    user scope for a hook that runs in user scope. `user_config_dir` is the
    hub's own when it differs from the person's default.
    """
    if group not in _DISPATCHABLE_GROUPS or _is_builtin_group_command(group, extension):
        return (
            f"it is not {group}.{extension} of extension {extension}, so it was not run."
        )
    project = None if user_scope else find_project_root(cwd or Path.cwd())
    user_root = user_config_root() if user_config_dir is None else user_config_dir
    command = extension_set(project, user_root).commands.get(f"{group}.{extension}")
    if (
        command is not None
        and command.extension_name == extension
        and command.contribution.kind == "add"
        and command.blocked_requires is None
    ):
        if command.scope == "user" or not user_scope:
            return None
    where = "installed for you" if user_scope else "active here"
    return f"it is not {group}.{extension} of extension {extension} {where}, so it was not run."


def build_hook_env(
    extension: str | None = None,
    *,
    user_scope: bool = True,
    id_token: bool = False,
    base_env: Mapping[str, str] | None = None,
    extra_env: Mapping[str, str] | None = None,
    user_config_dir: Path | None = None,
) -> dict[str, str]:
    """Build a hook's environment with unified viewer-identity projection.

    Handles both:
    - A CLI child process spawned by the team host (viewer credentials in `os.environ`)
    - An in-process team-host call (`_credentials.current_person()` in ContextVar)

    `extra_env` is merged before stripping sensitive variables and applying
    scope/token gates, so callers cannot smuggle `ACC_ID_TOKEN`,
    `ACC_HOME_PROJECTS`, or `AGENTS_CLI_EXTENSION_SETTINGS` past the gate.
    `ACC_ID_TOKEN` and `ACC_HOME_PROJECTS` are set only when `user_scope=True`,
    `id_token=True`, `extension` is opted in via `ACC_ID_TOKEN_EXTENSIONS`,
    we are running on the team host, a valid token exists, and home projects are
    configured. Any other hook gets neither.
    """
    env = dict(os.environ if base_env is None else base_env)
    # Job-action inputs belong only to the target job hook (passed via extra_env), never other hooks.
    env.pop(ACTION_INPUT_ENV, None)
    if extra_env:
        env.update(extra_env)

    env.pop(ID_TOKEN_ENV, None)
    env.pop(HOME_PROJECTS_ENV, None)
    env.pop(EXTENSION_SETTINGS_ENV, None)
    env[NO_UPDATE_CHECK_ENV] = "1"
    env[PANEL_CAPABILITIES_ENV] = PANEL_CAPABILITIES
    if user_scope:
        env[INSTALLED_EXTENSIONS_ONLY_ENV] = "1"
        env[USER_EXTENSIONS_ONLY_ENV] = "1"
        for var in USER_EXTENSION_SCRUB_ENV:
            env.pop(var, None)
        uv_cfg_env = user_uv_config_env(env)
        env.pop(UV_NO_CONFIG_ENV, None)
        env.pop(UV_CONFIG_FILE_ENV, None)
        env.update(uv_cfg_env)
        if "PYTHONPATH" in env:
            absolute = [
                p for p in env["PYTHONPATH"].split(os.pathsep) if os.path.isabs(p)
            ]
            if absolute:
                env["PYTHONPATH"] = os.pathsep.join(absolute)
            else:
                del env["PYTHONPATH"]

    person = current_person()
    if person is not None:
        # In-process team routes hold the viewer in ContextVar rather than os.environ.
        env["NO_GCE_CHECK"] = "true"
        env[HOST_ENV] = "remote"
        env.pop(ACCESS_TOKEN_ENV, None)
        env.pop(ACCESS_EMAIL_ENV, None)
        if person.token is not None:
            env[ACCESS_TOKEN_ENV] = person.token
            env[ACCESS_EMAIL_ENV] = person.email
        token = person.cloud_run_token() if id_token else None
        is_remote = True
    else:
        token = os.environ.get(ID_TOKEN_ENV) if id_token else None
        is_remote = os.environ.get(HOST_ENV) == "remote"

    if user_scope and not is_remote and not env.get(PROJECTS_ENV):
        # Lazy import avoids a circular import because `_local_repos` imports `HOST_ENV` here.
        from google.agents.cli._local_repos import read_hub_config

        user_root = user_config_root() if user_config_dir is None else user_config_dir
        local_projects = read_hub_config(user_root, []).projects
        if local_projects:
            env[PROJECTS_ENV] = ",".join(local_projects)

    homes = ",".join(
        p.strip() for p in os.environ.get(PROJECTS_ENV, "").split(",") if p.strip()
    )
    if (
        user_scope
        and id_token
        and extension is not None
        and extension in id_token_extensions()
        and is_remote
        and token
        and homes
    ):
        env[ID_TOKEN_ENV] = token
        env[HOME_PROJECTS_ENV] = homes

    return env


def hook_runner(
    *,
    user_scope: bool | Callable[[Sequence[str]], bool] = True,
    id_token: bool | Callable[[Sequence[str]], bool] = False,
    timeout: float | Callable[[Sequence[str]], float | None] | None = None,
    reap: bool = False,
    inject_settings: bool = True,
    user_config_dir: Path | None = None,
    extra_env: Mapping[str, str] | None = None,
    spec_cache: Any = None,
    cwd: Path | None = None,
    base_env: Mapping[str, str] | None = None,
    direct_only: bool = False,
) -> HookRunner:
    """Build a `HookRunner` bound to `dispatch_extension_hook` options."""

    def _run(args: Sequence[str]) -> Any | str:
        resolved_scope = user_scope if isinstance(user_scope, bool) else user_scope(args)
        resolved_token = id_token if isinstance(id_token, bool) else id_token(args)
        resolved_timeout = (
            timeout
            if timeout is None or isinstance(timeout, int | float)
            else timeout(args)
        )
        return dispatch_extension_hook(
            args,
            user_scope=resolved_scope,
            id_token=resolved_token,
            timeout=resolved_timeout,
            reap=reap,
            inject_settings=inject_settings,
            user_config_dir=user_config_dir,
            extra_env=extra_env,
            spec_cache=spec_cache,
            cwd=cwd,
            base_env=base_env,
            direct_only=direct_only,
        )

    return _run


def dispatch_extension_hook(
    args: Sequence[str],
    *,
    user_scope: bool = True,
    id_token: bool = False,
    timeout: float | None = None,
    reap: bool = False,
    inject_settings: bool = True,
    user_config_dir: Path | None = None,
    extra_env: Mapping[str, str] | None = None,
    spec_cache: Any = None,
    cwd: Path | None = None,
    base_env: Mapping[str, str] | None = None,
    direct_only: bool = False,
) -> Any | str:
    """Verify ownership, build the hook env, optionally inject settings, and run `args`."""
    if len(args) < 2 or args[0] not in _DISPATCHABLE_GROUPS:
        raise ValueError(
            f"Expected a hub hook command (or eval extension command), got {list(args)!r}"
        )
    group, extension = args[0], args[1]
    problem = hook_owner_problem(
        extension,
        user_scope=user_scope,
        user_config_dir=user_config_dir,
        group=group,
        cwd=cwd,
    )
    if problem:
        return HookNotOwned(problem)
    hook_env = build_hook_env(
        extension,
        user_scope=user_scope,
        id_token=id_token,
        base_env=base_env,
        extra_env=extra_env,
        user_config_dir=user_config_dir,
    )
    # `_settings.resolve_hook_settings_env` skips `hub <ext> settings` itself.
    if group == "hub" and inject_settings:
        settings_env = _resolve_settings_env(
            args,
            hook_env,
            user_config_dir=user_config_dir,
            spec_cache=spec_cache,
            project_dir=cwd,
        )
        env = {**hook_env, **settings_env}
    else:
        env = hook_env
    return run_hub_hook(
        args,
        env=env,
        timeout=timeout,
        reap=reap,
        user_config_dir=user_config_dir,
        direct_only=(group != "hub") or direct_only,
        cwd=cwd,
    )


def stream_extension_hook(
    args: Sequence[str],
    *,
    extra_env: Mapping[str, str] | None = None,
    user_config_dir: Path | None = None,
    inject_settings: bool = True,
    spec_cache: Any = None,
) -> int | str:
    """Run a user-scope extension's hub hook with this process's stdout and stderr, and return its exit code.

    For a long action the hub runs as a job (`result: job`): the job reads the
    lines the hook prints as they come, so nothing here parses or times out; the
    job's cancel stops the process group. Returns the reason instead when the
    extension does not own the hook or it cannot start.
    """
    if len(args) < 2 or args[0] != "hub":
        raise ValueError(f"Expected a hub hook command, got {list(args)!r}")
    problem = hook_owner_problem(
        args[1], user_scope=True, user_config_dir=user_config_dir
    )
    if problem:
        return problem
    base_env = build_hook_env(
        args[1], user_scope=True, id_token=False, extra_env=extra_env
    )
    if inject_settings:
        settings_env = _resolve_settings_env(
            args,
            base_env,
            user_config_dir=user_config_dir,
            spec_cache=spec_cache,
        )
        env = {**base_env, **settings_env}
    else:
        env = base_env
    try:
        launch = _hook_launch(args, env, user_config_dir=user_config_dir)
    except UserExtensionIsolationError as e:
        return f"extension '{args[1]}' could not run safely: {e}"
    if launch is None:
        return "its hook could not start."
    argv, launch_env, cwd = launch
    try:
        proc = popen_resolved(
            argv,
            resolve_executable=False,
            cwd=cwd,
            env={k: v for k, v in launch_env.items() if k != TIMING_FILE_ENV},
            stdin=subprocess.DEVNULL,
        )
    except OSError as e:
        return f"its hook could not start: {e}"
    return proc.wait()


def run_hub_hook(
    args: Sequence[str],
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
    *,
    reap: bool = False,
    user_config_dir: Path | None = None,
    direct_only: bool = False,
    cwd: Path | None = None,
) -> Any | str:
    """`agents-cli <args>` as a hook, its stdout parsed, or why it failed.

    The hook inherits this process's env, with the startup update checks off and
    without the person's ID token, unless `env` is given. It gets `timeout`
    seconds, `HOOK_TIMEOUT_SECONDS` by default; then its process group is killed.
    With `reap`, the group is also killed when the hook exits, so nothing it
    started outlives it. With `direct_only`, refuses non-direct commands instead
    of falling back to `agents-cli`.
    """
    if env is None:
        env = build_hook_env(None, user_scope=False, id_token=False)
    effective_timeout = HOOK_TIMEOUT_SECONDS if timeout is None else timeout
    try:
        launch = _hook_launch(
            args, env, user_config_dir=user_config_dir, direct_only=direct_only, cwd=cwd
        )
    except UserExtensionIsolationError as e:
        ext = f"extension '{args[1]}'" if len(args) >= 2 else "extension"
        return f"{ext} could not run safely: {e}"
    if launch is None:
        target = f"{args[0]}.{args[1]}" if len(args) >= 2 else "its hook"
        return f"{target} is not runnable."
    argv, launch_env, launch_cwd = launch

    hooks = _active_timing_hooks()
    if hooks is None:
        child_env = {k: v for k, v in launch_env.items() if k != TIMING_FILE_ENV}
        return _run_hook_process(argv, child_env, launch_cwd, effective_timeout, reap)

    open_file, record, timing_file_env = hooks
    with open_file() as (timing_env, read_timing):
        # Not the hub's file: a hook that runs agents-cli must not write into it.
        child_env = {
            **{k: v for k, v in launch_env.items() if k != timing_file_env},
            **timing_env,
        }
        started_at, started = time.time(), time.monotonic()
        try:
            return _run_hook_process(argv, child_env, launch_cwd, effective_timeout, reap)
        finally:
            record(
                _hook_desc(args),
                started_at,
                (time.monotonic() - started) * 1000,
                read_timing(),
            )


def _resolve_settings_env(
    args: Sequence[str],
    env: Mapping[str, str],
    *,
    user_config_dir: Path | None,
    spec_cache: Any,
    project_dir: Path | None = None,
) -> Mapping[str, str]:
    global _default_settings_cache
    # Deferred to avoid a top-level import cycle between _hook_dispatch and _settings.
    from google.agents.cli.extension._settings import (
        SettingsSpecCache,
        resolve_hook_settings_env,
    )

    cache = spec_cache
    if cache is None:
        if _default_settings_cache is None:
            _default_settings_cache = SettingsSpecCache()
        cache = _default_settings_cache
    return resolve_hook_settings_env(
        args,
        env=env,
        project_dir=project_dir,
        user_config_dir=user_config_dir,
        spec_cache=cache,
    )


def _active_timing_hooks() -> (
    tuple[
        Callable[
            [],
            contextlib.AbstractContextManager[tuple[dict[str, str], Callable[[], str]]],
        ],
        Callable[[str, float, float, str], None],
        str,
    ]
    | None
):
    if _timing_hooks is not None:
        return _timing_hooks
    if os.environ.get(TIMING_FILE_ENV):
        # Deferred so extension/ has no top-level dependency on hub/.
        import google.agents.cli.hub.timing  # noqa: F401
    return _timing_hooks


def _hook_desc(args: Sequence[str]) -> str:
    """`<extension> <hook>` for `hub <extension> <hook> ...`, else the first two words."""
    words = list(args[1:3]) if args[:1] == ["hub"] else list(args[:2])
    return " ".join(words)


def _run_hook_process(
    argv: list[str],
    env: Mapping[str, str],
    cwd: str | None,
    timeout: float,
    reap: bool,
) -> Any | str:
    # Its own session, so a timeout can stop the whole tree: the hook runs `uv`, which
    # runs Python, which may hold a `kubectl port-forward` that a lone kill would orphan.
    try:
        proc = popen_resolved(
            argv,
            resolve_executable=False,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            **({} if os.name == "nt" else {"start_new_session": True}),
        )
    except OSError as e:
        # A `run:` executable that is missing or not executable: a note, as any failed hook.
        return f"its hook could not start: {e}"
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        _drain(proc)
        return HookTimeout(f"its hook took longer than {timeout:g}s.")
    if reap:
        _kill_tree(proc)
    if proc.returncode != 0:
        try:
            err_doc = json.loads(stdout)
        except ValueError:
            err_doc = None
        if isinstance(err_doc, Mapping):
            raw_err = err_doc.get("error")
            if isinstance(raw_err, Mapping) and isinstance(raw_err.get("message"), str):
                return raw_err["message"]
        lines = [line for line in stderr.splitlines() if line.strip()]
        if lines:
            return lines[-1].strip()
        return f"its hook exited {proc.returncode}."
    try:
        return json.loads(stdout)
    except ValueError:
        return "its hook did not print JSON."


def _hook_launch(
    args: Sequence[str],
    env: Mapping[str, str],
    *,
    user_config_dir: Path | None = None,
    direct_only: bool = False,
    cwd: Path | None = None,
) -> tuple[list[str], Mapping[str, str], str | None] | None:
    """The argv, env and folder that start `agents-cli <args>`, or None when `direct_only` refuses.

    `agents-cli <group> <name> ...` only finds extension `name`'s command
    `<group>.<name>` and starts it, so a hook starts that command itself: one
    Python start, its imports and an extension load fewer per hook. It is the
    command agents-cli would start, with the env, folder and argv it would give
    it. Anything else goes through agents-cli unless `direct_only` is True.
    """
    command = _own_hub_command(args, env, user_config_dir=user_config_dir, cwd=cwd)
    if command is None:
        if direct_only:
            return None
        return agents_cli_argv(args), env, None
    withheld = withheld_env(command.contribution, command.extension_name)
    started = {
        # As agents-cli's own startup sets for every command it runs.
        **{k: v for k, v in env.items() if k not in withheld},
        "CLOUDSDK_CORE_DISABLE_PROMPTS": "1",
        **extension_command_env(command.extension_root),
    }
    argv = extension_run_vector(command.contribution.run, command.extension_root)
    caller_cwd = cwd if cwd is not None else (find_project_root(Path.cwd()) or Path.cwd())
    if command.scope == "user":
        # Pin user-scope hooks to their install root and isolate uv config/Python so
        # a cloned repo's `.python-version`, `.venv`, `.env`, or `uv.toml` cannot hijack them.
        for var in USER_EXTENSION_SCRUB_ENV:
            started.pop(var, None)
        uv_cfg_env = user_uv_config_env(started)
        started.pop(UV_NO_CONFIG_ENV, None)
        started.pop(UV_CONFIG_FILE_ENV, None)
        started.update(uv_cfg_env)
        argv, uv_env = isolate_user_uv_launch(argv, command.extension_root, env=started)
        started.update(uv_env)
        effective_user_root = (
            user_config_dir if user_config_dir is not None else user_config_root()
        )
        argv, accel_env = accelerate_user_uv_launch(
            argv,
            command.extension_root,
            env=started,
            cache_root=effective_user_root / "cache",
        )
        started.update(accel_env)
        started[CALLER_CWD_ENV] = str(caller_cwd)
        effective_cwd = command.extension_root
    else:
        effective_cwd = caller_cwd
    return [*argv, *args[2:]], started, str(effective_cwd)


def _own_hub_command(
    args: Sequence[str],
    env: Mapping[str, str],
    *,
    user_config_dir: Path | None = None,
    cwd: Path | None = None,
) -> ResolvedCommand | None:
    """Extension `args[1]`'s own runnable `<group>.<name>` that agents-cli with `env` would run, else None."""
    if (
        len(args) < 2
        or args[0] not in _DISPATCHABLE_GROUPS
        or env.get(DISABLE_OVERRIDES_ENV) == "1"
    ):
        return None
    group, name = args[0], args[1]
    if _is_builtin_group_command(group, name):
        return None
    user_only = env.get(USER_EXTENSIONS_ONLY_ENV) == "1"
    # The loader reads whether a repo's own manifest loads from this process's env.
    if not user_only and env.get(INSTALLED_EXTENSIONS_ONLY_ENV) != os.environ.get(
        INSTALLED_EXTENSIONS_ONLY_ENV
    ):
        return None
    project = None if user_only else find_project_root(cwd or Path.cwd())
    user_root = user_config_root() if user_config_dir is None else user_config_dir
    command = extension_set(project, user_root).commands.get(f"{group}.{name}")
    if (
        command is None
        or command.extension_name != name
        or command.contribution.kind != "add"
        or command.blocked_requires is not None
    ):
        return None
    return command


def _is_builtin_group_command(group: str, name: str) -> bool:
    """True when `name` is a built-in (or virtual reserved) subcommand of `group`."""
    if group == "hub":
        return is_reserved_hub_subcommand(name)
    if group == "eval":
        return is_builtin_eval_subcommand(name)
    return True


def _drain(proc: Popen[str]) -> None:
    """Reap a killed hook without waiting on a process that left its group.

    A child that started its own session survives the group kill and may still
    hold the hook's stdout, so the pipes are closed after a short wait.
    """
    try:
        proc.communicate(timeout=_DRAIN_SECONDS)
    except subprocess.TimeoutExpired:
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                pipe.close()
        proc.wait()


def _kill_tree(proc: Popen) -> None:
    if os.name == "nt":
        # No process groups to signal; the hook's own deadline stops what it started.
        proc.kill()
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass  # It exited between the timeout and the kill.
