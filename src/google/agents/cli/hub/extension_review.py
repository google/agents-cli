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

"""What a repo's own extensions would run, for the person who is about to list it.

A repo listed in the hub loads its own extension manifest and vendored
extensions, as any agents-cli command in that folder does. `hub link` shows this
and asks once before it adds a repo to `hub.yaml`.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import click

from google.agents.cli._runner import (
    INSTALLED_EXTENSIONS_ONLY_ENV,
    USER_EXTENSIONS_ONLY_ENV,
)
from google.agents.cli.extension._loader import load_extension_set
from google.agents.cli.extension._manifest import (
    ExtensionListError,
    extensions_file_path,
    read_extension_entries,
)
from google.agents.cli.extension._paths import vendored_extensions_dir


def echo_extension_review(repo: Path) -> None:
    """Print each extension the repo carries, its commands with full `run` vectors, pins and vendored folders."""
    repo = repo.resolve()
    click.echo(
        f"The extensions in {safe_text(repo)} would run on this machine when ACC shows its agents:"
    )
    with _reading_the_repo() as warnings:
        # `None` as the user root: only what the repo itself would add.
        extensions = load_extension_set(repo, None).extensions
    for spec in extensions:
        where = spec.root.resolve()
        label = "root manifest" if where == repo else _relative(where, repo)
        click.echo(f"Extension {safe_text(spec.name)} ({safe_text(label)})")
        for command in sorted(spec.commands, key=lambda c: c.name):
            click.echo(
                f"  {safe_text(command.kind)} {safe_text(command.name)}: "
                f"{json.dumps(list(command.run))}"
            )
    pins_path = extensions_file_path(repo, "project")
    try:
        with _reading_the_repo() as pin_warnings:
            pins = read_extension_entries(pins_path)
    except (ExtensionListError, OSError) as e:
        click.echo(f"{_relative(pins_path, repo)} could not be read: {safe_text(e)}")
        pins = []
        pin_warnings = []
    for message in [*warnings, *pin_warnings]:
        click.echo(f"Warning: {safe_text(message)}")
    for pin in pins:
        click.echo(
            f"Pin {safe_text(pin.name)}: {safe_text(pin.source)} "
            f"ref {safe_text(pin.ref)} sha {safe_text(pin.sha)}"
        )
    vendored = vendored_extensions_dir(repo)
    if vendored.is_dir():
        folders = ", ".join(
            sorted(safe_text(p.name) for p in vendored.iterdir() if p.is_dir())
        )
        click.echo(f"Vendored folders in {vendored.name}/: {folders or '(none)'}")
    if not extensions and not pins:
        click.echo("No extension commands load from this repo.")


@contextmanager
def _reading_the_repo() -> Generator[list[str]]:
    """Read the repo as a person with no env switches would, and hold its warnings.

    The loader's warnings carry the repo's own strings. They are collected here and
    shown through `safe_text`, not written to the terminal as they are.
    """
    messages: list[str] = []

    class _Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            messages.append(record.getMessage())

    root = logging.getLogger()
    handlers = root.handlers[:]
    saved_env = {
        name: os.environ.pop(name, None)
        for name in (INSTALLED_EXTENSIONS_ONLY_ENV, USER_EXTENSIONS_ONLY_ENV)
    }
    root.handlers = [_Collect(logging.WARNING)]
    try:
        yield messages
    finally:
        root.handlers = handlers
        for name, value in saved_env.items():
            if value is not None:
                os.environ[name] = value


def safe_text(value: object) -> str:
    """The text with newlines, carriage returns and escape codes shown as `\\x..`.

    Manifest strings are the repo author's, so they must not move the cursor,
    start a new line or set the terminal title in the review.
    """
    return "".join(
        c
        if c.isprintable()
        else f"\\x{ord(c):02x}"
        if ord(c) < 256
        else f"\\u{ord(c):04x}"
        for c in str(value)
    )


def _relative(path: Path, repo: Path) -> str:
    try:
        return path.relative_to(repo).as_posix()
    except ValueError:
        return str(path)
