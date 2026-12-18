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

"""The `/api/v1` routes, one module each.

A route module defines `ROUTE = Route(method, path, handler)`. Modules are
found by listing this package, so a new route is a new file and nothing else.
The route table is `contracts/proposed-cli/api-v1-routes.md`.
"""

from __future__ import annotations

import importlib
import pkgutil

from google.agents.cli.hub.api import Route


def discover_routes() -> tuple[Route, ...]:
    """Every route in this package, in module-name order."""
    routes: list[Route] = []
    for info in sorted(pkgutil.iter_modules(__path__), key=lambda m: m.name):
        module = importlib.import_module(f"{__name__}.{info.name}")
        route = getattr(module, "ROUTE", None)
        if not isinstance(route, Route):
            raise TypeError(f"{module.__name__} must define ROUTE = Route(...)")
        routes.append(route)
    return tuple(routes)
