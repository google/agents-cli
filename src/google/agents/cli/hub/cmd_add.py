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

"""agents-cli hub add."""

from __future__ import annotations

import json
import logging
import os
import shlex
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import click

from google.agents.cli import __version__
from google.agents.cli._click import directory_option, is_set_on_command_line
from google.agents.cli._gcp_client import GcpClient
from google.agents.cli._trust import require_confirmation
from google.agents.cli.extension._paths import user_cache_root, user_config_root
from google.agents.cli.hub import add_fields, records
from google.agents.cli.hub.live_cache import LiveListingCache
from google.agents.cli.hub.local_store import LOCAL_NONE_RESOURCE, open_local_store
from google.agents.cli.hub.membership import (
    join_acc,
    plan_put,
    plan_put_local,
    put,
    put_local,
)
from google.agents.cli.hub.record_check import is_extension_target, none_service_name
from google.agents.cli.hub.scan import ScanPlan, plan_scan
from google.agents.cli.hub.telemetry import provision_trajectories
from google.agents.cli.hub.tiers import TIERS


def _confirm_prompt(kw: dict[str, Any]) -> str:
    if kw.get("local"):
        return "Write a local catalog record for this agent?"
    if kw.get("resource") is None and not kw.get("scan"):
        if is_set_on_command_line("project") and kw.get("project"):
            return f"Register this agent (no endpoint) in {kw['project']}'s catalog?"
    return "Write a catalog record for this agent, and create its BigQuery trajectory objects?"


@click.command("add")
@click.argument("resource", required=False)
@directory_option(
    help="Workspace directory for local agent discovery (defaults to current directory)."
)
@click.option("--agent", default=None, help="Name the agent shows under.")
@click.option(
    "--scan",
    is_flag=True,
    default=False,
    help="Import every agent in --catalog-project that has no record yet, instead of one "
    "RESOURCE. Needs --catalog-project. Finds Agent Runtime engines and Cloud Run services "
    "deployed by agents-cli, ADK or Agent Garden (by their labels); add other "
    "services one by one. Lists as you, with your own sign-in, so it does not run as "
    "a service account. Always asks before writing unless --yes, so -i adds nothing.",
)
@click.option(
    "--exclude",
    "exclude",
    multiple=True,
    metavar="NAME",
    help="With --scan, skip the agent with this name. Repeat for several.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Print what would be written and write nothing. For a remote record it reads "
    "the existing record and Agent Registry entry unless --offline is passed; local "
    "writes stay offline.",
)
@click.option(
    "--offline",
    is_flag=True,
    default=False,
    help="With --dry-run, skip reading the existing record and Agent Registry entry "
    '(marks merged_from as "unknown").',
)
@click.option(
    "--replace",
    "replace_record",
    is_flag=True,
    default=False,
    help="Overwrite an existing record with only the fields given here instead of "
    "merging into it.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    default=False,
    help="With --dry-run for one agent, print the plan as hub-add-plan/v1 JSON.",
)
@click.option(
    "--environment",
    "env_name",
    default=None,
    envvar=records.ENV_VAR,
    show_default="dev",
    help="Catalog environment, e.g. dev, staging, prod.",
)
@click.option(
    "--tier",
    default=None,
    type=click.Choice(TIERS),
    help="Environment tier (dev, staging, or prod) for custom --environment names.",
)
@click.option(
    "--local",
    "local",
    is_flag=True,
    default=False,
    help="Write the record locally under ~/.config/agents-cli/registry/ instead of "
    "a remote catalog. Makes no network call. Not with --catalog-project or --scan.",
)
@click.option(
    "--catalog-project",
    "project",
    default=None,
    envvar=records.HOME_PROJECT_VAR,
    show_default="the project in the resource name",
    help="Catalog project: the home project whose gs://<P>-agents-cli holds "
    "the records. With --scan, also the project to scan.",
)
@click.option(
    "--target",
    default=None,
    callback=lambda _ctx, _param, value: _check_target(value),
    help="What the resource is: "
    f"{', '.join(records.USER_TARGETS)}, or the target of the extension that serves "
    "the agent (with --fleet). Needed only for a bare name.",
)
@click.option(
    "--region",
    default=None,
    help="Location of a bare name. Also the catalog bucket's location if it is "
    "created. With --scan, only this region is scanned.",
)
@click.option(
    "--fleet",
    default=None,
    metavar="PROJECT/...",
    help="The fleet an extension's agents run in, in the extension's own form "
    "(project/zone/cluster/namespace for Substrate). Only with an extension's "
    "--target; its first part must be the home project.",
)
@click.option(
    "--telemetry-dataset",
    default=None,
    help="BigQuery dataset to create and record for the agent's trajectories. Beats "
    "the service's BQ_ANALYTICS_DATASET_ID, which the agent still writes to; use it "
    "for an agent that has no writer yet.",
)
@click.option(
    "--repo", default=None, help="Repo of the agent's code, such as github.com/acme/bot."
)
@click.option("--ref", default=None, help="Git commit SHA deployed.")
@click.option("--deployed-by", default=None, help="Who deployed it (an email).")
@click.option("--framework", default=None, help="Framework, such as google-adk.")
@click.option("--framework-version", default=None, help="Version of the framework.")
@click.option("--harness", default=None, help="Harness, such as adk or claude-code.")
@click.option(
    "--manifest-path", default=None, help="Path of agents-cli-manifest.yaml in the repo."
)
@click.option("--language", default=None, help="Language of the agent's code.")
@click.option(
    "--url",
    default=None,
    help="The agent's own http(s) URL, when it differs from RESOURCE.",
)
@click.option(
    "--trajectories",
    default=None,
    help="Where its trajectories are: a gs:// prefix, a bq://[project.]dataset, or (with --local) "
    "a file:///ABSOLUTE/DIR folder. Beats BigQuery provisioning (nothing is created); "
    "not with --telemetry-dataset.",
)
@click.option(
    "--run-url", default=None, help="The CI run that deployed it (an http(s) URL)."
)
@click.option(
    "--deployed-project",
    default=None,
    help="The record's project: the project id it runs in, for a URL that names none.",
)
@click.option(
    "--protocol",
    "protocols",
    multiple=True,
    type=click.Choice(add_fields.PROTOCOLS),
    help="A protocol the agent speaks. Repeat for several.",
)
@click.option(
    "--owner", "owners", multiple=True, help="An owner (an email). Repeat for several."
)
@click.option(
    "--eval-source",
    "eval_sources",
    multiple=True,
    metavar="EXT=gs://B/F",
    help="Where extension EXT's evals hook reads this agent's results. Repeat for "
    "several extensions. Without RESOURCE, pass --local for a local record or "
    "--catalog-project P for a remote no-endpoint record.",
)
@require_confirmation(_confirm_prompt)
def cmd_add(
    resource: str | None,
    *,
    directory: Path | None = None,
    agent: str | None,
    scan: bool,
    dry_run: bool,
    offline: bool,
    replace_record: bool,
    as_json: bool,
    exclude: tuple[str, ...],
    env_name: str | None,
    local: bool,
    project: str | None,
    target: str | None,
    region: str | None,
    fleet: str | None,
    telemetry_dataset: str | None,
    protocols: tuple[str, ...],
    owners: tuple[str, ...],
    eval_sources: tuple[str, ...],
    auto_approve: bool,
    **scalars: str | None,
) -> None:
    """Register an agent locally or in a remote catalog.

    With --catalog-project (or a RESOURCE that names a project), puts the ACC marker in
    the agent's Agent Registry entry (an engine's description; Cloud Run
    services and URLs are registered first), then writes
    gs://<project>-agents-cli/registry/<agent>~<env>.json, creating the bucket
    on the first write. An extension's fleet keeps its record at
    agents/<agent>/<env>.json. Run it after deploying with another tool, or for
    an agent that hub agents list shows as unlisted.

    With --local, writes the same acc-record/v1 locally to
    ~/.config/agents-cli/registry/<agent>~<env>.json with no network call.
    Local records have no Agent Registry entry and contribute only trajectories
    and eval_sources when no remote record exists for (agent, env); any
    RESOURCE or --url is stored as data only.

    Adding to an existing record merges by default: scalars replace when given,
    --eval-source merges per extension, and --owner and --protocol replace when
    given. Pass --replace to overwrite the record with only the fields given
    here (plus identity). Adding a real RESOURCE to a no-endpoint (`none`)
    record upgrades it and (for remote records) deletes the old no-endpoint
    Service; a different RESOURCE on any other target is refused until you run
    `hub remove`.

    For a remote agent that writes BigQuery Agent Analytics rows, also creates
    its dataset, session-clustered agent_events table and trajectory_summaries
    view as you, lets its identity write to the dataset (dataset access only,
    never project IAM) and records bq://project.dataset. A step you may not
    take is printed as an `agents-cli telemetry setup` command; it never fails
    the add.

    Every field of the record a person can know is a flag (--repo, --ref,
    --framework, --url, --owner, --protocol, --eval-source, ...). Each is
    checked before anything is written. With no RESOURCE, pass --local or
    --catalog-project P on the command line (and at least one field besides identity):
    updates an existing record keeping its target and resource, or writes a
    no-endpoint record (target `none`).

    --dry-run prints what would be written and writes nothing. For a remote
    record it reads the existing record and Agent Registry entry unless
    --offline is passed; --local writes stay offline. --json prints it as
    hub-add-plan/v1: an object with schema, destination ("remote" or "local"),
    record (the acc-record/v1 it would write), path (its gs:// URL or local
    file path), registry ("create", "mark", "unchanged", "delete-old", "none",
    or "unknown" with --offline), merged_from (the existing record, null, or
    "unknown" with --offline), command (the agents-cli argv that does it) and
    notes (what else it does).

    With --scan, lists the agents in --catalog-project that have no record for --environment,
    asks once, and writes one record each, named after the deployment. Names
    that are taken, clash or are not valid are skipped, never renamed. Exits 1
    if any write failed. Without a terminal, pass --yes.

    \b
    Examples:
      agents-cli hub add projects/acme/locations/us-central1/services/bot --agent bot --environment prod
      agents-cli hub add https://bot.example.com --agent bot --environment prod --catalog-project acme
      agents-cli hub add --agent bench-bot --catalog-project acme --eval-source harbor=gs://acme-evals/bench
      agents-cli hub add --agent bench-bot --local --eval-source harbor=gs://acme-evals/bench
      agents-cli hub add --scan --catalog-project acme --environment dev --dry-run
      agents-cli hub add https://bot.example.com --agent bot --catalog-project acme-dev --repo github.com/acme/bot --owner me@acme.com --dry-run --json
    """
    given: dict[str, Any] = {k: v for k, v in scalars.items() if v is not None}
    if protocols:
        given["protocols"] = list(protocols)
    if owners:
        given["owners"] = list(owners)
    if scan:
        if local:
            raise click.UsageError("--local does not work with --scan.")
        _check_scan_options(
            resource,
            agent=agent,
            target=target,
            telemetry_dataset=telemetry_dataset,
            as_json=as_json,
            offline=offline,
            replace_record=replace_record,
            eval_sources=eval_sources,
            given=given,
        )
        _scan(
            project=project,
            env_name=env_name,
            region=region,
            dry_run=dry_run,
            exclude=exclude,
            auto_approve=auto_approve,
            cwd=directory,
        )
        return
    if exclude:
        raise click.UsageError("--exclude only works with --scan.")
    if local and is_set_on_command_line("project"):
        raise click.UsageError(
            "--local and --catalog-project do not go together: pass --local for a local "
            "record, or --catalog-project for a remote catalog."
        )
    if local and telemetry_dataset is not None:
        raise click.UsageError(
            "--telemetry-dataset does not work with --local: local writes make no "
            "cloud calls."
        )
    if as_json and not dry_run:
        raise click.UsageError("--json only works with --dry-run.")
    if offline and not dry_run:
        raise click.UsageError("--offline only works with --dry-run.")
    if given.get("trajectories") and telemetry_dataset:
        raise click.UsageError(
            "--trajectories and --telemetry-dataset do not go together: one names "
            "where the trajectories are, the other creates a dataset for them."
        )
    try:
        sources = add_fields.parse_eval_source_flags(eval_sources)
        fields = add_fields.clean_fields({**given, "eval_sources": sources})
    except add_fields.FieldError as e:
        raise click.UsageError(str(e)) from e
    if not local and str(fields.get("trajectories") or "").startswith("file://"):
        raise click.UsageError(
            "--trajectories file:// only works with --local: a remote record would point other people at your disk."
        )
    if agent is None:
        raise click.UsageError("Missing option '--agent'.")
    records.check_name(agent, "agent")

    if local:
        _add_local(
            resource,
            agent=agent,
            env_name=env_name,
            target=target,
            region=region,
            fleet=fleet,
            fields=fields,
            replace_record=replace_record,
            dry_run=dry_run,
            offline=offline,
            as_json=as_json,
        )
        return

    def command(resource: str | None) -> list[str]:
        return add_fields.add_command(
            resource,
            agent=agent,
            env_name=env_name,
            project=project,
            target=target,
            region=region,
            fleet=fleet,
            telemetry_dataset=telemetry_dataset,
            replace=replace_record,
            fields=fields,
        )

    if resource is None:
        if is_set_on_command_line("project"):
            _add_no_resource_remote(
                agent=agent,
                project=project,
                env_name=env_name,
                target=target,
                region=region,
                fleet=fleet,
                telemetry_dataset=telemetry_dataset,
                fields=fields,
                replace_record=replace_record,
                dry_run=dry_run,
                offline=offline,
                as_json=as_json,
                command=command(None),
            )
            return
        raise click.UsageError(
            "Missing destination for a record without RESOURCE. "
            "Pass --local, or --catalog-project P for the catalog ACC instances read."
        )
    if is_extension_target(target) and not fleet:
        raise click.UsageError(
            f"--target {target} is not one of {', '.join(records.USER_TARGETS)}, so it "
            "needs --fleet: an extension's record names the fleet its hook reads."
        )
    resource_project, resource_region = records.resource_project_and_region(resource)
    kind, full_resource = records.classify_resource(
        resource, target=target, project=project or resource_project, region=region
    )
    resource_project, resource_region = records.resource_project_and_region(full_resource)
    destination = records.resolve_outside_target(
        env_flag=env_name,
        home_flag=project,
        resource_project=resource_project,
        config=None,
        environ=os.environ,
    )
    if fleet:
        _check_fleet(fleet, kind, destination.home)
    owned_fields: dict[str, Any] = {
        "agents_cli_version": __version__,
        **{k: v for k, v in fields.items() if k != "deployed_project"},
    }
    if fields.get("deployed_project"):
        owned_fields["project"] = fields["deployed_project"]
    if fleet:
        owned_fields["fleet"] = fleet

    if is_extension_target(kind):
        # Extension-target records stay at agents/ and do not merge.
        record = records.build_record(
            agent=agent,
            env=destination.env,
            target=kind,
            resource=full_resource,
            written_by="add",
            **owned_fields,
        )
        if dry_run:
            _emit_plan(
                _record_plan(
                    record,
                    destination,
                    kind,
                    command=command(resource),
                    registry_action="none",
                    merged_from=None,
                    replace_record=replace_record,
                    provisions_bq=not record.get("trajectories"),
                ),
                as_json=as_json,
            )
            return
        store = records.open_store()
        location = region or resource_region or records.DEFAULT_BUCKET_LOCATION
        where = store.write_record(destination.home, record, location=location)
        click.echo(f"Wrote {where}")
        _print_remote_post_write(record)
        return

    if dry_run:
        if offline:
            record = records.merge(
                None,
                {
                    **owned_fields,
                    "agent": agent,
                    "env": destination.env,
                    "target": kind,
                    "resource": full_resource,
                    "written_by": "add",
                },
                replace=replace_record,
            )
            _emit_plan(
                _record_plan(
                    record,
                    destination,
                    kind,
                    command=command(resource),
                    registry_action="unknown",
                    merged_from="unknown",
                    replace_record=replace_record,
                    provisions_bq=not record.get("trajectories"),
                ),
                as_json=as_json,
            )
            return
        store = records.open_store()
        plan = plan_put(
            store,
            destination.home,
            agent,
            destination.env,
            owned_fields,
            resource=full_resource,
            target=kind,
            written_by="add",
            replace=replace_record,
            inspect_registry=True,
        )
        _emit_plan(
            _record_plan(
                plan.record,
                destination,
                str(plan.record["target"]),
                command=command(resource),
                registry_action=plan.registry,
                merged_from=plan.existing,
                replace_record=replace_record,
                provisions_bq=not plan.record.get("trajectories"),
            ),
            as_json=as_json,
        )
        return

    store = records.open_store()
    if not fields.get("trajectories"):
        # Check conflicts and bad existing records before provisioning BigQuery.
        plan = plan_put(
            store,
            destination.home,
            agent,
            destination.env,
            owned_fields,
            resource=full_resource,
            target=kind,
            written_by="add",
            replace=replace_record,
        )
        if telemetry_dataset is not None or not plan.record.get("trajectories"):
            found_traj = _trajectories(
                agent=agent,
                kind=kind,
                resource=full_resource,
                region=region or resource_region,
                dataset=telemetry_dataset,
            )
            if found_traj:
                owned_fields["trajectories"] = found_traj
    location = region or resource_region or records.DEFAULT_BUCKET_LOCATION
    result = put(
        store,
        destination.home,
        agent,
        destination.env,
        owned_fields,
        resource=full_resource,
        target=kind,
        written_by="add",
        location=location,
        retry="agents-cli " + shlex.join(command(resource)),
        replace=replace_record,
    )
    click.echo(f"Wrote {result.url}")
    _print_remote_post_write(result.record)


def _add_local(
    resource: str | None,
    *,
    agent: str,
    env_name: str | None,
    target: str | None,
    region: str | None,
    fleet: str | None,
    fields: dict[str, Any],
    replace_record: bool,
    dry_run: bool,
    offline: bool,
    as_json: bool,
) -> None:
    """Write or merge a local record under `~/.config/agents-cli/registry/` with no network calls."""
    env = env_name or os.environ.get(records.ENV_VAR) or records.DEFAULT_ENV
    records.check_name(env, "env")
    if resource is None:
        if target is not None:
            raise click.UsageError("--target needs a RESOURCE.")
        if fleet is not None:
            raise click.UsageError(
                "--fleet needs a RESOURCE and an extension's --target."
            )
        if not fields:
            raise click.UsageError(
                "Pass at least one field besides --agent and --local, such as "
                "--eval-source, --trajectories or --repo."
            )
        kind: str | None = None
        full_resource: str | None = None
    else:
        resource_project, _ = records.resource_project_and_region(resource)
        kind, full_resource = records.classify_resource(
            resource,
            target=target,
            project=fields.get("deployed_project") or resource_project,
            region=region,
        )
    owned_fields: dict[str, Any] = {
        "agents_cli_version": __version__,
        **{k: v for k, v in fields.items() if k != "deployed_project"},
    }
    if fields.get("deployed_project"):
        owned_fields["project"] = fields["deployed_project"]
    if fleet:
        owned_fields["fleet"] = fleet

    store = open_local_store()
    local_path = str(store.path_for(agent, env))
    cmd = add_fields.add_command(
        resource,
        agent=agent,
        env_name=env_name,
        local=True,
        target=target,
        region=region,
        fleet=fleet,
        replace=replace_record,
        fields=fields,
    )
    if dry_run:
        if offline:
            resolved_target = kind or "none"
            resolved_resource = full_resource or LOCAL_NONE_RESOURCE
            record = records.merge(
                None,
                {
                    **owned_fields,
                    "agent": agent,
                    "env": env,
                    "target": resolved_target,
                    "resource": resolved_resource,
                    "written_by": "add",
                },
                replace=replace_record,
            )
            record.pop("entry", None)
            _emit_plan(
                _local_plan(
                    record,
                    local_path,
                    command=cmd,
                    merged_from="unknown",
                    replace_record=replace_record,
                ),
                as_json=as_json,
            )
            return
        plan = plan_put_local(
            store,
            agent,
            env,
            owned_fields,
            resource=full_resource,
            target=kind,
            written_by="add",
            replace=replace_record,
        )
        _emit_plan(
            _local_plan(
                plan.record,
                str(store.path_for(agent, env, deployment_id=plan.deployment_id)),
                command=cmd,
                merged_from=plan.existing,
                replace_record=replace_record,
            ),
            as_json=as_json,
        )
        return

    result = put_local(
        store,
        agent,
        env,
        owned_fields,
        resource=full_resource,
        target=kind,
        written_by="add",
        retry="agents-cli " + shlex.join(cmd),
        replace=replace_record,
    )
    click.echo(f"Wrote {result.url}")


def _add_no_resource_remote(
    *,
    agent: str,
    project: str | None,
    env_name: str | None,
    target: str | None,
    region: str | None,
    fleet: str | None,
    telemetry_dataset: str | None,
    fields: dict[str, Any],
    replace_record: bool,
    dry_run: bool,
    offline: bool,
    as_json: bool,
    command: list[str],
) -> None:
    """Update an existing remote record keeping its target/resource/entry, or write a `none` record."""
    if target is not None:
        raise click.UsageError("--target needs a RESOURCE.")
    if fleet is not None:
        raise click.UsageError("--fleet needs a RESOURCE and an extension's --target.")
    if telemetry_dataset is not None:
        raise click.UsageError(
            "--telemetry-dataset needs a RESOURCE: an agent with no endpoint has no "
            "runtime to provision BigQuery for."
        )
    if not fields:
        raise click.UsageError(
            "Pass at least one field besides --agent and --catalog-project, such as "
            "--eval-source, --trajectories or --repo."
        )
    home = records.check_project(project or "")
    destination = records.resolve_outside_target(
        env_flag=env_name,
        home_flag=home,
        resource_project=None,
        config=None,
        environ=os.environ,
    )
    owned_fields: dict[str, Any] = {
        "agents_cli_version": __version__,
        **{k: v for k, v in fields.items() if k != "deployed_project"},
    }
    if fields.get("deployed_project"):
        owned_fields["project"] = fields["deployed_project"]

    if dry_run:
        if offline:
            entry = none_service_name(destination.home, agent, destination.env)
            record = records.merge(
                None,
                {
                    **owned_fields,
                    "agent": agent,
                    "env": destination.env,
                    "target": "none",
                    "resource": entry,
                    "entry": entry,
                    "written_by": "add",
                },
                replace=replace_record,
            )
            _emit_plan(
                _record_plan(
                    record,
                    destination,
                    "none",
                    command=command,
                    registry_action="unknown",
                    merged_from="unknown",
                    replace_record=replace_record,
                    provisions_bq=False,
                ),
                as_json=as_json,
            )
            return
        store = records.open_store()
        plan = plan_put(
            store,
            destination.home,
            agent,
            destination.env,
            owned_fields,
            resource=None,
            written_by="add",
            replace=replace_record,
            inspect_registry=True,
        )
        _emit_plan(
            _record_plan(
                plan.record,
                destination,
                str(plan.record["target"]),
                command=command,
                registry_action=plan.registry,
                merged_from=plan.existing,
                replace_record=replace_record,
                provisions_bq=False,
            ),
            as_json=as_json,
        )
        return

    store = records.open_store()
    location = region or records.DEFAULT_BUCKET_LOCATION
    result = put(
        store,
        destination.home,
        agent,
        destination.env,
        owned_fields,
        resource=None,
        written_by="add",
        location=location,
        retry="agents-cli " + shlex.join(command),
        replace=replace_record,
    )
    click.echo(f"Wrote {result.url}")
    _print_remote_post_write(result.record)


def _print_remote_post_write(record: Mapping[str, Any]) -> None:
    """Print bucket viewer grant lines for `eval_sources` (never run) and team-instance freshness."""
    sources = record.get("eval_sources")
    if isinstance(sources, Mapping) and sources:
        buckets = dict.fromkeys(str(loc).split("/")[2] for loc in sources.values())
        for bucket in buckets:
            click.echo(
                "gcloud storage buckets add-iam-policy-binding "
                f"gs://{bucket} --member user:<PERSON> "
                "--role roles/storage.objectViewer"
            )
    click.echo(
        "A team instance shows this entry within its cache window "
        "(30 s fresh, up to 10 min stale)."
    )


PLAN_SCHEMA = "hub-add-plan/v1"


def _local_plan(
    record: dict[str, Any],
    path: str,
    *,
    command: list[str],
    merged_from: dict[str, Any] | str | None,
    replace_record: bool,
) -> dict[str, Any]:
    notes: list[str] = [
        "Local record only: no Agent Registry entry and no cloud calls. "
        "Used by your local hub when no remote record exists for this agent and env."
    ]
    if merged_from == "unknown":
        notes.append("--offline skipped reading the existing local record.")
        if record.get("target") == "none":
            notes.append(
                "If a local record already exists for this agent and env, it keeps "
                "its existing target and resource."
            )
    elif merged_from is not None:
        if replace_record:
            notes.append(f"Replaces the existing local record at {path}.")
        else:
            notes.append(f"Merges into the existing local record at {path}.")
    else:
        notes.append(f"Creates a new local record at {path}.")
    return {
        "schema": PLAN_SCHEMA,
        "destination": "local",
        "record": record,
        "path": path,
        "registry": "none",
        "merged_from": merged_from,
        "command": command,
        "notes": notes,
    }


def _record_plan(
    record: dict[str, Any],
    destination: records.RecordTarget,
    kind: str,
    *,
    command: list[str],
    registry_action: str,
    merged_from: dict[str, Any] | str | None,
    replace_record: bool,
    provisions_bq: bool,
) -> dict[str, Any]:
    notes: list[str] = []
    dep_raw = record.get("deployment_id")
    dep_id = str(dep_raw) if isinstance(dep_raw, str) and dep_raw else None
    path = records.record_uri(
        destination.home, record["agent"], record["env"], kind, deployment_id=dep_id
    )
    if is_extension_target(kind):
        notes.append(
            "An extension's fleet is not in Agent Registry: only the record is written."
        )
    elif registry_action == "delete-old":
        notes.append(
            "Upgrades the existing no-endpoint entry: marks the new Agent Registry "
            "entry, writes the record, then deletes the old no-endpoint Service."
        )
    elif registry_action == "unchanged":
        notes.append("The Agent Registry entry already carries the ACC marker.")
    elif kind == "none":
        notes.append(
            "Registers a no-endpoint Agent Registry Service in global in the home "
            "project with the ACC marker; the record's entry names it."
        )
    else:
        notes.append(
            "Marks the agent's Agent Registry entry (a Cloud Run service or URL gets "
            "a registry Service in the home project first); the record's entry names it."
        )
    if provisions_bq and kind != "none" and not record.get("trajectories"):
        notes.append(
            "Without --trajectories, creates the BigQuery trajectory objects as you "
            "where the agent writes agent_events, and records where they are."
        )
    if merged_from == "unknown":
        notes.append("--offline skipped reading the existing record and Agent Registry.")
        if kind == "none":
            notes.append(
                "If a record already exists for this agent and env, it keeps its "
                "existing target and resource instead of writing a none entry."
            )
    elif merged_from is not None:
        if replace_record:
            notes.append(f"Replaces the existing record at {path}.")
        else:
            notes.append(f"Merges into the existing record at {path}.")
    elif is_extension_target(kind):
        notes.append(f"Replaces the record at {path} if there is one.")
    else:
        notes.append(f"Creates a new record at {path}.")
    return {
        "schema": PLAN_SCHEMA,
        "destination": "remote",
        "record": record,
        "path": path,
        "registry": registry_action,
        "merged_from": merged_from,
        "command": command,
        "notes": notes,
    }


def _emit_plan(plan: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        click.echo(json.dumps(plan, indent=2))
        return
    click.echo("Dry run, nothing written.")
    click.echo(f"Would write {plan['path']}:")
    click.echo(json.dumps(plan["record"], indent=2))
    for note in plan["notes"]:
        click.echo(f"Note: {note}")
    click.echo("Command: agents-cli " + shlex.join(plan["command"]))


def _trajectories(
    *,
    agent: str,
    kind: str,
    resource: str,
    region: str | None,
    dataset: str | None,
) -> str | None:
    """Provision the agent's BigQuery objects; what to record, never an error."""
    project, _ = records.resource_project_and_region(resource)
    try:
        return provision_trajectories(
            agent=agent,
            kind=kind,
            resource=resource,
            project=project,
            region=region,
            dataset=dataset,
        )
    except Exception as e:  # BigQuery must never fail a registration
        click.secho(f"BigQuery telemetry skipped: {type(e).__name__}: {e}", fg="yellow")
        return None


def _check_scan_options(
    resource: str | None,
    *,
    agent: str | None,
    target: str | None,
    telemetry_dataset: str | None,
    as_json: bool,
    offline: bool,
    replace_record: bool,
    eval_sources: tuple[str, ...],
    given: dict[str, Any],
) -> None:
    if as_json or eval_sources or given:
        raise click.UsageError(
            "--json, --eval-source and the record field flags do not work with "
            "--scan: add the agent with RESOURCE."
        )
    if offline:
        raise click.UsageError("--offline does not work with --scan.")
    if replace_record:
        raise click.UsageError("--replace does not work with --scan.")
    if telemetry_dataset is not None:
        raise click.UsageError(
            "--telemetry-dataset does not work with --scan: a scan creates no BigQuery "
            "objects. Add the agent with RESOURCE, or run `agents-cli observability enable --provision-only`."
        )
    if resource is not None:
        raise click.UsageError(
            "--scan imports every agent in the project, so it takes no RESOURCE. "
            "Drop one of them."
        )
    if agent is not None:
        raise click.UsageError(
            "--agent does not work with --scan: each agent is named after its "
            "deployment. To pick a name, add that one with RESOURCE and --agent."
        )
    if target is not None:
        raise click.UsageError("--target does not work with --scan.")


def _scan(
    *,
    project: str | None,
    env_name: str | None,
    region: str | None,
    dry_run: bool,
    exclude: tuple[str, ...],
    auto_approve: bool,
    cwd: Path | None = None,
) -> None:
    if not project:
        raise click.UsageError("--scan needs --catalog-project, the project to scan.")
    destination = records.resolve_outside_target(
        env_flag=env_name,
        home_flag=project,
        resource_project=project,
        config=None,
        environ=os.environ,
    )
    # Before the slow listing, so a typo does not print a plan of unusable paths.
    records.check_name(destination.env, "env")
    client = GcpClient()
    store = records.open_store()
    plan, notes = _plan(
        client,
        store=store,
        project=project,
        destination=destination,
        region=region,
        exclude=exclude,
        cwd=cwd,
    )
    for note in notes:
        logging.warning("%s", note)
    _print_plan(plan, incomplete=bool(notes))
    if dry_run:
        click.echo(
            f"Dry run, nothing written. Would import {len(plan.candidates)}, "
            f"skipped {len(plan.skipped)}."
        )
        return
    if not plan.candidates:
        click.echo(f"Imported 0, skipped {len(plan.skipped)}, failed 0.")
        return
    if not auto_approve and not _confirm(len(plan.candidates), destination.env):
        click.echo(f"Nothing written. Imported 0, skipped {len(plan.skipped)}, failed 0.")
        return

    # One bucket check and creation up front: a bucket-level problem would
    # otherwise repeat for every agent. The per-record writes check it again.
    store.ensure_bucket(
        destination.home, location=region or records.DEFAULT_BUCKET_LOCATION
    )
    imported = 0
    raced: list[str] = []
    failed: list[tuple[str, str]] = []
    for candidate in plan.candidates:
        try:
            record = records.build_record(
                agent=candidate.agent,
                env=destination.env,
                target=candidate.target,
                resource=candidate.resource,
                written_by="add",
                display_name=candidate.display_name,
            )
            # Create-only: a record that appeared since the plan is never replaced.
            join_acc(
                store,
                destination.home,
                record,
                location=region or records.DEFAULT_BUCKET_LOCATION,
                retry=f"agents-cli hub add {candidate.resource} --agent "
                f"{candidate.agent} --environment {destination.env}",
                if_absent=True,
            )
        except records.RecordExistsError:
            raced.append(candidate.agent)
        except click.ClickException as e:
            failed.append((candidate.agent, e.message))
        else:
            imported += 1
    # A failed write may still have left a record, so the cache goes either way.
    account = client.account()
    if account:
        LiveListingCache(user_cache_root() / "hub").invalidate(account, project)
    for name in raced:
        click.echo(f"Skipped {name}: a record appeared while importing.")
    for name, message in failed:
        click.echo(f"Failed {name}: {message}")
    click.echo(
        f"Imported {imported}, skipped {len(plan.skipped) + len(raced)}, "
        f"failed {len(failed)}."
    )
    if failed:
        raise click.exceptions.Exit(1)


def _plan(
    client: GcpClient,
    *,
    store: records.CatalogStore,
    project: str,
    destination: records.RecordTarget,
    region: str | None,
    exclude: tuple[str, ...],
    cwd: Path | None = None,
) -> tuple[ScanPlan, list[str]]:
    """The import plan and the notes the listing made (a note can mean it is incomplete)."""
    # Lazy import: the listing code is heavy and only --scan needs it.
    from google.agents.cli.deployments.cmd_list import list_project_deployments

    listing = list_project_deployments(
        client,
        project=project,
        region=region,
        cwd=cwd if cwd is not None else Path.cwd(),
        user_config_dir=user_config_root(),
    )
    existing = store.list_existing(destination.home, env=destination.env)
    plan = plan_scan(
        listing["deployments"],
        home=destination.home,
        env=destination.env,
        existing=existing,
        exclude=exclude,
    )
    return plan, list(listing["notes"])


def _print_plan(plan: ScanPlan, *, incomplete: bool) -> None:
    if plan.candidates:
        rows = [
            ("AGENT", "TARGET", "REGION", "RESOURCE", "RECORD"),
            *((c.agent, c.target, c.region, c.resource, c.path) for c in plan.candidates),
        ]
        widths = [max(len(row[i]) for row in rows) for i in range(5)]
        for row in rows:
            line = "  ".join(cell.ljust(w) for cell, w in zip(row, widths, strict=True))
            click.echo(line.rstrip())
    elif incomplete and not plan.skipped:
        click.echo(
            "No agents found, but listing the project reported problems, so the "
            "list may be incomplete."
        )
    else:
        click.echo("No agents to import.")
    for skip in plan.skipped:
        hint = (
            f" To add it under your own name, run: {skip.command}" if skip.command else ""
        )
        click.echo(f"Skipped {skip.agent} ({skip.resource}): {skip.reason}.{hint}")


def _confirm(count: int, env: str) -> bool:
    if not sys.stdin.isatty():
        raise click.ClickException(
            f"Cannot ask whether to import {count} agents without a terminal. "
            "Pass --yes to import them, or --dry-run to only list them."
        )
    return click.confirm(f"Write {count} catalog records for env {env}?", default=False)


def _check_target(target: str | None) -> str | None:
    if target is None or target in records.USER_TARGETS or is_extension_target(target):
        return target
    raise click.BadParameter(
        f"'{target}' is not a target. Use one of: {', '.join(records.USER_TARGETS)}, "
        "or the target of the extension that serves the agent.",
        param_hint="'--target'",
    )


def _check_fleet(fleet: str, kind: str, home: str) -> None:
    if not is_extension_target(kind):
        raise click.UsageError("--fleet goes with the --target of an extension.")
    # The address is in the extension's own form (agents-list/v1 `fleet`): Substrate's
    # is PROJECT/ZONE/CLUSTER/NAMESPACE, a Cloud Run server's PROJECT/REGION/SERVICE.
    parts = fleet.split("/")
    if len(parts) < 2 or not all(parts):
        raise click.UsageError(
            f"--fleet '{fleet}' must be PROJECT/... with no empty part, for example "
            "acme-prod/us-central1-a/fleet/acme or acme-prod/us-central1/gateway."
        )
    if parts[0] != home:
        raise click.UsageError(
            f"--fleet project '{parts[0]}' must be the home project '{home}': "
            "ACC ignores a fleet outside the catalog that names it."
        )
