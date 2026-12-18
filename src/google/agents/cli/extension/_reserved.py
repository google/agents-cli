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

"""Single registry of reserved commands that extensions cannot claim or replace.

Reads built-in `hub` subcommands directly from `hub_group` and guards closed
command subtrees (`extension.*`, `deployments.*`, `eval.runs.*`, `sources.*`,
plus recovery roots) by prefix, so adding a subcommand under those groups
protects it automatically across the loader, `extension add`, `extension
update`, `extension check`, alias mirroring, and direct hook dispatch.
"""

from __future__ import annotations

from collections.abc import Iterable

# Top-level commands (and entire subtrees) no extension may claim or replace:
# setup/auth/repair commands and core hub/deployments/sources readers.
RESERVED_ROOTS: frozenset[str] = frozenset(
    {
        "deployments",
        "extension",
        "info",
        "install",
        "login",
        "observability",
        "setup",
        "sources",
        "telemetry",
        "update",
    }
)

# Nested subtrees under otherwise-overridable groups that stay reserved.
RESERVED_PREFIXES: frozenset[str] = frozenset({"eval.runs"})

# Hub command namespaces that carry ID-token / cache semantics without a
# top-level Click command under `hub_group` (or optional internal subcommands),
# so no extension can claim `hub.bindings`, `hub.deploy`, or `hub.settings`.
VIRTUAL_HUB_COMMANDS: frozenset[str] = frozenset({"bindings", "deploy", "settings"})


def builtin_hub_subcommands() -> frozenset[str]:
    """Built-in `agents-cli hub <subcommand>` names from the live Click group."""
    from google.agents.cli.hub.cmd_hub_group import hub_group

    return frozenset(hub_group._lazy_commands) | frozenset(hub_group.commands)


def reserved_hub_subcommands() -> frozenset[str]:
    """Built-in and virtual `hub.<name>` subcommands extensions cannot claim."""
    return builtin_hub_subcommands() | VIRTUAL_HUB_COMMANDS


def is_reserved_hub_subcommand(name: str) -> bool:
    """True when `name` is a built-in or virtual `hub` subcommand."""
    return name in reserved_hub_subcommands()


def is_builtin_eval_subcommand(name: str) -> bool:
    """True when `name` is a built-in `eval` subcommand."""
    from google.agents.cli.eval.cmd_eval_group import eval_group

    return name in eval_group._lazy_commands or name in eval_group.commands


def is_reserved_command(command: str) -> bool:
    """True when `command` (dotted path) cannot be claimed or overridden by an extension."""
    if command == "hub":
        return True
    if command.startswith("hub."):
        return is_reserved_hub_subcommand(command.split(".", 2)[1])
    head = command.split(".", 1)[0]
    if head in RESERVED_ROOTS:
        return True
    return any(
        command == prefix or command.startswith(f"{prefix}.")
        for prefix in RESERVED_PREFIXES
    )


def filter_reserved_commands(commands: Iterable[str]) -> list[str]:
    """Sorted reserved command names found in `commands`."""
    return sorted({cmd for cmd in commands if is_reserved_command(cmd)})
