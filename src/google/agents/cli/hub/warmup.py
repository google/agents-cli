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

"""Declarative, bounded route warm-up shared by local startup and team sign-in (#1798).

Routes opt in with `Route(..., warm=True)` right next to their freshness declaration.
`RouteWarmer` discovers those routes, deduplicates in-flight warm-ups per
`(person, route)`, and caps concurrent reads at `DEFAULT_MAX_CONCURRENCY` so
warm-up does not spike Cloud Trace or Agent Registry quota.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from google.agents.cli._credentials import Person, acting_as
from google.agents.cli.extension._hub_hooks import has_hub_hook
from google.agents.cli.extension._shared_sets import extension_set, shared_extension_sets
from google.agents.cli.hub.api import ApiRequest, HubContext, Route
from google.agents.cli.hub.routes import discover_routes

logger = logging.getLogger(__name__)

# Concurrent warm-up reads per run; keeps startup and sign-in from spiking API quota.
DEFAULT_MAX_CONCURRENCY = 2
_BINDINGS_ROUTE_PATH = "/extensions/{extension}/bindings"
_EXT_PANEL_ROUTE_PATH = "/extensions/{extension}/panels/{panel_id}"


@dataclass(frozen=True)
class _WarmTarget:
    route: Route
    params: Mapping[str, str]
    path: str


def warm_routes(routes: Sequence[Route], *, host: str = "local") -> tuple[Route, ...]:
    """Every declaratively marked GET route to warm for `host`, in discovery order."""
    return tuple(
        route
        for route in routes
        if route.method == "GET"
        and route.warm
        and host in route.warm_hosts
        and "{" not in route.path
    )


def warm_paths(*, host: str = "local") -> tuple[str, ...]:
    """Paths of every declaratively marked warm route for `host`."""
    return tuple(route.path for route in warm_routes(discover_routes(), host=host))


def _query_map(route: Route) -> dict[str, list[str]]:
    query: dict[str, list[str]] = {}
    for key, value in route.warm_query:
        query.setdefault(key, []).append(value)
    return query


def _start_thread(work: Callable[[], None]) -> None:
    threading.Thread(target=work, name="hub-warm-up", daemon=True).start()


class RouteWarmer:
    """Runs declaratively marked warm routes with bounded concurrency and in-flight dedupe."""

    def __init__(
        self,
        context: HubContext,
        routes: Sequence[Route] | None = None,
        *,
        max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
    ) -> None:
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be at least 1")
        self._context = context
        self._routes = tuple(routes) if routes is not None else discover_routes()
        self._max_concurrency = max_concurrency
        self._lock = threading.Lock()
        self._in_flight: set[tuple[str, str]] = set()

    @property
    def routes(self) -> tuple[Route, ...]:
        """The marked warm routes that apply to this context's host."""
        return warm_routes(self._routes, host=self._context.host)

    def _extension_targets(self) -> tuple[_WarmTarget, ...]:
        """Warm targets for installed user-scope extension bindings and overview panels."""
        bindings_route = next(
            (
                r
                for r in self._routes
                if r.method == "GET" and r.path == _BINDINGS_ROUTE_PATH
            ),
            None,
        )
        panel_route = next(
            (
                r
                for r in self._routes
                if r.method == "GET" and r.path == _EXT_PANEL_ROUTE_PATH
            ),
            None,
        )
        if bindings_route is None and panel_route is None:
            return ()
        specs = extension_set(None, self._context.user_config_dir).extensions
        targets: list[_WarmTarget] = []
        seen: set[str] = set()
        for spec in specs:
            if spec.scope != "user":
                continue
            if bindings_route is not None and has_hub_hook(spec, ("bindings",)):
                path = f"/extensions/{spec.name}/bindings"
                if path not in seen:
                    seen.add(path)
                    targets.append(
                        _WarmTarget(bindings_route, {"extension": spec.name}, path)
                    )
            if (
                panel_route is not None
                and spec.static_panels
                and has_hub_hook(spec, ("panels",))
            ):
                for panel in spec.static_panels:
                    if panel.mode == "agent" or not panel.overview:
                        continue
                    path = f"/extensions/{spec.name}/panels/{panel.id}"
                    if path not in seen:
                        seen.add(path)
                        targets.append(
                            _WarmTarget(
                                panel_route,
                                {"extension": spec.name, "panel_id": panel.id},
                                path,
                            )
                        )
        return tuple(targets)

    def warm_sync(self, person: Person | None = None) -> None:
        """Warm every marked route for `person` (or local user), bounded to `max_concurrency`.

        Routes marked `warm_leader=True` (such as `/agents`, which populates
        `HubCache`'s fleet snapshot store) complete first so downstream warm routes
        (`/fleet/metrics`, `/signals`, extension bindings/overview panels) reuse the
        shared snapshot instead of repeating `agents_listing()`.
        """
        targets = tuple(_WarmTarget(route, {}, route.path) for route in self.routes)
        ext_targets = self._extension_targets()
        if not targets and not ext_targets:
            return
        leaders = tuple(t for t in targets if t.route.warm_leader)
        followers = tuple(t for t in targets if not t.route.warm_leader) + ext_targets
        if leaders:
            self._run_wave(leaders, person)
        if followers:
            self._run_wave(followers, person)

    def _run_wave(self, targets: tuple[_WarmTarget, ...], person: Person | None) -> None:
        if self._max_concurrency == 1 or len(targets) == 1:
            for target in targets:
                self._warm_one(target, person)
            return
        with ThreadPoolExecutor(
            max_workers=min(self._max_concurrency, len(targets)),
            thread_name_prefix="hub-warm",
        ) as pool:
            futures = [pool.submit(self._warm_one, target, person) for target in targets]
            for future in futures:
                future.result()

    def warm_async(
        self,
        person: Person | None = None,
        *,
        start: Callable[[Callable[[], None]], None] | None = None,
    ) -> None:
        """Start `warm_sync` in the background; never blocks the caller."""
        if not self.routes and not self._extension_targets():
            return
        launcher = start or _start_thread
        launcher(lambda: self.warm_sync(person))

    def _warm_one(self, target: _WarmTarget, person: Person | None) -> None:
        key = (person.email if person is not None else "", target.path)
        with self._lock:
            if key in self._in_flight:
                return
            self._in_flight.add(key)
        try:
            request = ApiRequest(
                self._context,
                params=target.params,
                query=_query_map(target.route),
            )
            if person is not None:
                with acting_as(person), shared_extension_sets():
                    target.route.handler(request)
            else:
                with shared_extension_sets():
                    target.route.handler(request)
        except Exception as e:  # The page's own read reports the failure.
            logger.warning("Warm read %s failed: %s", target.path, e)
        finally:
            with self._lock:
                self._in_flight.discard(key)
