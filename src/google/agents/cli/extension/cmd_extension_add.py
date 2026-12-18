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

"""agents-cli extension add command."""

from __future__ import annotations

import logging
import os
import shutil
from dataclasses import replace
from pathlib import Path

import click

from google.agents.cli.__init__ import __version__
from google.agents.cli._click import directory_option
from google.agents.cli._fs import delete_folder, make_folders_writable
from google.agents.cli._git import is_release_tag
from google.agents.cli._project import MANIFEST_RELPATH
from google.agents.cli._releases import LATEST
from google.agents.cli._trust import require_confirmation
from google.agents.cli.extension._deprecation import move_if_deprecated
from google.agents.cli.extension._hub_hooks import (
    foreign_hub_commands,
    foreign_hub_refusal,
)
from google.agents.cli.extension._loader import (
    clear_cache,
    current_extension_set,
    is_out_of_range,
    load_extension_spec,
)
from google.agents.cli.extension._manifest import (
    ExtensionEntry,
    ExtensionListError,
    check_extension_list,
    extensions_file_path,
    read_extension_entries,
    upsert_extension_entry,
)
from google.agents.cli.extension._paths import (
    scope_root,
    vendored_extensions_dir,
)
from google.agents.cli.extension._refs import (
    LOCAL_PREFIX,
    PYPI_PREFIX,
    ExtensionRef,
    RefParseError,
    is_local_reference,
    is_pypi_reference,
    parse_ref,
    parse_version_ref,
)
from google.agents.cli.extension._reserved import filter_reserved_commands
from google.agents.cli.extension._resolver import (
    CopyChangedError,
    ResolverError,
    discard_copy,
    materialize,
    pin_ref,
    resolve_sha,
    restore_hint,
)
from google.agents.cli.extension._skills import (
    SkillError,
    SkillExistsError,
    SkillUndoError,
    installed_skill_names,
    other_scope_extensions,
    remove_skills,
    replace_skills,
    report_skill_changes,
    skills_dir_for_scope,
)
from google.agents.cli.extension._spec import (
    EXTENSION_FILE,
    ExtensionSpec,
    ExtensionSpecError,
)
from google.agents.cli.extension._trust import confirm_trust


def _parse_or_fail(extension_dir: Path) -> ExtensionSpec | None:
    """Parse the vendored manifest, turning a bad one into a failed install.

    Parsed once here and handed to both gates, so a manifest is not read twice
    and the two cannot disagree about what it says.
    """
    try:
        return load_extension_spec(extension_dir)
    except ExtensionSpecError as e:
        raise click.ClickException(
            f"{EXTENSION_FILE} is not valid: {e}\nNothing was installed."
        ) from e


def _check_compat(spec: ExtensionSpec | None, ref: ExtensionRef) -> None:
    """Gate a freshly vendored extension against the running CLI version.

    `error` mode raises so the install fails; `warn` mode logs and proceeds.
    This is the deliberate install gate, the only place an incompatibility
    hard-fails; at runtime it only ever warns.
    """
    if spec is None or not is_out_of_range(spec):
        return
    msg = (
        f"Extension requires agents-cli {spec.requires_agents_cli} but you're "
        f"running {__version__}."
    )
    if spec.error_on_incompatible:
        raise click.ClickException(
            f"{msg} Not installing (on_incompatible: error). "
            f"{_incompatible_pin_hint(ref)}"
        )
    logging.warning("%s Installing anyway (on_incompatible: warn).", msg)


def _incompatible_pin_hint(ref: ExtensionRef) -> str:
    if ref.kind == "pypi":
        return (
            "Pin a compatible version or version range in the reference (e.g. "
            f"{PYPI_PREFIX}<package>==1.2.0 or '{PYPI_PREFIX}<package>>=1.2,<2'), "
            "or upgrade the CLI."
        )
    if ref.kind == "local":
        return "Update the local extension or upgrade the CLI."
    if ref.version_range is not None or is_release_tag(ref.ref) or ref.tier == "verified":
        return "Pin a compatible release with --version, or upgrade the CLI."
    return (
        "Pin a compatible ref with --ref (or a release with --version), "
        "or upgrade the CLI."
    )


def _check_reserved_commands(spec: ExtensionSpec | None) -> None:
    """Refuse an extension that claims a reserved command (see `extension._reserved`).

    Caught at install because that is where a human can read why. The loader
    ignores such a claim too, for manifests edited by hand.
    """
    if spec is None:
        return
    reserved = filter_reserved_commands(c.name for c in spec.commands)
    if reserved:
        raise click.ClickException(
            f"Extension claims {', '.join(repr(r) for r in reserved)}, which "
            "cannot be overridden: these commands set up, repair or report on "
            "agents-cli, its extensions and your agents, so they always run the "
            "built-in."
        )


def _check_hub_commands(name: str, spec: ExtensionSpec | None) -> None:
    """Refuse an extension that declares another extension's `hub.<name>` commands."""
    if spec is None:
        return
    foreign = foreign_hub_commands(name, [c.name for c in spec.commands])
    if foreign:
        raise click.ClickException(foreign_hub_refusal(name, foreign))


def _check_command_conflicts(
    spec: ExtensionSpec | None, scope: str, *, cwd: Path | None = None
) -> None:
    """Raise if the candidate claims a command *another* extension already owns.

    Re-adding the same name at the same scope is a replace, which is how a pin
    moves, so the candidate must not be read as conflicting with the copy it is
    about to overwrite.
    """
    if spec is None:
        return
    installed = current_extension_set(cwd=cwd)
    clashes = sorted(
        (contribution.name, owner.extension_name)
        for contribution in spec.commands
        if (owner := installed.commands.get(contribution.name)) is not None
        and owner.scope == scope
        and owner.extension_name != spec.name
    )
    if clashes:
        raise click.ClickException(
            "Command conflict(s) with an already-installed extension: "
            + ", ".join(f"{cmd} (owned by {owner!r})" for cmd, owner in clashes)
            + ". Remove or rename the conflicting extension."
        )


@click.command("add")
@click.argument("reference")
@directory_option(help="Project directory (defaults to the current directory).")
@click.option(
    "--global",
    "global_",
    is_flag=True,
    default=False,
    help=(
        "Install for all projects (user scope, global/org-wide). Default is "
        "project scope (committed to this repo only), so the extension cannot "
        "affect your other projects."
    ),
)
@click.option(
    "--ref",
    "ref_override",
    default=None,
    help=(
        "Pin a branch, tag, or SHA (for pypi@, write pypi@<package>==<version> "
        f"or 'pypi@<package>>=1.2,<2' instead). {LATEST} pins the newest vX.Y.Z tag."
    ),
)
@click.option(
    "--version",
    default=None,
    help=(
        "Pin the newest vX.Y.Z release matching a version or range, such as "
        f"1.9 or '>=1.9,<2', or {LATEST} for the newest release (for pypi@, "
        "write pypi@<package>==<version> or 'pypi@<package>>=1.2,<2' instead)."
    ),
)
@require_confirmation("Install this extension?")
def cmd_add(
    reference: str,
    global_: bool,
    ref_override: str | None,
    version: str | None,
    auto_approve: bool,
    *,
    directory: Path | None = None,
) -> None:
    """Add an extension from git, a local path, or PyPI."""
    scope = "user" if global_ else "project"
    if ref_override is not None and version is not None:
        raise click.UsageError("Pass either --ref or --version, not both.")
    if ref_override is not None or version is not None:
        flag = "--ref" if ref_override is not None else "--version"
        if is_pypi_reference(reference):
            raise click.UsageError(
                f"{flag} does not apply to a pypi@ extension: write the version or "
                f"version range into the reference, e.g. {PYPI_PREFIX}<package>==1.2.0 "
                f"or '{PYPI_PREFIX}<package>>=1.2,<2'."
            )
        if is_local_reference(reference):
            kind_noun = "branches or tags" if ref_override is not None else "releases"
            raise click.UsageError(
                f"{flag} does not apply to a {LOCAL_PREFIX} extension: a local folder "
                f"has no {kind_noun}. Drop {flag}."
            )
    try:
        ref = (
            parse_version_ref(reference, version=version)
            if version is not None
            else parse_ref(reference, ref_override=ref_override)
        )
    except RefParseError as e:
        raise click.ClickException(str(e)) from e

    if ref_override is not None:
        pin = ref_override
    else:
        pin = ref.ref if version else None

    ref = move_if_deprecated(ref, pin=pin)

    root = scope_root(scope, cwd=directory)
    if root is None:
        expected = (directory if directory is not None else Path.cwd()) / MANIFEST_RELPATH
        raise click.ClickException(
            f"No project manifest found at {expected}. "
            "Run inside a project (extensions install at project scope by default), "
            "pass -C/--directory PATH, or pass --global to install for all projects."
        )

    manifest = extensions_file_path(root, scope)
    try:
        check_extension_list(manifest)
    except (OSError, ExtensionListError) as e:
        raise click.ClickException(
            f"Cannot record extensions in {manifest}: {e}.\nNothing was installed."
        ) from e
    skills_dir = skills_dir_for_scope(scope, root)
    entries = read_extension_entries(manifest)
    installed_extensions = {entry.name for entry in entries}
    other_scope = other_scope_extensions(scope, root)
    try:
        ref = pin_ref(ref)
    except ResolverError as e:
        raise click.ClickException(str(e)) from e
    # After pinning: a release pin skips the prompt, and the prompt names the pin.
    if not confirm_trust(ref, auto_approve=auto_approve):
        raise click.ClickException("Aborted: extension not trusted.")
    try:
        sha = resolve_sha(ref)
    except ResolverError as e:
        raise click.ClickException(str(e)) from e
    name, extension_dir = _materialize_or_fail(ref, sha, root, installed_extensions)
    recorded_ref = _anchor_local_ref(ref, scope, root)

    # Every gate runs before anything is recorded, so a refused install leaves
    # no entry to roll back. The vendored copy has to exist first (the gates read
    # its manifest), so that is the only thing to clean up. Skills are staged
    # before any is swapped in, so a failed copy leaves them unchanged too.
    try:
        spec = _parse_or_fail(extension_dir)
        _check_other_scope(name, scope, other_scope, spec, skills_dir)
        _check_compat(spec, ref)
        _check_reserved_commands(spec)
        _check_hub_commands(name, spec)
        _check_command_conflicts(spec, scope, cwd=directory)
        removed_skills = _replace_skills_or_fail(
            spec, skills_dir, name, installed_extensions | other_scope
        )
    except click.ClickException as e:
        if extension_dir.exists():
            make_folders_writable(extension_dir)
            shutil.rmtree(extension_dir)
        # Removing the copy of an extension that is still recorded leaves the
        # entry pointing at nothing, and its commands silently fall back to the
        # built-ins until the copy is back.
        if name in installed_extensions:
            raise _still_recorded(e.format_message(), ref, extension_dir) from e
        raise

    entry = ExtensionEntry.for_ref(recorded_ref, name=name, sha=sha, scope=scope)
    try:
        upsert_extension_entry(manifest, entry)
        clear_cache()
    except (OSError, ExtensionListError) as e:
        if name in installed_extensions:
            raise click.ClickException(
                f"Could not record the new pin of {name!r} in {manifest}: {e}. Its copy "
                "and skills are already the new version. Fix the cause (for example, "
                "file permissions), then run the same `agents-cli extension add` again."
            ) from e
        _delete_unrecorded_install(extension_dir, skills_dir, spec)
        raise click.ClickException(
            f"Could not record {name!r} in {manifest}: {e}\nNothing was installed."
        ) from e

    click.secho(
        f"Added extension {name!r} ({scope} scope) from {recorded_ref.raw}.",
        fg="green",
    )
    report_skill_changes(spec, name, skills_dir, removed_skills)
    click.secho(
        "Extensions are experimental; the manifest format may still change.",
        dim=True,
    )


def _materialize_or_fail(
    ref: ExtensionRef, sha: str, root: Path, installed_extensions: set[str]
) -> tuple[str, Path]:
    try:
        return materialize(ref, sha, vendored_extensions_dir(root))
    except CopyChangedError as e:
        discard_copy(e.extension_dir)
        if e.extension_dir.name in installed_extensions:
            raise _still_recorded(str(e), ref, e.extension_dir) from e
        raise click.ClickException(str(e)) from e
    except ResolverError as e:
        raise click.ClickException(str(e)) from e


def _anchor_local_ref(ref: ExtensionRef, scope: str, root: Path) -> ExtensionRef:
    """Anchor a relative ``local@`` ref to the target scope root.

    Project-scope paths are stored relative to the project root (with POSIX
    separators) so ``sync`` and ``update`` resolve them identically from any
    directory; user-scope paths are stored absolute so they work across projects.
    """
    if ref.kind != "local" or Path(ref.upstream).is_absolute():
        return ref
    src_abs = Path(ref.upstream).resolve()
    if scope == "user":
        anchored = str(src_abs)
    else:
        try:
            anchored = Path(os.path.relpath(src_abs, root.resolve())).as_posix()
        except ValueError:
            # Windows cross-drive paths have no common relative path.
            anchored = str(src_abs)
    raw = f"{LOCAL_PREFIX}{anchored}"
    if ref.selector:
        raw = f"{raw}#{ref.selector}"
    return replace(ref, raw=raw, upstream=anchored)


def _still_recorded(
    message: str, ref: ExtensionRef, extension_dir: Path
) -> click.ClickException:
    return click.ClickException(
        f"{message}\n  {extension_dir.name!r} is still recorded; to restore its "
        f"copy, {restore_hint(ref, extension_dir)}"
    )


def _replace_skills_or_fail(
    spec: ExtensionSpec | None,
    skills_dir: Path,
    extension_name: str,
    installed_extensions: set[str],
) -> tuple[str, ...]:
    prefix = "Cannot install the extension's skills: "
    try:
        return replace_skills(spec, skills_dir, extension_name, installed_extensions)
    except SkillExistsError as e:
        raise click.ClickException(e.with_retry("run add again")) from e
    except SkillUndoError as e:
        # `extension sync` only restores skills of recorded extensions.
        message = (
            str(e)
            if extension_name in installed_extensions
            else e.with_fix("`agents-cli extension add` again")
        )
        raise click.ClickException(f"{prefix}{message}") from e
    except SkillError as e:
        raise click.ClickException(f"{prefix}{e}\nNothing was installed.") from e


def _check_other_scope(
    name: str,
    scope: str,
    other_scope: set[str],
    spec: ExtensionSpec | None,
    skills_dir: Path,
) -> None:
    """Refuse a name with skills the other scope has installed when both use one folder.

    Markers do not say which scope installed a skill, so the two copies would
    replace and delete each other's skills. Skills installed by the other copy
    count too: this copy would delete them.
    """
    if name not in other_scope:
        return
    try:
        has_skills = bool(spec is not None and spec.skills) or bool(
            installed_skill_names(skills_dir, name)
        )
    except SkillError as e:
        raise click.ClickException(str(e)) from e
    if has_skills:
        other = "user" if scope == "project" else "project"
        raise click.ClickException(
            f"Extension {name!r} is already installed at {other} scope. Your home "
            "folder is a project, so both scopes use ~/.agents/skills/ and cannot "
            f"both install it. Remove it at {other} scope first."
        )


def _delete_unrecorded_install(
    extension_dir: Path, skills_dir: Path, spec: ExtensionSpec | None
) -> None:
    delete_folder(extension_dir)
    if spec is not None:
        for failure in remove_skills(skills_dir, [skill.name for skill in spec.skills]):
            logging.warning("%s", failure)
