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

"""GET /api/v1/extensions: the active extensions, grouped by where they come from (route 15).

`extensions` is what `agents-cli extension list --json` (`extension-list/v1`)
prints with user scope only: the extensions installed for the person. `repos`
adds one entry per local repo that has its own project-scope extensions; a repo
whose list could not be read has `error`. The team instance lists user scope only.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from google.agents.cli._local_repos import has_project_extensions, scan_local_workspace
from google.agents.cli.extension._trust import TRUST_POLICY_FILE
from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route, cli_response
from google.agents.cli.hub.brand import (
    extension_logo_url,
    load_extension_about,
    load_extension_logo,
)
from google.agents.cli.hub.freshness import CATALOG
from google.agents.cli.hub.runner import ExtensionScope, RunPlan

FRESHNESS = CATALOG
COMMAND = ("extension", "list", "--json")


def _attach_logos(rows: list[Any], extensions_dir: Path) -> list[dict[str, Any]]:
    """Attach same-origin `/brand/extensions/<name>/logo` URLs for extensions shipping `ui/logo.svg`."""
    out: list[dict[str, Any]] = []
    for raw in rows:
        if not isinstance(raw, dict):
            continue
        item = dict(raw)
        name = item.get("name")
        if isinstance(name, str) and name:
            ext_dir = extensions_dir / name
            if "logo" not in item:
                logo = load_extension_logo(ext_dir)
                if logo is not None:
                    item["logo"] = extension_logo_url(name, logo)
            if "about" not in item:
                about = load_extension_about(ext_dir)
                if about is not None:
                    item["about"] = about
        out.append(item)
    return out


def _trust_policy_fingerprint(user_root: Path) -> str:
    """Size and mtime of user `trust-policy.yaml` so tier changes invalidate the cache."""
    path = user_root / TRUST_POLICY_FILE
    try:
        stat = path.stat()
    except OSError:
        return ""
    return f"{path}:{stat.st_size}:{stat.st_mtime_ns}"


def get_extensions(request: ApiRequest) -> ApiResponse:
    context = request.context
    user = request.read_cli(
        COMMAND,
        FRESHNESS,
        plan=RunPlan(context.project_dir, ExtensionScope.USER),
        cache_variant=_trust_policy_fingerprint(context.user_config_dir),
    )
    if user.returncode != 0 or user.timed_out or context.host != "local":
        if user.returncode == 0 and not user.timed_out and isinstance(user.payload, dict):
            user_exts = _attach_logos(
                user.payload.get("extensions", []),
                context.user_config_dir / "extensions",
            )
            return ApiResponse(200, {**user.payload, "extensions": user_exts})
        return cli_response(COMMAND, user)
    repos: list[dict[str, Any]] = []
    cached_doc = (
        None
        if request.is_refresh
        else context.cache.peek_local_fleet_doc(context.project_dir)
    )
    if cached_doc is not None:
        local_map: dict[str, Path] = {}
        for row in cached_doc.get("rows", ()):
            if (
                isinstance(row, dict)
                and row.get("target") == "local"
                and row.get("agent")
                and row.get("repo")
            ):
                local_map.setdefault(str(row["agent"]), Path(str(row["repo"])))
        repo_items = sorted(local_map.items())
    else:
        repo_items = sorted(
            scan_local_workspace(context.project_dir, context.user_config_dir)
            .local_repos()
            .items()
        )
    for agent, repo in repo_items:
        if not has_project_extensions(repo):
            continue
        entry: dict[str, Any] = {"agent": agent, "repo": str(repo)}
        found = request.read_cli(
            COMMAND, FRESHNESS, plan=RunPlan(repo, ExtensionScope.REPO)
        )
        if found.returncode == 0 and isinstance(found.payload, dict):
            entry["extensions"] = _attach_logos(
                [
                    e
                    for e in found.payload.get("extensions", [])
                    if e.get("scope") == "project"
                ],
                repo / ".agents" / "extensions",
            )
        else:
            # One repo's failure must not hide the rest of the page.
            entry["error"] = found.error or "The command did not print a JSON object."
        repos.append(entry)
    user_exts = _attach_logos(
        user.payload.get("extensions", []),
        context.user_config_dir / "extensions",
    )
    return ApiResponse(200, {**user.payload, "extensions": user_exts, "repos": repos})


ROUTE = Route("GET", "/extensions", get_extensions)
