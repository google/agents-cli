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

"""Checks and shared helpers for invoking git.

A value read from a project file or typed by the user can reach git as an
option (e.g. ``--upload-pack=<cmd>``, which runs a command). Callers check
values with these before building a git command, and also put ``--`` before
positional arguments where the git subcommand accepts it.
"""

import os
import re
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from google.agents.cli._runner import run_resolved

# Only a full 40-char SHA is unambiguous. A short/partial hex string could
# instead be a branch or tag named like hex (e.g. "cafe123").
_COMMIT_SHA_RE = re.compile(r"[0-9a-f]{40}")
_RELEASE_TAG_RE = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+(?:(?P<pre>a|b|rc)[0-9]+)?")
# scp-style, as offered by most hosts' "clone with SSH" button: git@host:org/repo.
GIT_SCP_RE = re.compile(r"^[A-Za-z0-9._-]+@(?P<host>[A-Za-z0-9._-]+):(?P<path>.+)$")

# Only branches and tags vouch for a pinned commit: GitHub also advertises
# refs/pull/*, which anyone can point at a commit in their fork.
BRANCH_AND_TAG_REFSPECS = (
    "+refs/heads/*:refs/remotes/origin/*",
    "+refs/tags/*:refs/tags/*",
)
BRANCH_AND_TAG_REF_PREFIXES = ("refs/remotes/origin", "refs/tags")


def is_commit_sha(value: str) -> bool:
    """True for a full 40-char lowercase hex commit SHA."""
    # fullmatch, not match with "$": "$" also matches before a trailing newline.
    return bool(_COMMIT_SHA_RE.fullmatch(value))


def is_release_tag(ref: str | None) -> bool:
    """True for an exact ``vX.Y.Z`` or ``vX.Y.Z{a|b|rc}N`` release tag."""
    return ref is not None and _RELEASE_TAG_RE.fullmatch(ref) is not None


def is_option_like(value: str) -> bool:
    """True when git would read ``value`` as an option rather than an operand.

    No valid git ref name starts with "-".
    """
    return value.startswith("-")


def run_git(
    *args: str,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run git with captured UTF-8 output and terminal prompts disabled."""
    merged_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})}
    return run_resolved(
        ["git", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=merged_env,
    )


def is_commit_on_branch_or_tag(repo_dir: Path | str, sha: str) -> bool:
    """True when ``sha`` is reachable from a fetched branch or tag of ``repo_dir``."""
    result = run_git(
        "-C",
        str(repo_dir),
        "for-each-ref",
        "--count=1",
        "--format=%(refname)",
        "--contains",
        sha,
        "--",
        *BRANCH_AND_TAG_REF_PREFIXES,
    )
    # git exits non-zero for a commit the repo doesn't hold.
    return result.returncode == 0 and bool(result.stdout.strip())


def parse_ls_remote_ref(
    stdout: str, ref: str
) -> tuple[str, Literal["branch", "tag", "ambiguous"]] | None:
    """Match only ``refs/heads/<ref>`` or ``refs/tags/<ref>`` (preferring ``^{}``)."""
    branch_ref = f"refs/heads/{ref}"
    tag_ref = f"refs/tags/{ref}"
    peeled_tag_ref = f"{tag_ref}^{{}}"

    branch_sha: str | None = None
    tag_sha: str | None = None
    peeled_tag_sha: str | None = None

    for line in stdout.splitlines():
        sha, sep, name = line.partition("\t")
        if not sep or not is_commit_sha(sha):
            continue
        if name == branch_ref:
            branch_sha = sha
        elif name == peeled_tag_ref:
            peeled_tag_sha = sha
        elif name == tag_ref:
            tag_sha = sha

    resolved_tag = peeled_tag_sha or tag_sha
    if branch_sha is not None and resolved_tag is not None:
        return branch_sha, "ambiguous"
    if branch_sha is not None:
        return branch_sha, "branch"
    if resolved_tag is not None:
        return resolved_tag, "tag"
    return None


def parse_ls_remote_release_tags(
    stdout: str, *, include_prereleases: bool = False
) -> list[str]:
    """Return ``vX.Y.Z`` tag names from ``git ls-remote --tags`` output.

    Set ``include_prereleases=True`` to include ``vX.Y.Z{a|b|rc}N`` tags.
    """
    tags: list[str] = []
    for line in stdout.splitlines():
        _, sep, name = line.partition("\t")
        if not sep or not name.startswith("refs/tags/"):
            continue
        tag = name.removeprefix("refs/tags/")
        match = _RELEASE_TAG_RE.fullmatch(tag)
        if match is not None and (include_prereleases or match.group("pre") is None):
            tags.append(tag)
    return tags


def github_path(remote: str) -> str | None:
    """Return the path of a github.com URL or SCP remote, without ``.git``.

    For a clone remote that is ``org/repo``; a browse URL keeps the rest, such
    as ``org/repo/tree/main/docs``.
    """
    scp = GIT_SCP_RE.match(remote)
    if scp is not None:
        host, path = scp.group("host"), scp.group("path")
    else:
        parts = urlsplit(remote)
        host, path = parts.hostname or "", parts.path
    if host.lower().removeprefix("www.") != "github.com":
        return None
    return path.strip("/").removesuffix(".git")
