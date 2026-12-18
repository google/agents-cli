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

"""Parse extension references for `agents-cli extension add`."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path, PureWindowsPath
from typing import Literal, TypeAlias
from urllib.parse import urlsplit

from packaging.specifiers import InvalidSpecifier, Specifier
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from google.agents.cli._fs import stays_inside
from google.agents.cli._git import GIT_SCP_RE, github_path, is_commit_sha
from google.agents.cli._releases import (
    AGENTS_CLI_REPO,
    CLI_RELEASE_REPOS,
    FIRST_PARTY_ORG,
    LATEST,
    url_tracks_cli_releases,
)

# Installed without a trust prompt.
_VERIFIED_REPOS = frozenset({"google/adk-recipes", *CLI_RELEASE_REPOS})

FIRST_PARTY_REPO = AGENTS_CLI_REPO

# Built-in public first-party extensions. Internal-only extensions attach dynamically
# when `_internal` is bundled.
PUBLIC_FIRST_PARTY_EXTENSIONS: frozenset[str] = frozenset({"claude", "langchain"})


def first_party_extensions() -> frozenset[str]:
    """Return known first-party extension shorthands for this build."""
    from google.agents.cli._internal_loader import load_internal

    internal = load_internal()
    if internal is None:
        return PUBLIC_FIRST_PARTY_EXTENSIONS
    return PUBLIC_FIRST_PARTY_EXTENSIONS | internal.first_party_extensions()


def first_party_extension_aliases() -> Mapping[str, str]:
    """Return legacy first-party extension aliases mapped to their canonical name."""
    from google.agents.cli._internal_loader import load_internal

    internal = load_internal()
    if internal is None:
        return {}
    return dict(internal.first_party_extension_aliases())


def bundled_first_party_extensions() -> frozenset[str]:
    """First-party extensions materialized from this build's bundled directory."""
    from google.agents.cli._internal_loader import load_internal

    internal = load_internal()
    if internal is None:
        return frozenset()
    return frozenset(internal.first_party_extensions())


def is_bundled_first_party_name(selector: str | None) -> bool:
    """Return True when ``selector`` (or its canonical alias) is bundled locally."""
    if not selector:
        return False
    canonical = first_party_extension_aliases().get(selector, selector)
    return canonical in bundled_first_party_extensions()


# "verified" is a repo in `_VERIFIED_REPOS` or a package in `_VERIFIED_PACKAGES`,
# "first_party" any other repo in the `google` GitHub org.
Tier: TypeAlias = Literal["verified", "first_party", "third_party"]

# Recorded as the ref of an extension added without one.
UNPINNED_REF = "HEAD"

# Schemes an extension may be cloned from: the set `--agent` already accepts for
# a template repo (scaffold/utils/remote_template.py), plus ssh://, which is how
# a self-hosted host is usually reached, and file://, for a bare repo on a shared
# mount — `local@` copies a working tree and cannot pin a commit against one.
# `git://` is left out deliberately: it is unauthenticated, and an extension's
# commands run arbitrary code on the machine that installs it.
GIT_URL_SCHEMES = ("https", "http", "ssh", "file")

LOCAL_PREFIX = "local@"
PYPI_PREFIX = "pypi@"
_EXTENSIONS_PACKAGE = "google-agents-cli-extensions"
# Normalized PyPI project names installed without a trust prompt, only from
# public PyPI (see `_trust.is_verified`). List only names Google already owns:
# anyone can register a free name and be trusted.
_VERIFIED_PACKAGES = frozenset({_EXTENSIONS_PACKAGE})
# https://packaging.python.org/en/latest/specifications/name-normalization/
PACKAGE_NAME_RE = re.compile(r"[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?")
# Checked after leading `==` is split off; `^!` allows mid-string epochs (`1!2.0`).
_SPECIFIER_RE = re.compile(r"^!|[<>=~,*]")
_PYPI_RANGE_EXAMPLE = f"e.g. '{PYPI_PREFIX}acme-extensions>=1.2,<2'"
_GIT_RANGE_HINT = "join versions and conditions with ',', e.g. '1.9' or '>=1.9,<2'"
# Matches `1`, `1.*`, `1.9`, `1.9.*`, `1.9.2` (not `1.9.2.*` or `v1.9`).
_BARE_VERSION_RE = re.compile(r"[0-9]+(\.[0-9]+(\.[0-9]+|\.\*)?|\.\*)?")
_VERSION_RANGE_RE = re.compile(r"~=|===?|!=|<=?|>=?")

_SCHEME_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]+)://")
# Host-prefixed shorthand like `github.com/org/repo` (not a local path).
_HOST_PREFIX_RE = re.compile(r"^[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+/")


class RefParseError(Exception):
    """Raised when an extension reference cannot be parsed."""


@dataclass(frozen=True)
class ExtensionRef:
    raw: str
    kind: str  # "first_party" | "github" | "git" | "local" | "pypi"
    tier: Tier
    # The org/repo of a git ref, the package name of a pypi ref, or a local path.
    upstream: str
    # Clone URL, set when the ref was given as one. Otherwise the ref names a
    # repo on github.com and the resolver builds the URL from it.
    url: str | None
    selector: str | None
    ref: str | None
    # `pin_ref` resolves this into `ref`.
    version_range: str | None


def _split_selector(value: str) -> tuple[str, str | None]:
    if "#" in value:
        base, selector = value.split("#", 1)
        if selector:
            _check_selector(selector)
        return base, (selector or None)
    return value, None


def _check_selector(selector: str) -> None:
    """Reject a selector that would point outside the source it selects from.

    The resolver joins the selector onto the checkout with pathlib, where an
    absolute selector replaces the checkout entirely and `..` climbs out of it.
    Either would vendor a directory the ref's kind, pin and trust decision do not
    describe: `langchain#/tmp/x` would install /tmp/x as verified, unprompted.
    """
    if not stays_inside(selector):
        raise RefParseError(
            f"invalid extension selector {selector!r}: use a relative path inside "
            "the source, with '/' separators and no '..', e.g. 'soc2' or "
            "'extensions/soc2'."
        )


def _as_git_url(base: str) -> str | None:
    """Return ``base`` unchanged if it is a clonable git URL, else None.

    A string carrying a scheme git cannot clone is an error rather than a None,
    so that `ftp://host/org/repo` is reported as a bad scheme instead of falling
    through and being read as the `org/repo` shorthand `ftp:/host/org`.
    """
    scheme = _SCHEME_RE.match(base)
    if scheme is not None:
        if scheme.group(1).lower() not in GIT_URL_SCHEMES:
            raise RefParseError(
                f"unsupported scheme in {base!r}: use "
                f"{', '.join(s + '://' for s in GIT_URL_SCHEMES)}, a 'git@host:org/repo' "
                "URL, an 'org/repo' shorthand, or 'local@<path>'."
            )
        return base
    return base if GIT_SCP_RE.match(base) else None


def _repo_identity(url: str) -> str:
    """Return an ``org/repo`` label for a clone URL.

    Used for messages, for the vendored directory's fallback name and for the
    readable part of the cache directory. The clone itself always uses the URL
    as given, so nothing here has to round-trip.
    """
    scp = GIT_SCP_RE.match(url)
    path = scp.group("path") if scp is not None else urlsplit(url).path
    parts = [p for p in path.split("/") if p]
    if not parts:
        raise RefParseError(f"no repository path in {url!r}.")
    if parts[-1].endswith(".git"):
        parts[-1] = parts[-1].removesuffix(".git")
    if not parts[-1]:
        raise RefParseError(f"no repository name in {url!r}.")
    return "/".join(parts[-2:])


def _looks_like_local_path(base: str) -> bool:
    """Return True when ``base`` is unambiguously a local filesystem path."""
    if base in (".", "..", "~"):
        return True
    if base.startswith(("/", "./", "../", "~/")) or base.endswith("/"):
        return True
    if "\\" in base:
        return True
    if PureWindowsPath(base).drive:
        return True
    if base.count("/") <= 1 or _HOST_PREFIX_RE.match(base):
        return False
    # Known multi-segment GitHub repo subpaths (e.g. `google/agents-cli/extensions/...`)
    # are deprecated remote template/extension specs, not local filesystem paths.
    org_repo = "/".join(base.split("/")[:2]).lower()
    return org_repo not in CLI_RELEASE_REPOS


def parse_ref(raw: str, *, ref_override: str | None = None) -> ExtensionRef:
    """Parse an extension reference string into a structured ExtensionRef.

    Supported forms:
      - ``soc2``                            shorthand for google/agents-cli
      - ``acme/acli-extensions``            any org/repo on github.com
      - ``acme/acli-extensions#soc2``       org/repo with extension selector
      - ``https://git.example.com/acme/acli-extensions``   any git host
      - ``git@git.example.com:acme/acli-extensions``       the same, over ssh
      - ``local@../my-extension``           local path
      - ``pypi@acme-extensions==1.2.0#core/soc2``  a wheel on a Python package
        index, with an optional version or version range and extension selector
      - pass ``ref_override`` to pin a literal branch, tag, SHA, or ``:latest``
        (a version or version range for pypi@)
    """
    raw = (raw or "").strip()
    if not raw:
        raise RefParseError("empty extension reference.")

    if is_pypi_reference(raw):
        return _parse_pypi(PYPI_PREFIX + raw[len(PYPI_PREFIX) :], ref_override)

    if is_local_reference(raw):
        path_part, selector = _split_selector(raw[len(LOCAL_PREFIX) :])
        if not path_part:
            raise RefParseError(f"local reference missing a path: {raw!r}.")
        if path_part == "~" or path_part.startswith(("~/", "~\\")):
            try:
                local_path = str(Path(path_part).expanduser())
            except RuntimeError as exc:
                raise RefParseError(
                    f"could not expand home directory in {raw!r}: {exc}"
                ) from exc
        else:
            local_path = path_part
        return ExtensionRef(
            raw=raw,
            kind="local",
            tier="third_party",
            upstream=local_path,
            url=None,
            selector=selector,
            ref=ref_override,
            version_range=None,
        )

    return _parse_repo(raw, ref_override)


def _parse_repo(raw: str, ref_override: str | None) -> ExtensionRef:
    if ref_override is not None and is_commit_sha(ref_override.strip()):
        ref_override = ref_override.strip()

    pre_selector = raw.split("#", 1)[0].strip()
    # Check git URLs before local paths so `file:///...` and `https://a/b/c` stay git refs,
    # and check local paths before validating `#selector` so Windows paths like `D:\repo#ext\sub`
    # still surface the `local@` hint.
    url = _as_git_url(pre_selector)
    if url is not None:
        _, selector = _split_selector(raw)
        return ExtensionRef(
            raw=raw,
            kind="git",
            tier=_tier(_github_repo(url)),
            upstream=_repo_identity(url),
            url=url,
            selector=selector,
            ref=ref_override,
            version_range=None,
        )

    if _looks_like_local_path(pre_selector):
        raise RefParseError(
            f"{raw!r} looks like a local path, not a GitHub 'owner/repo' shorthand. "
            f"Did you mean 'local@{raw}'?"
        )

    base, selector = _split_selector(raw)

    if "/" in base:
        return ExtensionRef(
            raw=raw,
            kind="github",
            tier=_tier(base),
            upstream=base,
            url=None,
            selector=selector,
            ref=ref_override,
            version_range=None,
        )

    # Shorthand: a bare name selects that extension from `AGENTS_CLI_REPO`
    # (google/agents-cli). The name becomes the selector, so it
    # needs the same check: `..` or `C:\tmp\evil` has no `/` to make it a repo.
    # Checked even when a `#selector` replaces it, so a junk name is not
    # silently recorded as a verified source.
    _check_selector(base)
    return ExtensionRef(
        raw=raw,
        kind="first_party",
        tier="verified",
        upstream=AGENTS_CLI_REPO,
        url=None,
        selector=selector or base,
        ref=ref_override,
        version_range=None,
    )


def parse_version_ref(raw: str, *, version: str) -> ExtensionRef:
    """Parse ``raw`` for ``--version`` (a version, version range, or ``:latest``)."""
    base = parse_ref(raw)
    if base.kind in ("pypi", "local"):
        raise RefParseError(f"version range {version!r} applies only to git extensions.")
    if version.strip() == LATEST:
        return replace(base, ref=LATEST)
    return with_version_range(base, version)


def parse_update_ref(
    raw: str, *, to: str, version_range: str | None = None
) -> ExtensionRef:
    """Parse ``raw`` for ``--to``, reading version-shaped git targets as ranges."""
    base = parse_ref(raw)
    stripped = to.strip()
    if stripped == LATEST and version_range is not None:
        return with_version_range(base, version_range, latest=True)
    if stripped == LATEST:
        return parse_ref(raw, ref_override=LATEST)
    if base.kind in ("pypi", "local"):
        return parse_ref(raw, ref_override=to)
    if is_commit_sha(stripped):
        return replace(base, ref=stripped)
    conditions = _split_range_conditions(to)
    if conditions is not None and any(_is_range_condition(c) for c in conditions):
        return replace(
            base,
            version_range=_parse_version_range(
                to, [_as_specifier(c) for c in conditions], hint=_GIT_RANGE_HINT
            ),
        )
    return replace(base, ref=to)


def with_version_range(
    ref: ExtensionRef, version_range: str, latest: bool = False
) -> ExtensionRef:
    if ref.kind in ("pypi", "local"):
        raise RefParseError(
            f"version range {version_range!r} applies only to git extensions."
        )
    conditions = _split_range_conditions(version_range)
    if conditions is None:
        raise RefParseError(
            f"invalid version range {version_range!r}: {_GIT_RANGE_HINT}."
        )
    return replace(
        ref,
        ref=LATEST if latest else None,
        version_range=_parse_version_range(
            version_range,
            [_as_specifier(c) for c in conditions],
            hint=_GIT_RANGE_HINT,
        ),
    )


def _split_range_conditions(raw: str) -> list[str] | None:
    value = raw.strip()
    # A SHA can be all digits, which would read as a version.
    if is_commit_sha(value):
        return None
    return [condition.strip() for condition in value.split(",")]


def _is_range_condition(condition: str) -> bool:
    return bool(
        _BARE_VERSION_RE.fullmatch(condition)
        or _VERSION_RANGE_RE.match(condition)
        or (
            _BARE_VERSION_RE.match(condition)
            and (
                _VERSION_RANGE_RE.search(condition)
                or any(ch.isspace() for ch in condition)
            )
        )
    )


def _as_specifier(condition: str) -> str:
    if not _BARE_VERSION_RE.fullmatch(condition):
        return condition
    if condition.endswith(".*") or condition.count(".") == 2:
        return f"=={condition}"
    return f"=={condition}.*"


def is_pypi_reference(raw: str) -> bool:
    """Whether ``raw`` is a ``pypi@`` reference, in any letter case."""
    raw = raw.strip()
    # `pypi@host:org/repo` is an ssh clone URL for a user named pypi.
    scp = GIT_SCP_RE.match(raw)
    if scp is not None and "/" in scp.group("path"):
        return False
    return raw[: len(PYPI_PREFIX)].lower() == PYPI_PREFIX


def is_local_reference(raw: str) -> bool:
    return raw.strip().startswith(LOCAL_PREFIX)


def strip_pin(value: str) -> str:
    """Return a --to or --ref value without surrounding spaces or a leading `==`."""
    return value.strip().removeprefix("==").strip()


def _parse_pypi(raw: str, ref_override: str | None) -> ExtensionRef:
    # Checked once stripped: " /etc" passes as a relative path until its space goes.
    spec, _, selector = raw[len(PYPI_PREFIX) :].partition("#")
    selector = selector.strip() or None
    if selector is not None:
        _check_selector(selector)
    if selector is not None and _VERSION_RANGE_RE.search(selector):
        raise RefParseError(
            f"version after the selector in {raw!r}: write it before '#', e.g. "
            f"'{PYPI_PREFIX}acme-extensions==1.2.0#core/soc2'."
        )
    package, constraint = _split_package_spec(raw, spec)
    version, version_range = _pypi_pin(constraint, example=_PYPI_RANGE_EXAMPLE)
    if version is not None and not _is_version(version):
        raise RefParseError(
            f"invalid version {version!r} in {raw!r}: pin a version with '==' or "
            f"a version range, {_PYPI_RANGE_EXAMPLE}."
        )
    if ref_override is not None and ref_override.strip() == LATEST:
        version = LATEST
    elif ref_override is not None:
        # Not checked as a Version: sync passes the recorded sha256 here.
        version, version_range = _pypi_pin(ref_override, example="e.g. '>=1.2,<2'")
        if version == LATEST:
            raise RefParseError(
                f"invalid version {ref_override!r}: pass {LATEST!r} without '=='."
            )
    return ExtensionRef(
        # Rebuilt with any --ref/--to pin, since it is recorded as the source.
        raw=pypi_source(package, version, selector)
        if version_range is None
        else _pypi_raw(package, version_range, selector),
        kind="pypi",
        tier="verified"
        if canonicalize_name(package) in _VERIFIED_PACKAGES
        else "third_party",
        upstream=package,
        url=None,
        selector=selector,
        ref=version,
        version_range=version_range,
    )


def _split_package_spec(raw: str, spec: str) -> tuple[str, str]:
    """Split ``package>=1.2,<2`` into the checked package and its constraint."""
    start = _VERSION_RANGE_RE.search(spec)
    end = start.start() if start else len(spec)
    package, constraint = spec[:end].strip(), spec[end:].strip()
    example = f"e.g. '{PYPI_PREFIX}acme-extensions==1.2.0'"
    if not package:
        raise RefParseError(f"no package name in {raw!r}: {example}.")
    if "[" in package:
        raise RefParseError(
            f"extras are not supported in {raw!r}: drop the '[...]', {example}."
        )
    if constraint and not strip_pin(constraint):
        raise RefParseError(f"no version after '==' in {raw!r}: {example}.")
    if _SPECIFIER_RE.search(package):
        raise RefParseError(
            f"unsupported version in {raw!r}: pin a version with '==' or a version "
            f"range, {_PYPI_RANGE_EXAMPLE}."
        )
    if not PACKAGE_NAME_RE.fullmatch(package):
        raise RefParseError(
            f"invalid package name {package!r} in {raw!r}: use a PyPI project "
            f"name, {example}."
        )
    return package, constraint


def _pypi_pin(value: str, *, example: str) -> tuple[str | None, str | None]:
    """Return ``(version, None)`` for an exact pin, else ``(None, version_range)``."""
    version = strip_pin(value)
    if not _SPECIFIER_RE.search(version):
        return version or None, None
    raw = value.strip()
    conditions = [_as_pypi_specifier(condition.strip()) for condition in raw.split(",")]
    return None, _parse_version_range(
        raw, conditions, hint=f"join conditions with ',', {example}"
    )


def _as_pypi_specifier(condition: str) -> str:
    if condition.endswith(".*") and _BARE_VERSION_RE.fullmatch(condition):
        return f"=={condition}"
    return condition


def _parse_version_range(raw: str, conditions: list[str], *, hint: str) -> str:
    try:
        # Parsing each condition catches empty ones (`1.9,`) that SpecifierSet skips.
        return ",".join(str(Specifier(condition)) for condition in conditions)
    except InvalidSpecifier as e:
        raise RefParseError(f"invalid version range {raw!r}: {hint}.") from e


def _is_version(value: str) -> bool:
    try:
        Version(value)
    except InvalidVersion:
        return False
    return True


def pypi_source(package: str, version: str | None, selector: str | None) -> str:
    return _pypi_raw(package, f"=={version}" if version else "", selector)


def _pypi_raw(package: str, constraint: str, selector: str | None) -> str:
    return f"{PYPI_PREFIX}{package}{constraint}{f'#{selector}' if selector else ''}"


def tracks_cli_releases(ref: ExtensionRef) -> bool:
    """Whether ``ref`` installs from a repo or PyPI package released with agents-cli."""
    if ref.kind == "pypi":
        return canonicalize_name(ref.upstream) == _EXTENSIONS_PACKAGE
    if ref.kind == "first_party":
        return True
    if ref.kind == "github":
        return ref.upstream.lower() in CLI_RELEASE_REPOS
    if ref.kind == "git" and ref.url is not None:
        return url_tracks_cli_releases(ref.url)
    return False


def _github_repo(url: str) -> str | None:
    """Return ``org/repo`` if ``url`` clones a github.com repo over https or ssh."""
    # Plain http could be tampered with, so it never names a trusted repo.
    if GIT_SCP_RE.match(url) is None and urlsplit(url).scheme.lower() not in (
        "https",
        "ssh",
    ):
        return None
    return github_path(url)


def _tier(repo: str | None) -> Tier:
    """Classify a github.com ``org/repo`` (None for any other source)."""
    if repo is None:
        return "third_party"
    repo = repo.lower()
    if repo in _VERIFIED_REPOS:
        return "verified"
    if repo.partition("/")[0] == FIRST_PARTY_ORG:
        return "first_party"
    return "third_party"
