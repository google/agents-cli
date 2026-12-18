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

"""Who the hub reads as on this machine, as `hub-session/v1` (route 3).

`agents-cli hub session --json` prints this, and `GET /api/v1/session` runs
that command. The team instance (`host: remote`, IAP) answers from its own
sign-in instead, so this module only builds the local session.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from google.agents.cli._activity import acc_auto_start_in
from google.agents.cli._credentials import LocalCredentials
from google.agents.cli._local_repos import read_hub_config
from google.agents.cli.extension._spec import ExtensionSpec
from google.agents.cli.hub.entries import (
    extension_entries,
    extension_hooks,
    extension_panels,
)

HUB_SESSION_SCHEMA = "hub-session/v1"


def local_session(
    credentials: LocalCredentials,
    user_config_dir: Path,
    specs: Sequence[ExtensionSpec] = (),
) -> dict[str, Any]:
    """The `hub-session/v1` document for the person signed in on this machine.

    `specs` are the user-scope extensions, whose manifests name the nav entries and the hooks.
    """
    notes: list[str] = []
    config = read_hub_config(user_config_dir, notes)
    identity = credentials.identity()
    body: dict[str, Any] = {
        "schema": HUB_SESSION_SCHEMA,
        "host": "local",
        "signed_in": identity.signed_in,
        "credential_source": identity.source,
        "catalog_projects": list(config.projects),
        # Locally the person may write; remote hosts set cloud_writes to False.
        "capabilities": {"cloud_writes": True},
        "activity": {"auto_start": acc_auto_start_in(user_config_dir)},
        "extension_entries": extension_entries(specs),
        "extension_hooks": extension_hooks(specs),
        "extension_panels": extension_panels(specs),
        "notes": [*identity.notes, *notes],
    }
    if config.pinned_projects:
        body["pinned_projects"] = list(config.pinned_projects)
    if config.recent_projects:
        body["recent_projects"] = list(config.recent_projects)
    if identity.email:
        body["email"] = identity.email
    return body
