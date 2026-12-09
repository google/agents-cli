#!/usr/bin/env python3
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

"""Utility script to generate lock files for all agent and deployment target combinations."""

import json
import logging
import os
import pathlib
import shutil
import tempfile

import click
from jinja2 import StrictUndefined, Template

from google.agents.cli._project import agent_package_name
from google.agents.cli._runner import run_resolved

from .language import LANGUAGE_CONFIGS
from .lock_utils import _scaffold_root, get_agent_configs, get_lock_filename

# go.mod/go.sum and package.json/package-lock.json live in the agent layer: the
# go and typescript base templates are framework-neutral and declare no deps.
GO_AGENT_TEMPLATE = _scaffold_root() / "agents" / "adk_go"
TS_AGENT_TEMPLATE = _scaffold_root() / "agents" / "adk_ts"


def ensure_lock_dir() -> pathlib.Path:
    """Ensure the locks directory exists and is empty.

    Returns:
        Path to the locks directory
    """
    lock_dir = _scaffold_root() / "resources" / "locks"

    # Remove if exists
    if lock_dir.exists():
        shutil.rmtree(lock_dir)

    # Create fresh directory
    lock_dir.mkdir(parents=True)

    return lock_dir


def generate_pyproject(
    template_path: pathlib.Path, deployment_target: str, config: dict
) -> str:
    """Generate pyproject.toml content from template.

    Args:
        template_path: Path to the pyproject.toml template
        deployment_target: Target deployment platform
        config: Agent configuration dictionary
    """
    with open(template_path, encoding="utf-8") as f:
        template = Template(
            f.read(), trim_blocks=True, lstrip_blocks=True, undefined=StrictUndefined
        )

    # Convert list to proper format for template
    tags = list(config.get("tags", []))
    context = {
        "cookiecutter": {
            "project_name": "locked-template",
            "deployment_target": deployment_target,
            "extra_dependencies": list(config.get("extra_dependencies", [])),
            "extra_optional_dependencies": dict(
                config.get("extra_optional_dependencies", {})
            ),
            "tags": tags,
            "is_a2a": "a2a" in tags,
            "agent_directory": config.get("agent_directory", "app"),
            "agent_package": agent_package_name(config.get("agent_directory", "app")),
            "agent_name": config.get("agent_name", ""),
            "agent_description": config.get("description", ""),
            "generated_at": "",
            "package_version": "",
            "session_type": "",
            "cicd_runner": "skip",
            "frontend_type": "",
            "agent_guidance_filename": "GEMINI.md",
        }
    }

    # Add debug logging
    logging.debug("Template context: %s", context)
    result = template.render(context)
    logging.debug("Generated pyproject.toml:\n%s", result)

    return result


def generate_lock_file(pyproject_content: str, output_path: pathlib.Path) -> None:
    """Generate uv.lock file from pyproject content."""
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_dir = pathlib.Path(tmpdir)

        # Write temporary pyproject.toml
        with open(tmp_dir / "pyproject.toml", "w", encoding="utf-8") as f:
            f.write(pyproject_content)

        # Run uv pip compile to generate lock file
        # Explicitly use PyPI to ensure consistent lock files
        run_resolved(
            ["uv", "lock", "--no-config", "--default-index", "https://pypi.org/simple"],
            cwd=tmp_dir,
            check=True,
        )

        # Best-effort audit: warn on unresolved advisories instead of aborting,
        # since some fixes are unreachable within our version constraints.
        audit = run_resolved(
            ["uv", "audit", "-U"],
            cwd=tmp_dir,
            check=False,
        )
        if audit.returncode != 0:
            logging.warning(
                "uv audit reported unresolved vulnerabilities for %s "
                "(exit %d); review the advisories above.",
                output_path.name,
                audit.returncode,
            )

        # Replace locked-template with {{cookiecutter.project_name}} in generated lock file
        lock_file_path = tmp_dir / "uv.lock"
        with open(lock_file_path, "r+", encoding="utf-8") as f:
            lock_content = f.read()
            f.seek(0)
            f.write(
                lock_content.replace("locked-template", "{{cookiecutter.project_name}}")
            )
            f.truncate()

        # Copy the generated lock file to output location
        shutil.copy2(lock_file_path, output_path)


def generate_go_lock_file() -> None:
    """Generate go.sum and go.mod for the adk_go template.

    Creates a temporary Go project using the CLI, upgrades its dependencies
    with go get -u and go mod tidy, then copies go.sum and go.mod back to the
    template (with project name replaced by the Jinja variable).
    """
    go_mod_path = GO_AGENT_TEMPLATE / "go.mod"
    go_sum_path = GO_AGENT_TEMPLATE / "go.sum"

    if not go_mod_path.exists():
        print("Skipping Go lock generation: go.mod template not found")
        return

    print("Generating go.sum for the adk_go template...")

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_dir = pathlib.Path(tmpdir)
        project_name = "go-lock-gen"

        # Generate a Go project using the CLI
        run_resolved(
            [
                "uv",
                "run",
                "--no-config",
                "agents-cli",
                "create",
                project_name,
                "-p",
                "-s",
                "-y",
                "-a",
                "adk_go",
                "-d",
                "cloud_run",
                "--output-dir",
                str(tmp_dir),
            ],
            check=True,
            capture_output=True,
        )

        project_dir = tmp_dir / project_name

        # go mod tidy never raises a version, so upgrade first to match what
        # uv lock does for the Python templates.
        run_resolved(
            ["go", "get", "-u", "./..."],
            cwd=project_dir,
            check=True,
        )
        run_resolved(
            ["go", "mod", "tidy"],
            cwd=project_dir,
            check=True,
        )

        # Copy go.sum back to template
        generated_sum = project_dir / "go.sum"
        if generated_sum.exists():
            shutil.copy2(generated_sum, go_sum_path)
            print(f"Generated {go_sum_path}")

        # Copy go.mod back to template (replace project name with Jinja var)
        generated_mod = project_dir / "go.mod"
        if generated_mod.exists():
            with open(generated_mod, encoding="utf-8") as f:
                go_mod_content = f.read()
            go_mod_content = go_mod_content.replace(
                project_name, "{{cookiecutter.project_name}}"
            )
            with open(go_mod_path, "w", encoding="utf-8") as f:
                f.write(go_mod_content)
            print(f"Updated {go_mod_path} with indirect dependencies")


def generate_typescript_lock_file() -> None:
    """Generate package-lock.json for the adk_ts template.

    Creates a temporary TypeScript project using the CLI, runs npm install,
    then copies package-lock.json back to the template (with project name
    replaced by the Jinja variable).
    """
    package_json_path = TS_AGENT_TEMPLATE / "package.json"
    lock_path = TS_AGENT_TEMPLATE / "package-lock.json"

    if not package_json_path.exists():
        print("Skipping TypeScript lock generation: package.json template not found")
        return

    print("Generating package-lock.json for the adk_ts template...")

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_dir = pathlib.Path(tmpdir)
        project_name = "ts-lock-gen"

        # Generate a TypeScript project using the CLI
        run_resolved(
            [
                "uv",
                "run",
                "--no-config",
                "agents-cli",
                "create",
                project_name,
                "-p",
                "-s",
                "-y",
                "-a",
                "adk_ts",
                "-d",
                "cloud_run",
                "--output-dir",
                str(tmp_dir),
            ],
            check=True,
            capture_output=True,
            # The template is hidden from create while its experiment is off.
            env={
                **os.environ,
                "AGENTS_CLI_EXPERIMENTS": json.dumps(
                    {LANGUAGE_CONFIGS["typescript"]["experiment"]: True}
                ),
            },
        )

        project_dir = tmp_dir / project_name

        # Drop the stale lockfile so peer dependency bumps resolve cleanly.
        (project_dir / "package-lock.json").unlink(missing_ok=True)

        # Run npm install to generate lock file
        run_resolved(
            ["npm", "install", "--package-lock-only"],
            cwd=project_dir,
            check=True,
        )

        # Copy package-lock.json back to template (replace project name with Jinja var)
        generated_lock = project_dir / "package-lock.json"
        if generated_lock.exists():
            with open(generated_lock, encoding="utf-8") as f:
                lock_content = f.read()
            lock_content = lock_content.replace(
                project_name, "{{cookiecutter.project_name}}"
            )
            with open(lock_path, "w", encoding="utf-8") as f:
                f.write(lock_content)
            print(f"Generated {lock_path}")


@click.command()
@click.option(
    "--template",
    type=click.Path(exists=True, path_type=pathlib.Path),
    default=None,
    help="Path to template pyproject.toml",
)
def main(template: pathlib.Path | None) -> None:
    """Generate lock files for all agent and deployment target combinations."""
    if template is None:
        template = _scaffold_root() / "base_templates" / "python" / "pyproject.toml"

    lock_dir = ensure_lock_dir()
    agent_configs = get_agent_configs()

    # Generate Python lock files
    for agent_name, config in agent_configs.items():
        # Only Python agents use uv lock files; other languages manage their own
        if config.get("language", "python") != "python":
            continue

        for target in config["deployment_targets"]:
            if target == "none":
                continue
            print(f"Generating lock file for {agent_name} with {target}...")

            # Generate pyproject content
            content = generate_pyproject(
                template,
                deployment_target=target,
                config=config,
            )

            # Generate lock file
            output_path = lock_dir / get_lock_filename(agent_name, target)
            generate_lock_file(content, output_path)
            print(f"Generated {output_path}")

    # Generate Go lock file (go.sum)
    generate_go_lock_file()

    # Generate TypeScript lock file (package-lock.json)
    generate_typescript_lock_file()


if __name__ == "__main__":
    main()
