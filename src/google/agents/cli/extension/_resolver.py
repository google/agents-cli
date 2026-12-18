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

"""Resolve extension references to pinned revisions and vendor extension directories."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import Any

import yaml
from packaging.specifiers import SpecifierSet
from packaging.version import Version

from google.agents.cli.__init__ import __version__
from google.agents.cli._fs import delete_folder, first_copy_error, make_folders_writable
from google.agents.cli._git import (
    BRANCH_AND_TAG_REFSPECS,
    is_commit_on_branch_or_tag,
    is_commit_sha,
    is_option_like,
    parse_ls_remote_release_tags,
    run_git,
)
from google.agents.cli._releases import LATEST, release_cap
from google.agents.cli._symlinks import (
    ScaffoldSymlinkSecurityError,
    find_repo_boundary,
    follow_symlink,
    vet_symlinks,
)
from google.agents.cli._tools import ToolNotExecutableError, ToolNotFoundError
from google.agents.cli.extension._paths import git_cache_dir_name, git_cache_root
from google.agents.cli.extension._pypi import (
    PypiError,
    extension_from_wheel,
    latest_wheel_release,
    resolve_wheel_sha256,
)
from google.agents.cli.extension._refs import (
    ExtensionRef,
    bundled_first_party_extensions,
    first_party_extension_aliases,
    is_bundled_first_party_name,
    pypi_source,
    tracks_cli_releases,
)
from google.agents.cli.extension._spec import EXTENSION_FILE, TEMPLATE_DIR
from google.agents.cli.scaffold.utils.fs import source_ignore_patterns

# An extension name becomes a directory component under the vendoring root, so it
# must not contain path separators or traversal — reject anything else.
_SAFE_NAME_RE = re.compile(r"[A-Za-z0-9._-]+")


def validate_extension_name(name: str) -> str:
    """Return ``name`` if safe as a single path component, else raise.

    Guards the vendoring path (``dest_root / name``, which ``_replace_tree``
    ``rmtree``s and recreates) against a malicious ``name:`` (e.g. ``../../x``)
    read from an upstream extension file or a committed manifest.
    """
    if name in (".", "..") or not _SAFE_NAME_RE.fullmatch(name):
        raise ResolverError(
            f"unsafe extension name {name!r}: use only letters, digits, '.', '_', '-'."
        )
    return name


# Seconds to wait for the shared git-cache lock before giving up.
_CACHE_LOCK_TIMEOUT_SECONDS = 120

# Records what a vendored copy was materialized from, so install can tell a
# copy that matches its pin from one it must not use or replace.
STAMP_FILE = ".agents-cli-extension-sha"

# Recorded as the pin of a `local@` extension, which has no commit to point at.
LOCAL_SHA = "local"

# Recorded as the pin of a bundled first-party extension.
BUNDLED_SHA = "bundled"


def bundled_first_party_dir(selector: str | None) -> Path | None:
    """Return the bundled directory for a bundled first-party extension, if available.

    Checks the wheel-packaged `_bundled/<name>` directory first, then a repo
    checkout's `extensions/<name>` when running from an editable install.
    Legacy aliases (such as `substrate` -> `ax`) resolve to their canonical bundle.
    """
    if not selector or not is_bundled_first_party_name(selector):
        return None
    canonical = first_party_extension_aliases().get(selector, selector)
    pkg_bundled = Path(__file__).resolve().parent / "_bundled" / canonical
    if (pkg_bundled / EXTENSION_FILE).is_file():
        return pkg_bundled
    parents = Path(__file__).resolve().parents
    if len(parents) > 5 and parents[4].name == "src":
        cli_root = parents[5]
        if (cli_root / "pyproject.toml").is_file():
            checkout_ext = cli_root / "extensions" / canonical
            if (checkout_ext / EXTENSION_FILE).is_file():
                return checkout_ext
    return None


def available_bundled_first_party_extensions() -> tuple[str, ...]:
    """Return sorted names of first-party extensions bundled in this installation."""
    return tuple(
        name
        for name in sorted(bundled_first_party_extensions())
        if bundled_first_party_dir(name) is not None
    )


def skip_symlinks(directory: str, names: list[str]) -> set[str]:
    """Names in ``directory`` that are symlinks, for ``copytree(ignore=...)``."""
    skipped = {n for n in names if Path(directory, n).is_symlink()}
    for name in sorted(skipped):
        logging.warning("Skipping symlink in extension source: %s", Path(directory, name))
    return skipped


def _git_ignored(root: Path) -> frozenset[str]:
    """POSIX paths, relative to ``root``, that git considers ignored there.

    ``root`` is the repository root a ``local@`` source's links must stay
    inside, so the list also covers the folders those links lead to.

    Asked of git rather than parsed out of ``.gitignore``, which buys four
    things no pattern match of our own would get right: nested ignore files and
    their negations, ``.git/info/exclude`` and the user's global
    ``core.excludesFile``, correct results when ``root`` is a subdirectory of
    the repository whose rules apply (a ``local@…#selector`` ref), and — the one
    that is a correctness bug rather than a gap — force-added files. Those are
    tracked, so they are part of the extension however the patterns read, and
    ``--others`` never lists them.

    Empty when ``root`` is not in a work tree, which is a perfectly ordinary way
    to hold an extension source — and empty, rather than an error, when there is
    no git at all: vendoring a local source has never needed one, and gaining a
    hard dependency on it here would be a regression, not a feature.
    """
    try:
        result = run_git(
            "-C",
            str(root),
            "ls-files",
            "--others",
            "--ignored",
            "--exclude-standard",
            # Collapse a wholly-ignored directory to its own name: the point is
            # to skip `.venv/` without first enumerating what is inside it.
            "--directory",
            "-z",
        )
    except (OSError, ToolNotFoundError, ToolNotExecutableError) as e:
        logging.debug("Could not ask git what %s ignores: %s", root, e)
        return frozenset()
    if result.returncode != 0:
        logging.debug("No git ignore rules apply to %s: %s", root, result.stderr.strip())
        return frozenset()
    return frozenset(path.rstrip("/") for path in result.stdout.split("\0") if path)


class _SourceExclusions:
    """What to leave behind when reading an extension source.

    One instance answers for both the fingerprint and the copy, deliberately. If
    the hash counted something the copy leaves out, every change to it would
    stamp a mismatch and provoke a re-copy that produces a byte-identical tree —
    reporting a repair that did not happen.

    Git's ignore rules are matched against real paths, relative to
    ``gitignore_root``, so they also apply to what a symlink leads to: a path
    reached through a link is one git has never heard of. A link whose target
    git ignores is refused, as templates refuse a link into an ignored folder.

    For a path inside ``source``, a folder at or above ``source`` does not
    count: an extension kept in an ignored scratch folder (``tmp/ext``) is still
    the user's to vendor. A link target outside ``source`` gets no such pass,
    or ``tmp/ext/key.json -> ../creds.json`` would copy a file git ignores.
    """

    def __init__(
        self,
        source: Path,
        gitignore_root: Path | None,
        *,
        skip_top_level_dirs: frozenset[str] = frozenset(),
    ):
        # None for a git checkout. It holds tracked files and nothing else, so
        # there is nothing ignored in it to find — and asking anyway would drop
        # a force-added file that the commit genuinely contains.
        self._source_real = os.path.realpath(source)
        self._root = os.path.realpath(gitignore_root) if gitignore_root else ""
        self._ignored = _git_ignored(gitignore_root) if gitignore_root else frozenset()
        self._source_parts: tuple[str, ...] = ()
        self._skip_top_level_dirs = skip_top_level_dirs
        if gitignore_root:
            self._source_parts = self._relative_parts(self._source_real) or ()

    def __call__(self, directory: str, names: list[str]) -> set[str]:
        excluded = source_ignore_patterns(directory, names)
        real_dir = os.path.realpath(directory)
        if self._skip_top_level_dirs and real_dir == self._source_real:
            excluded = excluded | (self._skip_top_level_dirs & set(names))
        if not self._ignored:
            return excluded
        for name in names:
            if name in excluded:
                continue
            path = os.path.join(directory, name)
            # A link git ignores is left behind like any other ignored file,
            # whatever it points to.
            if self._is_git_ignored(os.path.join(real_dir, name)):
                excluded.add(name)
                continue
            if not os.path.islink(path):
                continue
            target = os.path.realpath(path)
            if self._is_git_ignored(target):
                raise ScaffoldSymlinkSecurityError(
                    f"Symlink '{path}' points to '{target}', which git ignores, so "
                    "it is never copied. Link to a file the repository tracks instead."
                )
        return excluded

    def _is_git_ignored(self, real_path: str) -> bool:
        """Whether git ignores ``real_path`` or a folder above it (see the class docstring)."""
        parts = self._relative_parts(real_path)
        if parts is None:
            return False
        inside_source = parts[: len(self._source_parts)] == self._source_parts
        first = len(self._source_parts) if inside_source else 0
        # A wholly ignored folder is listed once, by its own name (`--directory`).
        return any(
            PurePosixPath(*parts[: i + 1]).as_posix() in self._ignored
            for i in range(first, len(parts))
        )

    def _relative_parts(self, real_path: str) -> tuple[str, ...] | None:
        """Parts of ``real_path`` relative to the gitignore root.

        A path outside the root starts with ``..``, which git never lists, so it
        matches nothing; ``follow_symlink`` refuses a link that leads there.
        """
        try:
            return Path(os.path.relpath(real_path, self._root)).parts
        except ValueError:  # On Windows, a path on another drive.
            return None


def _bundled_exclusions(root: Path) -> _SourceExclusions:
    return _SourceExclusions(root, None, skip_top_level_dirs=frozenset({"tests"}))


class ResolverError(Exception):
    """Raised when an extension cannot be resolved or vendored."""


class CopyChangedError(ResolverError):
    """Raised when vendoring fails after it started to change the vendored copy."""

    def __init__(self, message: str, extension_dir: Path) -> None:
        super().__init__(message)
        self.extension_dir = extension_dir


def read_stamp(extension_dir: Path) -> str | None:
    """Return what an extension dir was materialized from, or None if unstamped."""
    stamp = extension_dir / STAMP_FILE
    if not stamp.is_file():
        return None
    return stamp.read_text(encoding="utf-8").strip() or None


def discard_copy(extension_dir: Path) -> None:
    """Delete a copy that may be incomplete, so the next `agents-cli extension sync` fetches it.

    Warns when it cannot. The stamp goes first, so a copy only partly deleted
    never passes as current.
    """
    try:
        (extension_dir / STAMP_FILE).unlink(missing_ok=True)
    except OSError as e:
        logging.debug("Could not delete the stamp of %s: %s", extension_dir, e)
    delete_folder(extension_dir)


def restore_hint(ref: ExtensionRef, extension_dir: Path) -> str:
    """How to get the recorded copy back after `discard_copy`."""
    # Sync never replaces an existing pinned copy, so a leftover one must go first.
    if ref.kind != "local" and os.path.lexists(extension_dir):
        return f"delete {extension_dir}, then run agents-cli extension sync"
    return "run agents-cli extension sync"


def resolve_local_ref(ref: ExtensionRef, base_dir: Path | None) -> ExtensionRef:
    """Resolve a relative ``local@`` ref against ``base_dir`` without changing cwd."""
    if ref.kind != "local" or base_dir is None:
        return ref
    src = Path(ref.upstream)
    if src.is_absolute():
        return ref
    return replace(ref, upstream=str(base_dir / src))


def expected_stamp(ref: ExtensionRef, sha: str) -> str:
    """Return the stamp a freshly materialized copy of ``ref`` would carry.

    For a git ref that is the pinned SHA, and for a pypi ref the wheel's sha256.
    A ``local@`` ref has no commit to pin — its recorded pin is the constant
    ``LOCAL_SHA`` — so its copy is stamped with a hash of the source tree instead.
    Comparing that hash is what lets `extension sync` notice edits to a local
    source; comparing the pin would only match the sentinel against itself and
    never refresh. Bundled first-party extensions follow the same rule with
    ``BUNDLED_SHA``.
    """
    if ref.kind == "local":
        src, repo_root = _local_source(ref)
        return fingerprint(src, _SourceExclusions(src, repo_root), repo_root)
    if ref.kind == "first_party" and sha == BUNDLED_SHA:
        bundled = bundled_first_party_dir(ref.selector)
        if bundled is None:
            raise ResolverError(
                f"bundled first-party extension {ref.selector!r} is not available in "
                "this agents-cli installation."
            )
        return fingerprint(bundled, _bundled_exclusions(bundled), bundled)
    return sha


def fingerprint(
    root: Path, exclude: Callable[[str, list[str]], set[str]], repo_root: Path
) -> str:
    """Return a hash of the name and contents of every file under ``root``.

    Walked in sorted order and keyed on POSIX-style relative paths, so a given
    tree hashes identically across runs and platforms.

    Hashes exactly what the copy would contain: a symlink is hashed as the files
    it points to, and everything ``exclude`` drops is skipped.

    Scanned with ``os.scandir``, whose entries answer "directory or symlink?"
    from the directory read itself: one syscall per directory rather than a
    ``stat`` per name. An unreadable directory raises rather than being skipped,
    since a tree walked only in part hashes the same after a change inside the
    part that was missed.

    Raises ResolverError when a folder or file under ``root`` cannot be read,
    or a symlink under it cannot be followed.
    """
    digest = hashlib.sha256()
    # (directory, its POSIX path relative to root). A stack, so a deep source
    # tree cannot exhaust the interpreter's recursion limit.
    stack: list[tuple[str, str]] = [(str(root), "")]
    try:
        while stack:
            directory, rel_dir = stack.pop()
            with os.scandir(directory) as scan:
                entries = list(scan)
            excluded = exclude(directory, [entry.name for entry in entries])
            subdirs: list[os.DirEntry[str]] = []
            files: list[os.DirEntry[str]] = []
            for entry in entries:
                if entry.name in excluded:
                    continue
                if entry.is_symlink():
                    is_dir = follow_symlink(Path(entry.path), repo_root).is_dir()
                else:
                    is_dir = entry.is_dir(follow_symlinks=False)
                if is_dir:
                    subdirs.append(entry)
                else:
                    files.append(entry)
            prefix = f"{rel_dir}/" if rel_dir else ""
            for entry in sorted(files, key=lambda e: e.name):
                with open(entry.path, "rb") as f:
                    contents = hashlib.file_digest(f, "sha256").hexdigest()
                digest.update(f"{prefix}{entry.name}\0{contents}\0".encode())
            # Reversed, so popping visits the subdirectories in sorted order.
            for entry in sorted(subdirs, key=lambda e: e.name, reverse=True):
                stack.append((entry.path, f"{prefix}{entry.name}"))
    except (OSError, ScaffoldSymlinkSecurityError) as e:
        raise ResolverError(f"could not read local extension source {root}: {e}") from e
    return digest.hexdigest()


def _local_source(ref: ExtensionRef) -> tuple[Path, Path]:
    """Return the ``local@`` source dir and the root its symlinks must stay inside."""
    src = Path(ref.upstream)
    if not src.exists():
        raise ResolverError(f"local extension path not found: {ref.upstream}.")
    sub = _inside(src, ref.selector) if ref.selector else src
    if not (sub / EXTENSION_FILE).exists():
        raise ResolverError(f"{sub} has no {EXTENSION_FILE}.")
    return sub, find_repo_boundary(sub) or src


def _inside(root: Path, selector: str) -> Path:
    """Return ``root / selector``, or raise if it resolves outside ``root``.

    parse_ref keeps `..` and absolute paths out of a selector, but a symlink
    (or Windows junction) at any of its components would still carry the copy
    out of the source: copytree follows ``src`` itself, and ``vet_symlinks``
    only checks the entries beneath it.
    """
    sub = root / selector
    try:
        inside = sub.resolve().is_relative_to(root.resolve())
    # Python 3.11 reports a symlink loop as RuntimeError rather than OSError.
    except (OSError, RuntimeError) as e:
        raise ResolverError(f"could not resolve {sub}: {e}") from e
    if not inside:
        raise ResolverError(
            f"{sub} leads outside {root} through a symlink; an extension selector "
            "must name a real directory inside the source."
        )
    return sub


def _https_url(repo: str) -> str:
    return f"https://github.com/{repo}.git"


def _clone_url(ref: ExtensionRef) -> str:
    """Return the URL git should clone or query for a non-local ref."""
    if ref.url is not None:
        return ref.url
    return _https_url(ref.upstream)


def resolve_sha(ref: ExtensionRef) -> str:
    """Resolve an ExtensionRef to the exact revision to pin.

    That is the sentinel ``LOCAL_SHA`` for a local ref (unpinned), ``BUNDLED_SHA``
    for an unpinned alpha-only bundled first-party ref, the wheel's sha256 for a
    pypi ref, and the commit SHA for a git ref.
    """
    if ref.kind == "local":
        return LOCAL_SHA
    if ref.kind == "first_party":
        aliases = first_party_extension_aliases()
        if ref.selector in aliases:
            target = aliases[ref.selector]
            print(
                f"Note: extension '{ref.selector}' was renamed to '{target}'; run "
                f"`agents-cli extension remove {ref.selector} && "
                f"agents-cli extension add {target} --global` to migrate.",
                file=sys.stderr,
            )
    if (
        ref.kind == "first_party"
        and ref.ref is None
        and is_bundled_first_party_name(ref.selector)
    ):
        if bundled_first_party_dir(ref.selector) is not None:
            return BUNDLED_SHA
        available = available_bundled_first_party_extensions()
        avail_hint = (
            f" Available bundled extension(s): {', '.join(available)}."
            if available
            else ""
        )
        raise ResolverError(
            f"First-party extension {ref.selector!r} is not included in this "
            f"agents-cli build.{avail_hint} Pass an explicit git URL, "
            "`local@<path>`, or `--ref <ref>` to install from another source."
        )
    if ref.kind == "pypi":
        return _resolve_pypi_sha(ref)
    return _resolve_commit_sha(ref)


def _resolve_pypi_sha(ref: ExtensionRef) -> str:
    newest_allowed = (
        release_cap(__version__) if ref.ref is None and tracks_cli_releases(ref) else None
    )
    try:
        return resolve_wheel_sha256(ref.upstream, ref.ref, newest_allowed=newest_allowed)
    except PypiError as e:
        raise ResolverError(str(e)) from e


def _resolve_commit_sha(ref: ExtensionRef) -> str:
    # Anything short of a full SHA goes through ls-remote: a short hex string
    # could be a branch or tag named like hex.
    if ref.ref and is_commit_sha(ref.ref):
        return ref.ref
    target = ref.ref or "HEAD"
    if is_option_like(target):
        raise ResolverError(
            f"invalid ref {target!r}: pass a branch, tag, or commit SHA, "
            "which cannot start with '-'."
        )
    # git lists an annotated tag's `^{}` commit only when asked for it by name.
    try:
        result = run_git("ls-remote", "--", _clone_url(ref), target, f"{target}^{{}}")
    except (ToolNotFoundError, ToolNotExecutableError) as e:
        raise ResolverError(str(e)) from e
    if result.returncode != 0 or not result.stdout.strip():
        local_hint = ""
        if ref.kind == "github" and ref.upstream:
            try:
                if Path(ref.upstream).exists():
                    local_hint = f" Did you mean 'local@{ref.raw}'?"
            except OSError:
                pass
        raise ResolverError(
            f"could not resolve {target!r} in {ref.upstream!r}{_git_reason(result)}; "
            f"check the repo and ref.{local_hint}"
        )
    # ls-remote matches the end of a ref name, so `1.13` also lists `release/1.13`.
    names = _exact_ref_names(target)
    lines = [
        (sha, name)
        for sha, _, name in (line.partition("\t") for line in result.stdout.splitlines())
        if name in names
    ]
    if not lines:
        raise ResolverError(
            f"no tag or branch of {ref.upstream!r} is named {target!r}; check the ref."
        )
    # An annotated tag's `^{}` line is its commit; otherwise git's listing order
    # puts a branch before a lightweight tag of the same name.
    sha = next((s for s, name in lines if name.endswith("^{}")), lines[0][0])
    if not is_commit_sha(sha):
        raise ResolverError(
            f"git ls-remote returned {sha!r} for {target!r} in {ref.upstream!r}, "
            "which is not a commit SHA."
        )
    return sha


def _exact_ref_names(target: str) -> frozenset[str]:
    names = (target, f"refs/{target}", f"refs/heads/{target}", f"refs/tags/{target}")
    return frozenset(suffixed for name in names for suffixed in (name, f"{name}^{{}}"))


def pin_ref(ref: ExtensionRef) -> ExtensionRef:
    """Pin ``LATEST``, a version range, or an unversioned pypi ref to a release.

    Caps git and PyPI sources released with agents-cli at the running CLI version;
    warns when ``LATEST`` with a range skips a newer release outside it.
    """
    newest_allowed = release_cap(__version__) if tracks_cli_releases(ref) else None
    if ref.kind == "pypi":
        if ref.ref not in (None, LATEST):
            return ref
        pinned = _pin_pypi_release(ref, newest_allowed)
    elif ref.version_range is not None:
        pinned = _pin_newest_in_range(ref, ref.version_range, newest_allowed)
    elif ref.ref == LATEST:
        include_prereleases = newest_allowed is not None and newest_allowed.is_prerelease
        pinned = replace(
            ref,
            ref=_pick_release(
                _list_release_tags(ref, include_prereleases=include_prereleases),
                ref,
                None,
                newest_allowed,
            ),
        )
    else:
        return ref
    _log_pinned_release(pinned, newest_allowed)
    return pinned


def _pin_pypi_release(ref: ExtensionRef, newest_allowed: Version | None) -> ExtensionRef:
    try:
        release = latest_wheel_release(
            ref.upstream, ref.version_range, newest_allowed=newest_allowed
        )
    except PypiError as e:
        raise ResolverError(str(e)) from e
    version = str(release.version)
    if ref.version_range is not None:
        # `source` keeps the range, so `extension update` moves within it.
        if ref.ref == LATEST:
            _warn_if_newer_outside_range(
                ref.upstream, ref.version_range, release.version, release.newest_overall
            )
        return replace(ref, ref=version)
    return replace(ref, ref=version, raw=pypi_source(ref.upstream, version, ref.selector))


def _pin_newest_in_range(
    ref: ExtensionRef, version_range: str, newest_allowed: Version | None
) -> ExtensionRef:
    wanted = SpecifierSet(version_range)
    include_prereleases = bool(wanted.prereleases)
    tags = _list_release_tags(ref, include_prereleases=include_prereleases)
    # Pass `prereleases` explicitly: packaging 26 lets `in` match them by default.
    in_range = [
        tag
        for tag in tags
        if wanted.contains(Version(tag), prereleases=include_prereleases)
    ]
    if not in_range:
        raise ResolverError(
            f"{ref.upstream!r} has no release in {version_range}; widen the range, "
            "or pin a branch, tag, or SHA instead."
        )
    tag = _pick_release(in_range, ref, version_range, newest_allowed)
    if ref.ref == LATEST:
        newest_final = max(
            (
                v
                for t in tags
                if not (v := Version(t)).is_prerelease
                and (newest_allowed is None or v <= newest_allowed)
            ),
            default=None,
        )
        _warn_if_newer_outside_range(
            ref.upstream,
            version_range,
            Version(tag),
            newest_final,
        )
    return replace(ref, ref=tag)


def _list_release_tags(ref: ExtensionRef, *, include_prereleases: bool) -> list[str]:
    try:
        result = run_git("ls-remote", "--tags", "--", _clone_url(ref), "v*")
    except (ToolNotFoundError, ToolNotExecutableError) as e:
        raise ResolverError(str(e)) from e
    if result.returncode != 0:
        raise ResolverError(
            f"could not list the release tags of {ref.upstream!r}{_git_reason(result)}; "
            "check your network and git access, or pin a branch, tag, or SHA instead."
        )
    tags = parse_ls_remote_release_tags(
        result.stdout, include_prereleases=include_prereleases
    )
    if not tags:
        raise ResolverError(
            f"{ref.upstream!r} has no release tags; pin a branch, tag, or SHA instead."
        )
    return tags


def _pick_release(
    tags: Sequence[str],
    ref: ExtensionRef,
    version_range: str | None,
    newest_allowed: Version | None,
) -> str:
    # A release newer than the running CLI may need commands it doesn't have yet.
    eligible = [
        tag for tag in tags if newest_allowed is None or Version(tag) <= newest_allowed
    ]
    if not eligible:
        in_range = f" in {version_range}" if version_range is not None else ""
        widen = "widen the range, " if version_range is not None else ""
        raise ResolverError(
            f"{ref.upstream!r} has no release{in_range} at or below "
            f"agents-cli {__version__}; upgrade agents-cli, {widen}or pin "
            "a branch, tag, or SHA instead."
        )
    return _newest_release(eligible)


def _newest_release(tags: Sequence[str]) -> str:
    """The highest of ``vX.Y.Z`` tags, compared as versions.

    Compared as strings, ``v1.9.0`` would beat ``v1.10.0``.
    """
    return sorted(tags, key=Version)[-1]


def _warn_if_newer_outside_range(
    upstream: str, version_range: str, picked: Version, newest: Version | None
) -> None:
    if newest is not None and newest > picked:
        logging.warning(
            "Using %s of %s: %s is newer but outside %s. To move to it, pass --to "
            "a version range that includes it.",
            picked,
            upstream,
            newest,
            version_range,
        )


def _log_pinned_release(ref: ExtensionRef, newest_allowed: Version | None) -> None:
    in_range = f" in {ref.version_range}" if ref.version_range is not None else ""
    for_cli = f" for agents-cli {__version__}" if newest_allowed is not None else ""
    logging.info(
        "Using %s, the newest release of %s%s%s.",
        ref.ref,
        ref.upstream,
        in_range,
        for_cli,
    )


def _git_reason(result: subprocess.CompletedProcess) -> str:
    stderr = " ".join(result.stderr.split())
    return f" ({stderr})" if stderr else ""


def _extension_name_from_dir(extension_dir: Path, fallback: str) -> str:
    spec_path = extension_dir / EXTENSION_FILE
    if spec_path.exists():
        try:
            with open(spec_path, encoding="utf-8") as f:
                data: Any = yaml.safe_load(f) or {}
            if isinstance(data, dict) and isinstance(data.get("name"), str):
                return str(data["name"])
        except (OSError, RecursionError, UnicodeDecodeError, yaml.YAMLError):
            # Best-effort name detection only: fall back to the caller's name if
            # the file is unreadable/malformed. The loader reports it properly —
            # warned about and skipped on load, fatal for `add`/`update`.
            pass
    return fallback


def _replace_tree(
    src: Path, dest: Path, exclude: _SourceExclusions, repo_root: Path
) -> None:
    """Replace ``dest`` with a copy of ``src``, following links inside ``repo_root``.

    Leaves ``dest`` alone unless the swap itself fails; then raises
    CopyChangedError.
    """
    if dest.is_symlink():
        raise ResolverError(f"{dest} is a symlink, so it cannot be replaced.")
    # Copy alongside and swap, so an unreadable source cannot delete the working
    # copy on its way to failing. shutil.Error is an OSError.
    staged = dest.parent / f".{dest.name}.incoming"
    try:
        delete_folder(staged)
        # copytree follows every link it is not told to ignore, so each one is
        # checked first: dereferencing `notes.md -> ~/.ssh/id_rsa` would put the
        # key in the project, where it gets committed (CWE-59).
        shutil.copytree(src, staged, ignore=vet_symlinks(repo_root, exclude))
    except (OSError, ScaffoldSymlinkSecurityError) as e:
        delete_folder(staged)
        reason = first_copy_error(e) if isinstance(e, OSError) else str(e)
        raise ResolverError(f"could not copy {src} into {dest}: {reason}") from e
    try:
        if dest.exists():
            make_folders_writable(dest)
            shutil.rmtree(dest)
        staged.rename(dest)
    except OSError as e:
        delete_folder(staged)
        message = f"could not copy {src} into {dest}: {first_copy_error(e)}"
        raise CopyChangedError(message, dest) from e


def _write_stamp(extension_dir: Path, sha: str) -> None:
    """Record the SHA the copy was materialized from (written last, post-copy)."""
    try:
        (extension_dir / STAMP_FILE).write_text(sha, encoding="utf-8")
    except OSError as e:
        raise CopyChangedError(
            f"could not stamp {extension_dir}: {e}", extension_dir
        ) from e


def materialize(
    ref: ExtensionRef,
    sha: str,
    dest_root: Path,
    *,
    name: str | None = None,
) -> tuple[str, Path]:
    """Vendor an extension directory into ``dest_root/<extension_name>``.

    Returns ``(extension_name, extension_dir)``.
    For ``local@`` refs, copies from the local path.
    For ``pypi@`` refs, unpacks the wheel whose sha256 is ``sha``.
    For git refs, clones/reuses the cache and checks out ``sha``.

    When ``name`` is provided the vendored directory is placed at
    ``dest_root/<name>`` (the caller's stable id) and that name is returned,
    regardless of what the upstream ``agents-cli-extension.yaml`` declares.  This
    prevents an extension rename upstream from silently relocating (and losing) the
    vendored copy.
    """
    dest_root.mkdir(parents=True, exist_ok=True)
    if ref.kind == "local":
        return _materialize_local(ref, dest_root, name=name)
    if ref.kind == "first_party" and sha == BUNDLED_SHA:
        return _materialize_bundled(ref, dest_root, name=name)
    if ref.kind == "pypi":
        return _materialize_pypi(ref, sha, dest_root, name=name)
    return _materialize_commit(ref, sha, dest_root, name=name)


def _materialize_bundled(
    ref: ExtensionRef, dest_root: Path, *, name: str | None
) -> tuple[str, Path]:
    bundled = bundled_first_party_dir(ref.selector)
    if bundled is None:
        raise ResolverError(
            f"bundled first-party extension {ref.selector!r} is not available in "
            "this agents-cli installation."
        )
    spec_name = _extension_name_from_dir(bundled, ref.selector or bundled.name)
    resolved_name = validate_extension_name(name if name is not None else spec_name)
    extension_dir = dest_root / resolved_name
    exclude = _bundled_exclusions(bundled)
    stamp = fingerprint(bundled, exclude, bundled)
    _replace_tree(bundled, extension_dir, exclude, bundled)
    _write_stamp(extension_dir, stamp)
    return resolved_name, extension_dir


def _materialize_local(
    ref: ExtensionRef, dest_root: Path, *, name: str | None
) -> tuple[str, Path]:
    sub, repo_root = _local_source(ref)
    spec_name = _extension_name_from_dir(sub, sub.name)
    resolved_name = validate_extension_name(name if name is not None else spec_name)
    extension_dir = dest_root / resolved_name
    exclude = _SourceExclusions(sub, repo_root)
    # Fingerprinted before the copy, so a source edited while it is being
    # copied leaves the older stamp and the next sync redoes the copy,
    # rather than blessing a tree that is half of each.
    stamp = fingerprint(sub, exclude, repo_root)
    _replace_tree(sub, extension_dir, exclude, repo_root)
    _write_stamp(extension_dir, stamp)
    return resolved_name, extension_dir


def _materialize_pypi(
    ref: ExtensionRef, sha: str, dest_root: Path, *, name: str | None
) -> tuple[str, Path]:
    try:
        with extension_from_wheel(ref.upstream, sha, ref.selector) as sub:
            # Unpacking refused the wheel's symlinks, so none lead outside sub.
            return _vendor(ref, sha, sub, sub, dest_root, name=name)
    except PypiError as e:
        raise ResolverError(str(e)) from e


def _materialize_commit(
    ref: ExtensionRef,
    sha: str,
    dest_root: Path,
    *,
    name: str | None,
) -> tuple[str, Path]:
    checkout = _checkout(ref, sha)
    if ref.kind == "first_party":
        # Only an entry recorded before the move to the extensions repo reaches
        # here: add and update rewrite a new one first.
        canonical = (
            first_party_extension_aliases().get(ref.selector, ref.selector)
            if ref.selector
            else None
        )
        resolved_ref = replace(ref, selector=canonical) if canonical else ref
        sub = (
            _first_party_source(checkout, resolved_ref, sha)
            if resolved_ref.selector
            else checkout
        )
    else:
        sub = _inside(checkout, ref.selector) if ref.selector else checkout
    if not (sub / EXTENSION_FILE).exists():
        raise ResolverError(
            f"{ref.upstream}#{ref.selector or ''} has no {EXTENSION_FILE} at the pinned commit."
        )
    return _vendor(ref, sha, sub, checkout, dest_root, name=name)


def _checkout(ref: ExtensionRef, sha: str) -> Path:
    """Clone (or reuse) the repo in the shared cache and check out ``sha``.

    Returns the worktree root path.
    """
    # The SHA can come from a committed extension list, and git would read
    # anything but a commit (e.g. ``--upload-pack=<cmd>``) as an option.
    if not is_commit_sha(sha):
        raise ResolverError(
            f"invalid commit SHA {sha!r}: expected 40 lowercase hex characters. "
            "If it is the `sha:` recorded in .agents-cli/extensions.yaml (or "
            "agents-cli-extensions.yaml), fix it or remove and re-add the extension."
        )
    cache = git_cache_root()
    cache.mkdir(parents=True, exist_ok=True)
    repo_dir = cache / git_cache_dir_name(ref.upstream, ref.url)
    url = _clone_url(ref)

    # Lazy: the loader imports this module on every command, and only a checkout locks.
    from filelock import FileLock, Timeout

    # The cache is shared across processes and checkout mutates a single working
    # tree, so serialize all git operations on this repo with a per-repo lock.
    try:
        lock = FileLock(
            str(cache / f"{repo_dir.name}.lock"),
            timeout=_CACHE_LOCK_TIMEOUT_SECONDS,
        )
        with lock:
            return _checkout_locked(repo_dir, url, ref.upstream, sha)
    except Timeout as e:
        raise ResolverError(
            f"timed out waiting for the extension cache lock for {ref.upstream}; "
            "another agents-cli process may be resolving extensions."
        ) from e
    except (ToolNotFoundError, ToolNotExecutableError) as e:
        raise ResolverError(str(e)) from e


def _clone(repo_dir: Path, url: str, repo: str) -> None:
    """Clone ``url`` into ``repo_dir``, fetching as little as possible.

    Only the pinned commit is ever checked out, so the default branch's file
    contents are pure waste: ``--no-checkout`` skips materializing them and
    ``--filter=blob:none`` skips downloading them, leaving git to fetch blobs
    lazily for the commit that is actually wanted.

    ``--depth=1`` is deliberately not used. The caller checks out a SHA anywhere
    in the history of a branch or tag, which a shallow clone does not hold.
    """
    base = ["clone", "--quiet", "--no-checkout"]
    res = run_git(*base, "--filter=blob:none", "--", url, str(repo_dir))
    if res.returncode == 0:
        return

    # A server that does not set uploadpack.allowFilter needs no handling here:
    # measured against git 2.51, the client warns ("filtering not recognized by
    # server, ignoring") and completes a full clone, exit 0. What does fail is a
    # client older than the flag (git < 2.19), which rejects it as an unknown
    # option — so retry without it rather than breaking `extension add` outright.
    logging.debug("Blobless clone of %s failed, retrying in full: %s", repo, res.stderr)
    shutil.rmtree(repo_dir, ignore_errors=True)
    res = run_git(*base, "--", url, str(repo_dir))
    if res.returncode != 0:
        raise ResolverError(f"git clone failed for {repo}: {res.stderr.strip()}")


def _checkout_locked(repo_dir: Path, url: str, repo: str, sha: str) -> Path:
    if not (repo_dir / ".git").exists():
        _clone(repo_dir, url, repo)
    # A failed fetch leaves the refs of the last one, which still came from the
    # repo, so a pin already in the cache syncs offline.
    fetch = run_git(
        "-C",
        str(repo_dir),
        "fetch",
        "--quiet",
        "--prune",
        "--",
        "origin",
        *BRANCH_AND_TAG_REFSPECS,
    )
    # GitHub serves any commit in a repo's fork network from that repo's URL,
    # so a SHA that fetches and checks out is no proof the repo contains it.
    if not is_commit_on_branch_or_tag(repo_dir, sha):
        if fetch.returncode != 0:
            raise ResolverError(
                f"could not fetch {repo}{_git_reason(fetch)}, and commit {sha} is not "
                "on a branch or tag fetched before; check your network and git access."
            )
        raise ResolverError(
            f"commit {sha} is not on any branch or tag of {repo}, so it may come "
            "from a fork. Pin a branch, a tag, or a commit on one of them."
        )
    checkout = run_git("-C", str(repo_dir), "checkout", "--quiet", sha)
    if checkout.returncode != 0:
        raise ResolverError(f"git checkout {sha} failed: {checkout.stderr.strip()}")
    return repo_dir


def _first_party_source(checkout: Path, ref: ExtensionRef, sha: str) -> Path:
    """Find the extension directory for ``ref.selector`` under extensions/."""
    sub = _inside(checkout, f"extensions/{ref.selector}")
    if (sub / EXTENSION_FILE).exists():
        return sub
    template = _inside(checkout, f"extensions/{ref.selector}/{TEMPLATE_DIR}")
    if (template / EXTENSION_FILE).exists():
        return template
    pin = f" --ref {ref.ref}" if ref.ref else ""
    nested = sorted(
        manifest.parent.relative_to(checkout / "extensions").as_posix()
        for manifest in sub.rglob(EXTENSION_FILE)
    )
    if nested:
        commands = "\n".join(
            f"  agents-cli extension add {path.split('/', 1)[0]}#{path}{pin}"
            for path in nested
        )
        raise ResolverError(
            f"{ref.selector!r} has no {EXTENSION_FILE} in extensions/{ref.selector}/ "
            f"or its {TEMPLATE_DIR}/ at {sha}. Install one of the extensions found under "
            f"it instead:\n{commands}"
        )
    raise ResolverError(
        f"no first-party extension {ref.selector!r} in {ref.upstream} at {ref.ref or sha}. "
        f"Check the name, or move it to the extensions repo with "
        f"`agents-cli extension update`."
    )


def _vendor(
    ref: ExtensionRef,
    sha: str,
    sub: Path,
    source_root: Path,
    dest_root: Path,
    *,
    name: str | None,
) -> tuple[str, Path]:
    """Copy a fetched extension folder into ``dest_root`` and stamp it with ``sha``."""
    # The selected folder's own name, like a local@ copy; a nested selector is a path.
    fallback = PurePosixPath(ref.selector).name if ref.selector else None
    spec_name = _extension_name_from_dir(sub, fallback or ref.upstream.split("/")[-1])
    resolved_name = validate_extension_name(name if name is not None else spec_name)
    extension_dir = dest_root / resolved_name
    _replace_tree(sub, extension_dir, _SourceExclusions(sub, None), source_root)
    _write_stamp(extension_dir, sha)
    return resolved_name, extension_dir
