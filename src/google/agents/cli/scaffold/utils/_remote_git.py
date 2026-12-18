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

from __future__ import annotations

import logging
import pathlib
import shlex
import subprocess
from dataclasses import dataclass
from typing import Literal

from packaging.version import InvalidVersion, Version

from google.agents.cli._fs import delete_folder
from google.agents.cli._git import (
    is_commit_on_branch_or_tag,
    is_commit_sha,
    is_option_like,
    parse_ls_remote_ref,
    parse_ls_remote_release_tags,
    run_git,
)
from google.agents.cli._releases import (
    LATEST,
    release_cap,
    url_tracks_cli_releases,
)

_FIRST_RELEASE_WITH_SHA_PIN = Version("1.18.0")
# Gate manifest SHA-pin enforcement off until `scaffold upgrade --to` and
# follow-up fixes land; `base_template_sha` is still recorded in manifests.
ENFORCE_SHA_PIN = False


class TemplatePinError(RuntimeError):
    """Raised when a remote template's pinned commit or tag fails verification."""


@dataclass(frozen=True)
class ResolvedTargetRef:
    """Resolved remote template git ref and its commit SHA.

    Attributes:
        ref: Normalized branch name, tag name, or 40-character commit SHA.
        sha: Resolved 40-character commit SHA (equal to ``ref`` when ``kind == "sha"``).
        kind: Whether ``ref`` resolved as a ``"branch"``, ``"tag"``, or ``"sha"``.
    """

    ref: str
    sha: str
    kind: Literal["branch", "tag", "sha"]


def supports_sha_pin(version: str) -> bool:
    """Return True if agents-cli ``version`` verifies remote template SHA pins."""
    try:
        return Version(version) >= _FIRST_RELEASE_WITH_SHA_PIN
    except InvalidVersion:
        return False


def clone_branch_or_tag(
    repo_url: str,
    git_ref: str,
    repo_path: pathlib.Path,
) -> str:
    """Shallow-clone git_ref and return the checked-out 40-char HEAD SHA."""
    clone_args = [
        "clone",
        "--depth",
        "1",
        "--single-branch",
        "--branch",
        git_ref,
        "--",
        repo_url,
        str(repo_path),
    ]
    logging.debug(
        "Attempting to clone remote template with Git: %s",
        shlex.join(["git", *clone_args]),
    )
    result = run_git(*clone_args)

    if result.returncode != 0:
        if "Remote branch" in result.stderr or "not found" in result.stderr:
            logging.debug(
                "Clone with --single-branch failed, retrying without it "
                "(git_ref '%s' is likely a tag)",
                git_ref,
            )
            retry_args = [
                "clone",
                "--depth",
                "1",
                "--branch",
                git_ref,
                "--",
                repo_url,
                str(repo_path),
            ]
            retry = run_git(*retry_args)
            if retry.returncode != 0:
                raise subprocess.CalledProcessError(
                    retry.returncode, ["git", *retry_args], retry.stdout, retry.stderr
                )
            logging.debug("Git clone successful (without --single-branch).")
        else:
            raise subprocess.CalledProcessError(
                result.returncode, ["git", *clone_args], result.stdout, result.stderr
            )
    else:
        logging.debug("Git clone successful.")

    return _rev_parse_head(repo_path, repo_url)


def clone_pinned_sha(
    repo_url: str,
    git_ref: str,
    target_sha: str,
    repo_path: pathlib.Path,
) -> str:
    """Clone repo_url and check out target_sha only if a branch or tag reaches it.

    Tags must still match target_sha (branches may advance); ambiguous branch+tag refs
    fail. Returns the verified HEAD SHA; raises TemplatePinError on pin/trust failures.
    """
    if not is_commit_sha(target_sha):
        raise TemplatePinError(
            f"Invalid pinned commit SHA {target_sha!r} for {repo_url}: "
            "expected a 40-character lowercase hexadecimal SHA."
        )
    if is_option_like(git_ref):
        raise TemplatePinError(
            f"Invalid git ref {git_ref!r}: pass a branch, tag, or commit, "
            "which cannot start with '-'."
        )
    if is_commit_sha(git_ref) and git_ref != target_sha:
        raise TemplatePinError(
            f"Template ref {git_ref} conflicts with pinned commit {target_sha}."
        )

    preferred_branch: str | None = None
    if not is_commit_sha(git_ref):
        resolved = _inspect_remote_ref_for_pin(repo_url, git_ref, target_sha)
        if resolved is not None:
            remote_sha, kind = resolved
            if remote_sha == target_sha:
                head = clone_branch_or_tag(repo_url, git_ref, repo_path)
                if head == target_sha:
                    return head
                if kind == "tag":
                    raise _moved_tag_error(repo_url, git_ref, head, target_sha)
                delete_folder(repo_path)
            if kind == "branch":
                preferred_branch = git_ref

    return _clone_historical_pinned_sha(
        repo_url,
        git_ref,
        target_sha,
        repo_path,
        preferred_branch=preferred_branch,
    )


def resolve_upgrade_template_sha(
    repo_url: str,
    git_ref: str,
    pinned_sha: str,
) -> str | None:
    """Return ``pinned_sha`` for a commit or unmoved tag, or ``None`` for a branch so upgrade advances."""
    if not is_commit_sha(pinned_sha):
        raise TemplatePinError(
            f"Invalid base_template_sha {pinned_sha!r} in agents-cli-manifest.yaml: "
            "expected a 40-character lowercase hexadecimal SHA."
        )
    if is_option_like(git_ref):
        raise TemplatePinError(
            f"Invalid git ref {git_ref!r}: pass a branch, tag, or commit, "
            "which cannot start with '-'."
        )
    if is_commit_sha(git_ref):
        if git_ref != pinned_sha:
            raise TemplatePinError(
                f"Template ref {git_ref} conflicts with pinned base_template_sha "
                f"{pinned_sha}."
            )
        return pinned_sha

    resolved = _inspect_remote_ref(repo_url, git_ref)
    if resolved is None:
        raise TemplatePinError(
            f"Ref '{git_ref}' was not found as a branch or tag in {repo_url}. "
            "Update base_template in agents-cli-manifest.yaml to an existing "
            "branch, tag, or commit."
        )

    remote_sha, kind = resolved
    if kind == "ambiguous":
        raise TemplatePinError(
            f"Ref '{git_ref}' exists as both a branch and a tag in {repo_url}. "
            "Refusing to resolve an ambiguous ref; pin a 40-character commit SHA "
            "in base_template or remove the conflicting branch or tag."
        )
    if kind == "branch":
        return None
    if remote_sha != pinned_sha:
        raise TemplatePinError(
            f"Tag '{git_ref}' in {repo_url} now points to {remote_sha}, not the "
            f"pinned commit {pinned_sha}. Refusing to upgrade across a moved tag; "
            "if the change is expected, update base_template_sha in "
            "agents-cli-manifest.yaml."
        )
    return pinned_sha


def resolve_target_template_ref(
    repo_url: str,
    target: str,
    running_version: str | None = None,
) -> ResolvedTargetRef:
    """Resolve a branch, tag, 40-char SHA, or ``:latest`` in ``repo_url``.

    For CLI-tracked repos, ``:latest`` is capped at ``running_version`` when it is
    a published release (leaving it uncapped when ``None``, ``"0.0.0"``, dev, or
    unparseable). 40-char SHAs are accepted without querying the remote. Raises
    ``TemplatePinError`` on failure.
    """
    ref = target.strip()
    if not ref:
        raise TemplatePinError(
            f"Empty target ref: pass a branch, tag, commit SHA, or {LATEST} to --to."
        )
    if ref == LATEST:
        return _resolve_latest_release_target(repo_url, running_version=running_version)
    if is_option_like(ref):
        raise TemplatePinError(
            f"Invalid git ref {ref!r}: pass a branch, tag, or commit, "
            "which cannot start with '-'."
        )
    if is_commit_sha(ref):
        return ResolvedTargetRef(ref=ref, sha=ref, kind="sha")

    resolved = _inspect_remote_ref(repo_url, ref)
    if resolved is None:
        raise TemplatePinError(
            f"Ref '{ref}' was not found as a branch or tag in {repo_url}. "
            f"Pass an existing branch, tag, commit SHA, or {LATEST} to --to."
        )

    remote_sha, kind = resolved
    if kind == "ambiguous":
        raise TemplatePinError(
            f"Ref '{ref}' exists as both a branch and a tag in {repo_url}. "
            "Refusing to resolve an ambiguous ref; pass a 40-character commit SHA "
            "to --to or remove the conflicting branch or tag."
        )
    return ResolvedTargetRef(ref=ref, sha=remote_sha, kind=kind)


def _inspect_remote_ref_for_pin(
    repo_url: str,
    git_ref: str,
    target_sha: str,
) -> tuple[str, Literal["branch", "tag"]] | None:
    args, result = _ls_remote_ref(repo_url, git_ref)
    if result.returncode != 0:
        raise subprocess.CalledProcessError(
            result.returncode, ["git", *args], result.stdout, result.stderr
        )

    resolved = parse_ls_remote_ref(result.stdout, git_ref)
    if resolved is None:
        return None

    remote_sha, kind = resolved
    if kind == "ambiguous":
        raise _ambiguous_ref_error(repo_url, git_ref)
    if kind == "tag" and remote_sha != target_sha:
        raise _moved_tag_error(repo_url, git_ref, remote_sha, target_sha)
    return remote_sha, kind


def _clone_historical_pinned_sha(
    repo_url: str,
    git_ref: str,
    target_sha: str,
    repo_path: pathlib.Path,
    preferred_branch: str | None = None,
) -> str:
    _clone_no_checkout(repo_url, repo_path, branch=preferred_branch)
    # GitHub serves any commit in a repo's fork network from that repo's URL,
    # so fetching a SHA is no proof the repo itself contains it.
    found = is_commit_on_branch_or_tag(repo_path, target_sha)
    if not found and preferred_branch is not None:
        # Target may still live on another branch or tag after a force-push.
        delete_folder(repo_path)
        _clone_no_checkout(repo_url, repo_path)
        found = is_commit_on_branch_or_tag(repo_path, target_sha)

    if not found:
        raise TemplatePinError(
            f"Commit {target_sha} is not on any branch or tag of {repo_url}, "
            "so it may come from a fork. Pin a branch, a tag, or a commit on one of them."
        )

    if not is_commit_sha(git_ref):
        _check_tag_matches_pin(repo_path, repo_url, git_ref, target_sha)

    checkout = run_git("-C", str(repo_path), "checkout", "--quiet", target_sha)
    if checkout.returncode != 0:
        raise TemplatePinError(
            f"Could not check out commit {target_sha} in {repo_url}: "
            f"{checkout.stderr.strip()}"
        )

    head = _rev_parse_head(repo_path, repo_url)
    if head != target_sha:
        raise TemplatePinError(
            f"Checked out {head} instead of expected commit {target_sha} in {repo_url}."
        )
    return head


def _clone_no_checkout(
    repo_url: str,
    repo_path: pathlib.Path,
    branch: str | None = None,
) -> None:
    # Pin --origin so clone.defaultRemoteName in ~/.gitconfig cannot move refs off refs/remotes/origin/*.
    base = ["clone", "--quiet", "--no-checkout", "--origin", "origin"]
    if branch is not None:
        base.extend(["--single-branch", "--branch", branch, "--no-tags"])

    for filter_flag in ("--filter=tree:0", "--filter=blob:none"):
        args = [*base, filter_flag, "--", repo_url, str(repo_path)]
        logging.debug(
            "Cloning remote template without checkout: %s",
            shlex.join(["git", *args]),
        )
        res = run_git(*args)
        if res.returncode == 0:
            return
        # Older git clients or hosts may reject tree:0 or partial-clone filters altogether.
        logging.debug(
            "Partial clone (%s) of %s failed, retrying: %s",
            filter_flag,
            repo_url,
            res.stderr.strip(),
        )
        delete_folder(repo_path)

    full_args = [*base, "--", repo_url, str(repo_path)]
    logging.debug(
        "Cloning remote template without checkout: %s",
        shlex.join(["git", *full_args]),
    )
    res = run_git(*full_args)
    if res.returncode != 0:
        raise subprocess.CalledProcessError(
            res.returncode, ["git", *full_args], res.stdout, res.stderr
        )


def _check_tag_matches_pin(
    repo_path: pathlib.Path,
    repo_url: str,
    git_ref: str,
    target_sha: str,
) -> None:
    """Reject moved tags and ambiguous branch+tag refs; allow branches to advance."""
    branch_sha = _rev_parse_commit(repo_path, f"refs/remotes/origin/{git_ref}")
    tag_sha = _rev_parse_commit(repo_path, f"refs/tags/{git_ref}")
    if branch_sha is not None and tag_sha is not None:
        raise _ambiguous_ref_error(repo_url, git_ref)
    if tag_sha is not None and tag_sha != target_sha:
        raise _moved_tag_error(repo_url, git_ref, tag_sha, target_sha)


def _ambiguous_ref_error(repo_url: str, git_ref: str) -> TemplatePinError:
    return TemplatePinError(
        f"Ref '{git_ref}' exists as both a branch and a tag in {repo_url}. "
        "Refusing to trust an ambiguous ref; pin a 40-character commit SHA "
        "in base_template or remove the conflicting branch or tag."
    )


def _moved_tag_error(
    repo_url: str, git_ref: str, actual_sha: str, target_sha: str
) -> TemplatePinError:
    return TemplatePinError(
        f"Tag '{git_ref}' in {repo_url} now points to {actual_sha}, not the pinned "
        f"commit {target_sha}. If the tag moved intentionally, update "
        "base_template_sha in agents-cli-manifest.yaml."
    )


def _rev_parse_commit(repo_path: pathlib.Path, ref: str) -> str | None:
    result = run_git(
        "-C",
        str(repo_path),
        "rev-parse",
        "--verify",
        "--quiet",
        f"{ref}^{{commit}}",
    )
    if result.returncode != 0:
        return None
    sha = result.stdout.strip()
    return sha if is_commit_sha(sha) else None


def _rev_parse_head(repo_path: pathlib.Path, repo_url: str) -> str:
    result = run_git("-C", str(repo_path), "rev-parse", "HEAD")
    sha = result.stdout.strip()
    if result.returncode != 0 or not is_commit_sha(sha):
        detail = result.stderr.strip() or f"unexpected output {sha!r}"
        raise RuntimeError(
            f"Could not determine checked-out commit SHA for {repo_url}: {detail}"
        )
    return sha


def _resolve_latest_release_target(
    repo_url: str, running_version: str | None
) -> ResolvedTargetRef:
    result = run_git(
        "ls-remote", "--heads", "--tags", "--", repo_url, "refs/heads/v*", "refs/tags/v*"
    )
    if result.returncode != 0:
        raise TemplatePinError(
            f"Could not list release tags of {repo_url}: {result.stderr.strip()}"
        )
    newest_allowed = (
        release_cap(running_version) if url_tracks_cli_releases(repo_url) else None
    )
    include_prereleases = newest_allowed is not None and newest_allowed.is_prerelease
    tags = parse_ls_remote_release_tags(
        result.stdout, include_prereleases=include_prereleases
    )
    if not tags:
        raise TemplatePinError(
            f"{repo_url} has no release tags (vX.Y.Z); pass a branch, tag, or "
            "commit SHA to --to instead."
        )
    eligible = [
        tag for tag in tags if newest_allowed is None or Version(tag) <= newest_allowed
    ]
    if not eligible:
        raise TemplatePinError(
            f"{repo_url} has no release tag at or below agents-cli {running_version}; "
            "upgrade agents-cli or pass a specific branch, tag, or commit SHA to --to."
        )
    picked = max(eligible, key=Version)
    resolved = parse_ls_remote_ref(result.stdout, picked)
    if resolved is None or resolved[1] == "branch":
        raise TemplatePinError(
            f"Could not resolve commit SHA for release tag '{picked}' in {repo_url}."
        )
    remote_sha, kind = resolved
    if kind == "ambiguous":
        raise TemplatePinError(
            f"Ref '{picked}' exists as both a branch and a tag in {repo_url}. "
            "Refusing to resolve an ambiguous ref; pass a 40-character commit SHA "
            "to --to or remove the conflicting branch or tag."
        )
    for_cli = f" for agents-cli {running_version}" if newest_allowed is not None else ""
    logging.info("Using %s, the newest release of %s%s.", picked, repo_url, for_cli)
    return ResolvedTargetRef(ref=picked, sha=remote_sha, kind="tag")


def _inspect_remote_ref(
    repo_url: str, git_ref: str
) -> tuple[str, Literal["branch", "tag", "ambiguous"]] | None:
    _args, result = _ls_remote_ref(repo_url, git_ref)
    if result.returncode != 0:
        raise TemplatePinError(
            f"Could not inspect {repo_url} for ref '{git_ref}': {result.stderr.strip()}"
        )
    return parse_ls_remote_ref(result.stdout, git_ref)


def _ls_remote_ref(
    repo_url: str,
    git_ref: str,
) -> tuple[list[str], subprocess.CompletedProcess[str]]:
    args = [
        "ls-remote",
        "--heads",
        "--tags",
        "--",
        repo_url,
        f"refs/heads/{git_ref}",
        f"refs/tags/{git_ref}",
        f"refs/tags/{git_ref}^{{}}",
    ]
    return args, run_git(*args)
