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

"""Consent gate and source-based trust policy for extensions."""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote

import click
import yaml

from google.agents.cli._git import is_release_tag
from google.agents.cli._repo_read import RepoFileRefused, load_repo_yaml
from google.agents.cli.extension._pypi import PypiError, index_label, uses_public_index
from google.agents.cli.extension._refs import (
    FIRST_PARTY_REPO,
    ExtensionRef,
    first_party_extension_aliases,
    first_party_extensions,
    is_bundled_first_party_name,
)

TrustedTier = Literal["1p", "partner", "enterprise"]
ExtensionTier = Literal["1p", "partner", "enterprise", "unverified"]

TRUSTED_TIERS: tuple[str, ...] = ("1p", "partner", "enterprise")
TRUST_POLICY_FILE = "trust-policy.yaml"

_GITHUB_SHORTHAND_RE = re.compile(r"^[a-zA-Z0-9_-]+/[a-zA-Z0-9_.-]+(?:$|#)")


@dataclass(frozen=True)
class TrustRule:
    """One allowlist rule: a glob over normalized extension sources and its tier."""

    match: str
    tier: TrustedTier

    def to_dict(self) -> dict[str, str]:
        return {"match": self.match, "tier": self.tier}


# Built-in production trust policy. Only Google's GitHub org is 1p by default;
# orgs extend this in user-level `trust-policy.yaml`. Sample/demo patterns stay
# out of the CLI policy.
DEFAULT_TRUST_RULES: tuple[TrustRule, ...] = (
    TrustRule(match="github.com/google/*", tier="1p"),
)


def _has_traversal_or_spoof(normalized: str) -> bool:
    """Reject path traversal (`..`, `.`, `%2e%2e`, backslashes) or userinfo spoofing."""
    if "\\" in normalized:
        return True
    head = normalized.split("#", 1)[0].split("?", 1)[0]
    decoded = unquote(head)
    if "\\" in decoded:
        return True
    # Reject userinfo (`user@host`) in URL-like sources (preserve explicit `local@...` prefix).
    if not decoded.startswith("local@"):
        host_part = decoded.split("/", 1)[0]
        if "@" in host_part:
            return True
    segments = [seg for seg in decoded.split("/") if seg]
    return any(seg in (".", "..") for seg in segments)


def _normalize_source(source: str) -> str:
    s = source.strip()
    if s.startswith("git+"):
        s = s[4:]
    if s.startswith("https://"):
        s = s[8:]
    if _GITHUB_SHORTHAND_RE.match(s):
        s = f"github.com/{s}"
    if _has_traversal_or_spoof(s):
        return ""
    return s


def _glob_matches(pattern: str, value: str) -> bool:
    regex = "^" + ".*".join(re.escape(part) for part in pattern.split("*")) + "$"
    return re.match(regex, value) is not None


def load_trust_policy(user_config_dir: Path | None = None) -> tuple[TrustRule, ...]:
    """Return built-in trust rules plus any valid rules in user `trust-policy.yaml`.

    Only user-level config is read; a cloned repository can never declare itself
    trusted. Missing or invalid policy files fall back cleanly to built-in rules.
    """
    if user_config_dir is None:
        return DEFAULT_TRUST_RULES
    path = user_config_dir / TRUST_POLICY_FILE
    if not path.exists():
        return DEFAULT_TRUST_RULES
    try:
        raw = load_repo_yaml(path)
    except (
        OSError,
        RecursionError,
        UnicodeDecodeError,
        yaml.YAMLError,
        RepoFileRefused,
    ) as exc:
        logging.warning("Ignoring %s: %s", path, exc)
        return DEFAULT_TRUST_RULES
    if not isinstance(raw, dict):
        logging.warning("Ignoring %s: expected a mapping.", path)
        return DEFAULT_TRUST_RULES
    raw_rules = raw.get("rules")
    if not isinstance(raw_rules, list):
        return DEFAULT_TRUST_RULES
    extra: list[TrustRule] = []
    for item in raw_rules:
        if not isinstance(item, dict):
            continue
        match = item.get("match")
        tier = item.get("tier")
        if (
            isinstance(match, str)
            and match.strip()
            and isinstance(tier, str)
            and tier in TRUSTED_TIERS
        ):
            extra.append(TrustRule(match=match.strip(), tier=tier))  # type: ignore[arg-type]
    return (*DEFAULT_TRUST_RULES, *extra)


def tier_for_source(
    source: str, rules: Sequence[TrustRule] | None = None
) -> ExtensionTier:
    """Return the first matching tier for `source`, else `'unverified'`."""
    if not source or not source.strip():
        return "unverified"
    normalized = _normalize_source(source)
    if not normalized:
        return "unverified"
    active = DEFAULT_TRUST_RULES if rules is None else rules
    for rule in active:
        if _glob_matches(rule.match, normalized):
            return rule.tier
    return "unverified"


def tier_for_installed_source(
    source: str, rules: Sequence[TrustRule] | None = None
) -> ExtensionTier:
    """Resolve a user-scope install record's `source` to a tier.

    Only exact names in ``first_party_extensions()`` expand as first-party
    shorthands; any other slashless string stays untrusted unless matched by an
    explicit rule.
    """
    cleaned = (source or "").strip()
    if not cleaned:
        return "unverified"
    if cleaned in first_party_extensions() or cleaned in first_party_extension_aliases():
        target = first_party_extension_aliases().get(cleaned, cleaned)
        canonical = f"github.com/{FIRST_PARTY_REPO}#{target}"
        return tier_for_source(canonical, rules)
    return tier_for_source(cleaned, rules)


def trust_policy_document(user_config_dir: Path | None = None) -> dict[str, Any]:
    """JSON-serializable trust policy served on `GET /api/v1/info`."""
    return {"rules": [r.to_dict() for r in load_trust_policy(user_config_dir)]}


def _is_bundled_first_party(ref: ExtensionRef) -> bool:
    return (
        ref.kind == "first_party"
        and ref.ref is None
        and ref.version_range is None
        and is_bundled_first_party_name(ref.selector)
    )


def confirm_trust(ref: ExtensionRef, *, auto_approve: bool) -> bool:
    """Return True if it's OK to install/run this extension's code.

    Verified extensions are trusted at a release tag, when bundled with
    agents-cli, or at any version for a pypi package from public PyPI.
    Everything else prompts unless `auto_approve`.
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
    return is_verified(ref) and (
        ref.kind == "pypi" or _is_bundled_first_party(ref) or is_release_tag(ref.ref)
    )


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
