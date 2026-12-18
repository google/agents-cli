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

"""GET /api/v1/info: the handshake, as `hub-info/v1`.

Wraps `agents-cli info --json` and adds the hub's own API versions.

The output changes only with the CLI (this process's own install) and the
installed extensions, so the hub keeps it for the life of the process, per
person, and runs the command again when the project manifest or an extension
file changes, or on `?refresh=1`. Hub children skip the installed-skills query
(`AGENTS_CLI_NO_UPDATE_CHECK`).
"""

from __future__ import annotations

from pathlib import Path

from google.agents.cli._defaults import DEFAULT_REGION
from google.agents.cli._environments import environment_tiers_payload
from google.agents.cli._project import (
    EXTENSIONS_RELPATH,
    LEGACY_MANIFEST_FILENAME,
    MANIFEST_RELPATH,
    find_project_root,
)
from google.agents.cli._targets import target_capabilities_payload
from google.agents.cli._telemetry import CONFIG_FILENAME, get_telemetry_status
from google.agents.cli.extension._manifest import EXTENSIONS_FILE
from google.agents.cli.extension._paths import vendored_extensions_dir
from google.agents.cli.extension._spec import EXTENSION_FILE
from google.agents.cli.extension._trust import (
    TRUST_POLICY_FILE,
    trust_policy_document,
)
from google.agents.cli.hub.api import (
    CONTRACT_VERSION,
    MIN_CONTRACT_VERSION,
    ApiRequest,
    ApiResponse,
    Route,
    cli_response,
)
from google.agents.cli.hub.freshness import STATIC

# A day: in practice the life of the process, since extension changes miss the cache.
FRESHNESS = STATIC
COMMAND = ("info", "--json")
HUB_INFO_SCHEMA = "hub-info/v1"
MANIFEST_FILE = MANIFEST_RELPATH


def get_info(request: ApiRequest) -> ApiResponse:
    context = request.context
    plan = context.fleet_plan()
    result = request.read_cli(
        COMMAND,
        FRESHNESS,
        plan=plan,
        cache_variant=_fingerprint(context.user_config_dir, find_project_root(plan.cwd)),
    )
    response = cli_response(COMMAND, result)
    if response.status != 200:
        return response
    cli_body = response.body
    if isinstance(cli_body, dict):
        cli_body = dict(cli_body)
        # Hub children skip `npx skills list` (AGENTS_CLI_NO_UPDATE_CHECK=1), so omit the
        # resulting `null` rather than contradicting `agents-cli info --json`.
        if cli_body.get("installed_skills") is None:
            cli_body.pop("installed_skills", None)
        # Hub children force AGENTS_CLI_TELEMETRY=0 to skip spawning telemetry workers, so
        # report the hub process's real user telemetry setting instead of the child override.
        if "telemetry_enabled" in cli_body:
            telemetry_status = get_telemetry_status(
                config_path=context.user_config_dir / CONFIG_FILENAME
            )
            cli_body["telemetry_enabled"] = telemetry_status.enabled
            if "telemetry_source" in cli_body:
                cli_body["telemetry_source"] = telemetry_status.source
    return ApiResponse(
        200,
        {
            "schema": HUB_INFO_SCHEMA,
            "api_version": "v1",
            "contract_version": CONTRACT_VERSION,
            "min_contract_version": MIN_CONTRACT_VERSION,
            "default_region": DEFAULT_REGION,
            "trust_policy": trust_policy_document(context.user_config_dir),
            "cli": cli_body,
            "targets": target_capabilities_payload(),
            "environments": environment_tiers_payload(),
        },
    )


def _fingerprint(user_root: Path, project_root: Path | None) -> str:
    """Size and mtime of the project manifest and every extension file `info` reads."""
    parts: list[str] = []
    for root in (user_root, project_root):
        if root is None:
            continue
        files = [
            root / MANIFEST_RELPATH,
            root / LEGACY_MANIFEST_FILENAME,
            root / EXTENSIONS_RELPATH,
            root / EXTENSIONS_FILE,
            root / EXTENSION_FILE,
        ]
        if root == user_root:
            files.append(root / TRUST_POLICY_FILE)
        vendored = vendored_extensions_dir(root)
        if vendored.is_dir():
            files += sorted(d / EXTENSION_FILE for d in vendored.iterdir())
        for path in files:
            try:
                stat = path.stat()
            except OSError:
                continue
            parts.append(f"{path}:{stat.st_size}:{stat.st_mtime_ns}")
    return "|".join(parts)


ROUTE = Route("GET", "/info", get_info)
