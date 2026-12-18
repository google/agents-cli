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

"""Root Click group for the 'agents-cli' CLI.

Every command is registered lazily via `add_lazy_command`. The command
modules are imported only when the user invokes the command (or asks for
its specific --help). See `LazyGroup` in `_click.py`.
"""

from __future__ import annotations

import io
import logging
import os
import sys
import time
import traceback
from typing import TYPE_CHECKING

import click

from google.agents.cli import _activity, _telemetry
from google.agents.cli.__init__ import __version__
from google.agents.cli._click import (
    INVOCATION_ID_META_KEY,
    STARTUP_CHECKS_META_KEY,
    VERSION_BANNER_SHOWN_META_KEY,
    LazyGroup,
    normalize_cli_token,
    patch_source_in_help,
)
from google.agents.cli._project import is_project_moved

# Type-only: nothing under `extension.` may be imported at module scope. A run
# that bypasses overrides (AGENTS_CLI_DISABLE_OVERRIDES=1 — set for any command
# an extension re-enters) must not load extension discovery at all, and every other
# invocation pays for the import on cold start. `_apply_extensions` imports them
# only once it knows they are needed.
if TYPE_CHECKING:
    from google.agents.cli.extension._loader import ExtensionSet, ResolvedCommand

# Force utf-8 encoding and non-exception fallback for printing
if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if isinstance(sys.stderr, io.TextIOWrapper):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def _print_is_project_moved_tip() -> None:
    message = (
        "\n💡 Tip: It looks like the project folder may have been moved or renamed."
        " Try running `agents-cli install --clean` to reset the environment, then"
        " re-run your original command"
    )
    if is_project_moved():
        from google.agents.cli._output import Console

        Console(stderr=True).print(message, style="cyan")


class _MainGroup(LazyGroup):
    """Click group with lazy command loading and full-traceback exception handling."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._extensions_applied = False
        self._extension_set: ExtensionSet | None = None
        self._extended_groups: set[LazyGroup] = set()

    def list_commands(self, ctx):
        self._apply_extensions()
        return super().list_commands(ctx)

    def get_command(self, ctx, cmd_name):
        self._apply_extensions()
        return super().get_command(ctx, cmd_name)

    def _apply_extensions(self) -> None:
        if self._extensions_applied:
            return
        self._extensions_applied = True
        # Extension modules and _runner stay lazy so `import google.agents.cli.main`
        # stays within its startup budget.
        from google.agents.cli._runner import DISABLE_OVERRIDES_ENV

        if os.environ.get(DISABLE_OVERRIDES_ENV) == "1":
            return

        from google.agents.cli._output import configure_logging
        from google.agents.cli.extension._loader import current_extension_set

        # Command lookup runs before main()'s callback configures logging; a warning
        # logged with no handler installed gets logging's default one, doubling later lines.
        configure_logging()
        extension_set = current_extension_set()

        # Surface any extension whose declared `requires.agents_cli` range excludes
        # the running CLI. In "error" mode the loader keeps the claim and marks
        # it blocked, so only that extension's commands fail; recovery commands
        # stay on the built-in. We only warn here.
        for inc in extension_set.incompatible:
            if inc.error_on_incompatible:
                logging.warning(
                    "agents-cli: extension %r requires agents-cli %s but running %s; "
                    "its commands will fail until you run `agents-cli extension "
                    "update %s`, remove it, or pin a compatible CLI.",
                    inc.name,
                    inc.requires_agents_cli,
                    extension_set.running_version,
                    inc.name,
                )
            else:
                logging.warning(
                    "agents-cli: extension %r requires agents-cli %s but running %s; "
                    "applying anyway (may misbehave).",
                    inc.name,
                    inc.requires_agents_cli,
                    extension_set.running_version,
                )

        if not extension_set.commands:
            return

        self._extension_set = extension_set
        for name, resolved in extension_set.commands.items():
            self._install(name, resolved)
            self._mirror_onto_aliases(name, resolved, extension_set)

    def _mirror_onto_aliases(
        self, dotted: str, resolved: ResolvedCommand, extension_set: ExtensionSet
    ) -> list[str]:
        """Apply an override of `group...sub` to other registrations of the same command.

        `create` and `scaffold create` are two registrations of one command
        (identical `module:obj` target), so overriding the canonical
        `scaffold.create` must also take over `create`. Aliases inside the
        group follow the same rule: an override of `publish.gemini-enterprise`
        also takes over `publish.gemini`, and vice versa. The pairing is derived
        from the registry rather than hardcoded, so it can't rot when a command
        moves, and no extra modules are imported to work it out: parent groups
        are already loaded by the subcommand install above.
        """
        if "." not in dotted:
            return []
        parts = dotted.split(".")
        parent: LazyGroup | None = self
        for segment in parts[:-1]:
            if not isinstance(parent, LazyGroup):
                return []
            loaded = self._load_lazy_child(parent, segment)
            if not isinstance(loaded, LazyGroup):
                return []
            parent = loaded
        sub_name = parts[-1]
        entry = parent._lazy_commands.get(sub_name)
        if entry is None:
            return []
        prefix = ".".join(parts[:-1])
        siblings = [
            f"{prefix}.{name}"
            for name, (target, _short_help) in parent._lazy_commands.items()
            if target == entry[0] and name != sub_name
        ]
        top_level = (
            [
                name
                for name, (target, _short_help) in self._lazy_commands.items()
                if target == entry[0]
            ]
            if len(parts) == 2
            else []
        )
        from google.agents.cli.extension._reserved import is_reserved_command

        mirrored: list[str] = []
        for alias in siblings + top_level:
            # Skip aliases an extension claimed itself (that override wins) or reserved commands.
            if alias in extension_set.commands or is_reserved_command(alias):
                continue
            if self._install(alias, resolved):
                mirrored.append(alias)
        return mirrored

    def _builtin_names(self) -> set[str]:
        return set(self._lazy_commands) | set(self.commands)

    def _load_lazy_child(self, group: LazyGroup, name: str):
        import importlib

        loaded = group.commands.get(name)
        if loaded is not None:
            return loaded
        entry = group._lazy_commands.get(name)
        if entry is None:
            return None
        module_path, attr = entry[0].split(":")
        try:
            return getattr(importlib.import_module(module_path), attr)
        except Exception as e:  # import failure shouldn't crash extension application
            logging.warning("Could not load built-in %r for override check: %s", name, e)
            return None

    def _load_builtin(self, name: str):
        return self._load_lazy_child(self, name)

    def _install(self, name: str, resolved: ResolvedCommand) -> bool:
        """Install one command; dotted names (`group.sub` / `group.sub.leaf`) target a leaf."""
        if "." in name:
            return self._install_subcommand(name, resolved)
        return self._install_top_level(name, resolved)

    def _synthesize(self, resolved: ResolvedCommand, *, leaf: str, display: str):
        """Build the Click command for a contribution: the real one, or a stub.

        A stub is used when the owning extension is out of its declared range in
        `error` mode; it fails with the range and the remedies instead of
        running the extension's vector.
        """
        from google.agents.cli.extension._overrides import (
            make_blocked_command,
            make_override_command,
        )

        if resolved.blocked_requires is not None:
            return make_blocked_command(
                extension_name=resolved.extension_name,
                leaf_name=leaf,
                display_path=display,
                requires=resolved.blocked_requires,
                running=__version__,
            )
        return make_override_command(
            resolved.contribution,
            extension_name=resolved.extension_name,
            scope=resolved.scope,
            leaf_name=leaf,
            display_path=display,
            extension_root=resolved.extension_root,
            source=resolved.source,
        )

    def _install_top_level(self, name: str, resolved: ResolvedCommand) -> bool:

        is_builtin = name in self._builtin_names()
        if resolved.contribution.kind == "add" and is_builtin:
            logging.warning(
                "Extension %r tried to add command %r, which is a built-in; "
                "use commands.override instead. Skipping.",
                resolved.extension_name,
                name,
            )
            return False
        if resolved.contribution.kind == "override" and not is_builtin:
            logging.warning(
                "Extension %r overrides unknown command %r; skipping.",
                resolved.extension_name,
                name,
            )
            return False
        if is_builtin and isinstance(self._load_builtin(name), click.Group):
            logging.warning(
                "Extension %r cannot override command group %r; override a "
                "subcommand instead (e.g. %s.<sub>). Skipping.",
                resolved.extension_name,
                name,
                name,
            )
            return False
        self.add_override(
            name,
            self._synthesize(resolved, leaf=name, display=name),
            resolved.extension_name,
            resolved.first_party,
        )
        return True

    def _is_own_hub_hook(self, dotted: str, resolved: ResolvedCommand) -> bool:
        """A known hook of the extension itself, which also contributes `hub.<name>`."""
        from google.agents.cli.extension._hub_hooks import is_hub_hook_declaration

        name = resolved.extension_name
        runner = (
            self._extension_set.commands.get(f"hub.{name}")
            if self._extension_set
            else None
        )
        return (
            is_hub_hook_declaration(dotted, name)
            and runner is not None
            and runner.extension_name == name
        )

    def _install_subcommand(self, dotted: str, resolved: ResolvedCommand) -> bool:
        parts = dotted.split(".")
        if self._is_own_hub_hook(dotted, resolved):
            # A declaration only: `hub.<name>` is the command that runs the hook.
            return False
        if len(parts) < 2 or not all(parts):
            logging.warning(
                "Extension %r: invalid subcommand path %r; skipping %r.",
                resolved.extension_name,
                dotted,
                dotted,
            )
            return False

        parent: LazyGroup = self
        for idx, segment in enumerate(parts[:-1]):
            known = set(parent._lazy_commands) | set(parent.commands)
            prefix = ".".join(parts[: idx + 1])
            if segment not in known:
                logging.warning(
                    "Extension %r: parent command %r is not a built-in; skipping %r.",
                    resolved.extension_name,
                    prefix,
                    dotted,
                )
                return False
            child = self._load_lazy_child(parent, segment)
            if not isinstance(child, LazyGroup):
                logging.warning(
                    "Extension %r: %r is not a command group; skipping %r.",
                    resolved.extension_name,
                    prefix,
                    dotted,
                )
                return False
            parent = child

        sub_name = parts[-1]
        sub_known = sub_name in parent._lazy_commands or sub_name in parent.commands
        if resolved.contribution.kind == "override" and not sub_known:
            logging.warning(
                "Extension %r: %r has no subcommand %r; skipping.",
                resolved.extension_name,
                ".".join(parts[:-1]),
                sub_name,
            )
            return False
        if resolved.contribution.kind == "add" and sub_known:
            logging.warning(
                "Extension %r: subcommand %r already exists; use override. Skipping.",
                resolved.extension_name,
                dotted,
            )
            return False
        if sub_known and isinstance(self._load_lazy_child(parent, sub_name), click.Group):
            logging.warning(
                "Extension %r cannot override command group %r; override a "
                "subcommand instead (e.g. %s.<sub>); skipping %r.",
                resolved.extension_name,
                dotted,
                dotted,
                dotted,
            )
            return False
        self._extended_groups.add(parent)
        parent.add_override(
            sub_name,
            self._synthesize(resolved, leaf=sub_name, display=" ".join(parts)),
            resolved.extension_name,
            resolved.first_party,
        )
        return True

    def _reset_extensions(self) -> None:
        """Remove the installed extension commands and apply extensions again on next lookup."""
        self.clear_overrides()
        for group in self._extended_groups:
            group.clear_overrides()
        self._extended_groups.clear()
        self._extension_set = None
        self._extensions_applied = False

    def invoke(self, ctx: click.Context) -> None:
        # duration_ms covers dispatch through exit. Interpreter startup, imports
        # and extension loading happen before this and aren't included.
        started = time.monotonic()
        exit_code = 0
        error_class: str | None = None
        try:
            super().invoke(ctx)
        except click.exceptions.Exit as e:
            # Also how extension commands exit with their script's code.
            exit_code = e.exit_code
            raise
        # Abort (user cancelled) goes to Click, which prints "Aborted!" and exits 1,
        # instead of the traceback handler below.
        except click.Abort:
            exit_code = 1
            error_class = "Abort"
            raise
        except SystemExit as e:
            code = e.code
            exit_code = code if isinstance(code, int) else (0 if code is None else 1)
            raise
        except click.ClickException as e:
            from google.agents.cli._output import print_click_exception

            exit_code = e.exit_code
            error_class = _telemetry.error_class_of(e)
            if not ctx.meta.get(VERSION_BANNER_SHOWN_META_KEY):
                click.echo(f"agents-cli v{__version__}", err=True)
            _print_is_project_moved_tip()
            print_click_exception(e)
            ctx.exit(e.exit_code)
        except KeyboardInterrupt:
            exit_code = 130
            error_class = "KeyboardInterrupt"
            from google.agents.cli._output import Console

            console = Console(stderr=True)
            console.print(f"\nagents-cli v{__version__}", style="dim")
            console.print("Operation cancelled by user", style="yellow")
            ctx.exit(130)
        except Exception as exc:
            exit_code = 1
            error_class = _telemetry.error_class_of(exc)
            if not ctx.meta.get(VERSION_BANNER_SHOWN_META_KEY):
                click.echo(f"agents-cli v{__version__}", err=True)
            _print_is_project_moved_tip()
            traceback.print_exc()
            ctx.exit(1)
        finally:
            duration_ms = int((time.monotonic() - started) * 1000)
            _telemetry.record_invocation(
                ctx,
                exit_code,
                duration_ms,
                error_class,
                invocation_id=ctx.meta.get(INVOCATION_ID_META_KEY),
            )
            _activity.record_end(ctx, exit_code, duration_ms, error_class)


def _run_startup_checks() -> None:
    from google.agents.cli._skills_check import check_skills_version
    from google.agents.cli.scaffold.utils.version import display_update_message

    display_update_message()
    check_skills_version()


@click.group(
    cls=_MainGroup,
    context_settings={"token_normalize_func": normalize_cli_token},
)
@click.version_option(version=__version__, prog_name="agents-cli")
@click.pass_context
def main(ctx: click.Context):
    """Agents CLI — Agent Development Lifecycle toolchain.

    Build, evaluate, and deploy ADK agents with a single unified CLI.

    \b
    Quick start:
      agents-cli setup                 Install skills to your coding agent
      agents-cli create my-agent -i    Create a new agent project interactively
      agents-cli create my-agent -y    Create with defaults (adk_python, agent_runtime)
      agents-cli ui                    Open Agent Command Center
      agents-cli eval run              Run agent inference and grade the traces
      agents-cli scaffold enhance .    Add deployment/CI-CD to a project
      agents-cli deploy                Deploy the agent
    """
    # Disable gcloud interactive prompts for all CLI subprocesses
    # unless the user explicitly passes --interactive / -i.
    if "--interactive" not in sys.argv and "-i" not in sys.argv:
        os.environ["CLOUDSDK_CORE_DISABLE_PROMPTS"] = "1"

    from google.agents.cli._output import configure_logging

    configure_logging()
    # Deferred to leaf-command invocation so `--help` / `--version` at any
    # level never trigger update or skills checks.
    ctx.meta[STARTUP_CHECKS_META_KEY] = _run_startup_checks


# Setup commands
main.add_lazy_command(
    "setup",
    "google.agents.cli.setup.cmd_setup:cmd_setup",
    "Install agents-cli and skills to detected coding agents.",
)
main.add_lazy_command(
    "update",
    "google.agents.cli.setup.cmd_update:cmd_update",
    "Force reinstall agents skills to all detected coding agents.",
)

# Auth commands
main.add_lazy_command(
    "login",
    "google.agents.cli.setup.cmd_auth:cmd_login",
    "Authenticate with Google Cloud or AI Studio.",
)

# Scaffold command group + top-level `create` alias
main.add_lazy_command(
    "scaffold",
    "google.agents.cli.scaffold.cmd_scaffold_group:scaffold_group",
    "Scaffold, enhance, and upgrade agent projects.",
)
main.add_lazy_command(
    "create",
    "google.agents.cli.scaffold.commands.create:create",
    "Create GCP-based AI agent projects from templates.",
)

# Dev commands
main.add_lazy_command(
    "ui",
    "google.agents.cli.dev.cmd_playground:cmd_ui",
    "Open Agent Command Center.",
)
main.add_lazy_command(
    "playground",
    "google.agents.cli.dev.cmd_playground:cmd_playground",
    "(Deprecated) Start the local agent playground (use `agents-cli ui --playground`).",
)
main.add_lazy_command(
    "run",
    "google.agents.cli.run.cmd_run:cmd_run",
    "Run the agent with a single prompt (non-interactive).",
)
main.add_lazy_command(
    "lint",
    "google.agents.cli.dev.cmd_lint:cmd_lint",
    "Run code quality checks.",
)
main.add_lazy_command(
    "install",
    "google.agents.cli.dev.cmd_install:cmd_install",
    "Install project dependencies.",
)
main.add_lazy_command(
    "build",
    "google.agents.cli.dev.cmd_build:cmd_build",
    "Build the agent binary.",
    experiment="build_command",
)

# Data commands
main.add_lazy_command(
    "data-ingestion",
    "google.agents.cli.data.cmd_data_ingestion:cmd_data_ingestion",
    "(Deprecated) Removed: RAG is now a clone-and-study recipe.",
)

# Eval commands
main.add_lazy_command(
    "eval",
    "google.agents.cli.eval.cmd_eval_group:eval_group",
    "Evaluate agents and compare results.",
)

# Deploy + publish commands
main.add_lazy_command(
    "deploy",
    "google.agents.cli.deploy.cmd_deploy:cmd_deploy",
    "Deploy the agent.",
)
main.add_lazy_command(
    "deployments",
    "google.agents.cli.deployments.cmd_deployments_group:deployments_group",
    "Inspect deployed agents, revisions, traces, and logs.",
)
main.add_lazy_command(
    "publish",
    "google.agents.cli.publish.cmd_publish_group:publish_group",
    "Publish agents to various targets.",
)

# Infra commands
main.add_lazy_command(
    "infra",
    "google.agents.cli.infra.cmd_infra:infra_group",
    "Provision infrastructure for your agent project.",
)

main.add_lazy_command(
    "observability",
    "google.agents.cli.observability.cmd_observability_group:observability_group",
    "Manage per-environment agent observability backends (BigQuery Agent Analytics).",
)
main.add_lazy_command(
    "telemetry",
    "google.agents.cli.telemetry.cmd_telemetry:telemetry_group",
    "Manage CLI usage telemetry consent.",
)

# Extension commands
main.add_lazy_command(
    "extension",
    "google.agents.cli.extension.cmd_extension_group:extension_group",
    "Manage agents-cli extensions (experimental).",
)

# ACC backend
main.add_lazy_command(
    "hub",
    "google.agents.cli.hub.cmd_hub_group:hub_group",
    "The background server behind ACC.",
)
main.add_lazy_command(
    "sources",
    "google.agents.cli.hub.sources.cmd_sources:sources_group",
    "Inspect and set up data source readiness.",
)

# Info command
main.add_lazy_command(
    "info",
    "google.agents.cli.info.cmd_info:cmd_info",
    "Show project configuration, paths, and CLI version.",
)

# Patch the root group itself to show source file in --help.
# Lazy commands get patched on first access by LazyGroup.get_command.
patch_source_in_help(main)


if __name__ == "__main__":
    main()
