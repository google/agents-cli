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

"""Consent gate for running third-party extension code."""

from __future__ import annotations

import click

from google.agents.cli._git import is_release_tag
from google.agents.cli.extension._pypi import PypiError, index_label, uses_public_index
from google.agents.cli.extension._refs import ExtensionRef


def confirm_trust(ref: ExtensionRef, *, auto_approve: bool) -> bool:
    """Return True if it's OK to install/run this extension's code.

    Verified extensions are trusted at a release tag, or at any version for a
    pypi package from public PyPI. Everything else prompts unless `auto_approve`.
    """
    if auto_approve or _is_verified_release(ref):
        return True
    reason = (
        "is not a release, so it is not verified"
        if is_verified(ref)
        else "is not verified"
    )
    click.echo()
    click.secho(
        f"  Extension source {ref.raw!r}{_origin(ref)} {reason}. It can run "
        "arbitrary code on your machine when its commands are invoked.",
        fg="yellow",
    )
    return click.confirm("  Install and trust this extension?", default=False)


def _is_verified_release(ref: ExtensionRef) -> bool:
    return is_verified(ref) and (ref.kind == "pypi" or is_release_tag(ref.ref))


def is_verified(ref: ExtensionRef) -> bool:
    if ref.tier != "verified":
        return False
    if ref.kind != "pypi":
        return True
    # Google owns a verified package name only on PyPI; another index can serve
    # anything under it.
    try:
        return uses_public_index()
    except PypiError:
        # Resolving reports the bad index URL; trust nothing until then.
        return False


def _origin(ref: ExtensionRef) -> str:
    """Where the code comes from, beyond what ``ref.raw`` already says."""
    if ref.kind != "pypi":
        return f" at {ref.ref}" if ref.ref else ""
    # A version range in `ref.raw` doesn't say which release was picked.
    version = f" at {ref.ref}" if ref.version_range and ref.ref else ""
    try:
        return f"{version} from {index_label()}"
    except PypiError:
        # Resolving it reports the problem; the prompt can do without it.
        return version
