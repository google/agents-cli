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

"""agents-cli setup command — install skills via npx skills CLI."""

import contextlib
import importlib.metadata
import json
import logging
import os
import random
import shlex
import shutil
import stat
import sys
import tempfile
from pathlib import Path

import click

from google.agents.cli._click import RemovedOption
from google.agents.cli._runner import run
from google.agents.cli._skills_check import SKILLS_NPX_PACKAGE
from google.agents.cli._tools import (
    DEFAULT_SKILLS_SOURCE,
    ToolNotFoundError,
    check_npx_skills_ready,
    run_npx_skills,
)
from google.agents.cli.skills._bundle import (
    get_bundled_skills_dir,
    is_skill_dir,
)

_PACKAGE_NAME = "google-agents-cli"

_MOTTOS = [
    "Give your coding agent the power to build ADK projects.",
    "From prototype to production — one CLI away.",
    "Skills up. Ship faster.",
    "Agents skills, installed in seconds.",
    "Your coding agent just got an upgrade.",
]


def _print_logo():
    """Print the AGENTS CLI ASCII art logo with a random motto."""
    click.secho(
        " █▀█ █▀▀ █▀▀ █▄ █ ▀█▀ █▀   █▀▀ █  █",
        fg="blue",
        bold=True,
    )
    click.secho(
        " █▀█ █▄█ ██▄ █ ▀█  █  ▄█   █▄▄ █▄ █",
        fg="cyan",
        bold=True,
    )
    click.echo()
    click.echo(f" {random.choice(_MOTTOS)}")


def _print_section(number, title):
    """Print a numbered section header."""
    click.echo()
    click.secho(f" {number}. {title}", bold=True)
    click.echo(f" {'─' * (len(title) + 3)}")


def _is_ephemeral_install() -> bool:
    """Return True when running from an ephemeral runner env (uvx / pipx run)."""
    # uvx envs live in uv's versioned cache buckets, pipx run venvs in pipx's cache:
    # https://docs.astral.sh/uv/concepts/tools/#tool-environments
    prefix = Path(sys.prefix)
    if (prefix / "uv-receipt.toml").is_file():
        return False
    parent = prefix.parent
    if parent.name.startswith(("archive-v", "environments-v", "builds-v")):
        return True
    if parent.name == "pipx" and "cache" in parent.parent.name.lower():
        return True
    return parent.name == ".cache" and parent.parent.name == "pipx"


def _running_index_version() -> str | None:
    """Return the running version when it came from a pin-able package index."""
    from packaging import version as pkg_version

    from google.agents.cli import DEV_VERSION, __version__
    from google.agents.cli.scaffold.utils.version import UNKNOWN_VERSION

    if __version__ in (DEV_VERSION, UNKNOWN_VERSION):
        return None
    try:
        parsed = pkg_version.parse(__version__)
    except pkg_version.InvalidVersion:
        return None
    if parsed.local is not None:
        return None

    try:
        dist = importlib.metadata.distribution(_PACKAGE_NAME)
    except importlib.metadata.PackageNotFoundError:
        return None
    # Direct-URL installs (local wheel, path, URL, VCS) aren't index releases.
    if dist.read_text("direct_url.json") is not None:
        return None
    return __version__


def _resolve_cli_install(*, dev: bool) -> tuple[list[str] | None, str | None, bool]:
    """Decide whether setup should run ``uv tool install`` and with what args.

    Returns ``(tool_args, skip_message, already_installed)``.
    """
    if dev:
        project_root = _get_source_root()
        if not project_root:
            raise click.ClickException(
                "--dev requires running from the root of the agents-cli repository"
            )
        return (
            ["uv", "tool", "install", "--force", "--editable", str(project_root)],
            None,
            False,
        )

    from google.agents.cli import DEV_VERSION, __version__

    if not _is_ephemeral_install():
        ver_label = f" ({__version__})" if __version__ != DEV_VERSION else ""
        return (None, f"Already installed{ver_label}; skipping CLI install.", True)

    version = _running_index_version()
    if version is None:
        label = (
            f"{_PACKAGE_NAME} {__version__}"
            if __version__ != DEV_VERSION
            else _PACKAGE_NAME
        )
        return (
            None,
            f"Skipping CLI install ({label} is not from a package index; "
            "install persistently from the same wheel or source).",
            False,
        )

    # Not ==: uv tool upgrade keeps install constraints, so a pin would block
    # every later upgrade (https://docs.astral.sh/uv/concepts/tools/#upgrading-tools).
    return (["uv", "tool", "install", f"{_PACKAGE_NAME}>={version}"], None, False)


def _get_source_root():
    """Return the cwd if it is the agents-cli repo root, else None.

    Checks that a ``pyproject.toml`` with the ``agents-cli`` package
    name exists in the current working directory.
    """
    candidate = Path.cwd() / "pyproject.toml"
    if candidate.is_file():
        try:
            text = candidate.read_text()
            if 'name = "google-agents-cli"' in text:
                return Path.cwd()
        except OSError:
            pass
    return None


def _build_skills_args(source, *, workspace, agent):
    """Build the ``npx skills add`` argument list for ``source``."""
    args = ["add", source, "-y", "--copy", "--no-lockfile"]
    if "all" in agent:
        args.append("--all")
    elif agent:
        for a in agent:
            args.extend(["--agent", a])
    args.append("-p" if workspace else "-g")
    return args


def _skills_store_dir(*, workspace):
    """Return the canonical skills store (global home or workspace-relative)."""
    base = Path.cwd() if workspace else Path.home()
    return base / ".agents" / "skills"


def _display_path(path):
    """Render ``path`` with the home directory collapsed to ``~`` for output."""
    try:
        return f"~/{path.relative_to(Path.home()).as_posix()}"
    except ValueError:
        return str(path)


def _copy_bundled_skills(bundled_dir, dest_root):
    """Atomically copy every bundled skill into ``dest_root``.

    Returns the number of skills copied. Each skill is staged in a sibling temp
    directory and swapped in via ``os.replace`` so a failed copy never leaves a
    half-written skill folder behind.
    """
    try:
        dest_root.mkdir(parents=True, exist_ok=True)
        skills = [skill for skill in sorted(bundled_dir.iterdir()) if is_skill_dir(skill)]
        for skill in skills:
            target = dest_root / skill.name
            tmp_dir = Path(
                tempfile.mkdtemp(prefix=f".{skill.name}.", suffix=".tmp", dir=dest_root)
            )
            try:
                staged = tmp_dir / skill.name
                shutil.copytree(skill, staged)
                backup = None
                if os.path.lexists(target):
                    backup = tmp_dir / ".old"
                    os.replace(target, backup)
                try:
                    os.replace(staged, target)
                except OSError:
                    if backup is not None:
                        with contextlib.suppress(OSError):
                            os.replace(backup, target)
                    raise
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)
        return len(skills)
    except OSError as exc:
        raise click.ClickException(
            f"Could not copy bundled skills into {_display_path(dest_root)}: {exc}"
        ) from exc


def _skill_lock_path():
    """Return the global ``npx skills`` lockfile path."""
    xdg_state = os.environ.get("XDG_STATE_HOME")
    if xdg_state:
        return Path(xdg_state) / "skills" / ".skill-lock.json"
    return Path.home() / ".agents" / ".skill-lock.json"


def _clear_bundled_skill_lock_entries(bundled_dir):
    """Remove bundled skill keys from ``.skill-lock.json`` after a bundled install.

    ``npx skills add <local-path> -g`` does not update ``.skill-lock.json``, so
    pre-existing GitHub entries (for example from 1.x) would otherwise cause a
    later ``npx skills update -g`` to revert bundled skills back to GitHub.
    """
    lock_path = _skill_lock_path()
    if lock_path.is_symlink():
        logging.warning("Skipping symlinked skill lockfile %s.", _display_path(lock_path))
        return
    if not lock_path.is_file():
        return
    if not os.access(lock_path, os.W_OK):
        logging.warning("Skipping read-only skill lockfile %s.", _display_path(lock_path))
        return
    try:
        orig_mode = stat.S_IMODE(lock_path.stat().st_mode)
        data = json.loads(lock_path.read_text(encoding="utf-8"))
        bundled_names = {d.name for d in bundled_dir.iterdir() if is_skill_dir(d)}
    except (OSError, ValueError) as exc:
        logging.warning("Could not read %s: %s", _display_path(lock_path), exc)
        return
    if not isinstance(data, dict) or not isinstance(data.get("skills"), dict):
        return

    skills = data["skills"]
    removed = [name for name in bundled_names if name in skills]
    if not removed:
        return
    for name in removed:
        del skills[name]

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=lock_path.parent,
            prefix=".skill-lock.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(json.dumps(data, indent=2) + "\n")
        os.chmod(tmp_path, orig_mode)
        os.replace(tmp_path, lock_path)
    except OSError as exc:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        logging.warning("Could not update %s: %s", _display_path(lock_path), exc)


def install_skills(source, *, workspace, agent=(), bundled_dir=None):
    """Install skills via ``npx skills add``, falling back to a direct copy.

    1. ``npx -y skills@1.11.0 add <source> -y --copy --no-lockfile (-g|-p)``
       when ``npx`` and Node.js 22.20+ are available (by default ``source`` is
       the package's bundled skills directory).
    2. Atomic Python copy from ``bundled_dir`` into ``.agents/skills`` when
       ``npx``/Node.js is not ready or ``npx skills`` fails.

    Callers pass ``bundled_dir=None`` for an explicit ``--skills-source`` so the
    user's chosen source is never silently swapped for the bundled copy.
    """
    ready, reason = check_npx_skills_ready()
    fallback_reason: str | None = None

    if not ready:
        if bundled_dir is None:
            raise click.ClickException(f"Cannot run npx skills: {reason}")
        fallback_reason = reason
    else:
        args = _build_skills_args(source, workspace=workspace, agent=agent)
        try:
            run_npx_skills(args)
        except click.ClickException:
            if bundled_dir is None:
                raise
            logging.warning("Could not install bundled skills via npx skills.")
            fallback_reason = "npx skills failed"
        else:
            if (
                not workspace
                and bundled_dir is not None
                and str(source) == str(bundled_dir)
            ):
                _clear_bundled_skill_lock_entries(bundled_dir)
            return

    # Fallback: copy bundled skills directly (no npx / Node / git needed).
    dest_root = _skills_store_dir(workspace=workspace)
    copied = _copy_bundled_skills(bundled_dir, dest_root)
    if not workspace:
        _clear_bundled_skill_lock_entries(bundled_dir)
    logging.warning(
        "Installed %s skills by copying them into %s (%s).",
        copied,
        _display_path(dest_root),
        fallback_reason or "npx skills failed",
    )
    click.secho(
        "     Re-run 'agents-cli setup' with Node.js 22.20+ to register "
        "copies with agent-specific directories.",
        dim=True,
    )


_LEGACY_SKILLS = frozenset(
    {
        "adk-cheatsheet",
        "adk-deploy-guide",
        "adk-dev-guide",
        "adk-eval-guide",
        "adk-observability-guide",
        "adk-scaffold",
    }
)


def _check_legacy_skills():
    """Check local `.agents/skills` stores for legacy ADK skills and warn if found."""
    found: set[str] = set()
    for skills_dir in (
        Path.home() / ".agents" / "skills",
        Path.cwd() / ".agents" / "skills",
    ):
        try:
            if not skills_dir.is_dir():
                continue
            for entry in skills_dir.iterdir():
                if entry.name in _LEGACY_SKILLS and entry.is_dir():
                    found.add(entry.name)
        except OSError as e:
            logging.warning("Could not check %s for legacy skills: %s", skills_dir, e)

    if not found:
        return

    found_legacy = sorted(found)
    logging.warning(
        "Found legacy ADK skills installed: %s. "
        "These may conflict with the new `agents-cli` skills.",
        ", ".join(found_legacy),
    )
    click.secho(
        "     We suggest you uninstall them to avoid confusion, e.g.:",
        dim=True,
    )
    for name in found_legacy:
        click.secho(f"     npx skills remove {name}", dim=True)
    click.echo()


def _reject_legacy_agent_flag(
    ctx: click.Context, _param: click.Parameter, value: tuple[str, ...]
) -> None:
    if value:
        example = " ".join(f"--coding-agent {item}" for item in value)
        raise click.UsageError(
            "`--agent` was renamed to `--coding-agent` on `setup` "
            "(`--agent` is reserved for agent names). "
            f"Use `{example}` instead.",
            ctx=ctx,
        )


@click.command("setup")
@click.option(
    "--workspace",
    is_flag=True,
    default=False,
    help=(
        "Install to project/workspace scope instead of global. "
        "Skills are installed relative to the current directory."
    ),
)
@click.option(
    "--skip-auth",
    is_flag=True,
    default=False,
    help="Skip the authentication step.",
)
@click.option(
    "--dry-run",
    "--dryrun",
    is_flag=True,
    default=False,
    help="Show what would be done without making changes.",
)
@click.option(
    "--dev",
    is_flag=True,
    default=False,
    help="Install as editable from the local repo (for contributors).",
)
@click.option(
    "--interactive",
    "-i",
    is_flag=True,
    default=False,
    help="Enable interactive authentication prompt if not already authenticated.",
)
@click.option(
    "--skills-source",
    default=None,
    help="Skills source: local path, GitHub owner/repo, or URL. Overrides the bundled skills.",
)
@click.option(
    "--coding-agent",
    "coding_agents",
    multiple=True,
    help=(
        "Specify the coding agent to install skills to "
        "(e.g. --coding-agent claude-code --coding-agent cursor). "
        "Use 'all' to install for all supported coding agents."
    ),
)
@click.option(
    "--agent",
    "legacy_agent",
    cls=RemovedOption,
    multiple=True,
    hidden=True,
    expose_value=False,
    callback=_reject_legacy_agent_flag,
    help="Removed: use --coding-agent instead.",
)
def cmd_setup(
    *, workspace, skip_auth, dry_run, dev, interactive, skills_source, coding_agents
):
    """Install agents-cli and skills to detected coding agents.

    Installs the agents-cli tool (via uv tool install) when run through
    uvx or pipx run, and detects installed coding agents (Claude Code,
    Antigravity CLI, Cursor, Windsurf, etc.) to install ADK development
    skills via npx skills.

    By default, skills are installed globally for all detected agents.
    Use --workspace to install at the project level instead.
    Use --coding-agent to specify specific coding agents (e.g. --coding-agent claude-code --coding-agent cursor) or 'all'.
    Use --dry-run to preview what would happen without executing.
    Use --dev to install agents-cli as editable from the local repo (for contributors).
    Use --interactive / -i to enable interactive authentication if not already logged in.
    """
    click.echo("Setting up...")
    click.echo()
    _print_logo()

    scope = "workspace" if workspace else "global"

    bundled_dir = None
    if skills_source:
        source_path = Path(skills_source)
        # Only resolve to an absolute path if the source is a local file/directory
        # to prevent resolving remote URIs (e.g., GitHub URLs or package identifiers).
        if skills_source.startswith((".", "/")) or source_path.exists():
            source = str(source_path.resolve())
        else:
            source = skills_source
    else:
        bundled_dir = get_bundled_skills_dir()
        # Install from the wheel's bundled skills so versions stay in sync with the CLI.
        source = str(bundled_dir) if bundled_dir is not None else DEFAULT_SKILLS_SOURCE
    args = _build_skills_args(source, workspace=workspace, agent=coding_agents)

    # ── Dry Run ──
    if dry_run:
        _print_section(1, "Dry Run")
        click.echo()
        tool_args, skip_message, _ = _resolve_cli_install(dev=dev)
        if tool_args is not None:
            label = " (editable)" if dev else ""
            click.echo(f"  Would install agents-cli{label}:")
            click.secho(f"  ▸ {shlex.join(tool_args)}", fg="cyan", dim=True)
        else:
            click.echo(f"  CLI:   {skip_message}")
        click.echo()
        npx_ready, npx_reason = check_npx_skills_ready()
        if npx_ready or bundled_dir is None:
            click.echo("  Would install skills:")
            full_args = ["npx", "-y", SKILLS_NPX_PACKAGE, *args]
            click.secho(f"  ▸ {shlex.join(full_args)}", fg="cyan", dim=True)
            if not npx_ready and npx_reason:
                click.secho(f"  Note:  {npx_reason}", fg="yellow")
        else:
            dest_root = _skills_store_dir(workspace=workspace)
            click.echo(
                f"  Would copy bundled skills into {_display_path(dest_root)} "
                f"({npx_reason})."
            )
        click.echo(f"  Scope: {scope}")
        click.echo()

        if not skip_auth:
            from google.agents.cli.auth import is_authenticated

            authed, display = is_authenticated()
            if authed:
                click.echo(f"  Auth:  {display}")
            else:
                click.echo("  Auth:  Not authenticated")
        else:
            click.echo("  Auth:  Skipped")

        click.echo()
        click.secho("  No changes made (dry run).", fg="yellow")
        click.echo()
        return

    step = 1

    # ── Authentication ──
    _print_section(step, "Authentication")
    step += 1
    if not skip_auth:
        from google.agents.cli.auth import is_authenticated, run_auth_step

        click.echo()
        if interactive:
            # run_auth_step checks the current credentials itself.
            run_auth_step(show_header=False)
        else:
            authed, display = is_authenticated()
            if authed:
                click.secho(f"  Authenticated as {display}", fg="green")
            else:
                click.secho(
                    "  Not authenticated. Run 'agents-cli login -i' to sign in with"
                    " Google Cloud or a Gemini API key.",
                    fg="yellow",
                )
    else:
        click.echo()
        click.secho("  Skipped (--skip-auth)", dim=True)

    # ── CLI Installation ──
    _print_section(step, "CLI Installation")
    step += 1
    click.echo()
    tool_args, skip_message, cli_installed = _resolve_cli_install(dev=dev)
    cli_summary_note: str | None = None
    if tool_args is None:
        click.secho(f"  {skip_message}", dim=True)
        if not cli_installed:
            cli_summary_note = "Skipped (install from your wheel or source)"
    else:
        try:
            result = run(tool_args, capture=True, check=False)
        except ToolNotFoundError:
            click.secho("  Skipped CLI install ('uv' is not on PATH).", dim=True)
            cli_summary_note = "Skipped ('uv' not on PATH)"
        else:
            stdout = result.stdout or ""
            stderr = result.stderr or ""
            combined_lower = f"{stdout}\n{stderr}".lower()
            if "already installed" in combined_lower:
                from google.agents.cli.scaffold.utils.version import (
                    check_for_updates,
                )

                needs_update, current, latest = check_for_updates()
                if needs_update:
                    click.secho(
                        f"  Installed ({current}), but {latest} is available.",
                        fg="yellow",
                    )
                    click.secho(
                        "  Run 'uv tool upgrade google-agents-cli' to update.",
                        dim=True,
                    )
                else:
                    click.secho("  Already installed and up to date.", dim=True)
                cli_installed = True
            elif result.returncode != 0:
                spec = tool_args[-1]
                if not dev and (
                    "no solution found" in combined_lower
                    or "no version of" in combined_lower
                ):
                    click.secho(
                        f"  Skipped CLI install ({spec} is not available from "
                        "your configured package index).",
                        dim=True,
                    )
                    click.secho(
                        "  Install persistently from the same wheel or index "
                        "you used to run setup.",
                        dim=True,
                    )
                    cli_summary_note = f"Skipped ({spec} not on package index)"
                else:
                    logging.warning("Could not install agents-cli automatically.")
                    if stderr.strip():
                        for line in stderr.strip().splitlines():
                            click.echo(f"  {line}")
                    manual_cmd = shlex.join(tool_args)
                    click.secho(f"  Install manually: {manual_cmd}", dim=True)
                    cli_summary_note = f"Not installed (run: {manual_cmd})"
            else:
                for line in stdout.strip().splitlines():
                    click.echo(f"  {line}")
                cli_installed = True

    # ── Skills Installation ──
    _print_section(step, "Skills Installation")
    step += 1
    click.echo()

    # ── Legacy Skills Detection ──
    _check_legacy_skills()

    if not workspace:
        from google.agents.cli.setup._antigravity import (
            remove_legacy_antigravity_links,
        )

        for line in remove_legacy_antigravity_links():
            click.echo(f"  {line}")

    install_skills(
        source, workspace=workspace, agent=coding_agents, bundled_dir=bundled_dir
    )

    # ── Summary ──
    _print_section(step, "Summary")
    click.echo()

    # Auth status
    if skip_auth:
        click.echo("  Auth:   Skipped")
    else:
        from google.agents.cli.auth import is_authenticated

        # Step 1 already reported any problems; only show the final status here.
        authed, display = is_authenticated(report_problems=False)
        if authed:
            click.echo(f"  Auth:   {display}")
        else:
            click.echo("  Auth:   Not authenticated")

    # CLI tool status
    if cli_installed:
        if dev:
            click.echo("  CLI:    agents-cli installed (editable)")
        else:
            click.echo("  CLI:    agents-cli installed")
    else:
        click.echo(f"  CLI:    {cli_summary_note or 'Not installed'}")

    # Skills status
    click.echo("  Skills: Installed")
    click.echo(f"  Scope:  {scope}")

    click.echo()
    click.secho("  Done.", fg="green", bold=True)
    click.echo()
    # Coding agents load skills at session start, so one running setup won't see them yet.
    workflow_skill = (
        _skills_store_dir(workspace=workspace) / "google-agents-cli-workflow" / "SKILL.md"
    )
    if workflow_skill.is_file():
        click.echo(f"  Coding agent? Read {workflow_skill} now.")
        click.echo()
