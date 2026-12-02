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

from google.agents.cli._fs import delete_folder
from google.agents.cli._git import is_commit_on_branch_or_tag, is_commit_sha, run_git


class TemplatePinError(RuntimeError):
    """Raised when a remote template's pinned commit or tag fails verification."""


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
    if is_commit_sha(git_ref) and git_ref != target_sha:
        raise TemplatePinError(
            f"Template ref {git_ref} conflicts with pinned commit {target_sha}."
        )

    _clone_no_checkout(repo_url, repo_path)

    # GitHub serves any commit in a repo's fork network from that repo's URL,
    # so fetching a SHA is no proof the repo itself contains it.
    if not is_commit_on_branch_or_tag(repo_path, target_sha):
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


def _clone_no_checkout(repo_url: str, repo_path: pathlib.Path) -> None:
    # Pin --origin so clone.defaultRemoteName in ~/.gitconfig cannot move refs off refs/remotes/origin/*.
    base = ["clone", "--quiet", "--no-checkout", "--origin", "origin"]
    filtered_args = [*base, "--filter=blob:none", "--", repo_url, str(repo_path)]
    logging.debug(
        "Cloning remote template without checkout: %s",
        shlex.join(["git", *filtered_args]),
    )
    res = run_git(*filtered_args)
    if res.returncode == 0:
        return

    # Older git clients (< 2.19) reject --filter=blob:none; retry with a full clone.
    logging.debug(
        "Blobless clone of %s failed, retrying in full: %s", repo_url, res.stderr.strip()
    )
    delete_folder(repo_path)
    full_args = [*base, "--", repo_url, str(repo_path)]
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
        raise TemplatePinError(
            f"Ref '{git_ref}' exists as both a branch and a tag in {repo_url}. "
            "Refusing to trust an ambiguous ref; pin a 40-character commit SHA "
            "in base_template or remove the conflicting branch or tag."
        )
    if tag_sha is not None and tag_sha != target_sha:
        raise TemplatePinError(
            f"Tag '{git_ref}' in {repo_url} now points to {tag_sha}, not the pinned "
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
