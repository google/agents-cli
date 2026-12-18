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

"""Click helpers: lazy command loading, --help source paths, option sources."""

from __future__ import annotations

import contextlib
import functools
import importlib
import inspect
import os
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple, TypeVar, cast

import click
from click.core import ParameterSource

from google.agents.cli._experiments import resolve_experiment

_F = TypeVar("_F", bound=Callable[..., Any])


class RemovedOption(click.Option):
    """Hidden fail-fast option for a renamed or removed flag.

    Excluded from ``walk_builtin_commands`` option sets so exported CLI schemas
    and doc-reference validators reject stale references instead of treating
    them as accepted flags.
    """


def normalize_cli_token(token: str) -> str:
    """Normalize ``_`` and ``-`` so both spellings match commands, flags, and choices."""
    return token.replace("_", "-")


@contextlib.contextmanager
def preserve_cwd() -> Iterator[Path]:
    """Yield the caller's cwd and restore it on exit."""
    original = Path.cwd()
    try:
        yield original
    finally:
        with contextlib.suppress(OSError):
            os.chdir(original)


def resolve_caller_path(
    path: str | Path,
    caller_cwd: Path,
    *,
    fallback_dir: Path | None = None,
) -> Path:
    """Resolve a path typed by the caller before chdir-ing into ``-C``.

    Relative paths resolve against ``caller_cwd`` first; when ``fallback_dir``
    is provided and the caller-relative path does not exist, falls back to
    ``fallback_dir / path``.
    """
    candidate = Path(path)
    if candidate.is_absolute():
        return candidate
    caller_candidate = (caller_cwd / candidate).resolve()
    if fallback_dir is None or caller_candidate.exists():
        return caller_candidate
    return (fallback_dir / candidate).resolve()


def directory_option(
    param_name: str = "directory",
    *,
    exists: bool = True,
    help: str = "Project directory (defaults to the current directory).",
) -> Callable[[_F], _F]:
    """Attach canonical ``-C/--directory`` option to a directory-scoped command."""

    def _decorator(fn: _F) -> _F:
        return click.option(
            "-C",
            "--directory",
            param_name,
            type=click.Path(
                exists=exists, file_okay=False, resolve_path=True, path_type=Path
            ),
            default=None,
            help=help,
        )(fn)

    return _decorator


def directory_option_with_legacy_path(
    param_name: str = "repo_path",
    *,
    help: str = "Project directory (defaults to the current directory).",
) -> Callable[[_F], _F]:
    """Attach canonical ``-C/--directory`` and hidden deprecated ``--path`` alias.

    Place below ``@click.command`` and ``@json_output`` so conflicts surface as
    a ``bad_param`` error in JSON mode too.
    """

    def _decorator(fn: _F) -> _F:
        legacy_param = f"_legacy_path_for_{param_name}"

        @functools.wraps(fn)
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            legacy_path = kwargs.pop(legacy_param, None)
            directory = kwargs.get(param_name)
            if legacy_path is not None:
                if directory is not None:
                    raise click.UsageError(
                        "Pass either -C/--directory or --path, not both."
                    )
                kwargs[param_name] = legacy_path
            return fn(*args, **kwargs)

        wrapped = click.option(
            "--path",
            legacy_param,
            type=click.Path(file_okay=False, path_type=Path),
            default=None,
            hidden=True,
            help="Deprecated alias for -C/--directory.",
        )(wrapped)
        wrapped = click.option(
            "-C",
            "--directory",
            param_name,
            type=click.Path(
                exists=True, file_okay=False, resolve_path=True, path_type=Path
            ),
            default=None,
            help=help,
        )(wrapped)
        return cast(_F, wrapped)

    return _decorator


# Key under which the dispatched subcommand chain is recorded on ``ctx.meta``
# (root -> leaf, e.g. ``["scaffold", "create"]``). ``ctx.meta`` is shared across
# the whole context tree, so every level appends to the same list and any
# context can read the full path. Consumed by ``_telemetry``.
COMMAND_PATH_META_KEY = "agents_cli.command_path"
# Set on ``ctx.meta`` once the resolved leaf command actually runs, so a help
# view (``--help``, or a group given no subcommand) can be told apart from a
# run. Consumed by ``_telemetry``.
COMMAND_INVOKED_META_KEY = "agents_cli.command_invoked"
# Separates a recorded path segment from the extension that serves it:
# ``generate~<name>`` for a first-party extension's override, ``generate~ext``
# for any other. A command an extension adds is recorded as ``~<extension>``,
# never by name, since the extension author chose that name.
EXTENSION_PATH_SEPARATOR = "~"
# Compatibility alias used by hub and internal callers.
EXTENSION_PATH_MARKER = EXTENSION_PATH_SEPARATOR
_UNNAMED_EXTENSION = "ext"
# Activity feed (#898): the record's own copy of what telemetry hides.
COMMAND_NAMES_META_KEY = "agents_cli.command_names"
ARGV_META_KEY = "agents_cli.argv"
EXTENSION_NAME_META_KEY = "agents_cli.extension_name"
INVOCATION_ID_META_KEY = "agents_cli.invocation_id"
ACTIVITY_STARTED_META_KEY = "agents_cli.activity_started"
# Set on ``ctx.meta`` when a command already printed the CLI version banner so
# `_MainGroup.invoke` does not print a second version line on error.
VERSION_BANNER_SHOWN_META_KEY = "agents_cli.version_banner_shown"
# Set on ``ctx.meta`` by ``main()`` to run update/skills checks once a leaf
# command actually runs (skipping ``--help``, ``--version``, and bare groups).
STARTUP_CHECKS_META_KEY = "agents_cli.startup_checks"


@dataclass(frozen=True)
class _Override:
    command: click.Command
    extension_name: str
    # Only a first-party extension is recorded by name.
    first_party: bool


class LazyGroup(click.Group):
    """Click group that defers importing subcommand modules until needed.

    Register subcommands with `add_lazy_command(name, "module.path:obj",
    short_help)`. The module is imported only when the command is actually
    invoked (e.g. `tool name ...`) or when its own help is requested
    (`tool name --help`). The parent group's --help (`tool --help`) renders
    the supplied `short_help` strings directly without triggering any imports.

    `short_help` must match the real command's docstring summary; the parity
    test in tests/unittests/cli/test_click.py enforces this.

    Pattern reference:
    https://click.palletsprojects.com/en/stable/complex/#lazily-loading-subcommands

    TODO: Python 3.15 introduces a native `lazy` import keyword (PEP 810). Once
    our minimum Python version reaches 3.15, the `add_lazy_command` mechanism
    here may become redundant — revisit and consider simplifying.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._lazy_commands: dict[str, tuple[str, str]] = {}
        # name -> experiment label
        self._experiment_gates: dict[str, str] = {}
        self._overrides: dict[str, _Override] = {}
        self._hidden: set[str] = set()

    def add_lazy_command(
        self,
        name: str,
        import_path: str,
        short_help: str,
        experiment: str | None = None,
        hidden: bool = False,
    ) -> None:
        """Register a subcommand for lazy loading.

        If `experiment` is given, the command is only listed and invocable when
        that experiment resolves truthy; otherwise it behaves as if it were
        never registered (hidden from --help, "No such command" on invoke).

        The experiment gate is resolved per invocation in `list_commands`/`get_command`,
        not at this registration call: `main` is built once at import, so
        guarding registration would freeze visibility before a unit test could
        override the experiment.

        `hidden` keeps a command invocable but out of --help and the docs, e.g.
        an old name kept as an alias after a rename.
        """
        self._lazy_commands[name] = (import_path, short_help)
        if experiment is not None:
            self._experiment_gates[name] = experiment
        if hidden:
            self._hidden.add(name)

    def add_override(
        self, name: str, cmd: click.Command, extension_name: str, first_party: bool
    ) -> None:
        """Serve `name` with `cmd` from extension `extension_name`."""
        self._overrides[name] = _Override(cmd, extension_name, first_party)

    def clear_overrides(self) -> None:
        """Stop serving the commands added with `add_override`."""
        self._overrides.clear()

    @property
    def hidden_commands(self) -> frozenset[str]:
        """Names registered with `hidden=True`: invocable, but not listed."""
        return frozenset(self._hidden)

    def _is_visible(self, name: str) -> bool:
        """True if `name` is not hidden via experiment."""
        label = self._experiment_gates.get(name)
        if label is None:
            return True
        return bool(resolve_experiment(label))

    def list_commands(self, ctx: click.Context) -> list[str]:
        names = (
            set(super().list_commands(ctx))
            | set(self._lazy_commands)
            | set(self._overrides)
        ) - self._hidden
        return sorted(filter(self._is_visible, names))

    def _resolve_canonical_name(self, ctx: click.Context, cmd_name: str) -> str:
        """Map a normalized alias (e.g. ``trace_series`` <-> ``trace-series``) to its registered key."""
        if (
            cmd_name in self._overrides
            or cmd_name in self._lazy_commands
            or cmd_name in self.commands
        ):
            return cmd_name
        norm = ctx.token_normalize_func
        if norm is None:
            return cmd_name
        target = norm(cmd_name)
        for candidate in (*self._overrides, *self._lazy_commands, *self.commands):
            if self._is_visible(candidate) and norm(candidate) == target:
                return candidate
        return cmd_name

    def get_command(self, ctx: click.Context, cmd_name: str) -> click.Command | None:
        cmd_name = self._resolve_canonical_name(ctx, cmd_name)
        # Overrides are consulted only after the visibility check, so an installed
        # extension cannot expose a command that is gated off.
        if not self._is_visible(cmd_name):
            return None
        if cmd_name in self._overrides:
            return self._overrides[cmd_name].command
        if cmd_name in self._lazy_commands and cmd_name not in self.commands:
            import_path, _ = self._lazy_commands[cmd_name]
            module_path, attr = import_path.split(":")
            cmd = getattr(importlib.import_module(module_path), attr)
            patch_source_in_help(cmd)
            self.commands[cmd_name] = cmd
        return super().get_command(ctx, cmd_name)

    def resolve_command(
        self, ctx: click.Context, args: list[str]
    ) -> tuple[str | None, click.Command | None, list[str]]:
        cmd_name, cmd, rest = super().resolve_command(ctx, args)
        if cmd_name is not None and cmd is not None:
            cmd_name = self._resolve_canonical_name(ctx, cmd_name)
            # Record the dispatched command chain on ctx.meta as Click resolves
            # each level, so we can avoid parsing arguments later. Recorded here
            # rather than in get_command, which also runs for lookups that
            # aren't dispatch (e.g. listing commands for shell completion).
            ctx.meta.setdefault(COMMAND_PATH_META_KEY, []).append(
                self._path_segment(cmd_name)
            )
            ctx.meta.setdefault(COMMAND_NAMES_META_KEY, []).append(cmd_name)
            if not isinstance(cmd, click.Group):
                ctx.meta[ARGV_META_KEY] = list(rest)
            _flag_invocation(cmd)
        return cmd_name, cmd, rest

    def _path_segment(self, cmd_name: str) -> str:
        """The recorded path segment for a dispatched ``cmd_name``.

        Overrides only apply to built-ins and added commands never share a
        built-in's name, so an extension-served built-in name is an override.
        """
        override = self._overrides.get(cmd_name)
        if override is None:
            return cmd_name
        is_builtin = cmd_name in self._lazy_commands or cmd_name in self.commands
        recorded_name = cmd_name if is_builtin else ""
        extension = (
            override.extension_name if override.first_party else _UNNAMED_EXTENSION
        )
        return f"{recorded_name}{EXTENSION_PATH_SEPARATOR}{extension}"

    def format_commands(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        rows: list[tuple[str, str]] = []
        for name in self.list_commands(ctx):
            if name in self._overrides:
                rows.append(
                    (name, self._overrides[name].command.get_short_help_str(limit=1000))
                )
                continue
            if name in self.commands:
                # Don't truncate — Click's default of 45 would cut our docstring summaries.
                rows.append((name, self.commands[name].get_short_help_str(limit=1000)))
                continue
            lazy = self._lazy_commands.get(name)
            if lazy is not None:
                rows.append((name, lazy[1]))
        if rows:
            with formatter.section("Commands"):
                formatter.write_dl(rows)


def _flag_invocation(cmd: Any) -> None:
    """Make a leaf command set ``COMMAND_INVOKED_META_KEY`` when it runs.

    Click handles ``--help`` while parsing arguments and exits before calling
    ``invoke``, so the flag stays unset for help views. Groups only dispatch,
    so they are left alone.

    This wraps ``invoke`` on the command object itself, which is shared for the
    whole process, the same way ``patch_source_in_help`` wraps
    ``format_epilog``. The ``_invocation_flagged`` marker keeps it idempotent.
    """
    if isinstance(cmd, click.Group) or getattr(cmd, "_invocation_flagged", False):
        return

    original = cmd.invoke

    def _invoke(ctx: click.Context) -> Any:
        ctx.meta[COMMAND_INVOKED_META_KEY] = True
        ctx.meta[INVOCATION_ID_META_KEY] = uuid.uuid4().hex
        if ext := getattr(cmd, "extension_name", None):
            ctx.meta[EXTENSION_NAME_META_KEY] = ext
        if startup_checks := ctx.meta.pop(STARTUP_CHECKS_META_KEY, None):
            startup_checks()
        from google.agents.cli import _activity

        _activity.record_start(ctx, cmd)
        from google.agents.cli import _auto_start

        _auto_start.run_hook(
            ctx.meta.get(COMMAND_NAMES_META_KEY, []),
            ".".join(ctx.meta.get(COMMAND_PATH_META_KEY) or []) or None,
        )
        return original(ctx)

    cmd.invoke = _invoke
    cmd._invocation_flagged = True


def _source_path(cmd: Any) -> str | None:
    """Resolve the absolute file path of a command's callback module."""
    cb = cmd.callback
    if cb is None:
        return None
    try:
        mod = importlib.import_module(cb.__module__)
        return inspect.getfile(mod)
    except Exception:
        return None


# Opt-in debug env var for showing `Source: <path>` in `--help` epilogs.
HELP_SOURCE_ENV = "AGENTS_CLI_DEBUG_HELP_SOURCE"


def _help_source_enabled() -> bool:
    return os.environ.get(HELP_SOURCE_ENV, "").strip().lower() in ("1", "true", "yes")


def patch_source_in_help(cmd: Any) -> None:
    """Recursively patch commands to show source location in --help when debugging.

    Hidden from user-facing `--help` by default; set `AGENTS_CLI_DEBUG_HELP_SOURCE=1`
    to display `Source: <path>`. Idempotent so a command shared between two parents
    never renders two `Source:` lines.
    """
    if getattr(cmd, "_source_patched", False):
        return

    original = cmd.format_epilog

    def _patched(ctx: click.Context, formatter: click.HelpFormatter) -> None:
        original(ctx, formatter)
        if not _help_source_enabled():
            return
        path = _source_path(cmd)
        if path:
            formatter.write("\n")
            formatter.write(f"Source: {path}\n")

    cmd.format_epilog = _patched
    cmd._source_patched = True

    if isinstance(cmd, click.Group):
        for sub in cmd.commands.values():
            patch_source_in_help(sub)


def is_set_on_command_line(option: str) -> bool:
    """Whether the running command got ``option`` from the command line.

    False when it came from its default (or no command is running).
    """
    ctx = click.get_current_context(silent=True)
    return (
        ctx is not None
        and ctx.get_parameter_source(option) == ParameterSource.COMMANDLINE
    )


class BuiltinCommandNode(NamedTuple):
    """One node yielded by ``walk_builtin_commands``."""

    path: tuple[str, ...]
    command: click.Command
    is_group: bool
    invocable: bool
    deprecated: bool
    options: frozenset[str]
    visible_subcommands: frozenset[str]


def _builtin_children(
    group: click.Group, *, include_hidden: bool
) -> tuple[frozenset[str], list[tuple[str, click.Command]]]:
    """Return ``(visible_names, [(name, cmd), ...])`` for built-in subcommands only.

    Bypasses ``LazyGroup._overrides`` and extension discovery so user or repo
    extensions never pollute Click-tree exports or doc validation.
    """
    if isinstance(group, LazyGroup):
        all_names = set(group.commands) | set(group._lazy_commands)
        visible_names = frozenset(
            name for name in all_names - group._hidden if group._is_visible(name)
        )
        walk_names = sorted(
            name
            for name in (all_names if include_hidden else visible_names)
            if group._is_visible(name)
        )
        children: list[tuple[str, click.Command]] = []
        filtered_visible: set[str] = set()
        for name in walk_names:
            if name in group.commands:
                sub = group.commands[name]
            else:
                import_path, _ = group._lazy_commands[name]
                module_path, attr = import_path.split(":")
                sub = getattr(importlib.import_module(module_path), attr)
            if not sub.hidden and name in visible_names:
                filtered_visible.add(name)
            if include_hidden or not sub.hidden:
                children.append((name, sub))
        return frozenset(filtered_visible), children

    visible = frozenset(name for name, sub in group.commands.items() if not sub.hidden)
    children = [
        (name, sub)
        for name, sub in sorted(group.commands.items())
        if include_hidden or not sub.hidden
    ]
    return visible, children


def walk_builtin_commands(
    root: click.Group, *, include_hidden: bool = False
) -> Iterator[BuiltinCommandNode]:
    """Yield every built-in Click command in ``root`` (root first, sorted paths).

    Ignores extension overrides and clears ``AGENTS_CLI_EXPERIMENTS`` during the
    walk so callers see the deterministic built-in command tree.
    """
    prev_experiments = os.environ.pop("AGENTS_CLI_EXPERIMENTS", None)
    try:

        def _walk(
            cmd: click.Command, path: tuple[str, ...]
        ) -> Iterator[BuiltinCommandNode]:
            ctx = click.Context(cmd)
            is_group = isinstance(cmd, click.Group)
            opts: set[str] = set(ctx.help_option_names)
            for param in cmd.params:
                if isinstance(param, click.Option) and not isinstance(
                    param, RemovedOption
                ):
                    opts.update(param.opts)
                    opts.update(param.secondary_opts)
            if is_group:
                visible_subs, children = _builtin_children(
                    cmd, include_hidden=include_hidden
                )
            else:
                visible_subs, children = frozenset(), []
            yield BuiltinCommandNode(
                path=path,
                command=cmd,
                is_group=is_group,
                invocable=(not is_group) or bool(cmd.invoke_without_command),
                deprecated=bool(cmd.deprecated),
                options=frozenset(opts),
                visible_subcommands=visible_subs,
            )
            for name, sub in children:
                yield from _walk(sub, (*path, name))

        yield from _walk(root, ())
    finally:
        if prev_experiments is not None:
            os.environ["AGENTS_CLI_EXPERIMENTS"] = prev_experiments
