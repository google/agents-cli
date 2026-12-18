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

"""agents-cli deploy command — deploy the agent."""

import logging
import os
from dataclasses import replace
from pathlib import Path

import click
from click.core import ParameterSource

from google.agents.cli._click import (
    RemovedOption,
    directory_option,
    is_set_on_command_line,
    preserve_cwd,
)
from google.agents.cli._gcp_project import resolve_gcp_project
from google.agents.cli._json_output import (
    OutputMode,
    emit_result,
    json_output,
    output_mode,
    progress,
)
from google.agents.cli._project import (
    CREATE_PROJECT_HINT,
    LEGACY_MANIFEST_FILENAME,
    MANIFEST_RELPATH,
    NO_MANIFEST_FOUND,
    ProjectConfig,
    chdir_project_root,
    check_cli_version,
    find_project_root,
    manifest_relpath_for_project,
    read_project_config,
    require_deployment_target,
    resolve_deployment_metadata_path,
)
from google.agents.cli._remote import build_agent_runtime_passthrough_url
from google.agents.cli._targets import (
    AGENT_RUNTIME,
    CLOUD_RUN,
    DEPLOYABLE_TARGETS,
    GKE,
    TARGET_DISPLAY_NAMES,
)
from google.agents.cli.deploy import _preflight
from google.agents.cli.deploy._agent_runtime_validation import (
    validate_agent_runtime_deployment,
)
from google.agents.cli.deploy._bare_adk import (
    bare_adk_service_name,
    is_bare_python_adk_dir,
)
from google.agents.cli.deploy._bq_telemetry import (
    ANALYTICS_ENABLED_ENV,
    DATASET_ENV,
    BigQueryRest,
    DeployTelemetry,
    dataset_name,
    setup_command,
    uses_legacy_bq_analytics,
    valid_dataset_id,
)
from google.agents.cli.deploy._catalog import (
    WrittenRecord,
    require_env_tier,
    resolve_record_agent_name,
    write_deploy_failed,
    write_deploy_record,
    write_deploy_start,
)
from google.agents.cli.deploy._operation import (
    extract_project_and_location_from_resource,
    read_deployment_metadata_region,
    read_operation,
)
from google.agents.cli.deploy._result import DeployResult, deploy_result
from google.agents.cli.deploy._utils import (
    DEFAULT_CONCURRENCY,
    DEFAULT_CPU,
    DEFAULT_MAX_INSTANCES,
    DEFAULT_MEMORY,
    DEFAULT_MIN_INSTANCES,
    KeyValueChanges,
    MachineShape,
    check_dockerfile_lockfile,
    parse_kv_flag,
    parse_list_flag,
    read_project_dotenv,
    resolve_service_name,
    validate_deployment_region,
)
from google.agents.cli.deploy.agent_runtime import (
    agent_runtime_env,
    agent_runtime_writer,
    build_psc_interface_config,
    check_agent_runtime_operation,
    deploy_agent_runtime,
    list_agent_runtime_deployments,
    print_agent_runtime_dry_run,
)
from google.agents.cli.deploy.cloud_run import (
    _UNSET_PROJECT_NUMBER,
    check_cloud_run_status,
    cloud_run_resource,
    cloud_run_runtime_account,
    cloud_run_service_env,
    deploy_cloud_run,
    list_cloud_run_deployments,
)
from google.agents.cli.deploy.gke import deploy_gke, list_gke_deployments
from google.agents.cli.deployments.pricing._labels import sanitize_billing_label
from google.agents.cli.hub.records import resolve_record_env

_AGENT_RUNTIME = AGENT_RUNTIME
_CLOUD_RUN = CLOUD_RUN
_GKE = GKE
_DEPLOYMENT_TARGETS = DEPLOYABLE_TARGETS
_TARGET_DISPLAY_NAMES = TARGET_DISPLAY_NAMES


_SIZING_HINT = (
    "On GKE, configure sizing via Terraform and the HorizontalPodAutoscaler "
    "under deployment/terraform/."
)
_SECRETS_HINT = (
    "On GKE, mount secrets via Kubernetes Secrets or the Secret Manager CSI driver."
)
_LABELS_HINT = (
    "On GKE, resource labels are managed via Terraform under deployment/terraform/."
)
_ENV_VARS_HINT = (
    "On GKE, the deployment's env vars are managed via Terraform under "
    "deployment/terraform/."
)
# Flags that only some deployment targets support, in the order they are checked:
# (flag, targets that support it, hint shown on the other targets).
_TARGET_ONLY_FLAGS: tuple[tuple[str, tuple[str, ...], str], ...] = (
    ("--network-attachment", (_AGENT_RUNTIME,), ""),
    ("--dns-peering-domain", (_AGENT_RUNTIME,), ""),
    ("--dns-peering-project", (_AGENT_RUNTIME,), ""),
    ("--dns-peering-network", (_AGENT_RUNTIME,), ""),
    ("--agent-gateway-egress", (_AGENT_RUNTIME,), ""),
    ("--agent-gateway-ingress", (_AGENT_RUNTIME,), ""),
    ("--key", (_AGENT_RUNTIME,), ""),
    ("--agent-identity", (_AGENT_RUNTIME, _CLOUD_RUN), ""),
    ("--no-agent-identity", (_AGENT_RUNTIME, _CLOUD_RUN), ""),
    # TODO: b/555632530 - extend --update-only to Cloud Run and GKE, which have
    # the same "configuration owned by Terraform" problem but are untested for it.
    ("--update-only", (_AGENT_RUNTIME,), ""),
    ("--secrets", (_AGENT_RUNTIME, _CLOUD_RUN), _SECRETS_HINT),
    ("--remove-secrets", (_AGENT_RUNTIME, _CLOUD_RUN), _SECRETS_HINT),
    ("--clear-secrets", (_AGENT_RUNTIME, _CLOUD_RUN), _SECRETS_HINT),
    ("--build-args", (_AGENT_RUNTIME,), ""),
    ("--framework", (_AGENT_RUNTIME,), "Cloud Run and GKE record no framework."),
    ("--timeout", (_CLOUD_RUN,), ""),
    ("--ingress", (_CLOUD_RUN,), ""),
    ("--iap", (_CLOUD_RUN,), ""),
    (
        "--port",
        (_AGENT_RUNTIME, _CLOUD_RUN),
        "On GKE, the container port is set in the Kubernetes deployment under "
        "deployment/terraform/.",
    ),
    (
        "--service-account",
        (_AGENT_RUNTIME, _CLOUD_RUN),
        "On GKE, the workload's service account is managed via Terraform under "
        "deployment/terraform/.",
    ),
    ("--cluster-name", (_GKE,), ""),
    # On GKE these are owned by Terraform and the HorizontalPodAutoscaler; reject
    # them rather than silently ignoring them.
    ("--cpu", (_AGENT_RUNTIME, _CLOUD_RUN), _SIZING_HINT),
    ("--memory", (_AGENT_RUNTIME, _CLOUD_RUN), _SIZING_HINT),
    ("--min-instances", (_AGENT_RUNTIME, _CLOUD_RUN), _SIZING_HINT),
    ("--max-instances", (_AGENT_RUNTIME, _CLOUD_RUN), _SIZING_HINT),
    ("--concurrency", (_AGENT_RUNTIME, _CLOUD_RUN), _SIZING_HINT),
    ("--labels", (_AGENT_RUNTIME, _CLOUD_RUN), _LABELS_HINT),
    ("--remove-labels", (_AGENT_RUNTIME, _CLOUD_RUN), _LABELS_HINT),
    ("--clear-labels", (_AGENT_RUNTIME, _CLOUD_RUN), _LABELS_HINT),
    ("--remove-env-vars", (_AGENT_RUNTIME, _CLOUD_RUN), _ENV_VARS_HINT),
    ("--clear-env-vars", (_AGENT_RUNTIME, _CLOUD_RUN), _ENV_VARS_HINT),
    ("--no-wait", (_AGENT_RUNTIME, _CLOUD_RUN), ""),
)


def _reject_legacy_dry_run_short_flag(
    ctx: click.Context, _param: click.Parameter, value: bool
) -> None:
    if value:
        raise click.UsageError(
            "`-n` was removed from `deploy --dry-run` "
            "(`-n` is reserved for counts). Use `--dry-run` instead.",
            ctx=ctx,
        )


@click.command("deploy")
@json_output(events=True)
@directory_option(help="Agent project directory (defaults to current directory).")
@click.option("--project", default=None, help="GCP project ID.")
@click.option("--region", default=None, help="GCP region.")
@click.option(
    "--deployment-target",
    "-d",
    type=click.Choice(_DEPLOYMENT_TARGETS),
    default=None,
    help="Deployment target. Overrides agents-cli-manifest.yaml and lets deploy "
    "run without a manifest.",
)
@click.option(
    "--environment",
    "env_name",
    default=None,
    envvar="AGENTS_CLI_ENVIRONMENT",
    show_default="the manifest's environment for the project, else dev",
    help="Catalog environment, e.g. dev, staging, prod. "
    "For container env vars use --env-vars.",
)
@click.option(
    "--catalog-project",
    "home_project",
    default=None,
    envvar="AGENTS_CLI_CATALOG_PROJECT",
    show_default="the project deployed to",
    help="Catalog project: the home project whose gs://<P>-agents-cli holds the records.",
)
@click.option(
    "--secrets",
    "--update-secrets",
    "update_secrets",
    default=None,
    help="Comma-separated ENV=SECRET or ENV=SECRET:VERSION pairs "
    "(Agent Runtime, Cloud Run).",
)
@click.option(
    "--remove-secrets",
    default=None,
    help="Comma-separated secret KEYs to remove (Agent Runtime, Cloud Run). Keys "
    "that don't exist are ignored. A key can't appear in both --secrets and "
    "--remove-secrets. Cannot be combined with --clear-secrets.",
)
@click.option(
    "--clear-secrets",
    is_flag=True,
    default=False,
    help="Remove all secrets (Agent Runtime, Cloud Run), including ones set outside "
    "agents-cli (e.g. by Terraform); on Cloud Run this includes secrets mounted as "
    "volumes. Combine with --secrets to replace the secret set; the clear is "
    "applied first. Cannot be combined with --remove-secrets.",
)
@click.option(
    "--agent-identity/--no-agent-identity",
    default=None,
    help="Enable or disable Agent Identity. Passing neither leaves an existing "
    "agent's identity untouched (on update) or follows the project's identity "
    "default in agents-cli-manifest.yaml (on create).",
)
@click.option(
    "--env-vars",
    "--update-env-vars",
    "update_env_vars",
    default=None,
    help="Comma-separated KEY=VALUE env vars to add or update, applied on top of "
    "the project .env.",
)
@click.option(
    "--remove-env-vars",
    default=None,
    help="Comma-separated env var KEYs to remove (Agent Runtime, Cloud Run). Keys "
    "that don't exist are ignored. A key can't appear in --remove-env-vars and in "
    "--env-vars or the project .env. Cannot be combined with --clear-env-vars.",
)
@click.option(
    "--clear-env-vars",
    is_flag=True,
    default=False,
    help="Remove all env vars (Agent Runtime, Cloud Run), including ones set "
    "outside agents-cli (e.g. by Terraform); secrets are kept. The project .env, "
    "--env-vars and agents-cli's defaults are applied after the clear. Cannot be "
    "combined with --remove-env-vars.",
)
@click.option(
    "--iap",
    is_flag=True,
    default=False,
    help="Enable Identity-Aware Proxy (Cloud Run).",
)
@click.option(
    "--port",
    default=None,
    type=int,
    help="Container port (Cloud Run / Agent Runtime).",
)
@click.option(
    "--framework",
    default=None,
    show_default="the framework recorded in agents-cli-manifest.yaml",
    help=(
        "Framework the deployed container implements (Agent Runtime only). "
        "Sets agent_framework on the Agent Runtime resource, which the Google "
        "Cloud console reads to pick a playground. The API owns the accepted "
        "set and quietly falls back to 'custom' for anything else."
    ),
)
@click.option(
    "--memory",
    default=None,
    help=f"Memory limit (Agent Runtime, Cloud Run). Default: {DEFAULT_MEMORY}.",
)
# --cpu is a string (not int): CPU values may be fractional/suffixed.
@click.option(
    "--cpu",
    default=None,
    help=f"CPU limit (Agent Runtime, Cloud Run). Default: {DEFAULT_CPU}.",
)
@click.option(
    "--min-instances",
    default=None,
    type=int,
    help="Minimum number of instances (Agent Runtime, Cloud Run). "
    f"Default: {DEFAULT_MIN_INSTANCES}.",
)
@click.option(
    "--max-instances",
    default=None,
    type=int,
    help="Maximum number of instances (Agent Runtime, Cloud Run). "
    f"Default: {DEFAULT_MAX_INSTANCES}.",
)
@click.option(
    "--concurrency",
    default=None,
    type=int,
    help="Concurrent requests per container (Agent Runtime, Cloud Run). "
    f"Default: {DEFAULT_CONCURRENCY}.",
)
@click.option(
    "--timeout",
    default=None,
    type=click.IntRange(1, 3600),
    help="Request timeout in seconds (Cloud Run). Raise it for requests or "
    "connections that outlive Cloud Run's 300s default, which a new service "
    "gets. Left unset, an existing service keeps the timeout it has.",
)
@click.option("--service-account", default=None, help="Service account email.")
@click.option(
    "--agent",
    "agent_override",
    default=None,
    help="Logical ACC agent name for the catalog record (defaults to manifest name or local agent folder).",
)
@click.option(
    "--service-name",
    "service_name_override",
    default=None,
    help="Override the deployed service name (Cloud Run service or Agent Runtime "
    "display name); defaults to the project name. Not supported for GKE. If you "
    "override it, consider updating your Terraform and CI (if present) — they "
    "derive resource names from the project name.",
)
@click.option(
    "--image",
    default=None,
    help="Prebuilt container image URI. Skips the source build. On Agent "
    "Runtime the image must be in Artifact Registry, readable by the "
    "Agent Runtime service agent.",
)
@click.option(
    "--build-args",
    default=None,
    help="Comma-separated KEY=VALUE args passed to the container image build "
    "(Agent Runtime).",
)
@click.option(
    "--labels",
    "--update-labels",
    "update_labels",
    default=None,
    help="Comma-separated KEY=VALUE resource labels to add or update (Agent "
    "Runtime, Cloud Run). Additive: adds/updates the labels you name; labels "
    "you don't name are preserved.",
)
@click.option(
    "--remove-labels",
    default=None,
    help="Comma-separated label KEYs to remove (Agent Runtime, Cloud Run). Keys "
    "that don't exist are ignored. A key can't appear in both --labels and "
    "--remove-labels. Cannot be combined with --clear-labels.",
)
@click.option(
    "--clear-labels",
    is_flag=True,
    default=False,
    help="Remove all resource labels (Agent Runtime, Cloud Run). Combine with "
    "--labels to replace the label set; the clear is applied first. Cannot be "
    "combined with --remove-labels.",
)
@click.option(
    "--cluster-name",
    default=None,
    help="Cluster name (GKE).",
)
@click.option(
    "--dry-run",
    "--dryrun",
    is_flag=True,
    default=False,
    help="Print what would be executed without running it. Also runs the "
    "pre-flight checks and exits non-zero if any fails. For Agent Runtime, "
    "Cloud Run and GKE, also run read-only Google Cloud checks.",
)
@click.option(
    "-n",
    "legacy_dry_run_short",
    cls=RemovedOption,
    is_flag=True,
    default=False,
    hidden=True,
    expose_value=False,
    callback=_reject_legacy_dry_run_short_flag,
    help="Removed: use --dry-run instead.",
)
@click.option(
    "--skip-preflight",
    is_flag=True,
    default=False,
    help="Skip the offline pre-flight checks that run before a source build "
    "(lockfile, build inputs, Python version).",
)
@click.option(
    "--list",
    "list_deployments",
    is_flag=True,
    default=False,
    help="List existing deployments and exit.",
)
@click.option(
    "--no-wait",
    "no_wait",
    is_flag=True,
    default=False,
    help="Start the deployment and return immediately.",
)
@click.option(
    "--update-only",
    "update_only",
    is_flag=True,
    default=False,
    help="Update an existing deployment, and fail if there is none to update "
    "instead of creating one (Agent Runtime).",
)
@click.option(
    "--status",
    "status",
    is_flag=True,
    default=False,
    help="Check the status of a pending --no-wait deployment.",
)
@click.option(
    "--interactive",
    "-i",
    is_flag=True,
    default=False,
    help="Enable interactive prompts for underlying tooling (gcloud, etc).",
)
@click.option(
    "--yes",
    "-y",
    "--auto-approve",
    "yes",
    is_flag=True,
    default=False,
    help="Non-interactive: deploy to the project resolved from gcloud config "
    "without asking for confirmation.",
)
# The old name of --yes, kept so existing scripts and CI keep working.
@click.option("--no-confirm-project", is_flag=True, default=False, hidden=True)
@click.option(
    "--network-attachment",
    default=None,
    help="Network attachment resource name for PSC interface (Agent Runtime). "
    "Enables private VPC connectivity. "
    "Format: projects/PROJECT/regions/REGION/networkAttachments/NAME",
)
@click.option(
    "--dns-peering-domain",
    default=None,
    help="DNS peering domain suffix, e.g. 'my-internal.corp.' (Agent Runtime, requires --network-attachment).",
)
@click.option(
    "--dns-peering-project",
    default=None,
    help="Project ID hosting the Cloud DNS managed zone for DNS peering (Agent Runtime, requires --network-attachment).",
)
@click.option(
    "--dns-peering-network",
    default=None,
    help="VPC network name in the target project for DNS peering (Agent Runtime, requires --network-attachment).",
)
@click.option(
    "--agent-gateway-egress",
    default=None,
    help="Full resource name of an existing Agent Gateway to route the agent's "
    "outbound traffic through (Agent Runtime). The gateway must have "
    "governedAccessPath=AGENT_TO_ANYWHERE. Pass an empty value to unbind. "
    "Omit the flag to leave the current binding alone.",
)
@click.option(
    "--agent-gateway-ingress",
    default=None,
    help="Full resource name of an existing Agent Gateway to route the agent's "
    "inbound traffic through (Agent Runtime). The gateway must have "
    "governedAccessPath=CLIENT_TO_AGENT. Pass an empty value to unbind. "
    "Omit the flag to leave the current binding alone.",
)
@click.option(
    "--key",
    default=None,
    help="Cloud KMS key for customer-managed encryption (Agent Runtime). "
    "Format: projects/PROJECT/locations/LOCATION/keyRings/RING/cryptoKeys/KEY. "
    "Set on create only; cannot be changed later.",
)
@click.option(
    "--ingress",
    type=click.Choice(["all", "internal", "internal-and-cloud-load-balancing"]),
    default=None,
    help="Ingress traffic allowed to the service (Cloud Run).",
)
@click.pass_context
def cmd_deploy(
    ctx: click.Context,
    *,
    directory: Path | None,
    project: str | None,
    region: str | None,
    deployment_target: str | None,
    env_name: str | None,
    home_project: str | None,
    update_secrets: str | None,
    remove_secrets: str | None,
    clear_secrets: bool,
    agent_identity: bool | None,
    update_env_vars: str | None,
    remove_env_vars: str | None,
    clear_env_vars: bool,
    iap: bool,
    ingress: str | None,
    port: int | None,
    framework: str | None,
    memory: str | None,
    cpu: str | None,
    min_instances: int | None,
    max_instances: int | None,
    concurrency: int | None,
    timeout: int | None,
    service_account: str | None,
    agent_override: str | None,
    service_name_override: str | None,
    image: str | None,
    cluster_name: str | None,
    dry_run: bool,
    skip_preflight: bool,
    list_deployments: bool,
    no_wait: bool,
    update_only: bool,
    status: bool,
    interactive: bool,
    yes: bool,
    no_confirm_project: bool,
    network_attachment: str | None,
    dns_peering_domain: str | None,
    dns_peering_project: str | None,
    dns_peering_network: str | None,
    agent_gateway_egress: str | None,
    agent_gateway_ingress: str | None,
    build_args: str | None,
    update_labels: str | None,
    remove_labels: str | None,
    clear_labels: bool,
    key: str | None,
) -> None:
    """Deploy the agent.

    \b
    Dispatches by deployment target configured in agents-cli-manifest.yaml:
      agent_runtime → Agent Runtime in Gemini platform
      cloud_run    → gcloud run deploy
      gke          → terraform + docker build + kubectl apply

    \b
    Pass --deployment-target to override the manifest, or to deploy without a
    manifest (e.g. from a built container or CI):
      agents-cli deploy --deployment-target cloud_run

    \b
    Use --list to show existing deployments:
      agents-cli deploy --list

    \b
    Use --no-wait to start a deployment and return immediately:
      agents-cli deploy --no-wait

    \b
    Use --status to check on a --no-wait deployment:
      agents-cli deploy --status

    \b
    Pass --json for one result document on stdout, or --events jsonl to stream
    progress and end with the result (what the ACC hub runs):
      agents-cli deploy --yes --events jsonl
    """
    if list_deployments and output_mode() is not OutputMode.HUMAN:
        raise click.UsageError(
            "--list prints a table for people. For deployments as JSON, run "
            "`agents-cli deployments list --json`."
        )
    with preserve_cwd():
        _run_deploy(
            ctx,
            directory=directory,
            project=project,
            region=region,
            deployment_target=deployment_target,
            env_name=env_name,
            home_project=home_project,
            update_secrets=update_secrets,
            remove_secrets=remove_secrets,
            clear_secrets=clear_secrets,
            agent_identity=agent_identity,
            update_env_vars=update_env_vars,
            remove_env_vars=remove_env_vars,
            clear_env_vars=clear_env_vars,
            iap=iap,
            ingress=ingress,
            port=port,
            framework=framework,
            memory=memory,
            cpu=cpu,
            min_instances=min_instances,
            max_instances=max_instances,
            concurrency=concurrency,
            timeout=timeout,
            service_account=service_account,
            agent_override=agent_override,
            service_name_override=service_name_override,
            image=image,
            cluster_name=cluster_name,
            dry_run=dry_run,
            skip_preflight=skip_preflight,
            list_deployments=list_deployments,
            no_wait=no_wait,
            update_only=update_only,
            status=status,
            interactive=interactive,
            yes=yes,
            no_confirm_project=no_confirm_project,
            network_attachment=network_attachment,
            dns_peering_domain=dns_peering_domain,
            dns_peering_project=dns_peering_project,
            dns_peering_network=dns_peering_network,
            agent_gateway_egress=agent_gateway_egress,
            agent_gateway_ingress=agent_gateway_ingress,
            build_args=build_args,
            update_labels=update_labels,
            remove_labels=remove_labels,
            clear_labels=clear_labels,
            key=key,
        )


def _run_deploy(
    ctx: click.Context,
    *,
    directory: Path | None,
    project: str | None,
    region: str | None,
    deployment_target: str | None,
    env_name: str | None,
    home_project: str | None,
    update_secrets: str | None,
    remove_secrets: str | None,
    clear_secrets: bool,
    agent_identity: bool | None,
    update_env_vars: str | None,
    remove_env_vars: str | None,
    clear_env_vars: bool,
    iap: bool,
    ingress: str | None,
    port: int | None,
    framework: str | None,
    memory: str | None,
    cpu: str | None,
    min_instances: int | None,
    max_instances: int | None,
    concurrency: int | None,
    timeout: int | None,
    service_account: str | None,
    agent_override: str | None,
    service_name_override: str | None,
    image: str | None,
    cluster_name: str | None,
    dry_run: bool,
    skip_preflight: bool,
    list_deployments: bool,
    no_wait: bool,
    update_only: bool,
    status: bool,
    interactive: bool,
    yes: bool,
    no_confirm_project: bool,
    network_attachment: str | None,
    dns_peering_domain: str | None,
    dns_peering_project: str | None,
    dns_peering_network: str | None,
    agent_gateway_egress: str | None,
    agent_gateway_ingress: str | None,
    build_args: str | None,
    update_labels: str | None,
    remove_labels: str | None,
    clear_labels: bool,
    key: str | None,
) -> None:
    progress("validate", "Checking the project and flags")
    cfg, has_manifest = _load_deploy_config(deployment_target, directory=directory)

    region_explicit = is_set_on_command_line("region")
    if region_explicit:
        region = region or cfg.region
    elif not status:
        meta_region = read_deployment_metadata_region()
        env_entry = cfg.environments.get(env_name) if env_name else None
        env_region = (
            env_entry.get("region")
            if isinstance(env_entry, dict) and isinstance(env_entry.get("region"), str)
            else None
        )
        region = meta_region or env_region or cfg.region
    else:
        region = region or cfg.region
    validate_deployment_region(region, cfg.deployment_target)
    if agent_override is not None:
        from google.agents.cli.hub.records import check_name

        check_name(agent_override, "agent")
    service_name = _resolve_deploy_service_name(cfg, service_name_override)

    if not has_manifest:
        _warn_deploying_without_manifest(cfg, service_name)

    project_explicitly_passed = bool(project)
    # Resolve project once upfront — all deployment targets need it
    project = resolve_gcp_project(project, required=True)

    if status:
        emit_result(
            _check_deploy_status(
                cfg,
                project,
                region,
                service_name,
                env=env_name,
                region_explicit=region_explicit,
            )
        )
        return

    if list_deployments:
        _list_deployments(cfg, project, region)
        return

    # Build PSC interface config from networking flags
    psc_interface_config = build_psc_interface_config(
        network_attachment=network_attachment,
        dns_peering_domain=dns_peering_domain,
        dns_peering_project=dns_peering_project,
        dns_peering_network=dns_peering_network,
    )

    shape = MachineShape(
        cpu=cpu,
        memory=memory,
        min_instances=min_instances,
        max_instances=max_instances,
        concurrency=concurrency,
    )
    _validate_flags_for_target(cfg.deployment_target, _passed_flags(ctx))
    framework = cfg.framework if framework is None else framework

    label_changes = _parse_key_value_flags(
        "labels", update_labels, remove_labels, clear_labels
    )
    # An explicitly empty --secrets has always cleared an Agent Runtime agent's
    # secrets; on Cloud Run it sends nothing.
    secret_changes = _parse_key_value_flags(
        "secrets",
        update_secrets,
        remove_secrets,
        clear_secrets
        or (update_secrets == "" and cfg.deployment_target == _AGENT_RUNTIME),
    )
    cli_env_changes = _parse_key_value_flags(
        "env-vars", update_env_vars, remove_env_vars, clear_env_vars
    )
    explicit_env_keys = frozenset(cli_env_changes.updates)
    env_var_changes = _merge_dotenv(cli_env_changes)

    if _builds_from_source(cfg, image):
        if skip_preflight:
            logging.info("Skipping pre-flight checks (--skip-preflight).")
        else:
            _preflight.check_before_deploy(Path.cwd(), dry_run=dry_run)
    if image and build_args:
        raise click.UsageError(
            "--image deploys a prebuilt image, so there is nothing to build. "
            "Drop --build-args, or drop --image to build from the Dockerfile."
        )

    require_env_tier(
        cfg=cfg,
        project=project,
        env_flag=env_name,
        has_manifest=has_manifest,
    )

    # Prompt only once every flag is known to be valid, so a bad flag never
    # costs the user a confirmation.
    if not project_explicitly_passed and not (yes or no_confirm_project):
        _confirm_resolved_project(project, interactive=interactive)

    resolved_env = resolve_record_env(
        env_flag=env_name,
        project=project,
        config=cfg,
        environ=os.environ,
    )
    resolved_agent = resolve_record_agent_name(
        cfg, service_name, agent_flag=agent_override
    )
    if not env_var_changes.clear:
        billing_defaults = {
            k: v
            for k, v in (
                ("ADK_AGENT", sanitize_billing_label(resolved_agent)),
                ("ADK_ENV", sanitize_billing_label(resolved_env)),
            )
            if v
            and k not in env_var_changes.updates
            and k not in env_var_changes.removals
        }
        if billing_defaults:
            env_var_changes = KeyValueChanges(
                updates={**billing_defaults, **env_var_changes.updates},
                removals=env_var_changes.removals,
                clear=env_var_changes.clear,
            )
    telemetry, env_var_changes = _prepare_bq_telemetry(
        cfg,
        project,
        region,
        service_name,
        env_var_changes,
        env_name=resolved_env,
        explicit_env_keys=explicit_env_keys,
        dry_run=dry_run,
    )
    # The dataset this deploy used, named only when the dataset itself exists.
    trajectories = (
        f"bq://{project}.{telemetry.dataset}"
        if telemetry and "dataset" not in telemetry.outcome.problems
        else None
    )
    telemetry_finish_ok: list[bool | None] = [None]

    def _observability_state() -> str:
        if telemetry is None:
            obs = cfg.observability_for_env(resolved_env)
            explicit_bq = (
                env_var_changes.updates.get(ANALYTICS_ENABLED_ENV)
                if ANALYTICS_ENABLED_ENV in explicit_env_keys
                else None
            )
            explicit_disabled = ANALYTICS_ENABLED_ENV in env_var_changes.removals or (
                explicit_bq is not None
                and explicit_bq.strip().lower() in ("off", "false", "0", "no", "")
            )
            if (
                obs is not None
                and obs.enabled
                and obs.backend == "bqaa"
                and not explicit_disabled
                and DATASET_ENV not in env_var_changes.removals
            ):
                return "waiting"
            return "off"
        if dry_run:
            return "waiting"
        if telemetry_finish_ok[0] is not None:
            return "on" if telemetry_finish_ok[0] else "waiting"
        return "on" if telemetry.outcome.ok else "waiting"

    def result(*, env: str | None = env_name, **fields) -> DeployResult:
        return deploy_result(
            cfg=cfg,
            project=project,
            region=region,
            service_name=service_name,
            env=env,
            trajectories=trajectories,
            observability=_observability_state(),
            agent=resolve_record_agent_name(cfg, service_name, agent_flag=agent_override),
            **fields,
        )

    registered_resource: str | None = None
    start_record: WrittenRecord | None = None
    register_warnings: list[str] = []

    def _mark_started(
        res: str,
        op: str | None = None,
        *,
        update_step: bool = True,
        project_number_out: list[str | None] | None = None,
    ) -> None:
        nonlocal registered_resource, start_record
        registered_resource = res
        rec = write_deploy_start(
            cfg=cfg,
            project=project,
            region=region,
            service_name=service_name,
            resource=res,
            env_flag=env_name,
            home_flag=home_project,
            agent_flag=agent_override,
            operation=op,
            trajectories=trajectories,
            warnings_out=register_warnings,
            project_number_out=project_number_out,
        )
        if rec is not None:
            start_record = rec
        resolved_env = rec.env if rec is not None else env_name
        data = {
            key: value
            for key, value in (
                ("deployment_id", rec.deployment_id if rec is not None else None),
                ("resource", res),
                ("env", resolved_env),
                ("target", cfg.deployment_target),
                ("display_name", service_name),
            )
            if value is not None
        }
        label = resolved_env or "dev"
        progress(
            "register_start",
            f"Registered {service_name} ({label})",
            data=data,
            update_step=update_step,
        )

    cloud_run_project_numbers: list[str | None] = []
    if not dry_run and cfg.deployment_target == _CLOUD_RUN:
        if image is None:
            check_dockerfile_lockfile(Path.cwd())
        _mark_started(
            cloud_run_resource(project, region, service_name),
            project_number_out=cloud_run_project_numbers,
        )

    if not dry_run:
        progress(
            "deploy",
            f"Deploying {service_name} to {_TARGET_DISPLAY_NAMES[cfg.deployment_target]}",
        )
    resource: str | None = None
    url: str | None = None
    deployed_identity: str | None = None
    try:
        if cfg.deployment_target == _AGENT_RUNTIME:
            if dry_run:
                report = validate_agent_runtime_deployment(
                    project=project,
                    region=region,
                    display_name=service_name,
                    service_account=service_account,
                    secrets=secret_changes.updates,
                    update_only=update_only,
                    agent_identity=agent_identity,
                    identity_type_default=cfg.agent_runtime_identity_default,
                    allow_new_service_name=bool(service_name_override),
                )
                print_agent_runtime_dry_run(
                    project=project,
                    region=region,
                    shape=shape,
                    update_only=update_only,
                    psc_interface_config=psc_interface_config,
                    agent_gateway_egress=agent_gateway_egress,
                    agent_gateway_ingress=agent_gateway_ingress,
                    kms_key=key,
                    port=port,
                    language=cfg.language,
                    secret_changes=secret_changes,
                    label_changes=label_changes,
                    agent_card_sync=cfg.is_a2a,
                    image=image,
                    env_var_changes=env_var_changes,
                )
                report.raise_if_failed()
                emit_result(result(status="dry_run"))
                return
            deployed = deploy_agent_runtime(
                cfg=cfg,
                project=project,
                location=region,
                display_name=service_name,
                env_var_changes=env_var_changes,
                secret_changes=secret_changes,
                label_changes=label_changes,
                service_account=service_account,
                agent_identity=agent_identity,
                no_wait=no_wait,
                update_only=update_only,
                psc_interface_config=psc_interface_config,
                agent_gateway_egress=agent_gateway_egress,
                agent_gateway_ingress=agent_gateway_ingress,
                build_args=build_args,
                image=image,
                port=port,
                framework=framework,
                cpu=shape.cpu,
                memory=shape.memory,
                min_instances=shape.min_instances,
                max_instances=shape.max_instances,
                container_concurrency=shape.concurrency,
                kms_key=key,
                allow_new_service_name=bool(service_name_override),
                on_resource_ready=lambda res, op: _mark_started(
                    res, op, update_step=False
                ),
                persist_metadata=has_manifest
                or resolve_deployment_metadata_path() is not None,
            )
            if deployed is not None and deployed.api_resource is not None:
                resource = deployed.api_resource.name
                if resource:
                    url = _agent_runtime_passthrough_url(region, resource)
            spec = getattr(getattr(deployed, "api_resource", None), "spec", None)
            eff = getattr(spec, "effective_identity", None)
            if isinstance(eff, str) and eff.strip():
                deployed_identity = agent_runtime_writer(deployed, service_account)
            elif isinstance(service_account, str) and service_account.strip():
                deployed_identity = service_account.strip()
            if telemetry:
                telemetry_finish_ok[0] = telemetry.finish(
                    lambda: agent_runtime_writer(deployed, service_account)
                ).ok

        elif cfg.deployment_target == _CLOUD_RUN:
            # Grant BigQuery telemetry access before booting the Cloud Run revision so
            # the container's startup readiness check does not log a transient 403.
            pre_writer: str | None = None
            if telemetry:
                pre_writer = cloud_run_runtime_account(
                    project=project,
                    region=region,
                    service_name=service_name,
                    service_account=service_account,
                    agent_identity=agent_identity,
                    identity_default=cfg.cloud_run_identity_default,
                )
                if pre_writer:
                    telemetry_finish_ok[0] = telemetry.finish(pre_writer).ok
            url = deploy_cloud_run(
                cfg=cfg,
                project=project,
                region=region,
                service_name=service_name,
                image=image,
                shape=shape,
                timeout=timeout,
                ingress=ingress,
                port=port,
                iap=iap,
                service_account=service_account,
                agent_identity=agent_identity,
                env_var_changes=env_var_changes,
                secret_changes=secret_changes,
                label_changes=label_changes,
                no_wait=no_wait,
                dry_run=dry_run,
                project_number=(
                    cloud_run_project_numbers[0]
                    if cloud_run_project_numbers
                    else _UNSET_PROJECT_NUMBER
                ),
            )
            resource = cloud_run_resource(project, region, service_name)
            deployed_identity = (
                pre_writer.strip()
                if isinstance(pre_writer, str) and pre_writer.strip()
                else service_account
            )
            if telemetry and not pre_writer:
                telemetry_finish_ok[0] = telemetry.finish(
                    lambda: cloud_run_runtime_account(
                        project=project,
                        region=region,
                        service_name=service_name,
                        service_account=service_account,
                        agent_identity=agent_identity,
                        identity_default=cfg.cloud_run_identity_default,
                    )
                ).ok

        elif cfg.deployment_target == _GKE:
            url = deploy_gke(
                project=project,
                region=region,
                image=image,
                cluster_name=cluster_name,
                env_var_changes=env_var_changes,
                dry_run=dry_run,
                service_name=service_name,
                session_type=cfg.session_type,
            )

        else:
            manifest_label = manifest_relpath_for_project(Path.cwd())
            raise click.ClickException(
                f"Unknown deployment target: {cfg.deployment_target}. "
                f"Set deployment_target in {manifest_label}."
            )
    except Exception as exc:
        if not dry_run and registered_resource is not None:
            write_deploy_failed(
                cfg=cfg,
                project=project,
                region=region,
                service_name=service_name,
                resource=registered_resource,
                error=str(exc),
                env_flag=env_name,
                home_flag=home_project,
                agent_flag=agent_override,
                trajectories=trajectories,
            )
        raise

    if dry_run:
        # Nothing was deployed, so no resource, URL or console page to point at.
        emit_result(result(status="dry_run"))
        return
    if no_wait:
        if start_record is None:
            logging.info(
                "Deployment started. Its catalog record is not written for --no-wait; "
                "run `agents-cli hub add` once it finishes."
            )
        else:
            logging.info(
                "Deployment started; registered in catalog as deploying (%s).",
                start_record.uri,
            )
        effective_resource = resource or registered_resource
        if url is None and cfg.deployment_target == _AGENT_RUNTIME and effective_resource:
            url = _agent_runtime_passthrough_url(region, effective_resource)
        emit_result(
            result(
                status="started",
                env=start_record.env if start_record else env_name,
                resource=effective_resource,
                url=url,
                operation=_pending_operation_name(),
                record=start_record.uri if start_record else None,
            )
        )
        return
    progress("write_record", "Writing the catalog record")
    record_warnings: list[str] = []
    record = write_deploy_record(
        cfg=cfg,
        project=project,
        region=region,
        service_name=service_name,
        env_flag=env_name,
        home_flag=home_project,
        agent_flag=agent_override,
        resource=resource or registered_resource,
        url=url,
        trajectories=trajectories,
        identity=deployed_identity,
        warnings_out=record_warnings,
    )
    emit_result(
        result(
            status="deployed",
            # The record's env also covers the manifest and AGENTS_CLI_ENVIRONMENT.
            env=record.env if record else env_name,
            resource=resource,
            url=url,
            record=record.uri if record else None,
            record_warning=record_warnings[0] if record_warnings else None,
        )
    )
    if output_mode() is OutputMode.HUMAN:
        from google.agents.cli._auto_start import agent_link

        if link := agent_link(Path.cwd(), command_path="deploy"):
            click.echo(f"View this agent in ACC: {link}")


def _load_deploy_config(
    deployment_target: str | None,
    *,
    directory: Path | None = None,
) -> tuple[ProjectConfig, bool]:
    """Resolve project config for a deploy.

    When --deployment-target is given, deploy can run without a manifest. A
    project root (when present) is chdir'd into because deploy builds from cwd
    (--source ., relative terraform dirs).

    Returns the config and whether a manifest was found; the caller warns about
    the fallback defaults (including the resolved service name) when it wasn't.
    """
    search_dir = directory.resolve() if directory is not None else None
    project_root = find_project_root(search_dir)
    if project_root is None and deployment_target is None:
        raise click.ClickException(
            f"{NO_MANIFEST_FOUND}\n"
            "  Run this command from your project root, pass -C/--directory or\n"
            "  --deployment-target to deploy without a manifest, or create a project first:\n"
            f"{CREATE_PROJECT_HINT}"
        )
    if project_root is not None:
        chdir_project_root(project_root)
    elif search_dir is not None:
        os.chdir(search_dir)

    cfg = read_project_config()
    check_cli_version(cfg)
    if deployment_target:  # explicit flag overrides the manifest
        cfg.deployment_target = deployment_target
    require_deployment_target(cfg)
    if cfg.deployment_target not in _DEPLOYMENT_TARGETS:
        manifest_label = manifest_relpath_for_project(Path.cwd())
        raise click.ClickException(
            f"Unknown deployment target '{cfg.deployment_target}'.\n"
            f"  Set create_params.deployment_target in {manifest_label} to one "
            f"of: {', '.join(_DEPLOYMENT_TARGETS)}, or pass --deployment-target."
        )

    return cfg, project_root is not None


def _disable_bq_analytics_env(
    env_var_changes: KeyValueChanges,
    *,
    explicit_env_keys: frozenset[str] = frozenset(),
) -> KeyValueChanges:
    """Set ``BQ_ANALYTICS=off`` and clear ``BQ_ANALYTICS_DATASET_ID`` unless explicitly set."""
    updates = dict(env_var_changes.updates)
    removals = list(env_var_changes.removals)
    if (
        ANALYTICS_ENABLED_ENV not in explicit_env_keys
        and ANALYTICS_ENABLED_ENV not in removals
    ):
        updates[ANALYTICS_ENABLED_ENV] = "off"
    if DATASET_ENV not in explicit_env_keys:
        updates.pop(DATASET_ENV, None)
        if not env_var_changes.clear and DATASET_ENV not in removals:
            removals.append(DATASET_ENV)
    return replace(env_var_changes, updates=updates, removals=tuple(removals))


def _prepare_bq_telemetry(
    cfg: ProjectConfig,
    project: str,
    region: str,
    service_name: str,
    env_var_changes: KeyValueChanges,
    *,
    env_name: str | None = None,
    explicit_env_keys: frozenset[str] = frozenset(),
    dry_run: bool,
) -> tuple[DeployTelemetry | None, KeyValueChanges]:
    """Reconcile BigQuery Agent Analytics with manifest observability settings or 1.x code signal.

    Precedence:
    1. Explicit ``environments.<env>.observability`` in ``.agents-cli/manifest.yaml``
       (or ``create_params.environments.<env>.observability`` in ``agents-cli-manifest.yaml``):
       - Explicit CLI ``--env-vars BQ_ANALYTICS=...`` or ``--remove-env-vars BQ_ANALYTICS``
         overrides the manifest setting; ``.env`` does not.
       - ``enabled: false`` (or ``backend != "bqaa"``) skips BigQuery provisioning, sets
         ``BQ_ANALYTICS=off``, and removes ``BQ_ANALYTICS_DATASET_ID`` unless explicitly
         forced on via ``--env-vars BQ_ANALYTICS=on`` (which proceeds to BQ provisioning).
       - ``enabled: true`` with ``backend: bqaa`` provisions the dataset/tables/views/IAM
         and sets ``BQ_ANALYTICS=on`` plus ``BQ_ANALYTICS_DATASET_ID`` (resolving
         ``--env-vars``/``.env`` > ``observability.config.dataset`` > live service >
         ``<service>_telemetry``), unless explicitly disabled or removed via CLI flags.
    2. Absent ``observability`` key (un-upgraded 1.x repos): keeps existing behavior,
       provisioning BQAA when ``uses_legacy_bq_analytics(cfg.agent_directory)`` is true
       (unless explicitly disabled or removed via CLI flags).
    """
    obs = cfg.observability_for_env(env_name)
    if cfg.deployment_target not in (_CLOUD_RUN, _AGENT_RUNTIME):
        if obs is not None:
            logging.warning(
                "Manifest observability settings for environment '%s' are not applied "
                "automatically for %s deployments; configure observability in Terraform.",
                env_name,
                cfg.deployment_target,
            )
        return None, env_var_changes

    explicit_bq = (
        env_var_changes.updates.get(ANALYTICS_ENABLED_ENV)
        if ANALYTICS_ENABLED_ENV in explicit_env_keys
        else None
    )
    explicit_bq_disabled = ANALYTICS_ENABLED_ENV in env_var_changes.removals or (
        explicit_bq is not None
        and explicit_bq.strip().lower() in ("off", "false", "0", "no", "")
    )
    explicit_bq_enabled = explicit_bq is not None and not explicit_bq_disabled

    inject_bq_enabled = False
    if obs is not None:
        if not obs.enabled:
            if not explicit_bq_enabled:
                env_var_changes = _disable_bq_analytics_env(
                    env_var_changes, explicit_env_keys=explicit_env_keys
                )
                if dry_run:
                    click.echo(
                        f"  Observability is disabled for environment '{env_name}' in "
                        f"manifest ({ANALYTICS_ENABLED_ENV}=off); skipping BigQuery setup."
                    )
                return None, env_var_changes
        elif obs.backend != "bqaa":
            if not explicit_bq_enabled:
                env_var_changes = _disable_bq_analytics_env(
                    env_var_changes, explicit_env_keys=explicit_env_keys
                )
                logging.info(
                    "Manifest observability backend for environment '%s' is '%s'; "
                    "skipping BigQuery Agent Analytics provisioning.",
                    env_name,
                    obs.backend,
                )
                return None, env_var_changes
        else:
            if explicit_bq_disabled or DATASET_ENV in env_var_changes.removals:
                return None, env_var_changes
            inject_bq_enabled = not explicit_bq_enabled
    elif uses_legacy_bq_analytics(cfg.agent_directory):
        if explicit_bq_disabled:
            return None, env_var_changes
    else:
        if not explicit_bq_enabled:
            return None, env_var_changes

    if DATASET_ENV in env_var_changes.removals:
        return None, env_var_changes

    manifest_dataset = obs.dataset if obs is not None else None
    dataset = env_var_changes.updates.get(DATASET_ENV) or manifest_dataset
    live = ""
    if not dataset and not dry_run:
        try:
            if cfg.deployment_target == _CLOUD_RUN:
                deployed = cloud_run_service_env(
                    project=project, region=region, service_name=service_name
                )
            else:
                deployed = agent_runtime_env(
                    project=project, location=region, display_name=service_name
                )
            live = deployed.get(DATASET_ENV, "")
        except Exception as e:
            command = setup_command(
                agent=service_name, project=project, region=region, writers=[]
            )
            click.secho(
                f"BigQuery telemetry skipped: could not read the deployed service ({e}), "
                "so its dataset is unknown and left unchanged. Once it can be read, run "
                f"`agents-cli deploy` again, or: {command}",
                fg="yellow",
            )
            return None, env_var_changes
    dataset = dataset or live or dataset_name(service_name)
    if not valid_dataset_id(dataset):
        click.secho(
            f"BigQuery telemetry skipped: {DATASET_ENV}='{dataset}' is not a BigQuery "
            "dataset id (letters, digits and underscores, up to 1024).",
            fg="yellow",
        )
        return None, env_var_changes
    extra_updates: dict[str, str] = {}
    if inject_bq_enabled:
        extra_updates[ANALYTICS_ENABLED_ENV] = "on"
    if (
        DATASET_ENV not in env_var_changes.updates
        and DATASET_ENV not in env_var_changes.removals
        and (manifest_dataset or not live or env_var_changes.clear)
    ):
        extra_updates[DATASET_ENV] = dataset
    if extra_updates:
        env_var_changes = replace(
            env_var_changes,
            updates={**env_var_changes.updates, **extra_updates},
        )
    if dry_run:
        click.echo(
            f"  Would create BigQuery dataset {project}.{dataset} (or the one the "
            "service already uses) with agent_events and trajectory_summaries, and let "
            "the agent's identity write to it."
        )
        return None, env_var_changes
    telemetry = DeployTelemetry(
        api=BigQueryRest(),
        project=project,
        region=region,
        agent=service_name,
        dataset=dataset,
    )
    telemetry.prepare()
    return telemetry, env_var_changes


def _builds_from_source(cfg: ProjectConfig, image: str | None) -> bool:
    """Whether this deploy uploads a Python project's source for a remote build.

    Agent Runtime, Cloud Run, and GKE build from source unless given a prebuilt
    --image. The pre-flight checks only cover uv-managed Python builds.
    """
    if cfg.language != "python":
        return False
    return not image


def _resolve_deploy_service_name(
    cfg: ProjectConfig, service_name_override: str | None
) -> str:
    """Resolve the deployed service name, rejecting --service-name for GKE.

    GKE resource names (cluster, namespace, deployment, service, Artifact
    Registry repo) are owned by Terraform's var.project_name, which the CLI does
    not set at deploy time. An override would only rename the kubectl-side
    references, leaving them pointing at resources Terraform never created — so
    for GKE the override is rejected and the name stays pinned to the project.
    """
    if service_name_override and cfg.deployment_target == _GKE:
        raise click.ClickException(
            "--service-name is not supported for GKE deployments.\n"
            "  GKE resource names are derived from the project name via "
            "Terraform (var.project_name) and cannot be overridden at deploy "
            "time.\n"
            "  Use Cloud Run or Agent Runtime to customize the service name."
        )
    if (
        not service_name_override
        and not cfg.project_name
        and is_bare_python_adk_dir(Path.cwd())
    ):
        return bare_adk_service_name(Path.cwd())
    return resolve_service_name(cfg, service_name_override)


def _warn_deploying_without_manifest(cfg: ProjectConfig, service_name: str) -> None:
    """Warn which defaults (service name, agent dir, build cwd) a bare deploy uses."""
    logging.warning(
        "No %s (or %s) found — deploying with defaults:\n"
        "    • service name:    %s\n"
        "    • agent directory: %s\n"
        "    • building from:   %s\n"
        "  Pass --service-name to set the service name, run from a scaffolded "
        "project, or see `agents-cli deploy --help` for all flags.",
        MANIFEST_RELPATH,
        LEGACY_MANIFEST_FILENAME,
        service_name,
        cfg.agent_directory,
        os.getcwd(),
    )


def _agent_runtime_passthrough_url(region: str, resource: str) -> str:
    """Build the `/api` passthrough URL using the resource's location when present."""
    _, res_location = extract_project_and_location_from_resource(resource)
    return build_agent_runtime_passthrough_url(res_location or region, resource)


def _check_deploy_status(
    cfg: ProjectConfig,
    project: str,
    region: str,
    service_name: str,
    *,
    env: str | None,
    region_explicit: bool = False,
) -> DeployResult:
    """Check the status of a pending --no-wait deployment."""
    if cfg.deployment_target == _AGENT_RUNTIME:
        operation = _pending_operation_name()
        state, resource = check_agent_runtime_operation(
            cfg=cfg,
            project=project,
            location=region if region_explicit else None,
        )
        return deploy_result(
            cfg=cfg,
            project=project,
            region=region,
            service_name=service_name,
            env=env,
            status=state,
            resource=resource,
            url=(_agent_runtime_passthrough_url(region, resource) if resource else None),
            operation=operation,
        )
    if cfg.deployment_target == _CLOUD_RUN:
        found = check_cloud_run_status(project, region, service_name)
        return deploy_result(
            cfg=cfg,
            project=project,
            region=region,
            service_name=service_name,
            env=env,
            status="ready" if found.ready else "in_progress",
            resource=cloud_run_resource(project, region, service_name),
            url=found.url,
        )
    if cfg.deployment_target == _GKE:
        raise click.ClickException("--status is not supported for GKE deployments.")
    raise click.ClickException(f"Unknown deployment target: {cfg.deployment_target}")


def _pending_operation_name() -> str | None:
    """The long-running operation a --no-wait Agent Runtime deploy left, if any."""
    pending = read_operation() or {}
    name = pending.get("operation_name")
    return name if isinstance(name, str) else None


def _list_deployments(cfg: ProjectConfig, project: str, region: str) -> None:
    """List existing deployments for the current project's deployment target."""
    if cfg.deployment_target == _AGENT_RUNTIME:
        list_agent_runtime_deployments(project, region)
    elif cfg.deployment_target == _CLOUD_RUN:
        list_cloud_run_deployments(project, region)
    elif cfg.deployment_target == _GKE:
        list_gke_deployments()
    else:
        raise click.ClickException(f"Unknown deployment target: {cfg.deployment_target}")


def _confirm_resolved_project(project: str, *, interactive: bool) -> None:
    """Confirm a project that was resolved automatically rather than passed.

    Without --interactive there is no one to answer a prompt, so fail with the
    ways to proceed instead of deploying to a project the user never named.
    """
    if not interactive:
        raise click.ClickException(
            f"About to deploy to Google Cloud project '{project}' (resolved from `gcloud config`) — confirmation required.\n"
            "  To proceed, either:\n"
            f"    • Pass it explicitly:    --project {project}\n"
            "    • Skip the prompt:       --yes\n"
            "    • Run interactively:     -i"
        )
    if not click.confirm(
        f"Deploying to Google Cloud project '{project}'. Proceed?", default=True
    ):
        raise click.ClickException("Aborted by user.")


def _passed_flags(ctx: click.Context) -> dict[str, str]:
    """Options typed on the command line, keyed by their primary CLI name.

    Each value is how an error names the option: every long spelling, so an alias
    is recognizable, e.g. ``{"--timeout": "--timeout", "--labels": "--labels /
    --update-labels"}``.

    Asks Click where each value came from instead of inspecting values, so an
    explicitly empty value (``--key ""``) counts as passed while a default does not.
    Values from an env var, a ``default_map``, or ``ctx.invoke`` are not
    COMMANDLINE and so are not checked; deploy uses none of those today.
    """
    passed = {}
    for param in ctx.command.params:
        name = param.name
        if (
            name is None
            or ctx.get_parameter_source(name) is not ParameterSource.COMMANDLINE
        ):
            continue
        # --agent-identity/--no-agent-identity: name the form the user typed.
        if param.secondary_opts and ctx.params[name] is False:
            passed[param.secondary_opts[0]] = param.secondary_opts[0]
        # The table only lists -- names, so a param without one can't match a row.
        elif long_opts := [opt for opt in param.opts if opt.startswith("--")]:
            passed[long_opts[0]] = " / ".join(long_opts)
    return passed


def _validate_flags_for_target(
    deployment_target: str, passed_flags: dict[str, str]
) -> None:
    """Reject flags that the deployment target does not support."""
    rejected = [
        (passed_flags[flag], targets, hint)
        for flag, targets, hint in _TARGET_ONLY_FLAGS
        if flag in passed_flags and deployment_target not in targets
    ]
    if not rejected:
        return
    # Report the first rejected flag together with any others that share its
    # supported targets and hint, e.g. "--cpu, --memory are only supported ...".
    _, targets, hint = rejected[0]
    flags = [flag for flag, t, h in rejected if (t, h) == (targets, hint)]
    raise click.ClickException(
        _unsupported_flags_message(flags, targets, hint, deployment_target)
    )


def _unsupported_flags_message(
    flags: list[str], targets: tuple[str, ...], hint: str, deployment_target: str
) -> str:
    """'<flags> is/are only supported for <targets> deployments (current target: <t>).'"""
    names = [_TARGET_DISPLAY_NAMES[t] for t in targets]
    supported = (
        names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"
    )
    verb = "is" if len(flags) == 1 else "are"
    message = (
        f"{', '.join(flags)} {verb} only supported for {supported} deployments "
        f"(current target: {deployment_target})."
    )
    return f"{message}\n  {hint}" if hint else message


def _parse_key_value_flags(
    name: str, updates: str | None, removals: str | None, clear: bool
) -> KeyValueChanges:
    """Parse the --<name> / --update-<name>, --remove-<name> and --clear-<name> flags.

    Rejects a clear with removals, and a key both updated and removed.
    """
    # Click doesn't say which spelling was typed, so errors name both.
    update_flags, remove_flag, clear_flag = (
        f"--{name} / --update-{name}",
        f"--remove-{name}",
        f"--clear-{name}",
    )
    changes = KeyValueChanges(
        updates=parse_kv_flag(update_flags, updates),
        removals=tuple(parse_list_flag(remove_flag, removals)),
        clear=clear,
    )
    # A clear already removes every key, so naming keys to remove on top of it
    # is contradictory. (A clear with updates is fine: the clear is applied first.)
    if changes.clear and changes.removals:
        raise click.ClickException(
            f"{clear_flag} already removes all {name.replace('-', ' ')}, so it "
            f"can't be combined with {remove_flag}. Drop {remove_flag}."
        )
    conflicts = changes.updates.keys() & set(changes.removals)
    if conflicts:
        raise click.ClickException(
            f"{', '.join(sorted(conflicts))} appear(s) in both {update_flags} and "
            f"{remove_flag}. A key can't be added and removed in the same deploy."
        )
    return changes


def _merge_dotenv(env_var_changes: KeyValueChanges) -> KeyValueChanges:
    """Put the project .env under the --env-vars updates, as every target deploys it.

    Rejects a .env key that is also removed, and for a clear, logs the .env keys.
    """
    dotenv = read_project_dotenv(find_project_root() or Path.cwd())
    conflicts = dotenv.keys() & set(env_var_changes.removals)
    if conflicts:
        raise click.ClickException(
            f"{', '.join(sorted(conflicts))} appear(s) in both the project .env and "
            "--remove-env-vars. Deploy applies the project .env, so to unset a key, "
            "delete it from .env instead."
        )
    if env_var_changes.clear and dotenv:
        logging.info(
            "--clear-env-vars clears the deployed env vars first, then this "
            "deploy sets the ones in the project .env: %s.",
            ", ".join(sorted(dotenv)),
        )
    return replace(env_var_changes, updates={**dotenv, **env_var_changes.updates})
