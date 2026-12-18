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

import logging
import pathlib

from packaging.version import InvalidVersion
from packaging.version import parse as parse_pkg_version

from google.agents.cli._project import ProjectConfig, parse_version
from google.agents.cli.deploy._bq_telemetry import uses_legacy_bq_analytics
from google.agents.cli.scaffold.utils import remote_template

# Tracks when certain `scaffold create` flags were introduced, so that
# they're not passed to older releases that don't recognize them.
_LAST_RELEASE_WITHOUT_FLAG = {
    "agent_runtime_identity_default": parse_version("1.9.0"),
    "cloud_run_identity_default": parse_version("1.12.0"),
}
# First version where `create` renamed `--agent` to `--template`.
_FIRST_RELEASE_WITH_TEMPLATE_FLAG = parse_pkg_version("2.0.0a1")

_DEFAULT_REGION = ProjectConfig.region


def _parse_release_version(target_version: str):
    """Parse ``target_version`` as a PEP 440 version, returning None for dev/unknown."""
    try:
        parsed = parse_pkg_version(target_version)
    except InvalidVersion:
        logging.debug(
            "acli_version '%s' is not a dotted numeric version. Assuming all "
            "`scaffold create` flags are recognized.",
            target_version,
        )
        return None
    if parsed.release == (0, 0, 0):
        return None
    return parsed


def _flags_unknown_to(target_version: str | None, parsed_version=None) -> set[str]:
    """The create_params keys whose flag ``target_version`` doesn't recognize."""
    target = (
        parsed_version
        if parsed_version is not None
        else (
            _parse_release_version(target_version) if target_version is not None else None
        )
    )
    if target is None:
        return set()
    return {key for key, last in _LAST_RELEASE_WITHOUT_FLAG.items() if target <= last}


def _predates_template_flag(parsed_version) -> bool:
    """True when ``parsed_version`` still expects ``create --agent`` instead of ``--template``."""
    return (
        parsed_version is not None
        and parsed_version < _FIRST_RELEASE_WITH_TEMPLATE_FLAG
        and not (parsed_version.is_devrelease and parsed_version.major >= 2)
    )


def with_bq_writer(
    args: list[str],
    project_dir: pathlib.Path,
    agent_directory: str,
    *,
    target_version: str | None = None,
) -> list[str]:
    """Add --bq-analytics for pre-2.0 snapshots when a 1.x project attaches the writer.

    In 2.0, `--bq-analytics` is removed from `create` and replaced by
    `agents-cli observability enable`. Only pre-2.0 CLI releases accept the flag.
    """
    if "--bq-analytics" in args or "--no-bq-analytics" in args:
        return args
    parsed = _parse_release_version(target_version) if target_version else None
    if not _predates_template_flag(parsed):
        return args
    if uses_legacy_bq_analytics(project_dir / agent_directory):
        return [*args, "--bq-analytics"]
    return args


def metadata_to_cli_args(
    metadata: ProjectConfig,
    *,
    for_enhance: bool = False,
    target_version: str | None = None,
) -> list[str]:
    """Convert ProjectConfig to CLI arguments for re-creating or enhancing a project.

    Maps agents-cli-manifest.yaml metadata back to CLI arguments.
    Used by upgrade/enhance commands to re-template old/new versions.

    Args:
        metadata: The project configuration to convert.
        for_enhance: Returns the args for ``enhance`` rather than ``create``.
        target_version: The agents-cli release that will consume these args.
            None means "target the current version".
    """
    args: list[str] = []
    parsed_target = (
        _parse_release_version(target_version) if target_version is not None else None
    )

    if metadata.base_template:
        is_spec = remote_template.is_template_spec(metadata.base_template)
        if not for_enhance:
            template_flag = (
                "--agent" if _predates_template_flag(parsed_target) else "--template"
            )
            args.extend([template_flag, metadata.base_template])
        elif is_spec:
            # A spec goes in `enhance`'s positional argument, which is what it
            # fetches. --base-template only names a template inside the wheel, so
            # a spec there resolves to `agents/<org>/<repo>@<tag>` and is not found.
            args.append(metadata.base_template)
        else:
            args.extend(["--base-template", metadata.base_template])

    if metadata.agent_directory and metadata.agent_directory != "app":
        args.extend(["--agent-directory", metadata.agent_directory])

    # Without it a re-render writes the default region into the files it adds.
    if metadata.region and metadata.region != _DEFAULT_REGION:
        args.extend(["--region", str(metadata.region)])

    # Both are recorded by the template rather than chosen by the user: is_a2a
    # is derived from tags and framework comes from templateconfig, and `create`
    # has no flag for either. A re-render reads them from the template again.
    skip_keys = {"is_a2a"}
    if for_enhance:
        # The root agent is named at create time, so `enhance` has no flag for
        # it -- and needs none: it re-reads the name from the manifest it is
        # standing in. Passing it would abort with "No such option".
        skip_keys.add("root_agent_name")

    if parsed_target is not None:
        skip_keys |= _flags_unknown_to(target_version, parsed_version=parsed_target)

    for key, value in metadata.create_params.items():
        if key in skip_keys:
            continue
        # "none" is a valid value for deployment_target (prototype mode)
        if key != "deployment_target" and str(value).lower() in ("none", "skip"):
            continue
        if value is None or value is False or value == "":
            continue

        arg_name = f"--{key.replace('_', '-')}"
        if value is True:
            args.append(arg_name)
        else:
            args.extend([arg_name, str(value)])

    return args
