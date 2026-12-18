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

"""Which source answers an agent's traces (routes 7, 8, 8b and 8c): the owner's hook or core's.

A row the person has from an extension carries its `target` (and `fleet`), which the
UI sends back. Such a row's traces come from that extension's traces hook only, so
core's catalog command never runs for it and a refusal keeps the hook's own words.
Any other agent reads core's `deployments trace(s)`. The outline and step routes (8b, 8c) read
route 8's document the same way and slice it.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Any

from google.agents.cli._json_output import ErrorCode
from google.agents.cli.deployments._gcp import DEPLOYMENT_NOT_FOUND_CODE
from google.agents.cli.hub.api import (
    CLI_ERROR_STATUS,
    TRACE_BUSY_ERROR_CODE,
    TRACE_BUSY_RETRY_AFTER_MS,
    TRACE_QUOTA_RETRY_AFTER_MS,
    ApiRequest,
    ApiResponse,
    cli_error_code,
    cli_response,
    error_response,
)
from google.agents.cli.hub.freshness import Freshness
from google.agents.cli.hub.record_check import is_extension_target
from google.agents.cli.hub.runner import (
    CommandRunner,
    ExtensionScope,
    ParamError,
)

# Only these extension refusal codes pass the hook's own words through on exit 0.
_EXTENSION_REFUSAL_CODES = frozenset({ErrorCode.FORBIDDEN, ErrorCode.NOT_FOUND})
_FAILED = "The traces could not be read. Try again in a moment."
_TIMED_OUT = "Reading the traces took too long. Try again in a moment."

__all__ = [
    "TRACE_BUSY_ERROR_CODE",
    "TRACE_BUSY_RETRY_AFTER_MS",
    "TRACE_QUOTA_RETRY_AFTER_MS",
    "atif_flags",
    "local_env_read",
    "traces_response",
]


def _missing_catalog_trace_list(agent: str, env: str, reason: str) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "schema": "trace-list/v1",
        "agent": agent,
        "source": "cloud_trace",
        "content_captured": False,
        "bigquery_provisioned": False,
        "traces": [],
        "notes": [reason],
    }
    if env:
        doc["env"] = env
    return doc


def traces_response(
    request: ApiRequest,
    agent: str,
    *,
    core: list[str],
    owner: list[str],
    freshness: Freshness,
    max_cache_bytes: int = 0,
    refresh_args: Sequence[str] = (),
    derive: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    core_runner: CommandRunner | None = None,
    missing_catalog_env: str | None = None,
    local_missing_trace_id: str | None = None,
) -> ApiResponse:
    """`core` (the `deployments` args) or, for an extension row, `owner` (the `hub traces` args).

    With `derive` (an outline or a step range) the read is route 8's, and its document, kept
    like route 8's, is passed through `derive`. `refresh_args` go to a core command on
    `?refresh=1`; an extension's hook has no such flag. `core_runner` wraps only uncached core
    reads (cache hits and extension hooks bypass it). Cloud Trace quota or concurrency busy
    errors return HTTP 429 (`rate_limited`) with `retry_after_ms`; when `missing_catalog_env`
    is set (route 7 trace lists), missing-catalog errors return HTTP 200 with an empty
    `trace-list/v1` and note.
    """
    target = request.query.get("target", [""])[0]
    plan = request.agent_plan(agent)
    is_extension = is_extension_target(target)
    if is_extension:
        plan = replace(plan, scope=ExtensionScope.USER)
        flags = request.query_flags(("target",), ("fleet",))
        args = ["hub", "traces", "--agent", agent, *flags, *owner, "--json"]
    else:
        args = core
    res = request.read_cli(
        args,
        freshness,
        plan=plan,
        runner=None if is_extension else core_runner,
        max_cache_bytes=max_cache_bytes,
        refresh_args=() if is_extension else refresh_args,
    )
    if res.timed_out:
        return cli_response(args, res, include_command=False, timeout_message=_TIMED_OUT)
    if res.returncode != 0:
        if is_extension:
            return error_response(502, "command_failed", _FAILED)
        code = cli_error_code(res)
        if missing_catalog_env is not None and code == DEPLOYMENT_NOT_FOUND_CODE:
            return ApiResponse(
                200,
                _missing_catalog_trace_list(
                    agent, missing_catalog_env, res.error or _FAILED
                ),
            )
        if local_missing_trace_id is not None and code == DEPLOYMENT_NOT_FOUND_CODE:
            return error_response(
                404,
                ErrorCode.NOT_FOUND,
                f"Trace '{local_missing_trace_id}' not found in the local agent_events files.",
            )
        return cli_response(args, res, include_command=False, fallback_message=_FAILED)
    payload: Any = res.payload
    if is_extension and isinstance(payload, dict) and "error" in payload:
        err = payload["error"]
        code = err.get("code") if isinstance(err, dict) else None
        mapped = (
            CLI_ERROR_STATUS.get(code)
            if isinstance(code, str) and code in _EXTENSION_REFUSAL_CODES
            else None
        )
        if mapped is None:
            return error_response(502, "command_failed", _FAILED)
        return error_response(mapped.status, mapped.code, str(err.get("message", "")))
    if derive is not None and isinstance(payload, dict):
        payload = derive(payload)
    return ApiResponse(200, payload)


def atif_flags(request: ApiRequest) -> list[str]:
    """`--atif 1|2` from the `atif` query key (routes 7 and 8): which ATIF the person asks for.

    Without the key the command's default applies (ATIF 2.0; pass `atif=1` for 1.8 fallback).
    """
    value = request.query.get("atif", [""])[0]
    if value and value not in ("1", "2"):
        raise ParamError("atif must be 1 or 2.")
    return ["--atif", value] if value else []


def local_env_read(request: ApiRequest) -> tuple[bool, ApiResponse | None]:
    """Whether the read is of `env=local`, and the refusal when this hub has no local disk to read."""
    from google.agents.cli.deployments._local_traces import LOCAL_ENV

    if request.query.get("env", [""])[0] != LOCAL_ENV:
        return False, None
    if request.context.host != "local":
        return True, error_response(
            400, "bad_param", "Local traces are read only on a local hub."
        )
    return True, None
