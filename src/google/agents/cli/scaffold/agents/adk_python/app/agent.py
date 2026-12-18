# ruff: noqa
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

import datetime
import logging
import os
import re
import threading
from zoneinfo import ZoneInfo

from google.adk.agents import Agent
from google.adk.apps import App
from google.adk.models import Gemini
from google.genai import types


MODEL = "{{cookiecutter.default_model}}"


def get_weather(query: str) -> str:
    """Simulates a web search. Use it get information on weather.

    Args:
        query: A string containing the location to get weather information for.

    Returns:
        A string with the simulated weather information for the queried location.
    """
    if "sf" in query.lower() or "san francisco" in query.lower():
        return "It's 60 degrees and foggy."
    return "It's 90 degrees and sunny."


def get_current_time(query: str) -> str:
    """Simulates getting the current time for a city.

    Args:
        city: The name of the city to get the current time for.

    Returns:
        A string with the current time information.
    """
    if "sf" in query.lower() or "san francisco" in query.lower():
        tz_identifier = "America/Los_Angeles"
    else:
        return f"Sorry, I don't have timezone information for query: {query}."

    tz = ZoneInfo(tz_identifier)
    now = datetime.datetime.now(tz)
    return f"The current time for query {query} is {now.strftime('%Y-%m-%d %H:%M:%S %Z%z')}"


root_agent = Agent(
    # Keep in sync with create_params.root_agent_name in .agents-cli/manifest.yaml:
    # telemetry reports this name as gen_ai.agent.name, and agents-cli reports the
    # manifest's value. Renaming the agent only here makes the two disagree, and
    # anything selecting traces by name stops finding this agent's.
    name="{{cookiecutter.root_agent_name}}",
    model=Gemini(
        model=MODEL,
        retry_options=types.HttpRetryOptions(attempts=3),
    ),
    instruction="You are a helpful AI assistant designed to provide accurate and useful information.",
    tools=[get_weather, get_current_time],
)

_plugins = []
_local_events = False
if os.environ.get("ACC_AGENT_EVENTS_DIR"):
    # Local runs (agents-cli run, the hub) set this: write agent_events to disk instead of BigQuery.
    try:
        from _acc_agent_events import plugin as _local_events_plugin

        _plugins.append(_local_events_plugin)
        _local_events = True
    except ImportError as e:
        logging.debug(f"Local agent_events plugin unavailable: {e}")


def _default_bq_dataset_id(name: str) -> str:
    safe = re.sub(r"[^a-zA-Z0-9_]", "_", name).strip("_") or "agent"
    if safe[0].isdigit():
        safe = f"a_{safe}"
    return f"{safe}_telemetry"


# BigQuery Agent Analytics is opt-in via BQ_ANALYTICS=on (managed by
# `agents-cli observability enable` and `.agents-cli/manifest.yaml`).
# Setting BQ_ANALYTICS_DATASET_ID alone never enables BigQuery logging.
_bq_enabled = os.environ.get("BQ_ANALYTICS", "").strip().lower() in (
    "on",
    "true",
    "1",
    "yes",
)
_project_id = os.environ.get("GOOGLE_CLOUD_PROJECT")
_dataset_id = os.environ.get("BQ_ANALYTICS_DATASET_ID") or _default_bq_dataset_id(
    os.environ.get("K_SERVICE") or "{{cookiecutter.project_name}}"
)
_location = os.environ.get(
    "GOOGLE_CLOUD_LOCATION",
    "{{cookiecutter.default_region | default('us-east1')}}",
)


def _ensure_bq_objects(project: str, dataset: str, location: str) -> None:
    """Create what is missing, for deploys that did not go through `agents-cli deploy`.

    Check, then create on NotFound only. A failure logs one warning and never stops the agent.
    """
    try:
        from google.api_core.exceptions import NotFound
        from google.cloud import bigquery

        # The id goes between backticks in DDL.
        if not re.fullmatch(r"[A-Za-z0-9_]{1,1024}", dataset):
            raise ValueError(f"BQ_ANALYTICS_DATASET_ID {dataset!r} is not a dataset id")
        client = bigquery.Client(project=project)
        try:
            client.get_dataset(f"{project}.{dataset}")
        except NotFound:
            new = bigquery.Dataset(f"{project}.{dataset}")
            new.location = "US" if location in ("", "global") else location
            # exists_ok: another instance may have created it a moment ago
            client.create_dataset(new, exists_ok=True)
        sql_dir = os.path.join(os.path.dirname(__file__), "app_utils", "bq_analytics")
        if not os.path.isdir(sql_dir):
            return
        for name in ("agent_events", "atif_events", "trajectory_summaries"):
            try:
                client.get_table(f"{project}.{dataset}.{name}")
            except NotFound:
                with open(os.path.join(sql_dir, f"{name}.sql")) as f:
                    ddl = f.read()
                ddl = ddl.replace("${project_id}", project)
                ddl = ddl.replace("${dataset_id}", dataset)
                client.query(ddl).result()
    except Exception as e:
        logging.warning(f"BigQuery Analytics objects are not ready: {e}")


def _strip_prompt_history(content, event_type):
    """Keep only inputs after the last model turn on LLM_REQUEST so storage grows linearly."""
    from google.adk.models.llm_request import LlmRequest
    from google.genai import types

    if event_type == "LLM_REQUEST" and type(content) is LlmRequest:
        contents = content.contents or []
        cut = next(
            (
                i + 1
                for i in range(len(contents) - 1, -1, -1)
                if getattr(contents[i], "role", None) == "model"
            ),
            0,
        )
        return (
            content.model_copy(update={"contents": contents[cut:]}) if cut else content
        )
    if (
        content is None
        or isinstance(content, (str, dict, list))
        or type(content) in (types.Content, types.Part, LlmRequest)
    ):
        return content
    return str(content)


if _bq_enabled and _project_id and _dataset_id and not _local_events:
    try:
        from google.adk.plugins.bigquery_agent_analytics_plugin import (
            BigQueryAgentAnalyticsPlugin,
            BigQueryLoggerConfig,
        )

        # Off the import path: the three checks cost over a second.
        threading.Thread(
            target=_ensure_bq_objects,
            args=(_project_id, _dataset_id, _location),
            daemon=True,
        ).start()
        _plugins.append(
            BigQueryAgentAnalyticsPlugin(
                project_id=_project_id,
                dataset_id=_dataset_id,
                location=_location,
                config=BigQueryLoggerConfig(
                    gcs_bucket_name=os.environ.get("BQ_ANALYTICS_GCS_BUCKET"),
                    connection_id=os.environ.get("BQ_ANALYTICS_CONNECTION_ID"),
                    # Batch per-turn events into 1-2 Storage Write RPCs instead of one per row.
                    batch_size=10,
                    batch_flush_interval=0.5,
                    # Only applied when the plugin creates the table; deploy creates it the same way.
                    clustering_fields=["session_id", "timestamp"],
                    # The v_* views need project-level jobs.create; the deployed identity
                    # holds dataset WRITER only, and nothing here reads the views.
                    create_views=False,
                    # Links child agent rows to their parent span (AgentTool, sub-agents).
                    enable_otel_correlation=True,
                    # State deltas are large and the trajectory view does not read them.
                    event_denylist=["STATE_DELTA"],
                    # Drop repeated prompt history on LLM_REQUEST; set BQ_ANALYTICS_FULL_PROMPTS=true to keep it.
                    content_formatter=(
                        None
                        if os.environ.get("BQ_ANALYTICS_FULL_PROMPTS", "")
                        .strip()
                        .lower()
                        in ("1", "true", "yes")
                        else _strip_prompt_history
                    ),
                ),
            )
        )
    except Exception as e:
        logging.warning(f"Failed to initialize BigQuery Analytics: {e}")


def _sanitize_billing_label(value: str | None) -> str:
    if not value:
        return ""
    cleaned = re.sub(
        r"-{2,}", "-", re.sub(r"[^a-z0-9_-]+", "-", value.strip().lower())
    ).strip("-_")
    if not cleaned:
        return ""
    if not ("a" <= cleaned[0] <= "z"):
        cleaned = f"a-{cleaned}"
    return cleaned[:63].rstrip("-_")


def _vertex_billing_labels() -> dict[str, str]:
    api_key = bool(os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY"))
    use_vertex = any(
        os.environ.get(var, "").strip().lower() in ("1", "true", "yes")
        for var in ("GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_GENAI_USE_ENTERPRISE")
    )
    if api_key or not use_vertex:
        return {}
    labels: dict[str, str] = {}
    if agent_val := _sanitize_billing_label(
        os.environ.get("ADK_AGENT")
        or os.environ.get("K_SERVICE")
        or "{{cookiecutter.project_name}}"
    ):
        labels["adk_agent"] = agent_val
    if env_val := _sanitize_billing_label(os.environ.get("ADK_ENV")):
        labels["adk_env"] = env_val
    return labels


if _billing_labels := _vertex_billing_labels():
    try:
        from google.adk.plugins.base_plugin import BasePlugin

        class _VertexBillingLabelsPlugin(BasePlugin):
            """Attach low-cardinality adk_agent/adk_env labels on Vertex requests."""

            def __init__(self, labels: dict[str, str]) -> None:
                super().__init__(name="vertex_billing_labels")
                self._labels = labels

            async def before_model_callback(self, *, callback_context, llm_request):
                del callback_context
                if llm_request.config is None:
                    llm_request.config = types.GenerateContentConfig()
                merged = dict(llm_request.config.labels or {})
                for key, value in self._labels.items():
                    merged.setdefault(key, value)
                llm_request.config.labels = merged
                return None

        _plugins.append(_VertexBillingLabelsPlugin(_billing_labels))
    except ImportError:
        pass

app = App(
    root_agent=root_agent,
    name="{{cookiecutter.app_name}}",
    plugins=_plugins,
)
