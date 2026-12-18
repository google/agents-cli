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

"""Child runtime entrypoint run inside each Python agent's environment.

Executed by `LocalRuntimeManager` as `uv run python <_bootstrap.py>`. Imports
zero `google.agents.cli` modules so the child needs only the agent's own
dependencies (`google-adk`, `fastapi`, `uvicorn`). Never instantiates ADK Web's
`DevServer` and never registers `/dev/*` routes.
"""

from __future__ import annotations

import hmac
import importlib
import importlib.util
import inspect
import logging
import os
import sys
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

RUNTIME_TOKEN_HEADER = b"x-acc-runtime-token"


def _truthy(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


class _RuntimeTokenASGIMiddleware:
    """Rejects requests and WebSockets without the per-session `X-ACC-Runtime-Token` header."""

    def __init__(self, app: Any, expected_token: str) -> None:
        self._app = app
        self._expected = expected_token.encode("utf-8")

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        kind = scope.get("type")
        if kind not in ("http", "websocket"):
            await self._app(scope, receive, send)
            return
        sent = b""
        for key, value in scope.get("headers") or ():
            if key.lower() == RUNTIME_TOKEN_HEADER:
                sent = value
                break
        if kind == "websocket" and not hmac.compare_digest(sent, self._expected):
            # ASGI answers a close before accept with HTTP 403.
            await send({"type": "websocket.close", "code": 1008})
            return
        if not hmac.compare_digest(sent, self._expected):
            body = b'{"detail":"Forbidden: missing or invalid runtime token"}'
            await send(
                {
                    "type": "http.response.start",
                    "status": 403,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode("ascii")),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return
        await self._app(scope, receive, send)


def _strip_wildcard_cors(app: Any) -> None:
    """Remove any `*` CORSMiddleware configured on a custom FastAPI app (L3)."""
    middlewares = getattr(app, "user_middleware", None)
    if not isinstance(middlewares, list):
        return
    kept = []
    changed = False
    for mw in middlewares:
        cls_name = getattr(getattr(mw, "cls", None), "__name__", "")
        kwargs = getattr(mw, "kwargs", None) or {}
        origins = kwargs.get("allow_origins") or ()
        if cls_name == "CORSMiddleware" and ("*" in origins or origins == "*"):
            changed = True
            continue
        kept.append(mw)
    if changed:
        app.user_middleware = kept
        if hasattr(app, "middleware_stack"):
            app.middleware_stack = None


_SESSION_TRACE_PATH = "/debug/trace/session/{session_id}"
_EVENT_TRACE_PATH = "/debug/trace/{event_id}"
_DEV_SESSION_TRACE_PATH = "/dev/apps/{app_name}/debug/trace/session/{session_id}"
_DEV_EVENT_TRACE_PATH = "/dev/apps/{app_name}/debug/trace/{event_id}"


def _strip_dev_routes(app: Any) -> None:
    """Ensure custom apps never expose `/dev` or `/dev/*` routes."""
    router = getattr(app, "router", None)
    if router is None:
        return
    routes = getattr(router, "routes", None)
    if not isinstance(routes, list):
        return
    router.routes = [
        route
        for route in routes
        if not (
            getattr(route, "path", "") == "/dev"
            or str(getattr(route, "path", "")).startswith("/dev/")
        )
    ]
    _invalidate_openapi(app)


def _load_dotenv_if_present(*paths: Path) -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    for path in paths:
        if path.is_file():
            load_dotenv(path, override=False)


def _load_dotenv_for_agent(agent_dir: Path, project_root: Path) -> None:
    """Load the nearest `.env` at or above `agent_dir` without overriding process env."""
    loaded: Path | None = None
    for folder in (agent_dir, *agent_dir.parents):
        candidate = folder / ".env"
        if candidate.is_file():
            _load_dotenv_if_present(candidate)
            loaded = candidate
            break
    root_env = project_root / ".env"
    if loaded is not None and loaded != root_env and root_env.is_file():
        _load_dotenv_if_present(root_env)


def _build_custom_runtime_app(
    server_script: Path,
    agent_dir: Path,
    agent_name: str | None,
    session_db: str | None,
    artifacts_dir: str | None,
    *,
    factory_name: str = "create_app",
    extra_plugins: list[str] | None = None,
) -> Any:
    spec = importlib.util.spec_from_file_location(
        "_acc_custom_runtime_server", server_script
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load runtime server module from {server_script}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    factory = getattr(mod, factory_name, None)
    if factory is None or not callable(factory):
        raise RuntimeError(
            f"Runtime server module {server_script} has no callable '{factory_name}'"
        )
    kwargs: dict[str, Any] = {
        "agents_dir": agent_dir,
        "agent_alias": agent_name,
        "session_db_path": session_db,
        "artifacts_dir": artifacts_dir,
        "reload_agents": _truthy("ACC_RELOAD_AGENTS", default=True),
        "otel_to_cloud": _truthy("ACC_OTEL_TO_CLOUD", default=False),
        "runtime_token": "",
    }
    if extra_plugins and "extra_plugins" in inspect.signature(factory).parameters:
        kwargs["extra_plugins"] = extra_plugins
    created = factory(**kwargs)
    return created[0] if isinstance(created, tuple) else created


def _build_custom_fastapi_app(project_root: Path, agent_dir: Path) -> Any:
    target = agent_dir / "fast_api_app.py"
    if agent_dir.resolve() == project_root.resolve():
        spec = importlib.util.spec_from_file_location("_acc_custom_fast_api", target)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"Could not load {target}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
    else:
        rel_parts = agent_dir.resolve().relative_to(project_root.resolve()).parts
        module_name = ".".join((*rel_parts, "fast_api_app"))
        mod = importlib.import_module(module_name)
    app = getattr(mod, "app", None)
    if app is None:
        raise RuntimeError(f"{target} does not define `app`.")
    _strip_wildcard_cors(app)
    _alias_dev_trace_routes(app)
    _strip_dev_routes(app)
    _add_fallback_trace_routes(app)
    return app


def _alias_dev_trace_routes(app: Any) -> None:
    """Expose ADK DevServer's trace endpoints at `/debug/trace/*` before `/dev/*` is cut.

    Scaffolded projects build `app` with `get_fast_api_app(web=True)`, which attaches
    ADK's own span exporters and serves traces under `/dev/apps/{app_name}/debug/trace/*`.
    Aliasing those endpoints reuses ADK's exporters and matches the project's ADK schema
    without recording spans twice.
    """
    if not hasattr(app, "get"):
        return
    existing = _route_paths(app)
    if _SESSION_TRACE_PATH not in existing:
        dev_session = _find_get_endpoint(app, _DEV_SESSION_TRACE_PATH)
        if dev_session is not None:

            @app.get(_SESSION_TRACE_PATH, tags=["Debug"])
            async def get_session_trace(session_id: str) -> Any:
                return await _call_dev_trace_endpoint(
                    dev_session, "session_id", session_id
                )

    if _EVENT_TRACE_PATH not in existing:
        dev_event = _find_get_endpoint(app, _DEV_EVENT_TRACE_PATH)
        if dev_event is not None:

            @app.get(_EVENT_TRACE_PATH, tags=["Debug"])
            async def get_event_trace(event_id: str) -> Any:
                return await _call_dev_trace_endpoint(dev_event, "event_id", event_id)

    _invalidate_openapi(app)


def _add_fallback_trace_routes(app: Any) -> None:
    """Attach ADK span exporters for custom apps that lack `/dev` trace routes."""
    existing = _route_paths(app)
    need_session = _SESSION_TRACE_PATH not in existing
    need_event = _EVENT_TRACE_PATH not in existing
    if (not need_session and not need_event) or not hasattr(app, "get"):
        return
    try:
        from fastapi import HTTPException
        from google.adk.cli.api_server import ApiServerSpanExporter, InMemoryExporter
        from opentelemetry import trace
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    except ImportError:
        logger.info(
            "this ADK version cannot serve debug trace spans; Traces reads events only"
        )
        return
    try:
        from google.adk.telemetry._web_ui import ui_telemetry_from_otel
    except ImportError:
        ui_telemetry_from_otel = None

    provider = trace.get_tracer_provider()
    if isinstance(provider, trace.ProxyTracerProvider):
        provider = TracerProvider()
        trace.set_tracer_provider(provider)
    add_processor = getattr(provider, "add_span_processor", None)
    if not callable(add_processor):
        return

    if need_session:
        memory_exporter = InMemoryExporter({})
        add_processor(SimpleSpanProcessor(memory_exporter))

        @app.get(_SESSION_TRACE_PATH, tags=["Debug"])
        def get_session_trace(session_id: str) -> list[Any]:
            spans = memory_exporter.get_finished_spans(session_id)
            if not spans:
                return []
            if ui_telemetry_from_otel is not None:
                return ui_telemetry_from_otel(spans, ())
            return _serialize_otel_spans(spans)

    if need_event:
        trace_dict: dict[str, Any] = {}
        add_processor(SimpleSpanProcessor(ApiServerSpanExporter(trace_dict)))

        @app.get(_EVENT_TRACE_PATH, tags=["Debug"])
        def get_event_trace(event_id: str) -> Any:
            event_dict = trace_dict.get(event_id)
            if event_dict is None:
                raise HTTPException(status_code=404, detail="Trace not found")
            return event_dict

    _invalidate_openapi(app)


def _route_paths(app: Any) -> set[str]:
    routes = getattr(getattr(app, "router", None), "routes", None) or ()
    return {getattr(route, "path", "") for route in routes}


def _find_get_endpoint(app: Any, path: str) -> Any:
    routes = getattr(getattr(app, "router", None), "routes", None) or ()
    for route in routes:
        if getattr(route, "path", None) != path:
            continue
        methods = getattr(route, "methods", None)
        if methods is not None and "GET" not in methods:
            continue
        endpoint = getattr(route, "endpoint", None)
        if callable(endpoint):
            return endpoint
    return None


async def _call_dev_trace_endpoint(endpoint: Any, param_name: str, value: str) -> Any:
    params = inspect.signature(endpoint).parameters
    if param_name in params:
        kwargs: dict[str, Any] = {param_name: value}
        if "app_name" in params:
            kwargs["app_name"] = ""
        result = endpoint(**kwargs)
    elif len(params) == 1:
        result = endpoint(value)
    else:
        result = endpoint("", value)
    if inspect.isawaitable(result):
        return await result
    return result


def _invalidate_openapi(app: Any) -> None:
    if getattr(app, "openapi_schema", None) is not None:
        app.openapi_schema = None


def _local_agent_events_plugins() -> list[str]:
    """Dotted names of the plugin that writes agent_events to disk (none if turned off)."""
    # The plugin file sits in its own folder so no other sibling module gets on the path;
    # the template agent.py imports it from there too.
    sys.path.insert(0, str(Path(__file__).resolve().parent / "child"))
    if os.environ.get("ACC_AGENT_EVENTS_DIR") == "":
        return []
    return ["_acc_agent_events.plugin"]


def _build_adk_api_server_app(
    agent_dir: Path,
    agent_name: str | None,
    session_db: str | None,
    artifacts_dir: str | None,
    extra_plugins: list[str] | None = None,
) -> Any:
    from fastapi import HTTPException
    from google.adk.artifacts.file_artifact_service import FileArtifactService
    from google.adk.artifacts.in_memory_artifact_service import InMemoryArtifactService
    from google.adk.auth.credential_service.in_memory_credential_service import (
        InMemoryCredentialService,
    )
    from google.adk.cli.api_server import ApiServer
    from google.adk.cli.utils.agent_change_handler import AgentChangeEventHandler
    from google.adk.cli.utils.agent_loader import AgentLoader, is_single_agent_directory
    from google.adk.cli.utils.base_agent_loader import BaseAgentLoader
    from google.adk.evaluation.local_eval_set_results_manager import (
        LocalEvalSetResultsManager,
    )
    from google.adk.evaluation.local_eval_sets_manager import LocalEvalSetsManager
    from google.adk.memory.in_memory_memory_service import InMemoryMemoryService
    from google.adk.sessions.in_memory_session_service import InMemorySessionService

    try:
        from google.adk.telemetry._web_ui import ui_telemetry_from_otel
    except ImportError:
        ui_telemetry_from_otel = None

    single_agent = is_single_agent_directory(agent_dir)
    base_agents_dir = agent_dir.parent if single_agent else agent_dir

    try:
        from google.adk.cli.service_registry import load_services_module

        load_services_module(str(agent_dir))
    except ImportError:
        pass

    class _AliasedAgentLoader(BaseAgentLoader):
        def __init__(self, target: str, alias: str | None) -> None:
            self._disk = AgentLoader(target)
            self._alias = alias.strip() if alias else None
            self._runners_to_clean: set[str] | None = None

        def bind_runners_to_clean(self, runners_to_clean: set[str]) -> None:
            self._runners_to_clean = runners_to_clean

        def _disk_name(self, name: str) -> str:
            if (
                self._alias
                and name == self._alias
                and self._disk.is_single_agent
                and self._disk.single_agent_name
            ):
                return self._disk.single_agent_name
            return name

        def load_agent(self, name: str) -> Any:
            return self._disk.load_agent(self._disk_name(name))

        def list_agents(self) -> list[str]:
            if self._alias and self._disk.is_single_agent:
                return [self._alias]
            return sorted(self._disk.list_agents())

        def remove_agent_from_cache(self, name: str) -> None:
            disk_name = self._disk_name(name)
            self._disk.remove_agent_from_cache(disk_name)
            if (
                self._alias
                and self._runners_to_clean is not None
                and disk_name == self._disk.single_agent_name
            ):
                self._runners_to_clean.add(self._alias)

    class _LocalAdkApiServer(ApiServer):
        _serves_debug_trace_endpoints: bool = True

    loader = _AliasedAgentLoader(str(agent_dir), agent_name)

    session_service: Any = None
    if session_db:
        try:
            from google.adk.sessions.sqlite_session_service import SqliteSessionService

            db_file = Path(session_db)
            db_file.parent.mkdir(parents=True, exist_ok=True)
            session_service = SqliteSessionService(db_path=str(db_file))
        except (ImportError, OSError) as exc:
            logger.warning("SqliteSessionService unavailable (%s); using memory.", exc)
    if session_service is None:
        session_service = InMemorySessionService()

    artifact_service: Any = None
    if artifacts_dir:
        try:
            art_path = Path(artifacts_dir)
            art_path.mkdir(parents=True, exist_ok=True)
            artifact_service = FileArtifactService(root_dir=art_path)
        except OSError as exc:
            logger.warning("FileArtifactService unavailable (%s); using memory.", exc)
    if artifact_service is None:
        artifact_service = InMemoryArtifactService()

    # Older ADK servers take no extra_plugins: skip the events rather than fail the run.
    plugin_kwargs: dict[str, Any] = {}
    if extra_plugins:
        if "extra_plugins" in inspect.signature(ApiServer).parameters:
            plugin_kwargs["extra_plugins"] = extra_plugins
        else:
            logger.warning(
                "This ADK server takes no extra_plugins; agent_events stay off."
            )

    api_server = _LocalAdkApiServer(
        agent_loader=loader,
        session_service=session_service,
        artifact_service=artifact_service,
        memory_service=InMemoryMemoryService(),
        credential_service=InMemoryCredentialService(),
        eval_sets_manager=LocalEvalSetsManager(agents_dir=str(base_agents_dir)),
        eval_set_results_manager=LocalEvalSetResultsManager(
            agents_dir=str(base_agents_dir)
        ),
        agents_dir=str(base_agents_dir),
        **plugin_kwargs,
    )
    loader.bind_runners_to_clean(api_server.runners_to_clean)
    if single_agent:
        api_server.default_app_name = agent_name or agent_dir.name

    extra_kwargs: dict[str, Any] = {}
    if _truthy("ACC_RELOAD_AGENTS", default=True):

        def _setup_observer(observer: Any, srv: Any) -> None:
            handler = AgentChangeEventHandler(
                agent_loader=loader,
                runners_to_clean=srv.runners_to_clean,
                agents_dir=str(base_agents_dir),
            )
            observer.schedule(handler, str(base_agents_dir), recursive=True)
            observer.start()

        def _tear_down_observer(observer: Any, _: Any) -> None:
            observer.stop()
            observer.join()

        extra_kwargs["setup_observer"] = _setup_observer
        extra_kwargs["tear_down_observer"] = _tear_down_observer

    sig = inspect.signature(api_server.get_fast_api_app)
    if "bind_host" in sig.parameters:
        extra_kwargs["bind_host"] = "127.0.0.1"

    fastapi_app = api_server.get_fast_api_app(
        allow_origins=None,
        otel_to_cloud=_truthy("ACC_OTEL_TO_CLOUD", default=False),
        **extra_kwargs,
    )

    existing_paths = {getattr(r, "path", "") for r in fastapi_app.router.routes}
    if "/debug/trace/session/{session_id}" not in existing_paths:

        @fastapi_app.get("/debug/trace/session/{session_id}", tags=["Debug"])
        def get_session_trace(session_id: str) -> list[Any]:
            spans = api_server._memory_exporter.get_finished_spans(session_id)
            if not spans:
                return []
            if ui_telemetry_from_otel is not None:
                return ui_telemetry_from_otel(
                    spans, api_server._log_exporter.get_finished_logs()
                )
            return _serialize_otel_spans(spans)

    if "/debug/trace/{event_id}" not in existing_paths:

        @fastapi_app.get("/debug/trace/{event_id}", tags=["Debug"])
        def get_event_trace(event_id: str) -> Any:
            event_dict = api_server._trace_dict.get(event_id)
            if event_dict is None:
                raise HTTPException(status_code=404, detail="Trace not found")
            return event_dict

    _strip_dev_routes(fastapi_app)
    return fastapi_app


def _serialize_otel_spans(spans: Any) -> list[dict[str, Any]]:
    return [
        {
            "name": span.name,
            "span_id": span.context.span_id,
            "trace_id": span.context.trace_id,
            "start_time": span.start_time,
            "end_time": span.end_time,
            "attributes": dict(span.attributes or {}),
            "parent_span_id": span.parent.span_id if span.parent else None,
        }
        for span in spans
    ]


def _configure_sys_path(
    project_root: Path, pyproject_root_raw: str | None = None
) -> None:
    project_str = str(project_root)
    if project_str not in sys.path:
        sys.path.insert(0, project_str)
    if pyproject_root_raw:
        pyproject_str = str(Path(pyproject_root_raw).resolve())
        if pyproject_str not in sys.path:
            # Append so an ancestor monorepo root never shadows stdlib or installed packages.
            sys.path.append(pyproject_str)


def main() -> None:
    import uvicorn

    project_root = Path(os.environ.get("ACC_PROJECT_ROOT", ".")).resolve()
    agent_dir_raw = os.environ.get("ACC_AGENT_DIR", "app")
    agent_dir = (project_root / agent_dir_raw).resolve()
    agent_name = os.environ.get("ACC_AGENT_NAME") or None
    session_db = os.environ.get("ACC_SESSION_DB_PATH") or None
    artifacts_dir = os.environ.get("ACC_ARTIFACTS_DIR") or None
    custom_runtime_script = os.environ.get("ACC_CUSTOM_RUNTIME_SCRIPT") or None
    custom_runtime_factory = os.environ.get("ACC_CUSTOM_RUNTIME_FACTORY") or "create_app"
    runtime_token = os.environ.get("ACC_RUNTIME_TOKEN") or ""
    port = int(os.environ["ACC_RUNTIME_PORT"])

    _configure_sys_path(project_root, os.environ.get("ACC_PYPROJECT_ROOT"))
    _load_dotenv_for_agent(agent_dir, project_root)
    # Only the ApiServer path takes plugin names; a fast_api_app.py reads ACC_AGENT_EVENTS_DIR itself.
    events_plugins = _local_agent_events_plugins()

    if custom_runtime_script:
        app = _build_custom_runtime_app(
            Path(custom_runtime_script).resolve(),
            agent_dir,
            agent_name,
            session_db,
            artifacts_dir,
            factory_name=custom_runtime_factory,
            extra_plugins=events_plugins,
        )
    elif (agent_dir / "fast_api_app.py").is_file():
        app = _build_custom_fastapi_app(project_root, agent_dir)
    else:
        app = _build_adk_api_server_app(
            agent_dir,
            agent_name,
            session_db,
            artifacts_dir,
            events_plugins,
        )

    final_app: Any = (
        _RuntimeTokenASGIMiddleware(app, runtime_token) if runtime_token else app
    )
    uvicorn.run(final_app, host="127.0.0.1", port=port, log_level="info")


if __name__ == "__main__":
    main()
