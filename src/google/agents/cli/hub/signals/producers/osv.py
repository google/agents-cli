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

"""OSV (`api.osv.dev`) lockfile CVE producer for `signals/v1` (#1663)."""

from __future__ import annotations

import hashlib
import json
import math
import re
import subprocess
import threading
import time
import tomllib
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast

from google.agents.cli._environments import parse_order, row_tier, serving_sort_key
from google.agents.cli._git import is_option_like
from google.agents.cli._local_repos import scan_local_workspace
from google.agents.cli._runner import run_resolved
from google.agents.cli._text import FREE_TEXT_CONTROL_CHARS_RUN
from google.agents.cli._tools import ToolNotFoundError
from google.agents.cli.hub.contracts import (
    SignalEvidence,
    SignalLinks,
    SignalProducer,
    SignalRecord,
    SignalScope,
    SignalSeverity,
    SignalVulnerability,
    SourceRequirement,
    SourceScope,
)
from google.agents.cli.hub.governance import (
    GovernanceConfig,
    load_governance_config,
    parse_cve_severity_threshold,
)
from google.agents.cli.hub.signals.context import (
    ProducerContext,
    ProducerError,
    iso,
    signal_id,
)

SOURCE_ID = "osv"
OSV_API_BASE = "https://api.osv.dev/v1"
_BATCH_SIZE = 1000
_MAX_LOCKFILE_BYTES = 10 * 1024 * 1024
_LOCKFILE_CACHE_TTL_SECONDS = 900.0
_VULN_CACHE_TTL_SECONDS = 3600.0
_MAX_LOCKFILE_CACHE_ENTRIES = 256
_MAX_VULN_CACHE_ENTRIES = 1024
_REF_RE = re.compile(r"^[A-Za-z0-9._/@~^-]{1,128}$")
_PEP503_RE = re.compile(r"[-_.]+")
_SEVERITY_ORDER: dict[str, int] = {
    "critical": 4,
    "high": 3,
    "medium": 2,
    "low": 1,
}

# `(method, url, json_body, timeout_seconds) -> (status_code, body_bytes)`
OsvHttpFn = Callable[[str, str, Any, int], tuple[int, bytes]]


@dataclass(frozen=True)
class _LockTarget:
    agent: str
    env: str | None
    repo_dir: Path
    ref: str | None


@dataclass(frozen=True)
class _LoadedLockfile:
    text: str
    sha256: str
    source_label: str
    env: str | None


@dataclass(frozen=True)
class _VulnMatch:
    vuln_id: str
    package: str
    version: str
    severity: SignalSeverity
    fixable: bool
    fixed_version: str | None = None


class _OsvCache:
    """Thread-safe bounded TTL cache for OSV lockfile matches and vulnerability docs."""

    def __init__(
        self,
        *,
        lockfile_ttl: float = _LOCKFILE_CACHE_TTL_SECONDS,
        vuln_ttl: float = _VULN_CACHE_TTL_SECONDS,
        max_lockfiles: int = _MAX_LOCKFILE_CACHE_ENTRIES,
        max_vulns: int = _MAX_VULN_CACHE_ENTRIES,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._clock = clock or time.monotonic
        self._lockfile_ttl = lockfile_ttl
        self._vuln_ttl = vuln_ttl
        self._max_lockfiles = max_lockfiles
        self._max_vulns = max_vulns
        self._lockfiles: OrderedDict[
            str, tuple[float, tuple[tuple[str, str, tuple[str, ...]], ...]]
        ] = OrderedDict()
        self._vulns: OrderedDict[str, tuple[float, Mapping[str, Any]]] = OrderedDict()

    def get_lockfile(self, sha256: str) -> list[tuple[str, str, tuple[str, ...]]] | None:
        with self._lock:
            entry = self._lockfiles.get(sha256)
            if entry is None:
                return None
            expires_at, matches = entry
            if self._clock() >= expires_at:
                self._lockfiles.pop(sha256, None)
                return None
            self._lockfiles.move_to_end(sha256)
            return list(matches)

    def put_lockfile(
        self, sha256: str, matches: Sequence[tuple[str, str, tuple[str, ...]]]
    ) -> None:
        with self._lock:
            self._lockfiles[sha256] = (
                self._clock() + self._lockfile_ttl,
                tuple(matches),
            )
            self._lockfiles.move_to_end(sha256)
            while len(self._lockfiles) > self._max_lockfiles:
                self._lockfiles.popitem(last=False)

    def get_vuln(self, vid: str) -> Mapping[str, Any] | None:
        with self._lock:
            entry = self._vulns.get(vid)
            if entry is None:
                return None
            expires_at, doc = entry
            if self._clock() >= expires_at:
                self._vulns.pop(vid, None)
                return None
            self._vulns.move_to_end(vid)
            return doc

    def put_vuln(self, vid: str, doc: Mapping[str, Any]) -> None:
        with self._lock:
            self._vulns[vid] = (self._clock() + self._vuln_ttl, doc)
            self._vulns.move_to_end(vid)
            while len(self._vulns) > self._max_vulns:
                self._vulns.popitem(last=False)


_DEFAULT_OSV_CACHE = _OsvCache()
_HTTP_LOCK = threading.Lock()
_HTTP_SESSION: Any = None


def producers(context: ProducerContext) -> Sequence[SignalProducer]:
    """Return the OSV producer; `feed.py` handles disabled status."""
    return (OsvProducer(context=context),)


class OsvProducer:
    """Checks agent `uv.lock` dependencies against `api.osv.dev/v1/querybatch`."""

    source_id = SOURCE_ID
    label = "OSV Vulnerability Scanner"
    category: Literal["security"] = "security"
    feeds = ("vulnerable_agents",)
    emits_kinds: frozenset[str] = frozenset()
    emits_classes: frozenset[str] = frozenset({"vulnerability"})

    def __init__(
        self,
        *,
        context: ProducerContext | None = None,
        config: GovernanceConfig | None = None,
        user_config_dir: Path | None = None,
        cwd: Path | None = None,
        http_request: OsvHttpFn | None = None,
        now: Callable[[], datetime] | None = None,
        cache: _OsvCache | None = None,
    ) -> None:
        self._context = context
        self._user_config_dir = user_config_dir
        self._cwd = cwd
        self._config = _resolve_config(config, context, user_config_dir)
        self._http = http_request or _default_http_request
        self._now = now or (
            (lambda: context.now) if context is not None else (lambda: datetime.now(UTC))
        )
        self._cache = (
            cache
            if cache is not None
            else (_DEFAULT_OSV_CACHE if http_request is None else None)
        )

    def check_requirements(self, scope: SourceScope) -> Sequence[SourceRequirement]:
        """OSV uses a public API and requires no GCP setup or credentials."""
        del scope
        return ()

    def poll(self, scope: SignalScope) -> Sequence[SignalRecord]:
        """Check each agent's `uv.lock` (deployed commit first, else working tree)."""
        targets = self._discover_lock_targets(scope)
        if not targets:
            return ()

        git_roots: dict[Path, Path | None] = {}
        git_lock = threading.Lock()
        if len(targets) > 1:
            with ThreadPoolExecutor(max_workers=min(8, len(targets))) as pool:
                loaded_list = list(
                    pool.map(
                        lambda t: _load_lockfile(
                            t, git_roots=git_roots, git_lock=git_lock
                        ),
                        targets,
                    )
                )
        else:
            loaded_list = [
                _load_lockfile(targets[0], git_roots=git_roots, git_lock=git_lock)
            ]

        seen_keys: set[tuple[str, str]] = set()
        active_entries: list[tuple[str, _LoadedLockfile]] = []
        for target, loaded in zip(targets, loaded_list, strict=True):
            if loaded is None:
                continue
            dedupe = (target.agent, loaded.sha256)
            if dedupe in seen_keys:
                continue
            seen_keys.add(dedupe)
            active_entries.append((target.agent, loaded))

        if not active_entries:
            return ()

        matches_by_sha, vuln_cache = self._resolve_matches_and_vulns(active_entries)

        now_iso = iso(self._now())
        signals: list[SignalRecord] = []
        for agent, loaded in active_entries:
            raw_matches = matches_by_sha.get(loaded.sha256, ())
            if not raw_matches:
                continue
            sig = self._build_signal(
                agent=agent,
                loaded=loaded,
                raw_matches=raw_matches,
                vuln_cache=vuln_cache,
                now_iso=now_iso,
            )
            if sig is not None:
                signals.append(sig)

        return tuple(signals)

    def detail(self, sig_id: str, scope: SignalScope) -> tuple[SignalVulnerability, ...]:
        """Return individual CVEs for one `osv:<agent>:<sha256>` lockfile signal."""
        if not sig_id.startswith("osv:"):
            return ()
        rest = sig_id.removeprefix("osv:")
        agent_part, sep, hash_part = rest.partition(":")
        if not sep or not agent_part:
            return ()
        target_agents = scope.agents or (agent_part,)
        scoped = SignalScope(
            project=scope.project,
            catalog_projects=scope.catalog_projects,
            agents=target_agents,
        )
        targets = self._discover_lock_targets(scoped)
        if not targets:
            return ()

        loaded_entries: list[tuple[str, _LoadedLockfile]] = []
        for target in targets:
            loaded = _load_lockfile(target)
            if loaded is not None:
                loaded_entries.append((target.agent, loaded))
        if not loaded_entries:
            return ()

        sha_prefix = hash_part.split("~", 1)[0]
        matched = [
            entry
            for entry in loaded_entries
            if sha_prefix and entry[1].sha256.startswith(sha_prefix)
        ]
        selected = matched[0] if matched else loaded_entries[0]

        matches_by_sha, vuln_cache = self._resolve_matches_and_vulns([selected])
        raw_matches = matches_by_sha.get(selected[1].sha256, ())
        if not raw_matches:
            return ()
        qualifying = self._qualifying_matches(raw_matches, vuln_cache)
        if not qualifying:
            return ()

        out: list[SignalVulnerability] = []
        for item in qualifying:
            doc = vuln_cache.get(item.vuln_id, {})
            raw_summary = _opt_str(doc.get("summary"))
            summary = _clean_line(raw_summary, limit=240) if raw_summary else None
            cvss = _osv_cvss_score(doc)
            out.append(
                SignalVulnerability(
                    id=item.vuln_id,
                    severity=item.severity,
                    package=item.package,
                    installed_version=item.version,
                    fixed_version=item.fixed_version,
                    package_type="PyPI",
                    cvss=round(cvss, 1) if cvss is not None else None,
                    location="uv.lock",
                    summary=summary,
                    advisory_url=f"https://osv.dev/vulnerability/{item.vuln_id}",
                )
            )
        out.sort(
            key=lambda v: (
                -_SEVERITY_ORDER.get(v.severity, 0),
                -(v.cvss or 0.0),
                v.package,
                v.id,
            )
        )
        return tuple(out)

    def _resolve_matches_and_vulns(
        self, active_entries: Sequence[tuple[str, _LoadedLockfile]]
    ) -> tuple[
        dict[str, list[tuple[str, str, tuple[str, ...]]]],
        dict[str, Mapping[str, Any]],
    ]:
        matches_by_sha: dict[str, list[tuple[str, str, tuple[str, ...]]]] = {}
        uncached_pkgs_by_sha: dict[str, list[tuple[str, str]]] = {}
        for _, loaded in active_entries:
            if loaded.sha256 in matches_by_sha or loaded.sha256 in uncached_pkgs_by_sha:
                continue
            cached = (
                self._cache.get_lockfile(loaded.sha256)
                if self._cache is not None
                else None
            )
            if cached is not None:
                matches_by_sha[loaded.sha256] = cached
                continue
            pkgs = parse_uv_lock_packages(loaded.text)
            if not pkgs:
                matches_by_sha[loaded.sha256] = []
                if self._cache is not None:
                    self._cache.put_lockfile(loaded.sha256, ())
                continue
            uncached_pkgs_by_sha[loaded.sha256] = pkgs

        if uncached_pkgs_by_sha:
            unique_packages = list(
                dict.fromkeys(
                    pkg for pkgs in uncached_pkgs_by_sha.values() for pkg in pkgs
                )
            )
            batch_matches = self._query_batch(unique_packages)
            vulns_by_pkg = {(name, version): ids for name, version, ids in batch_matches}
            for sha, pkgs in uncached_pkgs_by_sha.items():
                sha_matches = [
                    (name, version, vulns_by_pkg[name, version])
                    for name, version in dict.fromkeys(pkgs)
                    if (name, version) in vulns_by_pkg
                ]
                matches_by_sha[sha] = sha_matches
                if self._cache is not None:
                    self._cache.put_lockfile(sha, sha_matches)

        vuln_cache: dict[str, Mapping[str, Any]] = {}
        needed_ids = sorted(
            {
                vid
                for _, loaded in active_entries
                for _, _, ids in matches_by_sha.get(loaded.sha256, ())
                for vid in ids
            }
        )
        missing_ids: list[str] = []
        for vid in needed_ids:
            cached_doc = self._cache.get_vuln(vid) if self._cache is not None else None
            if cached_doc is not None:
                vuln_cache[vid] = cached_doc
            else:
                missing_ids.append(vid)
        if missing_ids:
            fetched = self._fetch_vuln_details(missing_ids)
            vuln_cache.update(fetched)
            if self._cache is not None:
                for vid, doc in fetched.items():
                    self._cache.put_vuln(vid, doc)

        return matches_by_sha, vuln_cache

    def _qualifying_matches(
        self,
        raw_matches: Sequence[tuple[str, str, tuple[str, ...]]],
        vuln_cache: Mapping[str, Mapping[str, Any]],
    ) -> list[_VulnMatch]:
        min_rank = _SEVERITY_ORDER[self._config.cve_min_severity]
        qualifying: list[_VulnMatch] = []
        seen_vulns: set[tuple[str, str]] = set()

        for pkg_name, pkg_version, vuln_ids in raw_matches:
            for vid in vuln_ids:
                if (vid, pkg_name) in seen_vulns:
                    continue
                seen_vulns.add((vid, pkg_name))
                doc = vuln_cache.get(vid, {})
                sev = osv_severity(doc)
                if sev is None or _SEVERITY_ORDER[sev] < min_rank:
                    continue
                fixed_ver = osv_fixed_version(doc, pkg_name)
                fixable = fixed_ver is not None
                if self._config.cve_fixable_only and not fixable:
                    continue
                qualifying.append(
                    _VulnMatch(
                        vuln_id=vid,
                        package=pkg_name,
                        version=pkg_version,
                        severity=sev,
                        fixable=fixable,
                        fixed_version=fixed_ver,
                    )
                )

        qualifying.sort(
            key=lambda m: (-_SEVERITY_ORDER[m.severity], m.package, m.vuln_id)
        )
        return qualifying

    def ingest(self, event: Mapping[str, object]) -> Sequence[SignalRecord]:
        """OSV is poll-only and accepts no push events."""
        del event
        return ()

    def _discover_lock_targets(self, scope: SignalScope) -> list[_LockTarget]:
        allowed = set(scope.agents)
        repos_by_agent: dict[str, Path] = {}
        refs_by_agent: dict[
            str, list[tuple[str | None, str | None, int | None, str]]
        ] = {}

        if self._context is not None:
            for row in self._context.rows:
                agent = _opt_str(row.get("agent"))
                if not agent or (allowed and agent not in allowed):
                    continue
                if row.get("target") == "local":
                    repo = _opt_str(row.get("repo"))
                    if repo and agent not in repos_by_agent:
                        repos_by_agent[agent] = Path(repo)
                elif ref := _opt_str(row.get("ref")):
                    refs_by_agent.setdefault(agent, []).append(
                        (
                            _opt_str(row.get("env")),
                            row_tier(row),
                            parse_order(row.get("order")),
                            ref,
                        )
                    )
        else:
            workspace = scan_local_workspace(self._cwd, self._user_config_dir)
            for item in workspace.repos:
                if allowed and item.agent not in allowed:
                    continue
                repos_by_agent.setdefault(item.agent, item.repo_folder)

        targets: list[_LockTarget] = []
        for agent, repo_dir in sorted(repos_by_agent.items()):
            candidates = refs_by_agent.get(agent, [])
            if not candidates:
                targets.append(
                    _LockTarget(agent=agent, env=None, repo_dir=repo_dir, ref=None)
                )
                continue
            ordered = sorted(
                candidates,
                key=lambda item: serving_sort_key(item[0] or "", item[1], item[2]),
            )
            env, _tier, _order, ref = ordered[0]
            targets.append(_LockTarget(agent=agent, env=env, repo_dir=repo_dir, ref=ref))
        return targets

    def _query_batch(
        self, packages: Sequence[tuple[str, str]]
    ) -> list[tuple[str, str, tuple[str, ...]]]:
        matches: list[tuple[str, str, tuple[str, ...]]] = []
        for offset in range(0, len(packages), _BATCH_SIZE):
            chunk = packages[offset : offset + _BATCH_SIZE]
            body = {
                "queries": [
                    {"package": {"name": name, "ecosystem": "PyPI"}, "version": version}
                    for name, version in chunk
                ]
            }
            payload = self._request_json("POST", f"{OSV_API_BASE}/querybatch", body)
            results = payload.get("results") if isinstance(payload, Mapping) else None
            if not isinstance(results, list):
                continue
            for (name, version), item in zip(chunk, results, strict=False):
                if not isinstance(item, Mapping):
                    continue
                vulns = cast("Mapping[str, Any]", item).get("vulns")
                if not isinstance(vulns, list) or not vulns:
                    continue
                ids = tuple(
                    str(v["id"])
                    for v in vulns
                    if isinstance(v, Mapping) and isinstance(v.get("id"), str) and v["id"]
                )
                if ids:
                    matches.append((name, version, ids))
        return matches

    def _fetch_vuln_details(
        self, vuln_ids: Sequence[str]
    ) -> dict[str, Mapping[str, Any]]:
        def _fetch_one(vid: str) -> tuple[str, Mapping[str, Any]]:
            data = self._request_json("GET", f"{OSV_API_BASE}/vulns/{vid}", None)
            return vid, data if isinstance(data, Mapping) else {}

        workers = min(8, max(1, len(vuln_ids)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            return dict(pool.map(_fetch_one, vuln_ids))

    def _request_json(self, method: str, url: str, json_body: Any) -> Any:
        try:
            status, body = self._http(method, url, json_body, 20)
        except Exception as exc:  # isolate network / transport errors as unavailable
            raise ProducerError("unavailable", f"OSV request failed: {exc}") from exc
        if status >= 400:
            raise ProducerError(
                "unavailable", f"OSV API returned HTTP {status} for {url}."
            )
        try:
            return json.loads(body.decode("utf-8")) if body else {}
        except (ValueError, UnicodeDecodeError) as exc:
            raise ProducerError(
                "unavailable", f"OSV returned invalid JSON: {exc}"
            ) from exc

    def _build_signal(
        self,
        *,
        agent: str,
        loaded: _LoadedLockfile,
        raw_matches: Sequence[tuple[str, str, tuple[str, ...]]],
        vuln_cache: Mapping[str, Mapping[str, Any]],
        now_iso: str,
    ) -> SignalRecord | None:
        qualifying = self._qualifying_matches(raw_matches, vuln_cache)
        if not qualifying:
            return None
        worst = qualifying[0]
        counts_by_sev = {
            sev: sum(1 for item in qualifying if item.severity == sev)
            for sev in ("critical", "high", "medium", "low")
        }
        parts = [
            f"{counts_by_sev[sev]} {sev}"
            for sev in ("critical", "high", "medium", "low")
            if counts_by_sev[sev] > 0
        ]
        fix_word = "fixable " if self._config.cve_fixable_only else ""
        title = _clean_line(
            f"{', '.join(parts)} {fix_word}CVEs in uv.lock",
            limit=140,
        )
        top_pkgs = ", ".join(
            dict.fromkeys(f"{item.package}=={item.version}" for item in qualifying[:5])
        )
        reason = _clean_line(
            f"Lockfile has {len(qualifying)} {fix_word}vulnerabilities at or above "
            f"{self._config.cve_min_severity} (worst: {worst.vuln_id} in {worst.package}).",
            limit=500,
        )
        detail = _clean_line(
            f"lockfile source: {loaded.source_label}; packages: {top_pkgs}",
            limit=500,
        )
        return SignalRecord(
            id=signal_id("osv", agent, loaded.sha256),
            agent=agent[:128],
            env=loaded.env,
            category="security",
            kind="osv.lockfile_cves",
            security_class="vulnerability",
            severity=worst.severity,
            title=title,
            reason=reason,
            evidence=SignalEvidence(
                metric="fixable_cves" if self._config.cve_fixable_only else "cves",
                value=len(qualifying),
                threshold=self._config.cve_min_severity,
                detail=detail,
            ),
            links=SignalLinks(
                fix_route=f"/agents/{agent}",
                console_url=f"https://osv.dev/vulnerability/{worst.vuln_id}",
                docs_url="https://google.github.io/osv.dev/api/",
            ),
            source=self.source_id,
            first_seen=now_iso,
            last_seen=now_iso,
            state="open",
            admitted_to_attention=False,
        )


def parse_uv_lock_packages(lock_text: str) -> list[tuple[str, str]]:
    """Return `(name, version)` pairs from a `uv.lock` TOML document."""
    try:
        data = tomllib.loads(lock_text)
    except tomllib.TOMLDecodeError:
        return []
    packages = data.get("package")
    if not isinstance(packages, list):
        return []
    out: list[tuple[str, str]] = []
    for pkg in packages:
        if not isinstance(pkg, Mapping):
            continue
        source = pkg.get("source")
        if isinstance(source, Mapping) and ("virtual" in source or "editable" in source):
            continue
        name = pkg.get("name")
        version = pkg.get("version")
        if isinstance(name, str) and name and isinstance(version, str) and version:
            out.append((name, version))
    return out


def osv_fixed_version(vuln: Mapping[str, Any], package_name: str) -> str | None:
    """Return the first recorded fixed version in `vuln` for `package_name`, if any."""
    affected = vuln.get("affected")
    if not isinstance(affected, list):
        return None
    norm_target = _normalize_pypi_name(package_name)
    for entry in affected:
        if not isinstance(entry, Mapping):
            continue
        pkg = entry.get("package")
        if isinstance(pkg, Mapping):
            affected_name = pkg.get("name")
            if (
                isinstance(affected_name, str)
                and affected_name
                and _normalize_pypi_name(affected_name) != norm_target
            ):
                continue
        ranges = entry.get("ranges")
        if not isinstance(ranges, list):
            continue
        for rng in ranges:
            if not isinstance(rng, Mapping):
                continue
            events = rng.get("events")
            if not isinstance(events, list):
                continue
            for ev in events:
                if isinstance(ev, Mapping):
                    fixed = _opt_str(ev.get("fixed"))
                    if fixed:
                        return fixed
    return None


def is_osv_fixable(vuln: Mapping[str, Any], package_name: str) -> bool:
    """Whether `vuln` records a fixed version for `package_name`."""
    return osv_fixed_version(vuln, package_name) is not None


def _osv_cvss_score(vuln: Mapping[str, Any]) -> float | None:
    best_score: float | None = None
    severities = vuln.get("severity")
    if isinstance(severities, list):
        for entry in severities:
            if not isinstance(entry, Mapping):
                continue
            score = _cvss_base_score(entry.get("score"))
            if score is not None and (best_score is None or score > best_score):
                best_score = score
    return best_score


def osv_severity(vuln: Mapping[str, Any]) -> SignalSeverity | None:
    """Map OSV `database_specific.severity` or CVSS v3 score to `SignalSeverity`."""
    db_spec = vuln.get("database_specific")
    if isinstance(db_spec, Mapping):
        mapped = _map_severity_word(db_spec.get("severity"))
        if mapped is not None:
            return mapped

    best_score = _osv_cvss_score(vuln)
    if best_score is not None:
        if best_score >= 9.0:
            return "critical"
        if best_score >= 7.0:
            return "high"
        if best_score >= 4.0:
            return "medium"
        return "low"

    affected = vuln.get("affected")
    if isinstance(affected, list):
        for entry in affected:
            if not isinstance(entry, Mapping):
                continue
            eco = entry.get("ecosystem_specific")
            if isinstance(eco, Mapping):
                mapped = _map_severity_word(eco.get("severity"))
                if mapped is not None:
                    return mapped
    return None


def _load_lockfile(
    target: _LockTarget,
    *,
    git_roots: dict[Path, Path | None] | None = None,
    git_lock: threading.Lock | None = None,
) -> _LoadedLockfile | None:
    lock_path = _find_lockfile_path(target.repo_dir)
    fallback_note: str | None = None

    if target.ref and _is_safe_ref(target.ref):
        git_result = _read_lockfile_at_ref(
            target.repo_dir,
            lock_path,
            target.ref,
            git_roots=git_roots,
            git_lock=git_lock,
        )
        if git_result is not None:
            sha = hashlib.sha256(git_result.encode("utf-8")).hexdigest()
            return _LoadedLockfile(
                text=git_result,
                sha256=sha,
                source_label=f"deployed commit {target.ref[:12]}",
                env=target.env,
            )
        fallback_note = f"working tree (fallback: commit {target.ref[:12]} unavailable)"

    if lock_path is None:
        return None
    try:
        raw = lock_path.read_bytes()
    except OSError:
        return None
    if len(raw) > _MAX_LOCKFILE_BYTES:
        return None
    text = raw.decode("utf-8", errors="ignore")
    sha = hashlib.sha256(raw).hexdigest()
    return _LoadedLockfile(
        text=text,
        sha256=sha,
        source_label=fallback_note or "working tree",
        env=None,
    )


def _find_lockfile_path(repo_dir: Path) -> Path | None:
    for candidate in (repo_dir / "uv.lock", repo_dir.parent / "uv.lock"):
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def _read_lockfile_at_ref(
    repo_dir: Path,
    lock_path: Path | None,
    ref: str,
    *,
    git_roots: dict[Path, Path | None] | None = None,
    git_lock: threading.Lock | None = None,
) -> str | None:
    if git_roots is not None and git_lock is not None:
        with git_lock:
            have = repo_dir in git_roots
            git_root = git_roots.get(repo_dir)
        if not have:
            git_root = _git_toplevel(repo_dir)
            with git_lock:
                git_roots.setdefault(repo_dir, git_root)
    else:
        git_root = _git_toplevel(repo_dir)
    if git_root is None:
        return None
    rel_candidates: list[str] = []
    if lock_path is not None:
        try:
            rel_candidates.append(lock_path.resolve().relative_to(git_root).as_posix())
        except ValueError:
            pass
    try:
        repo_rel = repo_dir.resolve().relative_to(git_root)
        rel_candidates.append((repo_rel / "uv.lock").as_posix())
    except ValueError:
        pass
    rel_candidates.append("uv.lock")

    for rel in dict.fromkeys(rel_candidates):
        try:
            proc = run_resolved(
                ["git", "-C", str(git_root), "show", f"{ref}:{rel}"],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (ToolNotFoundError, OSError, subprocess.SubprocessError):
            return None
        if proc.returncode == 0 and proc.stdout:
            return proc.stdout
    return None


def _git_toplevel(repo_dir: Path) -> Path | None:
    try:
        proc = run_resolved(
            ["git", "-C", str(repo_dir), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (ToolNotFoundError, OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    return Path(proc.stdout.strip()).resolve()


def _is_safe_ref(ref: str) -> bool:
    return bool(ref and not is_option_like(ref) and _REF_RE.fullmatch(ref))


def _resolve_config(
    config: GovernanceConfig | None,
    context: ProducerContext | None,
    user_config_dir: Path | None,
) -> GovernanceConfig:
    base = (
        config
        if config is not None
        else load_governance_config(user_config_dir=user_config_dir)
    )
    if context is None:
        return base
    settings = context.settings(SOURCE_ID)
    if not settings:
        return base
    min_sev = settings.get("cve_min_severity")
    fixable = settings.get("cve_fixable_only")
    return GovernanceConfig(
        approved_models=base.approved_models,
        model_policy_configured=base.model_policy_configured,
        cve_min_severity=parse_cve_severity_threshold(
            min_sev, default=base.cve_min_severity
        ),
        cve_fixable_only=fixable if isinstance(fixable, bool) else base.cve_fixable_only,
        artifact_analysis_secrets=base.artifact_analysis_secrets,
    )


def _osv_http_session() -> Any:
    global _HTTP_SESSION
    if _HTTP_SESSION is None:
        with _HTTP_LOCK:
            if _HTTP_SESSION is None:
                # Lazy import keeps CLI cold start free of requests.
                import requests
                from requests.adapters import HTTPAdapter

                session = requests.Session()
                adapter = HTTPAdapter(pool_connections=8, pool_maxsize=16)
                session.mount("https://", adapter)
                session.mount("http://", adapter)
                _HTTP_SESSION = session
    return _HTTP_SESSION


def _default_http_request(
    method: str, url: str, json_body: Any, timeout: int
) -> tuple[int, bytes]:
    response = _osv_http_session().request(method, url, json=json_body, timeout=timeout)
    return int(response.status_code), bytes(response.content)


def _normalize_pypi_name(name: str) -> str:
    return _PEP503_RE.sub("-", name).lower()


def _map_severity_word(raw: Any) -> SignalSeverity | None:
    if not isinstance(raw, str):
        return None
    word = raw.strip().upper()
    if word == "CRITICAL":
        return "critical"
    if word == "HIGH":
        return "high"
    if word in ("MODERATE", "MEDIUM"):
        return "medium"
    if word == "LOW":
        return "low"
    return None


def _cvss_base_score(raw: Any) -> float | None:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    try:
        return float(text)
    except ValueError:
        pass
    if not text.startswith(("CVSS:3.0/", "CVSS:3.1/")):
        return None

    metrics: dict[str, str] = {}
    for part in text.split("/")[1:]:
        k, sep, v = part.partition(":")
        if sep:
            metrics[k] = v

    av = {"N": 0.85, "A": 0.62, "L": 0.55, "P": 0.20}.get(metrics.get("AV", ""))
    ac = {"L": 0.77, "H": 0.44}.get(metrics.get("AC", ""))
    ui = {"N": 0.85, "R": 0.62}.get(metrics.get("UI", ""))
    scope = metrics.get("S", "")
    pr_map = (
        {"N": 0.85, "L": 0.68, "H": 0.50}
        if scope == "C"
        else {"N": 0.85, "L": 0.62, "H": 0.27}
    )
    pr = pr_map.get(metrics.get("PR", ""))
    c = {"N": 0.0, "L": 0.22, "H": 0.56}.get(metrics.get("C", ""))
    i = {"N": 0.0, "L": 0.22, "H": 0.56}.get(metrics.get("I", ""))
    a = {"N": 0.0, "L": 0.22, "H": 0.56}.get(metrics.get("A", ""))
    if (
        av is None
        or ac is None
        or pr is None
        or ui is None
        or c is None
        or i is None
        or a is None
        or scope not in ("U", "C")
    ):
        return None

    iss = 1.0 - ((1.0 - c) * (1.0 - i) * (1.0 - a))
    if iss <= 0:
        return 0.0
    impact = (
        6.42 * iss if scope == "U" else 7.52 * (iss - 0.029) - 3.25 * ((iss - 0.02) ** 15)
    )
    if impact <= 0:
        return 0.0
    exploitability = 8.22 * av * ac * pr * ui
    raw_score = (
        min(impact + exploitability, 10.0)
        if scope == "U"
        else min(1.08 * (impact + exploitability), 10.0)
    )
    return math.ceil(raw_score * 10.0) / 10.0


def _clean_line(text: str, *, limit: int) -> str:
    cleaned = FREE_TEXT_CONTROL_CHARS_RUN.sub(" ", text).strip()
    if len(cleaned) <= limit:
        return cleaned
    return f"{cleaned[: limit - 3].rstrip()}..."


def _opt_str(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None
