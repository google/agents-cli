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

"""agents-cli extension list command."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import click

from google.agents.cli._click import directory_option
from google.agents.cli._output import emit
from google.agents.cli._project import find_project_root
from google.agents.cli.extension._loader import (
    ExtensionSet,
    current_extension_set,
    load_extension_set,
)
from google.agents.cli.extension._manifest import (
    EXTENSIONS_FILE,
    ExtensionEntry,
    read_extension_list,
)
from google.agents.cli.extension._paths import user_config_root
from google.agents.cli.extension._spec import ExtensionSpec
from google.agents.cli.extension._trust import (
    load_trust_policy,
    tier_for_installed_source,
)

EXTENSION_LIST_SCHEMA = "extension-list/v1"
_VERSION_TAG_RE = re.compile(r"^v?(\d+\.\d+(?:\.\d+)?(?:[-+][A-Za-z0-9._-]+)?)$")


@click.command("list")
@directory_option(help="Project directory (defaults to the current directory).")
@click.option("--json", "as_json", is_flag=True, default=False, help="Output as JSON.")
def cmd_list(as_json: bool, directory: Path | None = None) -> None:
    """List active extensions and the commands they contribute."""
    user_root = user_config_root()
    target_cwd = directory if directory is not None else Path.cwd()
    ps = (
        load_extension_set(find_project_root(target_cwd), user_root)
        if as_json
        else current_extension_set(cwd=target_cwd)
    )
    if as_json:
        emit(_list_document(ps, user_root=user_root))
        return
    if not ps.extensions:
        click.echo("No extensions installed.")
        return
    click.echo("Extensions:")
    # A spec can appear more than once in ps.extensions (e.g. inline manifest plus a
    # vendored copy from the same root); deduplicate for display.
    seen: set[tuple[str, str]] = set()
    for spec in ps.extensions:
        if (spec.name, spec.scope) in seen:
            continue
        seen.add((spec.name, spec.scope))
        cmds = ", ".join(sorted(c.name for c in spec.commands)) or "(none)"
        line = f"  {spec.name}  {spec.scope}  (commands: {cmds})"
        if spec.requires_agents_cli:
            line += f"  requires: {spec.requires_agents_cli}"
        click.echo(line)
    for c in ps.conflict_rows():
        click.echo(f"  ! conflict: {c}")
    for inc in ps.incompatible_rows():
        effect = (
            "its commands will not run" if inc["mode"] == "error" else "applied anyway"
        )
        click.echo(
            f"  ! incompatible: {inc['extension']} requires agents-cli "
            f"{inc['requires']} (running {inc['running']}) — {effect}"
        )


def _user_installed_entries(user_root: Path | None) -> dict[str, ExtensionEntry]:
    """Map user-scope extension name to its recorded install entry.

    Project-scope manifests are repository-controlled and never used to derive
    trust tiers.
    """
    if user_root is None:
        return {}
    manifest = user_root / EXTENSIONS_FILE
    if not manifest.exists():
        return {}
    return {
        entry.name: entry
        for entry in read_extension_list(manifest, warn=False).entries
        if entry.name
    }


def _resolved_version(
    spec: ExtensionSpec, installed: ExtensionEntry | None
) -> str | None:
    """Return a clean version string from the manifest or a semver-like install ref."""
    if spec.version:
        return re.sub(r"^v(?=\d)", "", spec.version.strip())
    if installed is not None and installed.ref:
        match = _VERSION_TAG_RE.match(installed.ref.strip())
        if match:
            return match.group(1)
    return None


def _list_document(
    ps: ExtensionSet,
    *,
    user_root: Path | None = None,
) -> dict[str, Any]:
    """`extension-list/v1`: each active extension once, its commands, and problems."""
    user_entries = _user_installed_entries(user_root)
    rules = load_trust_policy(user_root)
    extensions: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for spec in ps.extensions:
        if (spec.name, spec.scope) in seen:
            continue
        seen.add((spec.name, spec.scope))
        installed = user_entries.get(spec.name) if spec.scope == "user" else None
        tier = (
            tier_for_installed_source(installed.source if installed else "", rules)
            if spec.scope == "user"
            else "unverified"
        )
        row: dict[str, Any] = {
            "name": spec.name,
            "description": spec.description,
            "scope": spec.scope,
            "requires": spec.requires_agents_cli,
            "tier": tier,
            "commands": [
                {"name": c.name, "kind": c.kind, "description": c.description}
                for c in sorted(spec.commands, key=lambda c: c.name)
            ],
        }
        version = _resolved_version(spec, installed)
        if version:
            row["version"] = version
        if spec.skills:
            row["skills"] = sorted(s.name for s in spec.skills)
        extensions.append(row)
    return {
        "schema": EXTENSION_LIST_SCHEMA,
        "extensions": extensions,
        "conflicts": ps.conflict_rows(),
        "incompatible": ps.incompatible_rows(),
    }
