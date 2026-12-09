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

"""Shared CLI release constants and version-cap helpers."""

from __future__ import annotations

from packaging.version import InvalidVersion, Version

from google.agents.cli._git import github_path

FIRST_PARTY_ORG = "google"
AGENTS_CLI_REPO = f"{FIRST_PARTY_ORG}/agents-cli"
EXTENSIONS_REPO = f"{FIRST_PARTY_ORG}/agents-cli-extensions"
CLI_RELEASE_REPOS = frozenset({AGENTS_CLI_REPO, EXTENSIONS_REPO})

# Never recorded as a pin; git rejects it as a ref name, so it can't shadow a ref.
LATEST = ":latest"


def url_tracks_cli_releases(repo_url: str) -> bool:
    """Whether ``repo_url`` names a repo released in lockstep with agents-cli.

    Accepts any scheme: this recognizes a repo URL rather than trusting it.
    """
    repo = github_path(repo_url)
    return repo is not None and repo.lower() in CLI_RELEASE_REPOS


def release_cap(version: str | None) -> Version | None:
    """Return ``Version(version)`` for a published release, or None for dev/unknown builds."""
    # Source/editable checkouts report 0.0.0 (UNKNOWN_VERSION) or a dev release.
    if not version or version == "0.0.0":
        return None
    try:
        parsed = Version(version)
    except InvalidVersion:
        return None
    return None if parsed.is_devrelease else parsed
