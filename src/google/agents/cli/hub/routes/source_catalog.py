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

"""GET /api/v1/sources/{source}/catalog: lazy source measure discovery (`source-catalog/v1`)."""

from __future__ import annotations

import time
from collections.abc import Sequence

from google.agents.cli.extension._shared_sets import extension_set
from google.agents.cli.hub.api import ApiRequest, ApiResponse, Route, error_response
from google.agents.cli.hub.contracts.sources import SourceScope
from google.agents.cli.hub.freshness import CATALOG
from google.agents.cli.hub.runner import CliResult, ParamError, RunPlan, name_param
from google.agents.cli.hub.sources.query import (
    SourceNotFoundError,
    collect_source_catalog,
    default_provider_registry,
)

FRESHNESS = CATALOG.lasting(60)


def get_source_catalog(request: ApiRequest) -> ApiResponse:
    """Return `source-catalog/v1` for `{source}` with zero boot-time subprocess work."""
    source = name_param(request.params["source"], "source")
    project = request.query_name("project")
    catalog_project = request.query_name("catalog_project")
    scope = SourceScope(
        project=project,
        catalog_projects=(catalog_project,) if catalog_project else (),
    )
    argv: list[str] = ["sources", "catalog", "--source", source]
    if project is not None:
        argv.extend(["--project", project])
    if catalog_project is not None:
        argv.extend(["--catalog-project", catalog_project])
    fleet_plan = request.context.fleet_plan()

    def _run(args: Sequence[str], plan: RunPlan) -> CliResult:
        del args, plan
        specs = extension_set(None, request.context.user_config_dir).extensions
        registry = default_provider_registry(
            cwd=request.context.project_dir, extensions=specs
        )
        try:
            doc = collect_source_catalog(source, scope=scope, registry=registry)
        except SourceNotFoundError as exc:
            return CliResult(1, error_code="not_found", error=str(exc))
        except ValueError as exc:
            return CliResult(1, error_code="bad_param", error=str(exc))
        return CliResult(0, payload=doc)

    started = time.monotonic()
    result = request.context.cache.get_read(
        _run,
        argv,
        fleet_plan,
        FRESHNESS.ttl_seconds,
        stale_seconds=FRESHNESS.stale_seconds,
        refresh=request.is_refresh,
    )
    request.note_usage(["sources", "catalog"], result.returncode, started)
    if result.returncode == 0:
        return ApiResponse(200, result.payload)
    if result.error_code == "not_found":
        return error_response(404, "not_found", result.error)
    raise ParamError(result.error)


ROUTE = Route("GET", "/sources/{source}/catalog", get_source_catalog, warm=False)
