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

"""Copy agents-cli skills into a new project when a coding agent runs ``create``."""

import logging
import shutil
from itertools import takewhile
from pathlib import Path

import click

from google.agents.cli._coding_agent import is_coding_agent
from google.agents.cli.skills._bundle import (
    SKILL_BUNDLE_DIR,
    is_skill_dir,
)

_SKILLS = Path(".agents", "skills")
_WORKFLOW_SKILL = "google-agents-cli-workflow/SKILL.md"


def install_skills_for_agent(project: Path, guidance_filename: str) -> None:
    """Copy the agents-cli skills into ``project`` if a coding agent has none.

    Then print which skill to read, since agents load skills only at session start.
    """
    if not is_coding_agent():
        return
    try:
        found = _find_skills(project)
        if found is None:
            _copy_into(project, guidance_filename)
            found = project / _SKILLS
    except Exception as e:  # Optional step: never fail create.
        logging.warning(
            "Could not install agents-cli skills: %s\n"
            'Install them manually: cd "%s" && agents-cli setup --workspace',
            e,
            project,
        )
        return
    click.echo(f"\nCoding agent? Read {found / _WORKFLOW_SKILL} now.")


def _find_skills(project: Path) -> Path | None:
    """Return the skills folder that holds the workflow skill, or ``None``.

    Searches the project, its parents up to home when the project is under home,
    and home.
    """
    home = Path.home().resolve()
    parents = (
        takewhile(home.__ne__, project.parents) if project.is_relative_to(home) else ()
    )
    return next(
        (
            base / _SKILLS
            for base in (project, *parents, home)
            if _has_workflow_skill(base)
        ),
        None,
    )


def _has_workflow_skill(base: Path) -> bool:
    try:
        return (base / _SKILLS / _WORKFLOW_SKILL).is_file()
    except OSError:  # An unreadable folder must not stop the search.
        return False


def _copy_into(project: Path, guidance_filename: str) -> None:
    for skill in _skills_to_copy():
        target = project / _SKILLS / skill.name
        # A skill the template wrote wins over the copy.
        if not target.exists():
            shutil.copytree(skill, target)
    pointer = f"\nBefore working on this project, read `{(_SKILLS / _WORKFLOW_SKILL).as_posix()}`.\n"
    guidance = project / guidance_filename
    if guidance.is_file():
        with guidance.open("a", encoding="utf-8") as f:
            f.write(pointer)
    claude_md = project / "CLAUDE.md"
    if not claude_md.exists():
        claude_md.write_text(f"@{guidance_filename}\n{pointer}", encoding="utf-8")


def _skills_to_copy() -> list[Path]:
    """The skill folders ``create`` copies into the project: the bundled ones.

    A template's own skills arrive with its files under ``.agents/skills/``, and
    ``extension add`` installs the skills an extension's manifest declares. To
    have ``create`` copy more skills (for example a template manifest's
    ``skills:`` map, which nothing installs today), add their folders here.
    """
    return sorted(d for d in SKILL_BUNDLE_DIR.iterdir() if is_skill_dir(d))
