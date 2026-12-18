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

"""BigQuery trajectory objects created when `hub add` registers an agent (#744).

Same provisioning as `agents-cli deploy` (#700), run as the person who registers: dataset,
session-clustered `agent_events`, the view, and a dataset-level WRITER grant for the
agent's identity. Project IAM is never edited. Nothing here raises: a registration is
never failed by BigQuery, and a step the person may not take prints the
`agents-cli telemetry setup` command instead.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass, field

import click

from google.agents.cli._targets import get_target_spec
from google.agents.cli.deploy._bq_telemetry import (
    ANALYTICS_ENABLED_ENV,
    DATASET_ENV,
    BigQueryApi,
    BigQueryRest,
    DeployTelemetry,
    dataset_name,
    setup_command,
    valid_dataset_id,
)
from google.agents.cli.hub.host_policy import ENV_HOST
from google.agents.cli.hub.record_check import CLOUD_RUN, ENGINE


class ResourceMissing(Exception):
    """The registered resource does not exist."""


@dataclass
class RuntimeFacts:
    """What the deployed agent says about itself: plain env vars and its IAM member."""

    env: dict[str, str] = field(default_factory=dict)
    writer: str | None = None


def read_runtime_facts(kind: str, resource: str) -> RuntimeFacts:
    """Env and identity of a Cloud Run service or Agent Runtime engine.

    Raises `ResourceMissing` for a Cloud Run service that does not exist, so the default
    compute account of a typo is never granted anything; other failures raise as they are.
    """
    project, location, name = _parts(resource)
    # Lazy: these pull in the deploy stack, which a plain `hub add` of a URL never needs.
    if kind == "cloud_run":
        from google.agents.cli.deploy.cloud_run import (
            live_cloud_run_service,
            service_env_vars,
            service_runtime_account,
        )

        service = live_cloud_run_service(project, location, name)
        if service is None:
            raise ResourceMissing(f"{resource} does not exist")
        return RuntimeFacts(
            env=service_env_vars(service),
            writer=service_runtime_account(service, project),
        )
    from google.agents.cli._agent_platform import AgentPlatformClient
    from google.agents.cli.deploy.agent_runtime import (
        agent_runtime_writer,
        existing_plain_env_vars,
    )

    engine = AgentPlatformClient(
        project=project, location=location, api_version="v1beta1"
    ).runtimes.get(name=resource)
    return RuntimeFacts(
        env=existing_plain_env_vars(engine), writer=agent_runtime_writer(engine, None)
    )


def _parts(resource: str) -> tuple[str, str, str]:
    bits = resource.split("/")
    return bits[1], bits[3], bits[-1]


def project_id(number: str) -> str | None:
    """The id of a project given by number, or None when it cannot be looked up."""
    try:
        import requests

        from google.agents.cli.auth import get_access_token

        resp = requests.get(
            f"https://cloudresourcemanager.googleapis.com/v3/projects/{number}",
            headers={"Authorization": f"Bearer {get_access_token()}"},
            timeout=30,
        )
        resp.raise_for_status()
        return resp.json().get("projectId") or None
    except Exception:
        return None


def _say(message: str, command: str | None = None) -> None:
    tail = f" To finish it, run: {command}" if command else ""
    click.secho(f"BigQuery telemetry skipped: {message}{tail}", fg="yellow")


def provision_trajectories(
    *,
    agent: str,
    kind: str,
    resource: str,
    project: str | None,
    region: str | None,
    dataset: str | None = None,
    api: BigQueryApi | None = None,
    facts: Callable[[str, str], RuntimeFacts] = read_runtime_facts,
) -> str | None:
    """Create what the agent's trajectories need; the `bq://project.dataset` to record, or None.

    The dataset is `dataset` (the override), else the service's `BQ_ANALYTICS_DATASET_ID`,
    else `<agent>_telemetry` when that dataset already exists. An agent with none of
    these has no BigQuery writer: it gets one informational line and nothing else.
    Nothing is created, granted or looked up before the resource itself checks out, and a
    failure to read it skips everything.
    """
    spec = get_target_spec(kind)
    if spec is None or not spec.resource_collection:
        return None
    # The same check that registers the resource: its parts go into hosts and URLs.
    if not (CLOUD_RUN.fullmatch(resource) or ENGINE.fullmatch(resource)):
        _say(f"{resource} is not a valid Cloud Run or Agent Runtime resource name.")
        return None

    def command(project_arg: str | None) -> str:
        return setup_command(
            agent=agent,
            project=project_arg or "PROJECT_ID",
            region=region or "US",
            writers=[],
            dataset=dataset,
        )

    if os.environ.get(ENV_HOST) == "remote":
        # The team instance runs as its own service account, never as the person.
        _say("the team instance does not create BigQuery objects.", command(project))
        return None
    project = project or project_id(_parts(resource)[0])
    if not project:
        _say(
            f"{resource} names its project by number and its id could not be looked "
            "up. Replace PROJECT_ID with it.",
            command(None),
        )
        return None
    api = api or BigQueryRest()
    try:
        read = facts(kind, resource)
    except ResourceMissing as e:
        _say(f"{e}, so there is nothing to give access to.")
        return None
    except Exception as e:
        _say(
            f"could not read {resource} ({e}), so its dataset and identity are unknown.",
            command(project),
        )
        return None
    env_dataset = read.env.get(DATASET_ENV)
    env_enabled_raw = read.env.get(ANALYTICS_ENABLED_ENV)
    env_enabled = (
        env_enabled_raw.strip().lower() in ("on", "true", "1", "yes")
        if env_enabled_raw is not None
        else None
    )
    if dataset and env_dataset and dataset != env_dataset:
        click.secho(
            f"{agent} writes to {env_dataset} ({DATASET_ENV}), not {dataset}. The "
            f"grant and the record follow {dataset}.",
            fg="yellow",
        )
    if dataset:
        chosen = dataset
    elif env_enabled is False:
        chosen = None
    elif env_enabled is True:
        chosen = env_dataset or dataset_name(agent)
    else:
        chosen = env_dataset
    if not chosen and env_enabled is not False:
        chosen, problem = _existing_default(api, agent, project)
        if problem:
            _say(
                f"could not check for {dataset_name(agent)} ({problem}).",
                command(project),
            )
            return None
    if not chosen:
        click.echo(
            f"No BigQuery Agent Analytics writer enabled on {agent} ({ANALYTICS_ENABLED_ENV} / {DATASET_ENV} "
            "not enabled), so no trajectory objects were created. To enable one, run "
            "`agents-cli observability enable --environment <env>`, then run "
            "`agents-cli hub add` again."
        )
        return None
    if not valid_dataset_id(chosen):
        _say(
            f"'{chosen}' is not a BigQuery dataset id (letters, digits and underscores, "
            "up to 1024)."
        )
        return None
    step = DeployTelemetry(
        api=api,
        project=project,
        region=region or "US",
        agent=agent,
        dataset=chosen,
        cluster=True,
    )
    step.prepare()
    step.finish(read.writer)
    return f"bq://{project}.{chosen}" if "dataset" not in step.outcome.problems else None


def _existing_default(
    api: BigQueryApi, agent: str, project: str
) -> tuple[str | None, str | None]:
    """(`<agent>_telemetry` if it exists, why we could not tell)."""
    name = dataset_name(agent)
    try:
        return (name if api.get_dataset(project, name) else None), None
    except Exception as e:
        return None, str(e)
