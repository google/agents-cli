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

"""The hooks core asks an extension for under `hub <extension>`.

An extension declares one by contributing `hub.<extension>.<suffix>` next to
`hub.<extension>`, which is the command that runs it.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from google.agents.cli.extension._spec import ExtensionSpec

# `hub <ext> agents list`, `tabs`, `traces`, `actions`, `panels`, `evals`, `metrics`,
# `signals`, `status`, `bindings` and `settings`.
HUB_HOOK_SUFFIXES: tuple[tuple[str, ...], ...] = (
    ("agents", "list"),
    ("tabs",),
    ("traces",),
    ("actions",),
    ("panels",),
    ("evals",),
    ("metrics",),
    ("signals",),
    ("status",),
    ("bindings",),
    ("settings",),
)


def hub_hook_name(extension: str, suffix: tuple[str, ...]) -> str:
    """The command name that declares `suffix` for `extension`."""
    return ".".join(("hub", extension, *suffix))


def is_hub_hook_declaration(dotted: str, extension: str) -> bool:
    """True when `dotted` is a known hook of `extension` itself."""
    return any(dotted == hub_hook_name(extension, s) for s in HUB_HOOK_SUFFIXES)


def has_hub_hook(spec: ExtensionSpec, suffix: tuple[str, ...]) -> bool:
    """Whether `spec` declares both `hub.<name>` and `hub.<name>.<suffix>`."""
    names = {c.name for c in spec.commands}
    return f"hub.{spec.name}" in names and hub_hook_name(spec.name, suffix) in names


def foreign_hub_commands(extension: str, commands: Iterable[str]) -> list[str]:
    """The `hub.<X>` and `hub.<X>.*` commands in `commands` whose X is not `extension`.

    Only the extension named X may declare them: they run its hooks, which get
    its fleets and, on the team instance, the person's ID token.
    """
    return [
        c for c in commands if c.startswith("hub.") and c.split(".")[1:2] != [extension]
    ]


def foreign_hub_refusal(extension: str, foreign: Sequence[str]) -> str:
    """Why an extension that declares `foreign` hub commands is refused."""
    names = ", ".join(repr(c) for c in foreign)
    return (
        f"Extension {extension!r} declares {names}: a hub.<name> command belongs to "
        f"the extension of that name, so {extension!r} may declare only hub.{extension} "
        f"and hub.{extension}.<hook>."
    )
