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

"""Helpers that keep unmigrated 1.x repos on root config during scaffold ops."""

from __future__ import annotations

import pathlib
import shutil
from typing import Literal

from google.agents.cli._project import (
    DEPLOYMENT_METADATA_RELPATH,
    EXTENSIONS_RELPATH,
    LEGACY_DEPLOYMENT_METADATA_FILENAME,
    LEGACY_EXTENSIONS_FILENAME,
    LEGACY_MANIFEST_FILENAME,
    MANIFEST_RELPATH,
    PROJECT_CONFIG_DIR,
    resolve_manifest_path,
    uses_legacy_config_layout,
)

_PRESERVED_CONFIG_NAMES = frozenset(
    {
        pathlib.PurePosixPath(DEPLOYMENT_METADATA_RELPATH).name,
        pathlib.PurePosixPath(EXTENSIONS_RELPATH).name,
    }
)


def relocate_generated_config_for_legacy_layout(
    generated_project_dir: pathlib.Path,
    final_destination: pathlib.Path,
) -> None:
    """Move generated `.agents-cli/` files to root when enhancing an unmigrated 1.x repo."""
    if not uses_legacy_config_layout(final_destination):
        return

    gen_manifest = generated_project_dir / MANIFEST_RELPATH
    gen_legacy_manifest = generated_project_dir / LEGACY_MANIFEST_FILENAME
    if gen_manifest.exists():
        if gen_legacy_manifest.exists():
            gen_manifest.unlink()
        else:
            shutil.move(str(gen_manifest), str(gen_legacy_manifest))

    for relpath, legacy_name in (
        (DEPLOYMENT_METADATA_RELPATH, LEGACY_DEPLOYMENT_METADATA_FILENAME),
        (EXTENSIONS_RELPATH, LEGACY_EXTENSIONS_FILENAME),
    ):
        gen_file = generated_project_dir / relpath
        gen_legacy = generated_project_dir / legacy_name
        dest_legacy = final_destination / legacy_name
        if gen_file.exists():
            if gen_legacy.exists() or dest_legacy.exists() or dest_legacy.is_symlink():
                gen_file.unlink()
            else:
                shutil.move(str(gen_file), str(gen_legacy))

    gen_dotdir = generated_project_dir / PROJECT_CONFIG_DIR
    if gen_dotdir.is_dir() and not any(gen_dotdir.iterdir()):
        gen_dotdir.rmdir()


def prune_preserved_config_in_staged(
    generated_project_dir: pathlib.Path,
    final_destination: pathlib.Path,
) -> None:
    """Drop staged `.agents-cli/` metadata/extensions when the destination already has them."""
    staged_dotdir = generated_project_dir / PROJECT_CONFIG_DIR
    dest_dotdir = final_destination / PROJECT_CONFIG_DIR
    if not staged_dotdir.is_dir() or not dest_dotdir.is_dir():
        return
    for name in _PRESERVED_CONFIG_NAMES:
        staged_file = staged_dotdir / name
        dest_file = dest_dotdir / name
        if staged_file.exists() and (dest_file.exists() or dest_file.is_symlink()):
            staged_file.unlink()
    if not any(staged_dotdir.iterdir()):
        staged_dotdir.rmdir()


def merge_project_config_dir(
    src_dir: pathlib.Path,
    dest_dir: pathlib.Path,
    *,
    overlay_is_project: bool,
) -> None:
    """Merge `.agents-cli/` in place so existing extensions/metadata survive enhance."""
    for child in src_dir.iterdir():
        dest_child = dest_dir / child.name
        if (
            child.name in _PRESERVED_CONFIG_NAMES
            and (dest_child.exists() or dest_child.is_symlink())
            and not overlay_is_project
        ):
            continue
        if child.is_dir():
            shutil.copytree(child, dest_child, dirs_exist_ok=True)
        else:
            shutil.copy2(child, dest_child)


def legacy_upgrade_override(
    relative_path: str,
    project_dir: pathlib.Path,
    new_template_dir: pathlib.Path,
) -> tuple[Literal["skip", "preserve"], str, Literal["acli_unchanged"] | None] | None:
    """Prevent 3-way merge from splitting legacy 1.x root config across `.agents-cli/`."""
    normalized = relative_path.replace("\\", "/")
    current_file = project_dir / relative_path
    if (
        normalized in (MANIFEST_RELPATH, EXTENSIONS_RELPATH, DEPLOYMENT_METADATA_RELPATH)
        and not current_file.exists()
        and uses_legacy_config_layout(project_dir)
    ):
        return ("skip", "Project uses legacy root config layout", None)
    if (
        normalized == LEGACY_DEPLOYMENT_METADATA_FILENAME
        and current_file.exists()
        and not (new_template_dir / LEGACY_DEPLOYMENT_METADATA_FILENAME).exists()
        and (new_template_dir / DEPLOYMENT_METADATA_RELPATH).exists()
    ):
        return ("preserve", "Legacy deployment metadata preserved", "acli_unchanged")
    return None


def migrate_legacy_python_config(
    project_dir: pathlib.Path, dry_run: bool = False
) -> None:
    """Extract legacy [tool.agents-cli] config from pyproject.toml to manifest."""
    pyproject_path = project_dir / "pyproject.toml"
    manifest_path = project_dir / LEGACY_MANIFEST_FILENAME

    if not pyproject_path.exists():
        return

    # Lazy: tomlkit/yaml/click are only needed when migrating legacy pyproject.toml.
    import tomlkit

    content = pyproject_path.read_text(encoding="utf-8")
    doc = tomlkit.parse(content)

    tool_section = doc.get("tool", {})
    acli = tool_section.get("agents-cli")
    if acli is None:
        return

    existing_manifest = resolve_manifest_path(project_dir)
    if existing_manifest is not None:
        import click

        manifest_label = existing_manifest.relative_to(project_dir).as_posix()
        click.secho(
            f"  ▸ Legacy [tool.agents-cli] section found in pyproject.toml but {manifest_label} already exists. The legacy config will be ignored and that section can be safely deleted.",
            fg="yellow",
            dim=True,
        )
        return

    if dry_run:
        import click

        click.secho(
            "  ▸ [Dry run] Legacy pyproject.toml configuration would be migrated to agents-cli-manifest.yaml",
            fg="yellow",
            dim=True,
        )
        return

    manifest_data = {}
    project_section = doc.get("project", {})
    name = project_section.get("name") or acli.get("name")
    if name:
        manifest_data["name"] = str(name)

    acli_unwrapped = acli.unwrap()
    for k, v in acli_unwrapped.items():
        if k != "name" and v is not None:
            manifest_data[k] = v

    import yaml

    with open(manifest_path, "w", encoding="utf-8") as f:
        yaml.safe_dump(manifest_data, f, default_flow_style=False, sort_keys=False)

    # Remove legacy tool config lines from pyproject.toml last, after manifest write succeeds
    del tool_section["agents-cli"]
    if not tool_section:
        del doc["tool"]
    pyproject_path.write_text(tomlkit.dumps(doc), encoding="utf-8")

    import click

    click.secho(
        "  ▸ Legacy pyproject.toml configuration successfully migrated to agents-cli-manifest.yaml",
        fg="cyan",
        dim=True,
    )
