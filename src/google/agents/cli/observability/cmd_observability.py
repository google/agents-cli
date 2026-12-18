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

"""CLI commands: `agents-cli observability enable|disable|status`."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import click

from google.agents.cli import _internal_loader
from google.agents.cli._click import directory_option, preserve_cwd
from google.agents.cli._coding_agent import is_ci, is_coding_agent
from google.agents.cli._gcp_project import resolve_gcp_project
from google.agents.cli._json_output import (
    CommandError,
    ErrorCode,
    OutputMode,
    emit_result,
    json_output,
    output_mode,
)
from google.agents.cli._project import (
    DEFAULT_FRAMEWORK,
    ProjectConfig,
    find_project_root,
    read_project_config,
)
from google.agents.cli.deploy._bq_telemetry import (
    ANALYTICS_ENABLED_ENV,
    DATASET_ENV,
    BigQueryRest,
    DeployTelemetry,
    dataset_name,
    setup_command,
    uses_bq_analytics,
    valid_dataset_id,
)
from google.agents.cli.deploy._catalog import write_deploy_record
from google.agents.cli.hub.records import resolve_record_env
from google.agents.cli.observability._live import (
    inspect_live_service,
    patch_live_service_env,
)
from google.agents.cli.observability._manifest import (
    DEFAULT_BACKEND,
    SUPPORTED_BACKENDS,
    detect_terraform_dir,
    update_manifest_observability,
)
from google.agents.cli.observability._status import (
    ObservabilityStatus,
    check_observability_status,
)

COST_PII_DISCLOSURE = (
    "BigQuery Agent Analytics logs full prompts, responses, and tool payloads to "
    "BigQuery (`agent_events`). Estimated cost: ~$0.20/month per 10k conversations "
    "(free tiers cover most small agents). No automatic retention TTL is configured; "
    "set a BigQuery partition expiration if your data policy requires one."
)


def _validate_backend(backend: str) -> str:
    normalized = backend.strip().lower()
    if normalized not in SUPPORTED_BACKENDS:
        supported = ", ".join(SUPPORTED_BACKENDS)
        raise click.BadParameter(
            f"Unsupported observability backend '{backend}'. Supported: {supported}.",
            param_hint="--backend",
        )
    return normalized


def _validate_dataset_flag(dataset: str | None) -> str | None:
    if dataset is not None and not valid_dataset_id(dataset):
        raise click.BadParameter(
            f"'{dataset}' is not a BigQuery dataset id (letters, digits, underscores).",
            param_hint="--dataset",
        )
    return dataset


_SUPPORTED_ADK_PYTHON_FRAMEWORKS = frozenset({DEFAULT_FRAMEWORK, "adk", ""})


def _supported_adk_python_frameworks() -> frozenset[str]:
    internal = _internal_loader.load_internal()
    extra = (
        internal.extra_bq_analytics_frameworks() if internal is not None else frozenset()
    )
    return _SUPPORTED_ADK_PYTHON_FRAMEWORKS | extra


def _check_supported_framework(cfg: ProjectConfig) -> None:
    lang = (cfg.language or "python").strip().lower()
    framework = (cfg.framework or DEFAULT_FRAMEWORK).strip().lower()
    if lang != "python" or framework not in _supported_adk_python_frameworks():
        raise click.ClickException(
            f"BigQuery Agent Analytics opt-in via `agents-cli observability enable` "
            f"currently supports ADK Python agents only (detected language='{lang}', "
            f"framework='{framework}'). Cloud Trace remains active by default."
        )


def _resolve_project_and_env(
    *,
    cfg: ProjectConfig,
    env_flag: str | None,
    project_flag: str | None,
    region_flag: str | None,
    service_name_flag: str | None,
) -> tuple[str, str | None, str | None, str]:
    resolved_project = project_flag
    if not resolved_project and env_flag and env_flag in cfg.environments:
        env_project = cfg.environments[env_flag].get("project")
        if isinstance(env_project, str) and env_project:
            resolved_project = env_project
    if not resolved_project:
        resolved_project = resolve_gcp_project(None, required=False)

    env = resolve_record_env(
        env_flag=env_flag,
        project=resolved_project or "",
        config=cfg,
        environ=os.environ,
    )
    if not resolved_project and env in cfg.environments:
        env_project = cfg.environments[env].get("project")
        if isinstance(env_project, str) and env_project:
            resolved_project = env_project

    resolved_region = region_flag
    if not resolved_region and env in cfg.environments:
        env_region = cfg.environments[env].get("region")
        if isinstance(env_region, str) and env_region:
            resolved_region = env_region
    if not resolved_region:
        resolved_region = cfg.region or None

    service_name = service_name_flag or cfg.project_name or Path.cwd().name
    return env, resolved_project, resolved_region, service_name


def _confirm_enable(*, auto_approve: bool) -> None:
    if auto_approve:
        return
    if (
        output_mode() is not OutputMode.HUMAN
        or is_coding_agent()
        or is_ci()
        or not sys.stdin.isatty()
    ):
        raise click.UsageError(f"{COST_PII_DISCLOSURE} Pass --yes to confirm.")
    click.echo()
    click.echo(COST_PII_DISCLOSURE)
    click.echo()
    if not click.confirm("Enable BigQuery Agent Analytics?", default=False):
        click.secho("Aborted.", fg="yellow")
        raise click.Abort()


def _run_provision_only(
    *,
    agent: str | None,
    dataset: str | None,
    project: str | None,
    region: str | None,
    writers: tuple[str, ...],
) -> None:
    if not agent:
        raise click.UsageError(
            "--agent is required when running standalone BigQuery provisioning."
        )
    resolved_dataset = _validate_dataset_flag(dataset) or dataset_name(agent)
    resolved_project = resolve_gcp_project(project, required=True)
    resolved_region = region or "US"
    step = DeployTelemetry(
        api=BigQueryRest(),
        project=resolved_project,
        region=resolved_region,
        agent=agent,
        dataset=resolved_dataset,
        cluster=True,
        err=output_mode() is not OutputMode.HUMAN,
    )
    step.prepare()
    problems: dict[str, str] = {}
    failed = False
    for writer in writers or (None,):
        outcome = step.finish(writer, admin=True)
        if not outcome.ok:
            failed = True
            problems.update(outcome.problems)
    payload: dict[str, Any] = {
        "state": "waiting" if failed else "on",
        "backend": DEFAULT_BACKEND,
        "agent": agent,
        "project": resolved_project,
        "region": resolved_region,
        "dataset": resolved_dataset,
        "provision_only": True,
    }
    if problems:
        payload["problems"] = problems
    emit_result(payload)
    if failed:
        raise click.exceptions.Exit(1)


def _print_status_human(status: ObservabilityStatus) -> None:
    color = {"on": "green", "waiting": "yellow", "off": "bright_black"}[status.state]
    click.echo(
        f"Observability ({status.env}): "
        + click.style(status.state.upper(), fg=color, bold=True)
        + f" (backend: {status.backend})"
    )
    if status.project and status.dataset:
        click.echo(f"  Dataset:     {status.project}.{status.dataset}")
    elif status.dataset:
        click.echo(f"  Dataset:     {status.dataset}")
    click.echo(f"  Source:      {status.source}")
    click.echo(f"  Reason:      {status.reason}")
    if status.terraform_managed:
        click.echo("  Management:  Terraform (deployment/terraform/)")
    if status.missing:
        click.echo(f"  Missing:     {', '.join(status.missing)}")
    if status.action_command:
        click.echo(f"  Next step:   {status.action_command}")


@click.command("enable")
@directory_option(help="Agent project directory (defaults to current directory).")
@click.option(
    "--environment",
    "-e",
    "env_name",
    default=None,
    envvar="AGENTS_CLI_ENVIRONMENT",
    show_default="the manifest's environment for the project, else dev",
    help="Target environment, e.g. dev, staging, prod.",
)
@click.option(
    "--backend",
    default=DEFAULT_BACKEND,
    show_default=True,
    help="Observability backend to enable (currently: bqaa).",
)
@click.option(
    "--dataset",
    default=None,
    help="Optional BigQuery dataset ID override (default: <agent>_telemetry).",
)
@click.option("--project", default=None, help="Google Cloud project ID.")
@click.option("--region", default=None, help="Google Cloud / BigQuery region.")
@click.option(
    "--agent",
    "--service-name",
    "service_name_override",
    default=None,
    help="Deployed agent / service name (required for --provision-only).",
)
@click.option(
    "--writer",
    "writers",
    multiple=True,
    help="Identity to grant BigQuery dataset WRITER access (standalone admin provisioning).",
)
@click.option(
    "--provision-only",
    is_flag=True,
    default=False,
    help="Provision BigQuery objects and writer IAM only without modifying a project manifest.",
)
@click.option(
    "-y",
    "--yes",
    "--auto-approve",
    "auto_approve",
    is_flag=True,
    default=False,
    help="Confirm cost and PII disclosure without prompting.",
)
@json_output
def cmd_enable(
    *,
    directory: Path | None,
    env_name: str | None,
    backend: str,
    dataset: str | None,
    project: str | None,
    region: str | None,
    service_name_override: str | None,
    writers: tuple[str, ...],
    provision_only: bool,
    auto_approve: bool,
) -> None:
    """Enable persistent observability for an environment."""
    backend = _validate_backend(backend)
    _validate_dataset_flag(dataset)

    with preserve_cwd():
        if directory is not None:
            os.chdir(directory.resolve())

        # Standalone admin provisioning (replaces `telemetry setup`).
        if provision_only:
            _run_provision_only(
                agent=service_name_override,
                dataset=dataset,
                project=project,
                region=region,
                writers=writers,
            )
            return

        project_root = find_project_root()
        if project_root is None:
            raise click.ClickException(
                "No agent project found in the current directory or any parent. "
                "Run inside a project, or pass --provision-only --agent <name> "
                "--project <project> for standalone BigQuery provisioning."
            )

        os.chdir(project_root)
        cfg = read_project_config(str(project_root))
        _check_supported_framework(cfg)
        _confirm_enable(auto_approve=auto_approve)

        env, resolved_project, resolved_region, service_name = _resolve_project_and_env(
            cfg=cfg,
            env_flag=env_name,
            project_flag=project,
            region_flag=region,
            service_name_flag=service_name_override,
        )

        manifest_path = update_manifest_observability(
            project_root,
            env,
            enabled=True,
            backend=backend,
            dataset=dataset,
        )
        cfg = read_project_config(str(project_root))
        obs = cfg.observability_for_env(env)
        effective_dataset = (obs.dataset if obs else None) or dataset_name(service_name)
        agent_hook_missing = not uses_bq_analytics(project_root / cfg.agent_directory)
        tf_dir = detect_terraform_dir(
            project_root, env, deployment_target=cfg.deployment_target
        )

        if tf_dir is not None:
            tf_rel = tf_dir.relative_to(project_root).as_posix()
            action = f"cd {tf_rel} && terraform apply"
            status = ObservabilityStatus(
                state="waiting",
                backend=backend,
                env=env,
                project=resolved_project,
                region=resolved_region,
                dataset=effective_dataset,
                source="manifest",
                reason="terraform_apply_required",
                missing=["terraform_apply"],
                action_command=action,
                terraform_managed=True,
            )
            payload: dict[str, Any] = {
                **status.to_dict(),
                "manifest": str(manifest_path),
                "applied_live": False,
            }
            if agent_hook_missing:
                payload["agent_hook_missing"] = True
            emit_result(payload)
            if output_mode() is OutputMode.HUMAN:
                click.echo(f"Updated {manifest_path} ({env}: {backend} enabled).")
                if agent_hook_missing:
                    click.secho(
                        f"Note: {cfg.agent_directory}/agent.py does not attach "
                        "BigQueryAgentAnalyticsPlugin yet. See "
                        "https://google.github.io/agents-cli/guide/observability/upgrade-to-atif/ "
                        "to add the BQ_ANALYTICS-gated writer block.",
                        fg="yellow",
                    )
                click.echo(
                    f"Environment '{env}' is Terraform-managed ({tf_rel}). "
                    'Ensure BQ_ANALYTICS="on" is configured in your Terraform service '
                    "definition and apply:"
                )
                click.echo(f"  {action}")
            return

        live = (
            inspect_live_service(
                cfg.deployment_target,
                project=resolved_project,
                region=resolved_region,
                service_name=service_name,
            )
            if resolved_project and resolved_region
            else None
        )

        if live is None or not live.deployed:
            action = f"agents-cli deploy --environment {env}"
            status = ObservabilityStatus(
                state="waiting",
                backend=backend,
                env=env,
                project=resolved_project,
                region=resolved_region,
                dataset=effective_dataset,
                source="manifest",
                reason="not_deployed",
                missing=["not_deployed"],
                action_command=action,
                terraform_managed=False,
            )
            payload = {
                **status.to_dict(),
                "manifest": str(manifest_path),
                "applied_live": False,
            }
            if agent_hook_missing:
                payload["agent_hook_missing"] = True
            emit_result(payload)
            if output_mode() is OutputMode.HUMAN:
                click.echo(f"Updated {manifest_path} ({env}: {backend} enabled).")
                if agent_hook_missing:
                    click.secho(
                        f"Note: {cfg.agent_directory}/agent.py does not attach "
                        "BigQueryAgentAnalyticsPlugin yet. See "
                        "https://google.github.io/agents-cli/guide/observability/upgrade-to-atif/ "
                        "to add the BQ_ANALYTICS-gated writer block.",
                        fg="yellow",
                    )
                if live and live.lookup_error:
                    click.secho(
                        f"Could not inspect live service ({live.lookup_error}).",
                        fg="yellow",
                    )
                click.echo(
                    f"Observability is waiting for deployment. Run `{action}` to "
                    "provision BigQuery objects and enable BQ_ANALYTICS=on."
                )
            return

        assert resolved_project is not None and resolved_region is not None
        step = DeployTelemetry(
            api=BigQueryRest(),
            project=resolved_project,
            region=resolved_region,
            agent=service_name,
            dataset=effective_dataset,
            cluster=True,
            err=output_mode() is not OutputMode.HUMAN,
        )
        step.prepare()
        outcome = step.finish(live.writer)

        patch_live_service_env(
            cfg.deployment_target,
            project=resolved_project,
            region=resolved_region,
            service_name=service_name,
            updates={
                ANALYTICS_ENABLED_ENV: "on",
                DATASET_ENV: effective_dataset,
            },
        )

        if "dataset" not in outcome.problems:
            write_deploy_record(
                cfg=cfg,
                project=resolved_project,
                region=resolved_region,
                service_name=service_name,
                env_flag=env,
                home_flag=None,
                resource=live.resource,
                url=live.url,
                trajectories=f"bq://{resolved_project}.{effective_dataset}",
            )

        if outcome.ok:
            status = ObservabilityStatus(
                state="on",
                backend=backend,
                env=env,
                project=resolved_project,
                region=resolved_region,
                dataset=effective_dataset,
                source="manifest",
                reason="active",
                terraform_managed=False,
            )
        else:
            admin_cmd = setup_command(
                agent=service_name,
                project=resolved_project,
                region=resolved_region,
                writers=[live.writer] if live.writer else [],
                dataset=effective_dataset,
            )
            status = ObservabilityStatus(
                state="waiting",
                backend=backend,
                env=env,
                project=resolved_project,
                region=resolved_region,
                dataset=effective_dataset,
                source="manifest",
                reason="bq_setup_incomplete",
                missing=sorted(outcome.problems),
                action_command=admin_cmd,
                terraform_managed=False,
            )

        payload = {
            **status.to_dict(),
            "manifest": str(manifest_path),
            "applied_live": True,
        }
        if agent_hook_missing:
            payload["agent_hook_missing"] = True
        emit_result(payload)
        if output_mode() is OutputMode.HUMAN:
            click.echo(
                f"Updated {manifest_path} and patched live service '{service_name}'."
            )
            if agent_hook_missing:
                click.secho(
                    f"Note: {cfg.agent_directory}/agent.py does not attach "
                    "BigQueryAgentAnalyticsPlugin yet. See "
                    "https://google.github.io/agents-cli/guide/observability/upgrade-to-atif/ "
                    "to add the BQ_ANALYTICS-gated writer block.",
                    fg="yellow",
                )
            _print_status_human(status)


@click.command("disable")
@directory_option(help="Agent project directory (defaults to current directory).")
@click.option(
    "--environment",
    "-e",
    "env_name",
    default=None,
    envvar="AGENTS_CLI_ENVIRONMENT",
    show_default="the manifest's environment for the project, else dev",
    help="Target environment, e.g. dev, staging, prod.",
)
@click.option(
    "--backend",
    default=DEFAULT_BACKEND,
    show_default=True,
    help="Observability backend to disable (currently: bqaa).",
)
@click.option("--project", default=None, help="Google Cloud project ID.")
@click.option("--region", default=None, help="Google Cloud / BigQuery region.")
@click.option(
    "--agent",
    "--service-name",
    "service_name_override",
    default=None,
    help="Deployed agent / service name.",
)
@json_output
def cmd_disable(
    *,
    directory: Path | None,
    env_name: str | None,
    backend: str,
    project: str | None,
    region: str | None,
    service_name_override: str | None,
) -> None:
    """Disable persistent observability for an environment."""
    backend = _validate_backend(backend)
    with preserve_cwd():
        if directory is not None:
            os.chdir(directory.resolve())
        project_root = find_project_root()
        if project_root is None:
            raise click.ClickException(
                "No agent project found in the current directory or any parent."
            )

        os.chdir(project_root)
        cfg = read_project_config(str(project_root))
        env, resolved_project, resolved_region, service_name = _resolve_project_and_env(
            cfg=cfg,
            env_flag=env_name,
            project_flag=project,
            region_flag=region,
            service_name_flag=service_name_override,
        )
        prev_obs = cfg.observability_for_env(env)
        effective_dataset = (prev_obs.dataset if prev_obs else None) or dataset_name(
            service_name
        )

        manifest_path = update_manifest_observability(
            project_root,
            env,
            enabled=False,
            backend=backend,
        )
        tf_dir = detect_terraform_dir(
            project_root, env, deployment_target=cfg.deployment_target
        )
        applied_live = False
        action: str | None = None

        if tf_dir is not None:
            tf_rel = tf_dir.relative_to(project_root).as_posix()
            action = f"cd {tf_rel} && terraform apply"
        elif resolved_project and resolved_region:
            live = inspect_live_service(
                cfg.deployment_target,
                project=resolved_project,
                region=resolved_region,
                service_name=service_name,
            )
            if live.lookup_error:
                raise CommandError(
                    ErrorCode.FAILED,
                    f"Updated {manifest_path} ({env}: {backend} disabled), but could not "
                    f"inspect live service '{service_name}' ({live.lookup_error}). The "
                    "live service was not patched and may still be logging to BigQuery. "
                    f"Re-run `agents-cli observability disable --environment {env}` once "
                    "access is restored.",
                )
            if live.deployed:
                # Keep catalog `trajectories` URI intact so historical sessions stay browsable.
                patch_live_service_env(
                    cfg.deployment_target,
                    project=resolved_project,
                    region=resolved_region,
                    service_name=service_name,
                    updates={ANALYTICS_ENABLED_ENV: "off"},
                )
                applied_live = True

        delete_hint = (
            f"bq rm -r -f {resolved_project}:{effective_dataset}"
            if resolved_project
            else f"bq rm -r -f <project>:{effective_dataset}"
        )
        status = ObservabilityStatus(
            state="off",
            backend=backend,
            env=env,
            project=resolved_project,
            region=resolved_region,
            dataset=effective_dataset,
            source="manifest",
            reason="disabled",
            action_command=action,
            terraform_managed=tf_dir is not None,
        )
        payload = {
            **status.to_dict(),
            "manifest": str(manifest_path),
            "applied_live": applied_live,
            "data_deletion_command": delete_hint,
        }
        emit_result(payload)
        if output_mode() is not OutputMode.HUMAN:
            return

        click.echo(f"Updated {manifest_path} ({env}: {backend} disabled).")
        if applied_live:
            click.echo(f"Patched live service '{service_name}' with BQ_ANALYTICS=off.")
        elif tf_dir is not None and action:
            click.echo(
                f"Environment '{env}' is Terraform-managed. Set BQ_ANALYTICS=\"off\" "
                "in your Terraform service definition and apply:"
            )
            click.echo(f"  {action}")
        click.echo(
            "Existing BigQuery data is retained and remains browsable in ACC. "
            f"To delete stored data, run: {delete_hint}"
        )


@click.command("status")
@directory_option(help="Agent project directory (defaults to current directory).")
@click.option(
    "--environment",
    "-e",
    "env_name",
    default=None,
    envvar="AGENTS_CLI_ENVIRONMENT",
    show_default="the manifest's environment for the project, else dev",
    help="Target environment, e.g. dev, staging, prod.",
)
@click.option("--project", default=None, help="Google Cloud project ID.")
@click.option("--region", default=None, help="Google Cloud / BigQuery region.")
@click.option(
    "--agent",
    "--service-name",
    "service_name_override",
    default=None,
    help="Deployed agent / service name.",
)
@json_output
def cmd_status(
    *,
    directory: Path | None,
    env_name: str | None,
    project: str | None,
    region: str | None,
    service_name_override: str | None,
) -> None:
    """Report 3-state observability status (off, waiting, on)."""
    with preserve_cwd():
        if directory is not None:
            os.chdir(directory.resolve())
        project_root = find_project_root()
        if project_root is None:
            raise click.ClickException(
                "No agent project found in the current directory or any parent."
            )

        os.chdir(project_root)
        cfg = read_project_config(str(project_root))
        env, resolved_project, resolved_region, service_name = _resolve_project_and_env(
            cfg=cfg,
            env_flag=env_name,
            project_flag=project,
            region_flag=region,
            service_name_flag=service_name_override,
        )
        status = check_observability_status(
            project_dir=project_root,
            cfg=cfg,
            env=env,
            project=resolved_project,
            region=resolved_region,
            service_name=service_name,
        )
        emit_result(status.to_dict())
        if output_mode() is OutputMode.HUMAN:
            _print_status_human(status)
