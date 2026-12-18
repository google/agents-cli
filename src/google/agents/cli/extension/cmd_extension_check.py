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

"""agents-cli extension check command."""

from __future__ import annotations

import json
import os
import signal
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, cast

import click
import yaml
from pydantic import ValidationError

from google.agents.cli._output import emit
from google.agents.cli._repo_read import RepoFileRefused, load_repo_yaml
from google.agents.cli._runner import (
    extension_command_env,
    extension_run_vector,
    popen_resolved,
)
from google.agents.cli.extension._compat import validate_range
from google.agents.cli.extension._hook_dispatch import build_hook_env
from google.agents.cli.extension._hub_hooks import (
    HUB_HOOK_SUFFIXES,
    foreign_hub_commands,
    foreign_hub_refusal,
    hub_hook_name,
    is_hub_hook_declaration,
)
from google.agents.cli.extension._reserved import filter_reserved_commands
from google.agents.cli.extension._resolver import ResolverError, validate_extension_name
from google.agents.cli.extension._spec import (
    EXTENSION_FILE,
    V1ALPHA1,
    ExtensionCommand,
    ExtensionEntry,
    ExtensionManifest,
    ExtensionSkill,
    ExtensionSpec,
    ExtensionSpecError,
    parse_extension_spec,
)
from google.agents.cli.hub.brand import validate_extension_ui_assets
from google.agents.cli.hub.row_state import STATE_KINDS

if TYPE_CHECKING:
    from subprocess import Popen

CHECK_HOOK_TIMEOUT_SECONDS = 10.0
_DRAIN_SECONDS = 2.0
_SCRIPT_SUFFIXES = frozenset({".py", ".sh", ".js", ".ts", ".rb", ".pl"})
_READ_ONLY_HOOKS: tuple[tuple[str, ...], ...] = (
    ("agents", "list"),
    ("status",),
    ("bindings",),
    ("settings",),
)
_STATUS_LEVELS = frozenset({"ok", "warn", "error", "off"})
_BINDING_SHAPES = frozenset({"owns", "binds", "overlays", "all"})
_SETTING_TYPES = frozenset({"enum", "bool", "number", "string", "agents", "secret_ref"})
_SETTING_SCOPES = frozenset({"user", "project", "agent", "fleet"})


@dataclass(frozen=True)
class CheckItem:
    """Result of one validation step."""

    name: str
    status: str  # "pass" | "fail" | "warn"
    detail: str

    def wire(self) -> dict[str, str]:
        return {"name": self.name, "status": self.status, "detail": self.detail}


@dataclass(frozen=True)
class CheckReport:
    """Aggregated validation report for one extension."""

    extension: str | None
    path: Path
    checks: tuple[CheckItem, ...]
    errors: tuple[str, ...]
    warnings: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not self.errors

    def document(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "extension": self.extension,
            "path": str(self.path),
            "checks": [c.wire() for c in self.checks],
            "errors": list(self.errors),
            "warnings": list(self.warnings),
        }


@click.command("check")
@click.argument("path", default=".", required=False)
@click.option("--json", "as_json", is_flag=True, default=False, help="Output as JSON.")
@click.option(
    "--run-hooks",
    is_flag=True,
    default=False,
    help="Execute safe read-only hooks (agents.list, status, bindings, settings) and validate JSON output.",
)
@click.option(
    "--timeout",
    type=float,
    default=CHECK_HOOK_TIMEOUT_SECONDS,
    show_default=True,
    help="Timeout in seconds for each hook executed with --run-hooks.",
)
def cmd_check(path: str, as_json: bool, run_hooks: bool, timeout: float) -> None:
    """Validate an extension manifest and its hub hook declarations."""
    report = check_extension(Path(path), run_hooks=run_hooks, timeout=timeout)
    if as_json:
        emit(report.document())
    else:
        _print_report(report)
    if not report.ok:
        raise click.exceptions.Exit(1)


def check_extension(
    target: Path,
    *,
    run_hooks: bool = False,
    timeout: float = CHECK_HOOK_TIMEOUT_SECONDS,
) -> CheckReport:
    """Validate an extension directory or manifest file and return a structured report."""
    resolved = target.resolve()
    if resolved.is_file():
        manifest_path = resolved
        extension_root = resolved.parent
    elif resolved.is_dir():
        extension_root = resolved
        manifest_path = resolved / EXTENSION_FILE
    else:
        return CheckReport(
            extension=None,
            path=resolved,
            checks=(CheckItem("manifest", "fail", f"path not found: {resolved}"),),
            errors=(f"Path not found: {resolved}.",),
            warnings=(),
        )

    if not manifest_path.is_file():
        msg = f"No {EXTENSION_FILE} found at {manifest_path}."
        return CheckReport(
            extension=None,
            path=manifest_path,
            checks=(CheckItem("manifest", "fail", "manifest missing"),),
            errors=(msg,),
            warnings=(),
        )

    checks: list[CheckItem] = []
    errors: list[str] = []
    warnings: list[str] = []

    raw_data, load_err = _read_manifest_yaml(manifest_path)
    if load_err is not None:
        errors.append(load_err)
        checks.append(CheckItem("manifest", "fail", "YAML could not be parsed"))
        return CheckReport(
            extension=None,
            path=manifest_path,
            checks=tuple(checks),
            errors=tuple(errors),
            warnings=tuple(warnings),
        )

    spec, spec_errors, spec_warnings = _validate_manifest(raw_data, extension_root)
    warnings.extend(spec_warnings)
    if spec is None:
        errors.extend(spec_errors)
        checks.append(
            CheckItem("manifest", "fail", f"{len(spec_errors)} schema error(s)")
        )
        return CheckReport(
            extension=None,
            path=manifest_path,
            checks=tuple(checks),
            errors=tuple(errors),
            warnings=tuple(warnings),
        )

    name_err = _validate_name(spec.name)
    if name_err is not None:
        errors.append(name_err)
        checks.append(CheckItem("manifest", "fail", "invalid extension name"))
    else:
        checks.append(CheckItem("manifest", "pass", V1ALPHA1))

    hook_check, hook_errors = _check_hub_hooks(spec)
    checks.append(hook_check)
    errors.extend(hook_errors)

    exec_check, exec_errors, exec_warnings = _check_executables(spec, extension_root)
    checks.append(exec_check)
    errors.extend(exec_errors)
    warnings.extend(exec_warnings)

    if spec.skills:
        skill_check, skill_errors = _check_skills(spec, extension_root)
        checks.append(skill_check)
        errors.extend(skill_errors)

    ui_result = validate_extension_ui_assets(extension_root)
    if ui_result is not None:
        detail, ui_errors, ui_warnings = ui_result
        ui_status = "fail" if ui_errors else ("warn" if ui_warnings else "pass")
        checks.append(CheckItem("ui_assets", ui_status, detail))
        errors.extend(ui_errors)
        warnings.extend(ui_warnings)

    if run_hooks:
        hook_run_checks, hook_run_errors = _run_read_only_hooks(
            spec, extension_root, timeout=timeout
        )
        checks.extend(hook_run_checks)
        errors.extend(hook_run_errors)

    return CheckReport(
        extension=spec.name,
        path=manifest_path,
        checks=tuple(checks),
        errors=tuple(errors),
        warnings=tuple(warnings),
    )


def _read_manifest_yaml(manifest_path: Path) -> tuple[dict[str, Any], str | None]:
    try:
        data = load_repo_yaml(manifest_path)
    except (
        OSError,
        RecursionError,
        UnicodeDecodeError,
        yaml.YAMLError,
        RepoFileRefused,
    ) as e:
        return {}, f"{manifest_path}: could not be read or parsed: {e}"
    if data is not None and not isinstance(data, dict):
        return (
            {},
            f"{manifest_path}: expected a YAML mapping, found {type(data).__name__}.",
        )
    return data or {}, None


def _validate_manifest(
    data: dict[str, Any], extension_root: Path
) -> tuple[ExtensionSpec | None, list[str], list[str]]:
    warnings: list[str] = []

    try:
        manifest = ExtensionManifest.model_validate(data)
    except ValidationError:
        # Delegate to parse_extension_spec on failure so field-level errors
        # keep the loader's exact descriptions and did-you-mean hints.
        try:
            parse_extension_spec(
                data, root=extension_root, default_name=extension_root.name
            )
        except ExtensionSpecError as e:
            raw_lines = [line.strip() for line in str(e).splitlines() if line.strip()]
            parsed_errors = [line.removeprefix("- ").strip() for line in raw_lines]
            return None, parsed_errors or [str(e)], warnings
        return None, ["Manifest validation failed."], warnings

    requires_agents_cli: str | None = None
    error_on_incompatible = False
    if manifest.requires is not None:
        if manifest.requires.agents_cli is not None:
            range_str = str(manifest.requires.agents_cli)
            if validate_range(range_str):
                requires_agents_cli = range_str
            else:
                warnings.append(
                    f"requires.agents_cli {range_str!r} is not a valid version range."
                )
        error_on_incompatible = manifest.requires.on_incompatible == "error"

    commands = tuple(
        ExtensionCommand(
            name=name,
            run=tuple(entry.run),
            description=entry.description,
            kind=kind,
        )
        for kind in ("override", "add")
        for name, entry in getattr(manifest.commands, kind).items()
    )

    spec = ExtensionSpec(
        name=manifest.name or extension_root.name,
        description=manifest.description,
        root=extension_root,
        commands=commands,
        requires_agents_cli=requires_agents_cli,
        error_on_incompatible=error_on_incompatible,
        skills=tuple(
            ExtensionSkill(name=skill_name, path=entry.path)
            for skill_name, entry in manifest.skills.items()
        ),
        display_name=manifest.acc.display_name if manifest.acc else None,
        serves_targets=tuple(manifest.acc.serves.targets) if manifest.acc else (),
        serves_drivers=tuple(manifest.acc.serves.drivers) if manifest.acc else (),
        entries=tuple(
            ExtensionEntry(e.mode, e.placement.group, e.placement.after)
            for e in (manifest.acc.entries if manifest.acc else ())
        ),
    )

    acc = data.get("acc")
    if isinstance(acc, dict) and "entries" in acc:
        raw_entries = acc.get("entries")
        if not isinstance(raw_entries, list):
            warnings.append("acc.entries must be a list of entries.")
        elif len(raw_entries) > len(spec.entries):
            dropped = len(raw_entries) - len(spec.entries)
            warnings.append(
                f"acc.entries: {dropped} invalid or duplicate entry(s) were ignored."
            )

    for cmd in spec.commands:
        first = cmd.run[0]
        if PurePosixPath(first).suffix in _SCRIPT_SUFFIXES:
            warnings.append(
                f"commands.{cmd.kind}.{cmd.name}: `run` starts with script {first!r}; "
                f'prefix an interpreter (e.g. ["python", {first!r}]) for Windows compatibility.'
            )

    return spec, [], warnings


def _validate_name(name: str) -> str | None:
    try:
        validate_extension_name(name)
    except ResolverError as e:
        return f"Invalid extension name {name!r}: {e}"
    return None


def _check_hub_hooks(spec: ExtensionSpec) -> tuple[CheckItem, list[str]]:
    errors: list[str] = []
    cmd_names = [c.name for c in spec.commands]

    reserved = filter_reserved_commands(cmd_names)
    if reserved:
        names = ", ".join(repr(r) for r in reserved)
        errors.append(
            f"Extension {spec.name!r} claims reserved command(s) {names}, "
            "which cannot be overridden."
        )

    foreign = foreign_hub_commands(spec.name, cmd_names)
    if foreign:
        errors.append(foreign_hub_refusal(spec.name, foreign))

    base_name = f"hub.{spec.name}"
    own_prefix = f"{base_name}."
    valid_suffixes = ", ".join(".".join(s) for s in HUB_HOOK_SUFFIXES)
    declared_hooks: list[ExtensionCommand] = []

    for cmd in spec.commands:
        if not cmd.name.startswith(own_prefix):
            continue
        if cmd.kind != "add":
            errors.append(
                f"Hub hook {cmd.name!r} must be declared under commands.add, "
                f"not commands.{cmd.kind}."
            )
        if not is_hub_hook_declaration(cmd.name, spec.name):
            errors.append(
                f"Unknown hub hook {cmd.name!r} for extension {spec.name!r}. "
                f"Valid suffixes: {valid_suffixes}."
            )
        else:
            declared_hooks.append(cmd)

    has_base_add = any(c.name == base_name and c.kind == "add" for c in spec.commands)
    if declared_hooks and not has_base_add:
        errors.append(
            f"Extension {spec.name!r} declares hub hooks but is missing base "
            f"command {base_name!r} under commands.add."
        )

    if errors:
        return CheckItem(
            "hooks", "fail", f"{len(errors)} hook declaration error(s)"
        ), errors
    detail = f"{len(declared_hooks)} hub hook(s) declared"
    return CheckItem("hooks", "pass", detail), []


def _check_executables(
    spec: ExtensionSpec, extension_root: Path
) -> tuple[CheckItem, list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    root_resolved = extension_root.resolve()

    for cmd in spec.commands:
        for idx, token in enumerate(cmd.run):
            if not _is_local_file_reference(token, is_first=(idx == 0)):
                continue
            candidate = (extension_root / token).resolve()
            if not _is_within(candidate, root_resolved):
                errors.append(
                    f"commands.{cmd.kind}.{cmd.name}: path {token!r} escapes "
                    f"extension root {extension_root}."
                )
                continue
            if not candidate.exists():
                errors.append(
                    f"commands.{cmd.kind}.{cmd.name}: referenced file {token!r} "
                    f"does not exist under {extension_root}."
                )
                continue
            if idx == 0 and candidate.is_file() and os.name != "nt":
                if not os.access(candidate, os.X_OK):
                    warnings.append(
                        f"commands.{cmd.kind}.{cmd.name}: {token!r} is not executable (missing +x)."
                    )

    if errors:
        return (
            CheckItem("executables", "fail", f"{len(errors)} missing or invalid path(s)"),
            errors,
            warnings,
        )
    detail = f"{len(spec.commands)} command(s) checked"
    status = "warn" if warnings else "pass"
    return CheckItem("executables", status, detail), [], warnings


def _is_local_file_reference(token: str, *, is_first: bool) -> bool:
    if not token or "://" in token:
        return False
    if not is_first and token.startswith("-"):
        return False
    if os.path.isabs(token):
        return False
    if "/" in token or "\\" in token:
        return True
    return PurePosixPath(token).suffix in _SCRIPT_SUFFIXES


def _is_within(candidate: Path, root: Path) -> bool:
    try:
        candidate.relative_to(root)
    except ValueError:
        return False
    return True


def _check_skills(
    spec: ExtensionSpec, extension_root: Path
) -> tuple[CheckItem, list[str]]:
    errors: list[str] = []
    root_resolved = extension_root.resolve()
    for skill in spec.skills:
        candidate = (extension_root / skill.path).resolve()
        if not _is_within(candidate, root_resolved):
            errors.append(
                f"skills.{skill.name}: path {skill.path!r} escapes extension root."
            )
        elif not candidate.is_dir():
            errors.append(
                f"skills.{skill.name}: directory {skill.path!r} does not exist "
                f"under {extension_root}."
            )
    if errors:
        return CheckItem("skills", "fail", f"{len(errors)} skill path error(s)"), errors
    return CheckItem("skills", "pass", f"{len(spec.skills)} skill(s) checked"), []


def _run_read_only_hooks(
    spec: ExtensionSpec, extension_root: Path, *, timeout: float
) -> tuple[list[CheckItem], list[str]]:
    add_commands = {c.name: c for c in spec.commands if c.kind == "add"}
    base_cmd = add_commands.get(f"hub.{spec.name}")

    checks: list[CheckItem] = []
    errors: list[str] = []
    ran_any = False

    env = {
        **build_hook_env(spec.name, user_scope=False, id_token=False),
        **extension_command_env(extension_root),
        "CLOUDSDK_CORE_DISABLE_PROMPTS": "1",
    }

    for suffix in _READ_ONLY_HOOKS:
        hook_name = hub_hook_name(spec.name, suffix)
        hook_cmd = add_commands.get(hook_name)
        if hook_cmd is None:
            continue
        ran_any = True
        suffix_str = ".".join(suffix)
        check_name = f"hook:{suffix_str}"

        if base_cmd is not None:
            argv = [
                *extension_run_vector(base_cmd.run, extension_root),
                *suffix,
                "--json",
            ]
        else:
            argv = [*extension_run_vector(hook_cmd.run, extension_root), "--json"]

        payload, run_err = _exec_hook_json(argv, env, extension_root, timeout)
        if run_err is not None:
            errors.append(f"{hook_name}: {run_err}")
            checks.append(CheckItem(check_name, "fail", run_err))
            continue

        payload_errors = _validate_hook_payload(suffix, payload)
        if payload_errors:
            for err in payload_errors:
                errors.append(f"{hook_name}: {err}")
            checks.append(
                CheckItem(check_name, "fail", f"{len(payload_errors)} payload error(s)")
            )
        else:
            checks.append(CheckItem(check_name, "pass", "valid JSON"))

    if not ran_any:
        checks.append(CheckItem("run-hooks", "pass", "no read-only hooks declared"))

    return checks, errors


def _exec_hook_json(
    argv: list[str],
    env: Mapping[str, str],
    cwd: Path,
    timeout: float,
) -> tuple[Any, str | None]:
    try:
        proc = popen_resolved(
            argv,
            resolve_executable=False,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            **({} if os.name == "nt" else {"start_new_session": True}),
        )
    except OSError as e:
        return None, f"could not start hook: {e}"

    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_process_tree(proc)
        _drain_process(proc)
        return None, f"timed out after {timeout:g}s"

    if proc.returncode != 0:
        lines = [line.strip() for line in stderr.splitlines() if line.strip()]
        detail = lines[-1] if lines else f"exited with code {proc.returncode}"
        return None, f"hook failed ({detail})"

    try:
        return json.loads(stdout), None
    except ValueError as e:
        return None, f"stdout is not valid JSON ({e})"


def _kill_process_tree(proc: Popen[str]) -> None:
    if os.name == "nt":
        proc.kill()
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _drain_process(proc: Popen[str]) -> None:
    try:
        proc.communicate(timeout=_DRAIN_SECONDS)
    except subprocess.TimeoutExpired:
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                pipe.close()
        proc.wait()


def _validate_hook_payload(suffix: tuple[str, ...], payload: Any) -> list[str]:
    """Validate read-only hook JSON structure against its contract."""
    if suffix == ("agents", "list"):
        return _validate_agents_list(payload)
    if suffix == ("status",):
        return _validate_status(payload)
    if suffix == ("bindings",):
        return _validate_bindings(payload)
    if suffix == ("settings",):
        return _validate_settings(payload)
    return []


def _validate_agents_list(payload: Any) -> list[str]:
    if not isinstance(payload, Mapping):
        return ["expected a JSON object."]
    errors: list[str] = []
    if "schema" in payload and payload["schema"] != "agents-list/v1":
        errors.append(f"expected schema 'agents-list/v1', got {payload['schema']!r}.")
    rows = payload.get("rows")
    if not isinstance(rows, list):
        errors.append("expected 'rows' to be a list.")
        return errors
    for idx, raw_row in enumerate(rows):
        if not isinstance(raw_row, Mapping):
            errors.append(f"rows[{idx}] must be an object.")
            continue
        row = cast(Mapping[str, Any], raw_row)
        for field in ("agent", "target", "where", "state"):
            val = row.get(field)
            if not isinstance(val, str) or not val:
                errors.append(f"rows[{idx}].{field} must be a non-empty string.")
        if "state_kind" in row and row["state_kind"] not in STATE_KINDS:
            allowed = ", ".join(STATE_KINDS)
            errors.append(f"rows[{idx}].state_kind must be one of: {allowed}.")
    return errors


def _validate_status(payload: Any) -> list[str]:
    if payload == {}:
        return []
    if not isinstance(payload, Mapping):
        return ["expected a JSON object."]
    errors: list[str] = []
    if "schema" in payload and payload["schema"] != "extension-status/v1":
        errors.append(
            f"expected schema 'extension-status/v1', got {payload['schema']!r}."
        )
    items = payload.get("items")
    if not isinstance(items, list):
        errors.append("expected 'items' to be a list.")
        return errors
    for idx, raw_item in enumerate(items):
        if not isinstance(raw_item, Mapping):
            errors.append(f"items[{idx}] must be an object.")
            continue
        item = cast(Mapping[str, Any], raw_item)
        for field in ("id", "label", "headline"):
            val = item.get(field)
            if not isinstance(val, str) or not val:
                errors.append(f"items[{idx}].{field} must be a non-empty string.")
        if item.get("level") not in _STATUS_LEVELS:
            allowed = ", ".join(sorted(_STATUS_LEVELS))
            errors.append(f"items[{idx}].level must be one of: {allowed}.")
    return errors


def _validate_bindings(payload: Any) -> list[str]:
    if not isinstance(payload, Mapping):
        return ["expected a JSON object."]
    errors: list[str] = []
    if "schema" in payload and payload["schema"] != "extension-bindings/v1":
        errors.append(
            f"expected schema 'extension-bindings/v1', got {payload['schema']!r}."
        )
    if payload.get("applies_to") not in _BINDING_SHAPES:
        allowed = ", ".join(sorted(_BINDING_SHAPES))
        errors.append(f"applies_to must be one of: {allowed}.")
    bindings = payload.get("bindings")
    if not isinstance(bindings, list):
        errors.append("expected 'bindings' to be a list.")
        return errors
    for idx, raw_entry in enumerate(bindings):
        if not isinstance(raw_entry, Mapping):
            errors.append(f"bindings[{idx}] must be an object.")
            continue
        entry = cast(Mapping[str, Any], raw_entry)
        for field in ("agent", "summary"):
            val = entry.get(field)
            if not isinstance(val, str) or not val:
                errors.append(f"bindings[{idx}].{field} must be a non-empty string.")
    return errors


def _validate_settings(payload: Any) -> list[str]:
    if payload == {}:
        return []
    if not isinstance(payload, Mapping):
        return ["expected a JSON object."]
    errors: list[str] = []
    if "schema" in payload and payload["schema"] != "extension-settings/v1":
        errors.append(
            f"expected schema 'extension-settings/v1', got {payload['schema']!r}."
        )
    settings = payload.get("settings")
    if not isinstance(settings, list):
        errors.append("expected 'settings' to be a list.")
        return errors
    for idx, raw_item in enumerate(settings):
        if not isinstance(raw_item, Mapping):
            errors.append(f"settings[{idx}] must be an object.")
            continue
        item = cast(Mapping[str, Any], raw_item)
        for field in ("id", "label"):
            val = item.get(field)
            if not isinstance(val, str) or not val:
                errors.append(f"settings[{idx}].{field} must be a non-empty string.")
        if item.get("type") not in _SETTING_TYPES:
            allowed = ", ".join(sorted(_SETTING_TYPES))
            errors.append(f"settings[{idx}].type must be one of: {allowed}.")
        if item.get("scope") not in _SETTING_SCOPES:
            allowed = ", ".join(sorted(_SETTING_SCOPES))
            errors.append(f"settings[{idx}].scope must be one of: {allowed}.")
    return errors


def _print_report(report: CheckReport) -> None:
    label = report.extension or "(unknown)"
    status_word = "OK" if report.ok else "FAILED"
    click.echo(f"Extension check [{status_word}]: {label} ({report.path})")
    for check in report.checks:
        marker = {"pass": "PASS", "warn": "WARN", "fail": "FAIL"}.get(
            check.status, check.status.upper()
        )
        click.echo(f"  [{marker}] {check.name}: {check.detail}")
    if report.warnings:
        click.echo("Warnings:")
        for warning in report.warnings:
            click.echo(f"  - {warning}")
    if report.errors:
        click.echo("Errors:")
        for error in report.errors:
            click.echo(f"  - {error}")
