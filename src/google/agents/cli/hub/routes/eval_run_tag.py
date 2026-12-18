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

"""POST /api/v1/agents/{agent}/evals/runs/{run_id}/tags: attach or remove tags and links.

Wraps `agents-cli eval runs tag RUN_ID -C REPO [--tag K=V]... [--link N=URL]...
[--remove K]... --json`. Body: `{"tags"?: {K: V}, "links"?: {N: URL}, "remove"?: [K]}`.
Local hub only (`host: remote` answers `403 writes_refused`). Drops `EVAL_RUNS`
cache on success so `GET /evals/runs` and `GET /evals/runs/{run_id}` reflect the
updated labels immediately.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import click

from google.agents.cli.eval._labels import (
    LINK_PREFIX,
    validate_label_key,
    validate_label_value,
    validate_link_name,
    validate_link_url,
    validate_remove_keys,
)
from google.agents.cli.hub.api import (
    ApiRequest,
    ApiResponse,
    Route,
    cli_response,
    error_response,
)
from google.agents.cli.hub.runner import (
    ExtensionScope,
    ParamError,
    RunPlan,
    id_param,
    name_param,
)

_ALLOWED_FIELDS = frozenset({"tags", "links", "remove"})
_MAX_ENTRIES = 50


def post_eval_run_tags(request: ApiRequest) -> ApiResponse:
    refusal = request.refuse_writes()
    if refusal is not None:
        return refusal

    agent = name_param(request.params["agent"], "agent")
    run_id = id_param(request.params["run_id"], "run_id")
    body = request.json_body()
    tags, links, removals = _validate_body(body)

    located = request.run_cli_for_agent(agent, ("hub", "agents", "path", agent, "--json"))
    if located.status != 200:
        return located
    repo = located.body.get("path") if isinstance(located.body, dict) else None
    if not repo:
        return error_response(404, "not_found", f"No local repo for agent {agent}.")

    args: list[str] = ["eval", "runs", "tag", run_id, "-C", repo]
    for key, value in tags:
        args.extend(["--tag", f"{key}={value}"])
    for name, url in links:
        args.extend(["--link", f"{name}={url}"])
    for key in removals:
        args.extend(["--remove", key])
    args.append("--json")

    result = request.read_cli(args, plan=RunPlan(Path(repo), ExtensionScope.REPO))
    if result.timed_out or result.returncode != 0:
        return cli_response(
            args,
            result,
            command_label="agents-cli eval runs tag",
            usage_message="Invalid tag parameters.",
        )

    request.context.invalidate_write("eval-run-tag", agents=(agent,))
    return ApiResponse(200, result.payload)


def _validate_body(
    body: dict[str, Any],
) -> tuple[list[tuple[str, str]], list[tuple[str, str]], list[str]]:
    unknown = sorted(set(body) - _ALLOWED_FIELDS)
    if unknown:
        raise ParamError(f"Unknown field(s): {', '.join(unknown)}.")

    tags: list[tuple[str, str]] = []
    raw_tags = body.get("tags")
    if raw_tags is not None:
        if not isinstance(raw_tags, dict):
            raise ParamError("tags must be an object mapping tag keys to string values.")
        if len(raw_tags) > _MAX_ENTRIES:
            raise ParamError(f"tags must contain at most {_MAX_ENTRIES} entries.")
        for key, value in raw_tags.items():
            if not isinstance(key, str):
                raise ParamError(f"Invalid tag key {key!r}: must be a string.")
            if not isinstance(value, str):
                raise ParamError(f"Tag {key!r} value must be a string.")
            try:
                validate_label_key(key)
                if key.startswith(LINK_PREFIX):
                    validate_link_url(value, name=key[len(LINK_PREFIX) :])
                else:
                    validate_label_value(value, key=key)
            except click.ClickException as exc:
                raise ParamError(exc.message) from exc
            tags.append((key, value))

    links: list[tuple[str, str]] = []
    raw_links = body.get("links")
    if raw_links is not None:
        if not isinstance(raw_links, dict):
            raise ParamError(
                "links must be an object mapping link names to https:// URLs."
            )
        if len(raw_links) > _MAX_ENTRIES:
            raise ParamError(f"links must contain at most {_MAX_ENTRIES} entries.")
        for name, url in raw_links.items():
            if not isinstance(name, str):
                raise ParamError(f"Invalid link name {name!r}: must be a string.")
            if not isinstance(url, str):
                raise ParamError(f"Link {name!r} URL must be a string.")
            try:
                validate_link_name(name)
                validate_link_url(url, name=name)
            except click.ClickException as exc:
                raise ParamError(exc.message) from exc
            links.append((name, url))

    removals: list[str] = []
    raw_remove = body.get("remove")
    if raw_remove is not None:
        if not isinstance(raw_remove, list):
            raise ParamError("remove must be a list of tag or link.<name> keys.")
        if len(raw_remove) > _MAX_ENTRIES:
            raise ParamError(f"remove must contain at most {_MAX_ENTRIES} keys.")
        for key in raw_remove:
            if not isinstance(key, str):
                raise ParamError(f"Invalid remove key {key!r}: must be a string.")
        try:
            removals = validate_remove_keys(raw_remove)
        except click.ClickException as exc:
            raise ParamError(exc.message) from exc

    if not tags and not links and not removals:
        raise ParamError("Specify at least one entry in tags, links, or remove.")

    tag_keys = {key for key, _ in tags}
    link_keys = {f"{LINK_PREFIX}{name}" for name, _ in links}
    remove_keys = set(removals)
    overlapping_links = sorted(tag_keys & link_keys)
    if overlapping_links:
        raise ParamError(
            f"Conflicting key {overlapping_links[0]!r}: specify it in either tags or links, not both."
        )
    overlapping_removals = sorted((tag_keys | link_keys) & remove_keys)
    if overlapping_removals:
        raise ParamError(
            f"Conflicting key {overlapping_removals[0]!r}: cannot both set and remove the same key."
        )

    return tags, links, removals


ROUTE = Route("POST", "/agents/{agent}/evals/runs/{run_id}/tags", post_eval_run_tags)
