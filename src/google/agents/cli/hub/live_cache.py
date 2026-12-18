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

"""Private atomic on-disk JSON caches for live project listings and stale-fill readings.

`DiskJsonStore` is the one shared 0o700/0o600 atomic JSON store backing both
`LiveListingCache` (`live-*.json` and `status-*.json`) and `TurnReadingCache`
(`fleet_metrics_turns/*.json`). On a local hub, `HubCache.invalidate(CacheScope.FLEET)`
clears the live listing stores so disk and memory stay aligned while keeping
`TurnReadingCache` intact as the last-good stale-fill backup.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

TTL_SECONDS = 60
FLEET_TURNS_CACHE_DIR_ENV = "AGENTS_CLI_FLEET_TURNS_CACHE_DIR"


@dataclass(frozen=True)
class DiskJsonStore:
    """Private (0o700 dir, 0o600 file) atomic JSON store with wall-clock expiry."""

    folder: Path
    prefix: str = ""
    digest_len: int = 24
    clock: Callable[[], float] = time.time
    label: str = "disk cache"

    def path_for(self, key: str) -> Path:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[: self.digest_len]
        return self.folder / f"{self.prefix}{digest}.json"

    def read(
        self,
        key: str,
        *,
        max_age: float,
        inclusive: bool = False,
        allow_future: bool = False,
    ) -> tuple[Mapping[str, Any], float] | None:
        """Return `(doc, age_seconds)` if present, valid JSON object, and within `max_age`."""
        path = self.path_for(key)
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            logging.debug("Ignored the unreadable %s %s", self.label, path)
            return None
        if not isinstance(doc, Mapping):
            return None
        saved_at = doc.get("saved_at")
        if not isinstance(saved_at, (int, float)) or isinstance(saved_at, bool):
            return None
        age = self.clock() - float(saved_at)
        if not allow_future and age < 0:
            return None
        if (age > max_age) if inclusive else (age >= max_age):
            return None
        return doc, age

    def write(self, key: str, doc: Mapping[str, Any], *, allow_nan: bool = False) -> None:
        """Atomically write `doc` (adding `saved_at` when absent) readable by owner only."""
        path = self.path_for(key)
        payload_doc = doc if "saved_at" in doc else {"saved_at": self.clock(), **doc}
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            serialized = json.dumps(payload_doc, allow_nan=allow_nan)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(serialized)
            # Replace is atomic, so a parallel run never reads half a file.
            os.replace(tmp, path)
        except (OSError, ValueError) as e:
            logging.warning("Could not save the %s: %s", self.label, e)
            _remove_quietly(tmp)

    def delete(self, key: str) -> None:
        """Drop one cached entry, ignoring missing files."""
        path = self.path_for(key)
        try:
            path.unlink(missing_ok=True)
        except OSError as e:
            logging.warning("Could not clear the %s: %s", self.label, e)

    def clear(self) -> None:
        """Drop all JSON files matching `self.prefix` in `self.folder`."""
        try:
            paths = list(self.folder.glob(f"{self.prefix}*.json"))
        except OSError:
            return
        for path in paths:
            _remove_quietly(path)


def default_fleet_disk_stores(cache_root: Path) -> tuple[DiskJsonStore, ...]:
    """The on-disk live listing stores cleared on a local hub when `CacheScope.FLEET` invalidates."""
    hub_dir = cache_root / "hub"
    return (
        DiskJsonStore(hub_dir, prefix="live-", label="live listing cache"),
        DiskJsonStore(hub_dir, prefix="status-", label="live listing cache"),
    )


@dataclass(frozen=True)
class RawListing:
    """The unmatched live deployments of one project, the Agent Runtime regions they cover and the notes the read made."""

    regions: tuple[str, ...]
    deployments: tuple[Mapping[str, Any], ...]
    notes: tuple[str, ...]


@dataclass(frozen=True)
class ProjectLiveStatus:
    """Cached per-project live status snapshots for Cloud Run and Agent Runtime."""

    cloud_run_outcome: str | None = None
    ar_outcomes: Mapping[str, str] = field(default_factory=dict)
    statuses: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    ar_revisions_checked: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class LiveListingCache:
    folder: Path
    clock: Callable[[], float] = time.time

    @property
    def _listings(self) -> DiskJsonStore:
        return DiskJsonStore(
            self.folder,
            prefix="live-",
            digest_len=24,
            clock=self.clock,
            label="live listing cache",
        )

    @property
    def _statuses(self) -> DiskJsonStore:
        return DiskJsonStore(
            self.folder,
            prefix="status-",
            digest_len=24,
            clock=self.clock,
            label="live listing cache",
        )

    @staticmethod
    def _key(account: str, project: str) -> str:
        return f"{account}\0{project}"

    def read(
        self, account: str, project: str, regions: Sequence[str]
    ) -> RawListing | None:
        """The saved listing, if it is fresh and covers every one of `regions`."""
        loaded = self._listings.read(
            self._key(account, project),
            max_age=TTL_SECONDS,
            allow_future=True,
        )
        if loaded is None:
            return None
        doc, _ = loaded
        saved_regions = doc.get("regions")
        deployments = doc.get("deployments")
        notes = doc.get("notes")
        if not all(isinstance(v, list) for v in (saved_regions, deployments, notes)):
            return None
        assert isinstance(saved_regions, list)
        assert isinstance(deployments, list)
        assert isinstance(notes, list)
        if not set(regions) <= set(saved_regions):
            return None
        # A listing saved for more regions must read the same as one made for these.
        kept = tuple(
            d
            for d in deployments
            if d.get("target") != "agent_runtime" or d.get("region") in regions
        )
        return RawListing(tuple(regions), kept, tuple(notes))

    def write(self, account: str, project: str, listing: RawListing) -> None:
        doc = {
            "saved_at": self.clock(),
            "regions": list(listing.regions),
            "deployments": list(listing.deployments),
            "notes": list(listing.notes),
        }
        self._listings.write(self._key(account, project), doc)

    def read_status(self, account: str, project: str) -> ProjectLiveStatus | None:
        """The saved live status enrichment for `project`, if still within the 60s TTL."""
        loaded = self._statuses.read(
            self._key(account, project),
            max_age=TTL_SECONDS,
            allow_future=True,
        )
        if loaded is None:
            return None
        doc, _ = loaded
        cr_outcome = doc.get("cloud_run_outcome")
        ar_outcomes = doc.get("ar_outcomes")
        statuses = doc.get("statuses")
        ar_checked = doc.get("ar_revisions_checked", [])
        notes = doc.get("notes", [])
        if cr_outcome is not None and not isinstance(cr_outcome, str):
            return None
        if not isinstance(ar_outcomes, Mapping) or not isinstance(statuses, Mapping):
            return None
        if not isinstance(ar_checked, list) or not isinstance(notes, list):
            return None
        return ProjectLiveStatus(
            cloud_run_outcome=cr_outcome,
            ar_outcomes={
                str(k): str(v)
                for k, v in ar_outcomes.items()
                if isinstance(k, str) and isinstance(v, str)
            },
            statuses={
                str(k): dict(v)
                for k, v in statuses.items()
                if isinstance(k, str) and isinstance(v, Mapping)
            },
            ar_revisions_checked=tuple(s for s in ar_checked if isinstance(s, str)),
            notes=tuple(n for n in notes if isinstance(n, str)),
        )

    def write_status(self, account: str, project: str, status: ProjectLiveStatus) -> None:
        doc = {
            "saved_at": self.clock(),
            "cloud_run_outcome": status.cloud_run_outcome,
            "ar_outcomes": dict(status.ar_outcomes),
            "statuses": {k: dict(v) for k, v in status.statuses.items()},
            "ar_revisions_checked": list(status.ar_revisions_checked),
            "notes": list(status.notes),
        }
        self._statuses.write(self._key(account, project), doc)

    def invalidate(self, account: str, project: str) -> None:
        """Drop the saved listing, so the next read lists the project again."""
        key = self._key(account, project)
        self._listings.delete(key)
        self._statuses.delete(key)

    def clear(self) -> None:
        """Drop all cached live listings and statuses in this folder."""
        self._listings.clear()
        self._statuses.clear()


def _remove_quietly(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        # Only tidying up after a failed write or clear.
        logging.debug("Could not remove %s", path)
