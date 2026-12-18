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

"""agents-cli update command — update skills from the bundled package."""

import logging
import sys
from pathlib import Path

import click

from google.agents.cli._runner import run
from google.agents.cli._tools import ToolNotFoundError
from google.agents.cli._trust import require_confirmation
from google.agents.cli.setup._antigravity import remove_legacy_antigravity_links
from google.agents.cli.setup.cmd_setup import install_skills
from google.agents.cli.skills._bundle import get_bundled_skills_dir


def _is_running_uv_tool() -> bool | None:
    """Return True if this process runs from uv's ``google-agents-cli`` tool env.

    Returns False for pip/pipx/venv/uvx installs or a different uv tool dir
    than ``uv tool dir``; returns None if ``uv`` is not on PATH.
    """
    prefix = Path(sys.prefix)
    if not (prefix / "uv-receipt.toml").is_file():
        return False

    # `uv tool dir` honors UV_TOOL_DIR: https://docs.astral.sh/uv/reference/storage/#tools
    try:
        result = run(["uv", "tool", "dir"], capture=True, check=False)
    except ToolNotFoundError:
        return None
    if result.returncode != 0 or not (result.stdout or "").strip():
        return False

    tool_dir = Path(result.stdout.strip())
    return prefix.resolve() == (tool_dir / "google-agents-cli").resolve()


def _upgrade_cli() -> None:
    """Best-effort CLI upgrade via ``uv tool upgrade``."""
    is_uv_tool = _is_running_uv_tool()
    if is_uv_tool is None:
        click.secho(
            "Skipped CLI upgrade ('uv' is not on PATH). "
            "Upgrade google-agents-cli with your package manager (e.g. pip, pipx, or uv).",
            dim=True,
        )
        return
    if not is_uv_tool:
        click.secho(
            "Skipped CLI upgrade (google-agents-cli is not installed via 'uv tool'). "
            "Upgrade it with the package manager you used to install it (e.g. pip or pipx).",
            dim=True,
        )
        return

    try:
        result = run(
            ["uv", "tool", "upgrade", "google-agents-cli"],
            capture=True,
            check=False,
        )
    except ToolNotFoundError:
        click.secho(
            "Skipped CLI upgrade ('uv' is not on PATH). "
            "Upgrade google-agents-cli with your package manager (e.g. pip, pipx, or uv).",
            dim=True,
        )
        return

    stdout = (result.stdout or "").strip()
    stderr = (result.stderr or "").strip()
    combined = f"{stdout}\n{stderr}".lower()

    if result.returncode == 0:
        output = stdout or stderr
        if output:
            click.echo(output)
        return

    if "is not installed" in combined:
        click.secho(
            "Skipped CLI upgrade (google-agents-cli is not installed via 'uv tool'). "
            "Upgrade it with the package manager you used to install it (e.g. pip or pipx).",
            dim=True,
        )
        return

    logging.warning("Could not upgrade google-agents-cli via uv tool.")
    if stderr:
        for line in stderr.splitlines():
            click.echo(f"  {line}")
    click.secho(
        "  Upgrade manually with 'uv tool upgrade google-agents-cli' or your package manager.",
        dim=True,
    )


@click.command("update")
@click.option(
    "--workspace",
    is_flag=True,
    default=False,
    help="Update workspace-level skills instead of global.",
)
@require_confirmation("This will force-reinstall agents-cli skills to all detected IDEs.")
def cmd_update(workspace, auto_approve):
    """Force reinstall agents skills to all detected coding agents.

    Runs a best-effort CLI upgrade when installed as a uv tool, then
    reinstalls the skills bundled with the installed CLI via npx skills
    (falling back to an atomic copy into .agents/skills if npx or
    Node.js 22.20+ is unavailable).
    """
    bundled_dir = get_bundled_skills_dir()
    if bundled_dir is None:
        raise click.ClickException(
            "Bundled skills not found in this agents-cli installation."
        )

    # Upgrade first: uv upgrades the tool environment in place, so bundled_dir then
    # holds the new skills (https://docs.astral.sh/uv/concepts/tools/#upgrading-tools).
    click.echo()
    _upgrade_cli()

    click.echo()
    if not workspace:
        for line in remove_legacy_antigravity_links():
            click.echo(f"  {line}")
    install_skills(str(bundled_dir), workspace=workspace, bundled_dir=bundled_dir)

    # Avoid bold colors here: bold-bright-green renders as hard-to-read
    # white-on-green in some Windows terminals (see b/525049570).
    click.echo()
    click.secho("✓ Skills updated.", fg="green")
