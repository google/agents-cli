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

"""Synthesize Click commands that dispatch to an extension's run vector."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

import click

from google.agents.cli._credentials import HOME_PROJECTS_ENV, ID_TOKEN_ENV
from google.agents.cli._output import print_error
from google.agents.cli._project import find_project_root
from google.agents.cli._releases import LATEST
from google.agents.cli._runner import (
    CALLER_CWD_ENV,
    DISABLE_OVERRIDES_ENV,
    UserExtensionIsolationError,
    run_extension_command,
    user_uv_config_env,
)
from google.agents.cli.extension._deprecation import (
    warn_if_installed_from_agents_cli_repo,
)
from google.agents.cli.extension._spec import ExtensionCommand

if TYPE_CHECKING:
    from google.agents.cli.extension._loader import ResolvedCommand

# A pinned tag re-resolves to itself, so a plain `extension update` can't fix this.
_TO_COMPATIBLE_REF = f"--to <tag, version or range> (or {LATEST} for the newest release)"


def installed_override(
    dotted: str, *, project_root: Path | None = None
) -> ResolvedCommand | None:
    """The extension override installed for `dotted` (e.g. `eval.generate`), if any.

    Click dispatch is where overrides normally take effect, so a built-in that
    calls another command's callback in-process (`eval run` → `eval generate`)
    would silently run the built-in. Such a command looks the override up here
    and dispatches to it instead.
    """
    if os.environ.get(DISABLE_OVERRIDES_ENV) == "1":
        return None
    if project_root is not None:
        from google.agents.cli.extension._loader import load_extension_set
        from google.agents.cli.extension._paths import user_config_root

        extension_set = load_extension_set(project_root, user_config_root())
    else:
        from google.agents.cli.extension._loader import current_extension_set

        extension_set = current_extension_set()
    resolved = extension_set.commands.get(dotted)
    if resolved is None or resolved.contribution.kind != "override":
        return None
    if resolved.blocked_requires:
        raise click.ClickException(
            f"{dotted!r} comes from extension {resolved.extension_name!r}, which "
            f"requires agents-cli {resolved.blocked_requires}.\n"
            f"  Update it:      agents-cli extension update {resolved.extension_name} "
            f"{_TO_COMPATIBLE_REF}\n"
            f"  Or remove it:   agents-cli extension remove {resolved.extension_name}"
        )
    return resolved


def _is_own_hub_hook(contribution: ExtensionCommand, extension_name: str) -> bool:
    own_hub = f"hub.{extension_name}"
    name = contribution.name
    return contribution.kind == "add" and (
        name == own_hub or name.startswith(f"{own_hub}.")
    )


def _run_contribution(
    contribution: ExtensionCommand,
    *,
    extension_name: str,
    scope: str,
    extension_root: Path,
    argv: list[str],
    display_path: str,
    cwd: Path | None = None,
    extra_env: Mapping[str, str] | None = None,
) -> int:
    """Run an extension contribution, isolating user-scope launches from repo uv config."""
    caller_cwd = cwd if cwd is not None else (find_project_root() or Path.cwd())
    drop_env = withheld_env(contribution, extension_name)
    try:
        if scope == "user":
            if _is_own_hub_hook(contribution, extension_name):
                effective_cwd = extension_root
                merged_extra: Mapping[str, str] | None = {
                    **(extra_env or {}),
                    CALLER_CWD_ENV: str(caller_cwd),
                    **user_uv_config_env(os.environ),
                }
            else:
                effective_cwd = caller_cwd
                merged_extra = extra_env
            return run_extension_command(
                contribution.run,
                argv,
                cwd=effective_cwd,
                extension_root=extension_root,
                drop_env=drop_env,
                extra_env=merged_extra,
                isolate_uv=True,
            )
        if extra_env is not None:
            return run_extension_command(
                contribution.run,
                argv,
                cwd=caller_cwd,
                extension_root=extension_root,
                drop_env=drop_env,
                extra_env=extra_env,
            )
        return run_extension_command(
            contribution.run,
            argv,
            cwd=caller_cwd,
            extension_root=extension_root,
            drop_env=drop_env,
        )
    except UserExtensionIsolationError as e:
        raise click.ClickException(
            f"Extension '{extension_name}' command {display_path!r} could not run safely: {e}"
        ) from e
    except FileNotFoundError as e:
        raise click.ClickException(
            f"Extension '{extension_name}' command {display_path!r} could not run: "
            f"executable {contribution.run[0]!r} not found. "
            "Check the extension's `run:` entry."
        ) from e


def run_override(
    resolved: ResolvedCommand,
    argv: list[str],
    *,
    display_path: str,
    cwd: Path | None = None,
    extra_env: Mapping[str, str] | None = None,
) -> None:
    """Run a resolved override's vector, exiting with its code on failure."""
    warn_if_installed_from_agents_cli_repo(resolved.extension_name, resolved.source)
    if resolved.contribution.kind == "override":
        click.echo(
            f"running {display_path!r} via extension {resolved.extension_name!r} ({resolved.scope} scope)",
            err=True,
        )
    code = _run_contribution(
        resolved.contribution,
        extension_name=resolved.extension_name,
        scope=resolved.scope,
        extension_root=resolved.extension_root,
        argv=argv,
        display_path=display_path,
        cwd=cwd,
        extra_env=extra_env,
    )
    if code != 0:
        # Exit with the child's code, matching what a direct `agents-cli <cmd>`
        # would return; a ClickException would flatten every failure to 1.
        print_error(
            f"{display_path} (extension '{resolved.extension_name}') failed with "
            f"exit code {code}."
        )
        raise click.exceptions.Exit(code)


def withheld_env(contribution: ExtensionCommand, extension_name: str) -> tuple[str, ...]:
    """The variables an extension command must not get from its parent.

    The person's ID token, with the projects it may go to, is only for the
    extension's own `hub.<name>` hooks, which the hub hands it to when the admin
    opted that extension in (`hub.runner.hook_env`); no override or other command
    gets it.
    """
    if _is_own_hub_hook(contribution, extension_name):
        return ()
    return (ID_TOKEN_ENV, HOME_PROJECTS_ENV)


def bypass_hint(display_path: str) -> str:
    """How to run the built-in instead, in the shell the user is actually in.

    `VAR=1 cmd` is not valid on cmd.exe or PowerShell, and this text is what
    someone reads when an override has already broken something for them.
    """
    if os.name == "nt":
        return f"set {DISABLE_OVERRIDES_ENV}=1 && agents-cli {display_path}"
    return f"{DISABLE_OVERRIDES_ENV}=1 agents-cli {display_path}"


def make_blocked_command(
    *,
    extension_name: str,
    leaf_name: str,
    display_path: str,
    requires: str,
    running: str,
) -> click.Command:
    """Build a Click command that refuses to run and says why.

    Used when an extension declared `on_incompatible: error` and the running CLI is
    outside its range. Falling back to the built-in is not safe for an override
    — it would quietly do something else — so the command fails and points at
    the ways out. Only this command is affected; the rest of the CLI works.
    """
    short = f"unavailable: extension '{extension_name}' needs agents-cli {requires}"

    @click.command(
        name=leaf_name,
        short_help=short,
        help=(
            f"`{display_path}` is provided by extension '{extension_name}', which "
            f"requires agents-cli {requires}; you are running {running}. The "
            "extension asked to fail rather than fall back (`on_incompatible: "
            "error`), because the built-in would do something different.\n\n"
            "Fix it by updating the extension, removing it, or running the "
            "built-in explicitly:\n"
            f"  agents-cli extension update {extension_name} {_TO_COMPATIBLE_REF}\n"
            f"  agents-cli extension remove {extension_name}\n"
            f"  {bypass_hint(display_path)}"
        ),
        context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
    )
    @click.argument("extra_args", nargs=-1, type=click.UNPROCESSED)
    def _blocked(extra_args: tuple[str, ...]) -> None:
        raise click.ClickException(
            f"{display_path!r} comes from extension {extension_name!r}, which requires "
            f"agents-cli {requires} (running {running}).\n"
            f"  Update it:      agents-cli extension update {extension_name} "
            f"{_TO_COMPATIBLE_REF}\n"
            f"  Or remove it:   agents-cli extension remove {extension_name}\n"
            f"  Or bypass it:   {bypass_hint(display_path)}"
        )

    setattr(_blocked, "extension_name", extension_name)  # noqa: B010 (ty rejects the attribute form)
    return _blocked


def make_override_command(
    contribution: ExtensionCommand,
    *,
    extension_name: str,
    scope: str,
    leaf_name: str,
    display_path: str,
    extension_root: Path,
    source: str | None = None,
) -> click.Command:
    """Build a Click command that runs an extension contribution.

    `--help` is intercepted to describe the contribution; all other argv after
    the command name passes verbatim to the run vector.
    """
    run_display = " ".join(contribution.run)
    verb = "Overrides" if contribution.kind == "override" else "Adds"
    help_text = (
        f"{verb} `{display_path}` via extension '{extension_name}' ({scope} scope).\n\n"
        f"{contribution.description}\n\n"
        f"Runs: {run_display}\n\n"
        "Argv after the command name passes through to the script verbatim.\n\n"
        "To bypass extension overrides and run the built-in:\n"
        f"  {bypass_hint(display_path)}"
    )
    short = f"{contribution.description or run_display}  [\u2191 {extension_name}]"

    @click.command(
        name=leaf_name,
        short_help=short,
        help=help_text,
        context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
    )
    @click.argument("extra_args", nargs=-1, type=click.UNPROCESSED)
    def _cmd(extra_args: tuple[str, ...]) -> None:
        warn_if_installed_from_agents_cli_repo(extension_name, source)
        if contribution.kind == "override":
            click.echo(
                f"running {display_path!r} via extension {extension_name!r} ({scope} scope)",
                err=True,
            )
        code = _run_contribution(
            contribution,
            extension_name=extension_name,
            scope=scope,
            extension_root=extension_root,
            argv=list(extra_args),
            display_path=display_path,
        )
        raise click.exceptions.Exit(code)

    setattr(_cmd, "extension_name", extension_name)  # noqa: B010
    return _cmd
