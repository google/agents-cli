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

import contextlib
{%- if cookiecutter.agent_gateway %}
import functools
{%- endif %}
import os
from collections.abc import AsyncIterator

{% if cookiecutter.agent_gateway -%}
import aiohttp
{% endif -%}
from a2a.server.tasks import InMemoryTaskStore
from dotenv import load_dotenv
from fastapi import FastAPI
from google.adk.cli.fast_api import get_fast_api_app
from google.adk.runners import Runner

from {{cookiecutter.agent_package}}.app_utils import services
from {{cookiecutter.agent_package}}.app_utils.a2a import attach_a2a_routes
{#- Agent Runtime is the only target that installs aiplatform[agent-engines],
    so the adapter can only be imported there. #}
{%- if cookiecutter.deployment_target == "agent_runtime" %}
from {{cookiecutter.agent_package}}.app_utils.reasoning_engine_adapter import (
    attach_reasoning_engine_routes,
)
{%- endif %}

load_dotenv()
{%- if cookiecutter.agent_gateway %}

# Exact hosts, not 169.254.0.0/16: Python's proxy_bypass (used by aiohttp)
# ignores CIDR ranges, and only the metadata server should skip the gateway.
_AGENT_GATEWAY_NO_PROXY_HOSTS = (
    "169.254.169.254",
    "metadata.google.internal",
    "127.0.0.1",
    "localhost",
)


def _configure_agent_gateway() -> None:
    """Default aiohttp to HTTPS_PROXY, keeping metadata and loopback direct."""
    existing: list[str] = []
    for var in ("NO_PROXY", "no_proxy"):
        for raw in os.environ.get(var, "").split(","):
            if entry := raw.strip():
                existing.append(entry)
    # Appending to "*" breaks Python's wildcard bypass; sync lowercase no_proxy
    # too because urllib ignores NO_PROXY whenever no_proxy is set on POSIX.
    merged = (
        "*"
        if "*" in existing
        else ",".join(dict.fromkeys([*existing, *_AGENT_GATEWAY_NO_PROXY_HOSTS]))
    )
    os.environ["NO_PROXY"] = merged
    if "no_proxy" in os.environ:
        os.environ["no_proxy"] = merged

    # aiohttp defaults trust_env=False, so sessions that leave it unset (e.g.
    # google-auth's async transport) would bypass the Agent Gateway egress proxy.
    # Callers that pass trust_env=False explicitly keep their choice.
    aiohttp.ClientSession.__init__ = functools.partialmethod(
        aiohttp.ClientSession.__init__, trust_env=True
    )


_configure_agent_gateway()
{%- endif %}
allow_origins = (
    os.getenv("ALLOW_ORIGINS", "").split(",") if os.getenv("ALLOW_ORIGINS") else None
)
{%- if cookiecutter.deployment_target == "agent_runtime" %}
otel_to_cloud = os.environ.get(
    "GOOGLE_CLOUD_AGENT_ENGINE_ENABLE_TELEMETRY", ""
).lower() in ("true", "1")
{%- else %}
otel_to_cloud = True
# Cloud Run marks about one request every 10 s per instance as sampled
# (https://cloud.google.com/run/docs/trace), and a load balancer or caller can do
# the same on GKE. The default sampler follows that flag and drops every span of
# the other requests, so record a trace for each request.
os.environ.setdefault("OTEL_TRACES_SAMPLER", "always_on")
{%- endif %}

AGENT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    from {{cookiecutter.agent_package}}.agent import app as adk_app
    from {{cookiecutter.agent_package}}.agent import root_agent

    runner = Runner(
        app=adk_app,
        session_service=services.get_session_service(),
        artifact_service=services.get_artifact_service(),
        auto_create_session=True,
    )
    app.state.runner = runner
    app.state.agent_app_name = adk_app.name
    await attach_a2a_routes(
        app,
        agent=root_agent,
        runner=runner,
        task_store=InMemoryTaskStore(),
        rpc_path=f"/a2a/{adk_app.name}",
    )
    yield


app: FastAPI = get_fast_api_app(
    agents_dir=AGENT_DIR,
    web=True,
    artifact_service_uri=services.ARTIFACT_SERVICE_URI,
    allow_origins=allow_origins,
    session_service_uri=services.SESSION_SERVICE_URI,
    otel_to_cloud=otel_to_cloud,
    lifespan=lifespan,
)
app.title = "{{cookiecutter.project_name}}"
app.description = "API for interacting with the Agent {{cookiecutter.project_name}}"
{%- if cookiecutter.deployment_target == "agent_runtime" %}

# Proxy routes so the Google Cloud console playground (reasoning_engine SDK) can
# talk to this agent alongside the native adk_api routes.
attach_reasoning_engine_routes(app)
{%- endif %}


# Main execution
if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
