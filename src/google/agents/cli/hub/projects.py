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

"""The Google Cloud projects the signed-in person can choose, as `hub-projects/v1`.

Cloud Resource Manager's `projects:search` lists the active projects the person
may see, read with their own credentials: on a local hub their user ADC, on the
team instance the token they signed in with. Nothing is billed to a project, as
no project is chosen yet. The home projects in hub.yaml come first, marked
`saved`, so the one ACC reads now is always on the list, even when the search
fails or the person lacks `resourcemanager.projects.get` on it.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from typing import Any

PROJECTS_SCHEMA = "hub-projects/v1"
SEARCH_URL = "https://cloudresourcemanager.googleapis.com/v3/projects:search"
DEFAULT_LIMIT = 20
MAX_LIMIT = 50
# What a typed filter keeps: the characters project ids and display names share.
_FILTER_CHARS = re.compile(r"[^A-Za-z0-9_.:-]+")

# (url, params) -> (status, JSON body); the command passes an authorized session's GET.
Search = Callable[[str, dict[str, Any]], tuple[int, Any]]


def search_query(text: str) -> str:
    """The `projects:search` query for what the person typed: active projects whose id or name holds it."""
    words = [w for w in _FILTER_CHARS.split(text.strip()) if w]
    if not words:
        return "state:ACTIVE"
    needle = "*".join(words)
    return f"state:ACTIVE AND (id:*{needle}* OR displayName:*{needle}*)"


def _matches(project: str, text: str) -> bool:
    words = [w.lower() for w in _FILTER_CHARS.split(text.strip()) if w]
    return all(w in project.lower() for w in words)


def _error_note(status: int, body: Any) -> str:
    message = ""
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        message = str(body["error"].get("message") or "")
    detail = f": {message}" if message else ""
    return f"Couldn't list your Google Cloud projects (HTTP {status}){detail}"


def list_projects(
    search: Search | None,
    homes: Sequence[str],
    *,
    pinned: Sequence[str] = (),
    recent: Sequence[str] = (),
    suggested: Sequence[str] = (),
    query: str = "",
    limit: int = DEFAULT_LIMIT,
    notes: Sequence[str] = (),
) -> dict[str, Any]:
    """The `hub-projects/v1` document: active, pinned, recent, and suggested projects first, then CRM search.

    `search` is None when the person is not signed in; `notes` then says why.
    """
    limit = max(1, min(limit, MAX_LIMIT))
    out_notes = list(notes)
    home_set = set(homes)
    pinned_set = set(pinned)
    recent_set = set(recent)
    suggested_set = set(suggested)

    rows_by_id: dict[str, dict[str, Any]] = {}
    rows: list[dict[str, Any]] = []
    for p in dict.fromkeys([*homes, *pinned, *recent, *suggested]):
        if not _matches(p, query):
            continue
        row: dict[str, Any] = {
            "project_id": p,
            "name": p,
            "saved": p in home_set or p in pinned_set or p in recent_set,
        }
        if p in pinned_set:
            row["pinned"] = True
        if p in recent_set:
            row["recent"] = True
        if p in suggested_set:
            row["suggested"] = True
        rows_by_id[p] = row
        rows.append(row)

    truncated = False
    if search is not None:
        status, body = search(
            SEARCH_URL, {"query": search_query(query), "pageSize": limit}
        )
        if status == 200 and isinstance(body, dict):
            for project in body.get("projects") or []:
                if not isinstance(project, dict):
                    continue
                project_id = project.get("projectId")
                if not isinstance(project_id, str):
                    continue
                name = project.get("displayName")
                if project_id in rows_by_id:
                    if (
                        isinstance(name, str)
                        and name
                        and rows_by_id[project_id]["name"] == project_id
                    ):
                        rows_by_id[project_id]["name"] = name
                    continue
                row = {
                    "project_id": project_id,
                    "name": name if isinstance(name, str) and name else project_id,
                    "saved": False,
                }
                rows_by_id[project_id] = row
                rows.append(row)
            truncated = bool(body.get("nextPageToken"))
        else:
            out_notes.append(_error_note(status, body))
    if len(rows) > limit:
        rows, truncated = rows[:limit], True
    return {
        "schema": PROJECTS_SCHEMA,
        "query": query,
        "projects": rows,
        "truncated": truncated,
        "notes": out_notes,
    }
