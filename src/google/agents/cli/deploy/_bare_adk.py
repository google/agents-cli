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

"""Temporary container build staging for bare Python ADK directories."""

from __future__ import annotations

import os
import re
import shutil
import tomllib
from pathlib import Path

from google.agents.cli._project import PROJECT_CONFIG_DIR, has_manifest

_MAX_SERVICE_NAME_LEN = 63
_SKIP_FILENAMES = frozenset({"deployment_metadata.json"})
_SKIP_DIRS = frozenset(
    {
        ".venv",
        "venv",
        "__pycache__",
        ".adk",
        "artifacts",
        ".google-agents-cli",
        PROJECT_CONFIG_DIR,
    }
)
_SKIP_SUFFIXES = (".pyc", ".pyo")


def is_bare_python_adk_dir(root: Path) -> bool:
    """Return True when ``root`` is an unmanifested Python ADK folder without a Dockerfile."""
    if (root / "Dockerfile").exists():
        return False
    if has_manifest(root):
        return False
    return (root / "agent.py").is_file() or (root / "__init__.py").is_file()


def bare_adk_service_name(root: Path) -> str:
    """Derive a valid Cloud Run / Agent Runtime service name from ``root.name``."""
    sanitized = re.sub(r"[^a-z0-9-]+", "-", root.name.lower()).strip("-")
    if not sanitized:
        return "agent"
    if not sanitized[0].isalpha():
        sanitized = f"a-{sanitized}"
    return sanitized[:_MAX_SERVICE_NAME_LEN].rstrip("-") or "agent"


def _is_skipped_relpath(rel_posix: str) -> bool:
    parts = rel_posix.split("/")
    name = parts[-1]
    if name in _SKIP_FILENAMES:
        return True
    if name == ".env" or name.startswith(".env."):
        return True
    if name.endswith(_SKIP_SUFFIXES):
        return True
    return any(part in _SKIP_DIRS for part in parts[:-1])


_BARE_ADK_SERVER_CODE = '''\
"""Auto-generated HTTP + reasoning_engine entrypoint for bare Python ADK folders."""

import functools
import importlib
import inspect
import json
import os
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, encoders, responses
from google.adk.cli.fast_api import get_fast_api_app
from starlette.concurrency import iterate_in_threadpool, run_in_threadpool

_CODE_DIR = str(Path(__file__).resolve().parent)
_OTEL_TO_CLOUD = os.environ.get(
    "GOOGLE_CLOUD_AGENT_ENGINE_ENABLE_TELEMETRY", ""
).lower() in ("true", "1")


@functools.cache
def _get_session_service():
    if uri := os.environ.get("SESSION_SERVICE_URI"):
        from google.adk.cli.utils.service_factory import (
            create_session_service_from_options,
        )

        return create_session_service_from_options(
            base_dir=_CODE_DIR, session_service_uri=uri
        )
    if agent_engine_id := os.environ.get("GOOGLE_CLOUD_AGENT_ENGINE_ID"):
        from google.adk.sessions.vertex_ai_session_service import (
            VertexAiSessionService,
        )

        return VertexAiSessionService(
            project=os.environ.get("GOOGLE_CLOUD_PROJECT"),
            # Use the runtime-injected Agent Engine region, not
            # GOOGLE_CLOUD_LOCATION (which is often "global" for Gemini models).
            location=os.environ.get("GOOGLE_CLOUD_AGENT_ENGINE_LOCATION")
            or os.environ.get("GOOGLE_CLOUD_LOCATION"),
            agent_engine_id=agent_engine_id,
        )
    from google.adk.sessions.in_memory_session_service import (
        InMemorySessionService,
    )

    return InMemorySessionService()


def _resolve_session_service_uri() -> str | None:
    try:
        from google.adk.cli.service_registry import get_service_registry

        get_service_registry().register_session_service(
            "shared", lambda uri, **kw: _get_session_service()
        )
        return "shared://session"
    except ImportError:
        if uri := os.environ.get("SESSION_SERVICE_URI"):
            return uri
        if agent_engine_id := os.environ.get("GOOGLE_CLOUD_AGENT_ENGINE_ID"):
            project = os.environ.get("GOOGLE_CLOUD_PROJECT")
            location = os.environ.get(
                "GOOGLE_CLOUD_AGENT_ENGINE_LOCATION"
            ) or os.environ.get("GOOGLE_CLOUD_LOCATION")
            if project and location:
                return (
                    f"agentengine://projects/{project}/locations/{location}"
                    f"/reasoningEngines/{agent_engine_id}"
                )
        return None


app: FastAPI = get_fast_api_app(
    agents_dir=_CODE_DIR,
    web=False,
    session_service_uri=_resolve_session_service_uri(),
    otel_to_cloud=_OTEL_TO_CLOUD,
)


def _attach_reasoning_engine_routes(target: FastAPI) -> None:
    try:
        from agentplatform.agent_engines.templates.adk import AdkApp
    except ImportError:
        try:
            from vertexai.agent_engines import AdkApp
        except ImportError:
            return

    runtime = None
    streaming_methods: set[str] = set()
    sync_methods: set[str] = set()

    def get_runtime():
        nonlocal runtime, streaming_methods, sync_methods
        if runtime is None:
            agent_mod = importlib.import_module("app.agent")
            adk_app = getattr(agent_mod, "app", None)
            root_agent = getattr(agent_mod, "root_agent", None)
            runtime = (
                AdkApp(
                    app=adk_app,
                    session_service_builder=_get_session_service,
                    instrumentor_builder=lambda _p: None,
                )
                if adk_app is not None
                else AdkApp(
                    agent=root_agent,
                    session_service_builder=_get_session_service,
                    instrumentor_builder=lambda _p: None,
                )
            )
            runtime.set_up()
            ops = runtime.register_operations()
            streaming_methods = set(ops.get("stream", [])) | set(
                ops.get("async_stream", [])
            )
            sync_methods = set(ops.get("", [])) | set(ops.get("async", []))
        return runtime

    def resolve_method(class_method: str, *, streaming: bool):
        rt = get_runtime()
        allowed = streaming_methods if streaming else sync_methods
        if class_method not in allowed:
            raise HTTPException(
                status_code=404,
                detail=f"Unsupported reasoning_engine method: {class_method!r}",
            )
        return getattr(rt, class_method)

    @target.post("/api/stream_reasoning_engine")
    async def stream_query(request: Request) -> responses.StreamingResponse:
        body = await request.json()
        method = resolve_method(body["class_method"], streaming=True)
        kwargs = body.get("input") or {}
        stream = (
            await method(**kwargs)
            if inspect.iscoroutinefunction(method)
            else method(**kwargs)
        )

        async def generator():
            if hasattr(stream, "__aiter__"):
                async for event in stream:
                    yield json.dumps(encoders.jsonable_encoder(event)) + "\\n"
            else:
                async for event in iterate_in_threadpool(stream):
                    yield json.dumps(encoders.jsonable_encoder(event)) + "\\n"

        return responses.StreamingResponse(
            content=generator(), media_type="application/json"
        )

    @target.post("/api/reasoning_engine")
    async def query(request: Request) -> responses.JSONResponse:
        body = await request.json()
        method = resolve_method(body["class_method"], streaming=False)
        kwargs = body.get("input") or {}
        if inspect.iscoroutinefunction(method):
            output = await method(**kwargs)
        else:
            output = await run_in_threadpool(method, **kwargs)
        return responses.JSONResponse(
            content=encoders.jsonable_encoder({"output": output})
        )


_attach_reasoning_engine_routes(app)
'''


def _dependencies_from_pyproject(pyproject_path: Path) -> list[str]:
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    deps = data.get("project", {}).get("dependencies", [])
    if not isinstance(deps, list):
        return []
    return [str(dep) for dep in deps if str(dep).strip()]


def stage_bare_adk_build_context(
    source_dir: Path,
    staging_dir: Path,
    packaged_files: list[str],
) -> list[str]:
    """Stage a temporary container build context for a bare Python ADK folder.

    Copies non-ignored agent files into ``staging_dir/app`` (excluding ``.env``,
    virtualenvs, caches, and ``artifacts/``), supplies dependency files, and
    writes a ``Dockerfile`` that serves the ADK agent over HTTP.
    """
    app_dir = staging_dir / "app"
    app_dir.mkdir(parents=True, exist_ok=True)

    for entry in packaged_files:
        rel = entry.removeprefix("./")
        if not rel or _is_skipped_relpath(rel):
            continue
        src = source_dir / rel
        if not src.is_file():
            continue
        dst = app_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    req_src = source_dir / "requirements.txt"
    pyproject_src = source_dir / "pyproject.toml"
    uv_lock_src = source_dir / "uv.lock"

    if req_src.is_file():
        shutil.copy2(req_src, staging_dir / "requirements.txt")
        install_block = (
            "COPY ./requirements.txt ./\n"
            "RUN pip install --no-cache-dir -r requirements.txt\n"
        )
        cmd_line = 'CMD ["sh", "-c", "uvicorn _bare_adk_server:app --host 0.0.0.0 --port ${PORT:-8080}"]\n'
    elif pyproject_src.is_file() and uv_lock_src.is_file():
        shutil.copy2(pyproject_src, staging_dir / "pyproject.toml")
        shutil.copy2(uv_lock_src, staging_dir / "uv.lock")
        install_block = (
            "COPY --from=ghcr.io/astral-sh/uv:0.8.13 /uv /uvx /bin/\n"
            "COPY ./pyproject.toml ./uv.lock ./\n"
            "RUN uv sync --frozen --no-install-project\n"
        )
        cmd_line = 'CMD ["sh", "-c", "uv run --no-sync uvicorn _bare_adk_server:app --host 0.0.0.0 --port ${PORT:-8080}"]\n'
    elif pyproject_src.is_file():
        deps = _dependencies_from_pyproject(pyproject_src) or [
            "google-adk[gcp]>=2.10,<3.0.0",
            "google-cloud-aiplatform[agent-engines]>=1.156.0,<2.0.0",
        ]
        (staging_dir / "requirements.txt").write_text(
            "\n".join(deps) + "\n", encoding="utf-8"
        )
        install_block = (
            "COPY ./requirements.txt ./\n"
            "RUN pip install --no-cache-dir -r requirements.txt\n"
        )
        cmd_line = 'CMD ["sh", "-c", "uvicorn _bare_adk_server:app --host 0.0.0.0 --port ${PORT:-8080}"]\n'
    else:
        (staging_dir / "requirements.txt").write_text(
            "google-adk[gcp]>=2.10,<3.0.0\ngoogle-cloud-aiplatform[agent-engines]>=1.156.0,<2.0.0\n",
            encoding="utf-8",
        )
        install_block = (
            "COPY ./requirements.txt ./\n"
            "RUN pip install --no-cache-dir -r requirements.txt\n"
        )
        cmd_line = 'CMD ["sh", "-c", "uvicorn _bare_adk_server:app --host 0.0.0.0 --port ${PORT:-8080}"]\n'

    (staging_dir / "_bare_adk_server.py").write_text(
        _BARE_ADK_SERVER_CODE, encoding="utf-8"
    )
    dockerfile_text = (
        "FROM python:3.12-slim\n"
        "WORKDIR /code\n"
        f"{install_block}"
        "COPY ./_bare_adk_server.py ./\n"
        "COPY ./app ./app\n"
        "EXPOSE 8080\n"
        f"{cmd_line}"
    )
    (staging_dir / "Dockerfile").write_text(dockerfile_text, encoding="utf-8")

    staged: list[str] = []
    for dirpath, dirnames, filenames in os.walk(staging_dir):
        dirnames.sort()
        rel_dir = Path(dirpath).relative_to(staging_dir)
        for fname in sorted(filenames):
            rel = (rel_dir / fname).as_posix()
            staged.append(f"./{rel}")
    return staged
