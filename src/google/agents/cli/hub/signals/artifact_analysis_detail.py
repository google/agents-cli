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

"""On-demand Container Analysis CVE occurrence lookup and parsing."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any, cast

import click

from google.agents.cli._gcp_client import GcpClient, GcpHttpError
from google.agents.cli._text import FREE_TEXT_CONTROL_CHARS_RUN
from google.agents.cli.hub.contracts import SignalSeverity, SignalVulnerability
from google.agents.cli.hub.signals.context import ProducerError

_DETAIL_MAX_PAGES = 5
_SEVERITY_ORDER: dict[str, int] = {
    "critical": 4,
    "high": 3,
    "medium": 2,
    "low": 1,
}
_PACKAGE_TYPE_LABELS: dict[str, str] = {
    "PYPI": "PyPI",
    "OS": "OS",
    "GO": "Go",
    "NPM": "npm",
    "MAVEN": "Maven",
    "CARGO": "Cargo",
    "NUGET": "NuGet",
    "RUBYGEMS": "RubyGems",
    "COMPOSER": "Composer",
}


def fetch_artifact_vulnerabilities(
    client: GcpClient,
    *,
    api_base: str,
    project: str,
    region: str,
    digest: str,
    min_severity: str,
    fixable_only: bool,
) -> tuple[SignalVulnerability, ...]:
    """Fetch, filter, deduplicate, and sort per-CVE records for an image digest."""
    occurrences = _fetch_vulnerability_occurrences(
        client,
        api_base=api_base,
        project=project,
        region=region,
        digest=digest,
    )
    if not occurrences:
        return ()
    min_rank = _SEVERITY_ORDER[min_severity]
    items: list[SignalVulnerability] = []
    seen: set[tuple[str, str, str | None]] = set()
    for occ in occurrences:
        for item in _occurrence_to_vulnerabilities(
            occ,
            min_rank=min_rank,
            fixable_only=fixable_only,
        ):
            dedupe_key = (item.id, item.package, item.installed_version)
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            items.append(item)
    items.sort(
        key=lambda v: (
            -_SEVERITY_ORDER.get(v.severity, 0),
            -(v.cvss or 0.0),
            v.package,
            v.id,
        )
    )
    return tuple(items)


def _fetch_vulnerability_occurrences(
    client: GcpClient,
    *,
    api_base: str,
    project: str,
    region: str,
    digest: str,
) -> list[Mapping[str, Any]]:
    loc_part = f"locations/{region}/" if region else ""
    url = f"{api_base}/projects/{project}/{loc_part}occurrences"
    out: list[Mapping[str, Any]] = []
    page_token: str | None = None
    for _ in range(_DETAIL_MAX_PAGES):
        params: dict[str, Any] = {
            "filter": f'resourceUrl="https://{digest}" AND kind="VULNERABILITY"',
            "pageSize": 200,
        }
        if page_token:
            params["pageToken"] = page_token
        try:
            payload = client.get_json(project, url, params=params)
        except GcpHttpError as exc:
            if exc.is_service_disabled:
                raise ProducerError(
                    "needs_setup",
                    f"Artifact Analysis / Container Scanning API is disabled in {project}.",
                ) from exc
            if exc.status_code == 403:
                raise ProducerError(
                    "no_access",
                    f"Missing roles/containeranalysis.occurrences.viewer in {project}.",
                ) from exc
            if exc.status_code == 404:
                return []
            raise ProducerError("unavailable", exc.message) from exc
        except click.ClickException as exc:
            raise ProducerError("unavailable", exc.message) from exc
        if not isinstance(payload, Mapping):
            break
        raw_occ = payload.get("occurrences")
        if isinstance(raw_occ, list):
            out.extend(o for o in raw_occ if isinstance(o, Mapping))
        page_token = _opt_str(payload.get("nextPageToken"))
        if not page_token:
            break
    return out


def _clean_line(text: str, *, limit: int) -> str:
    cleaned = FREE_TEXT_CONTROL_CHARS_RUN.sub(" ", text).strip()
    if len(cleaned) <= limit:
        return cleaned
    return f"{cleaned[: limit - 3].rstrip()}..."


def _opt_str(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _version_label(raw: Any) -> str | None:
    if not isinstance(raw, Mapping):
        return None
    return _opt_str(raw.get("fullName")) or _opt_str(raw.get("name"))


def _advisory_url(vuln_id: str, vuln: Mapping[str, Any]) -> str | None:
    related = vuln.get("relatedUrls")
    if isinstance(related, list):
        for entry in related:
            if not isinstance(entry, Mapping):
                continue
            url = _opt_str(entry.get("url"))
            if url and url.startswith("https://"):
                return url
    if vuln_id.startswith("CVE-"):
        return f"https://nvd.nist.gov/vuln/detail/{vuln_id}"
    return None


def _occurrence_to_vulnerabilities(
    occ: Mapping[str, Any],
    *,
    min_rank: int,
    fixable_only: bool,
) -> list[SignalVulnerability]:
    vuln = occ.get("vulnerability")
    if not isinstance(vuln, Mapping):
        return []
    eff_sev = str(vuln.get("effectiveSeverity") or "").lower()
    if eff_sev not in _SEVERITY_ORDER or _SEVERITY_ORDER[eff_sev] < min_rank:
        return []
    occ_fixable = bool(vuln.get("fixAvailable"))
    if fixable_only and not occ_fixable:
        return []
    vuln_id = (_opt_str(occ.get("noteName")) or "").rsplit("/", 1)[-1]
    if not vuln_id:
        return []
    raw_cvss = vuln.get("cvssScore")
    cvss = (
        round(float(raw_cvss), 1)
        if isinstance(raw_cvss, (int, float))
        and not isinstance(raw_cvss, bool)
        and math.isfinite(float(raw_cvss))
        and float(raw_cvss) > 0
        else None
    )
    raw_summary = _opt_str(vuln.get("shortDescription"))
    summary = _clean_line(raw_summary, limit=240) if raw_summary else None
    advisory_url = _advisory_url(vuln_id, vuln)
    issues = vuln.get("packageIssue")
    if not isinstance(issues, list):
        return []
    has_issue_fix = any(
        isinstance(issue, Mapping)
        and _version_label(issue.get("fixedVersion")) is not None
        for issue in issues
    )
    out: list[SignalVulnerability] = []
    for issue in issues:
        if not isinstance(issue, Mapping):
            continue
        fixed_ver = _version_label(issue.get("fixedVersion"))
        if fixable_only and has_issue_fix and fixed_ver is None:
            continue
        pkg = (
            _opt_str(issue.get("affectedPackage"))
            or _opt_str(issue.get("fixedPackage"))
            or ""
        )
        if not pkg:
            continue
        installed_ver = _version_label(issue.get("affectedVersion"))
        raw_type = (_opt_str(issue.get("packageType")) or "").upper()
        pkg_type = _PACKAGE_TYPE_LABELS.get(raw_type) or _opt_str(
            issue.get("packageType")
        )
        location: str | None = None
        locs = issue.get("fileLocation")
        if isinstance(locs, list) and locs and isinstance(locs[0], Mapping):
            location = _opt_str(locs[0].get("filePath"))
        out.append(
            SignalVulnerability(
                id=vuln_id,
                severity=cast("SignalSeverity", eff_sev),
                package=pkg,
                installed_version=installed_ver,
                fixed_version=fixed_ver,
                package_type=pkg_type,
                cvss=cvss,
                location=location,
                summary=summary,
                advisory_url=advisory_url,
            )
        )
    return out
