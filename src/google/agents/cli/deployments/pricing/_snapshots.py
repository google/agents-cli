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

"""Local and optional GCS snapshot persistence for daily catalog pricing."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import tempfile
import urllib.parse
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from google.agents.cli.extension._paths import user_cache_root

from . import _http
from ._state import STATE
from ._types import CACHE_DIR_ENV, CACHE_URI_ENV, is_offline, utc_today

logger = logging.getLogger(__name__)

_SNAPSHOT_FILE_RE = re.compile(r"^catalog-(\d{4}-\d{2}-\d{2})\.json\Z")


def cache_dir() -> Path:
    """Return the directory holding daily pricing snapshots."""
    override = os.environ.get(CACHE_DIR_ENV, "").strip()
    if override:
        return Path(override)
    return user_cache_root() / "prices"


def cache_uri() -> str:
    """Return optional `gs://bucket/prefix` snapshot mirror URI, or empty string."""
    return os.environ.get(CACHE_URI_ENV, "").strip()


def write_snapshot(snapshot: Mapping[str, Any], directory: Path | None = None) -> Path:
    """Atomically write a snapshot JSON file under `directory` (default `cache_dir()`)."""
    target_dir = directory or cache_dir()
    day = str(snapshot["snapshot_date"])
    target = target_dir / f"catalog-{day}.json"
    target_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.stem}.", suffix=".tmp", dir=target_dir
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(snapshot, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_name, target)
        with STATE.lock:
            STATE.dir_snapshot_cache.pop(str(target_dir), None)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
    return target


def _parse_gcs_uri(uri: str) -> tuple[str, str] | None:
    text = uri.strip()
    if not text:
        return None
    parsed = urllib.parse.urlparse(text)
    if parsed.scheme != "gs" or not parsed.netloc:
        STATE.warn_once(
            logger,
            f"gcs:invalid:{text}",
            "Ignoring invalid pricing cache URI %r; expected gs://bucket[/prefix].",
            text,
        )
        return None
    return parsed.netloc, parsed.path.strip("/")


def _parse_snapshot_payload(raw: Any) -> dict[str, Any] | None:
    if (
        not isinstance(raw, dict)
        or not isinstance(raw.get("snapshot_date"), str)
        or not isinstance(raw.get("entries"), Mapping)
    ):
        return None
    return raw


def _read_snapshot_file(path: Path) -> dict[str, Any] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    cache_key = str(path)
    with STATE.lock:
        cached = STATE.snapshot_cache.get(cache_key)
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            return cached[2]
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    parsed = _parse_snapshot_payload(raw)
    if parsed is None:
        return None
    with STATE.lock:
        STATE.snapshot_cache[cache_key] = (st.st_mtime_ns, st.st_size, parsed)
    return parsed


def _load_snapshots_indexed(
    target_dir: Path,
) -> tuple[list[dict[str, Any]], frozenset[str]]:
    dir_key = str(target_dir)
    dir_mtime_ns: int | None = None
    try:
        st = target_dir.stat()
        if os.path.isdir(target_dir):
            dir_mtime_ns = st.st_mtime_ns
    except OSError:
        dir_mtime_ns = None

    disk_snaps: list[dict[str, Any]] | None = None
    disk_days: frozenset[str] = frozenset()
    if dir_mtime_ns is not None:
        with STATE.lock:
            cached_dir = STATE.dir_snapshot_cache.get(dir_key)
            if cached_dir is not None and cached_dir[0] == dir_mtime_ns:
                disk_snaps = cached_dir[1]
                disk_days = cached_dir[2]

    if disk_snaps is None:
        by_date: dict[str, dict[str, Any]] = {}
        if dir_mtime_ns is not None:
            try:
                with os.scandir(target_dir) as it:
                    for entry in it:
                        match = _SNAPSHOT_FILE_RE.match(entry.name)
                        if match is None or not entry.is_file():
                            continue
                        snap = _read_snapshot_file(Path(entry.path))
                        if snap is not None:
                            by_date[str(snap["snapshot_date"])] = snap
            except OSError:
                pass
        disk_snaps = [by_date[day] for day in sorted(by_date)]
        disk_days = frozenset(by_date)
        if dir_mtime_ns is not None:
            with STATE.lock:
                STATE.dir_snapshot_cache[dir_key] = (dir_mtime_ns, disk_snaps, disk_days)

    with STATE.lock:
        mem_items = [
            (mem_day, snap)
            for (mem_dir, mem_day), snap in STATE.memory_snapshots.items()
            if mem_dir == dir_key and mem_day not in disk_days
        ]
    if not mem_items:
        return disk_snaps, disk_days
    merged = {str(s["snapshot_date"]): s for s in disk_snaps}
    for mem_day, snap in mem_items:
        merged[mem_day] = snap
    return [merged[day] for day in sorted(merged)], frozenset(merged)


def _load_snapshots(target_dir: Path) -> list[dict[str, Any]]:
    snaps, _ = _load_snapshots_indexed(target_dir)
    return snaps


class LocalSnapshotStore:
    """Daily pricing snapshots cached on local disk with in-memory fallback."""

    def __init__(self, target_dir: Path | None = None) -> None:
        self.target_dir = target_dir or cache_dir()

    def has_local_day(self, day: str) -> bool:
        _, days = _load_snapshots_indexed(self.target_dir)
        return day in days

    def load_all(self) -> list[dict[str, Any]]:
        return _load_snapshots(self.target_dir)

    def save(self, snapshot: Mapping[str, Any]) -> Path | None:
        day = str(snapshot["snapshot_date"])
        today_path = self.target_dir / f"catalog-{day}.json"
        try:
            written = write_snapshot(snapshot, self.target_dir)
            with STATE.lock:
                STATE.dir_snapshot_cache.pop(str(self.target_dir), None)
            return written
        except OSError as exc:
            logger.warning(
                "Could not write pricing snapshot %s (%s); keeping in memory.",
                today_path,
                type(exc).__name__,
            )
            with STATE.lock:
                STATE.memory_snapshots[str(self.target_dir), day] = dict(snapshot)
            return None


class GcsSnapshotStore:
    """Optional GCS snapshot mirror layered over a `LocalSnapshotStore`."""

    def __init__(
        self,
        uri: str,
        local: LocalSnapshotStore,
        *,
        session_factory: Callable[[], Any] | None = None,
        timeout: int = 15,
    ) -> None:
        self.uri = uri.strip()
        self.local = local
        self._parsed = _parse_gcs_uri(self.uri)
        self._session_factory = session_factory or _http.authorized_session
        self._timeout = timeout

    def has_local_day(self, day: str) -> bool:
        return self.local.has_local_day(day)

    def load_all(self) -> list[dict[str, Any]]:
        self._sync_if_needed()
        return self.local.load_all()

    def save(self, snapshot: Mapping[str, Any]) -> Path | None:
        path = self.local.save(snapshot)
        self._upload_snapshot(snapshot)
        return path

    def _sync_if_needed(self) -> None:
        if self._parsed is None or is_offline():
            return
        today = utc_today().isoformat()
        if self.local.has_local_day(today):
            return
        cache_key = f"{self.local.target_dir}|{self.uri}"
        with STATE.lock:
            if (cache_key, today) in STATE.gcs_synced_days:
                return
            STATE.gcs_synced_days.add((cache_key, today))
        bucket, prefix = self._parsed
        self._sync_from_gcs(bucket, prefix)

    def _sync_from_gcs(self, bucket: str, prefix: str) -> None:
        import google.auth.exceptions
        import requests

        encoded_bucket = urllib.parse.quote(bucket, safe="")
        object_prefix = f"{prefix}/catalog-" if prefix else "catalog-"
        try:
            session = self._session_factory()
            for item in self._list_objects(session, encoded_bucket, object_prefix):
                self._download_object(session, encoded_bucket, item)
        except (
            google.auth.exceptions.GoogleAuthError,
            requests.RequestException,
            OSError,
            ValueError,
        ) as exc:
            STATE.warn_once(
                logger,
                f"gcs:sync:{self.uri}",
                "Could not sync pricing snapshots from %s (%s); "
                "continuing with local cache.",
                self.uri,
                type(exc).__name__,
            )

    def _list_objects(
        self, session: Any, encoded_bucket: str, object_prefix: str
    ) -> list[Mapping[str, Any]]:
        items: list[Mapping[str, Any]] = []
        page_token: str | None = None
        seen_tokens: set[str] = set()
        for _ in range(_http.MAX_PAGES):
            params = {"prefix": object_prefix}
            if page_token:
                params["pageToken"] = page_token
            url = (
                f"{_http.GCS_STORAGE_API}/b/{encoded_bucket}/o?"
                f"{urllib.parse.urlencode(params)}"
            )
            resp = session.get(url, timeout=self._timeout)
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, Mapping):
                raise ValueError("GCS list response is not a JSON object.")
            raw_items = payload.get("items") or []
            if not isinstance(raw_items, list):
                raise ValueError("GCS list response 'items' field is not a list.")
            items.extend(item for item in raw_items if isinstance(item, Mapping))
            next_token = payload.get("nextPageToken")
            if not isinstance(next_token, str) or not next_token:
                break
            if next_token in seen_tokens:
                raise ValueError("GCS object listing returned duplicate page token.")
            seen_tokens.add(next_token)
            page_token = next_token
        return items

    def _download_object(
        self, session: Any, encoded_bucket: str, item: Mapping[str, Any]
    ) -> None:
        name = item.get("name")
        if not isinstance(name, str) or not name:
            return
        filename = name.rsplit("/", 1)[-1]
        match = _SNAPSHOT_FILE_RE.match(filename)
        if match is None:
            return
        day = match.group(1)
        if self.local.has_local_day(day):
            return
        declared_size = item.get("size")
        if declared_size is not None:
            try:
                if int(declared_size) > _http.GCS_SNAPSHOT_MAX_BYTES:
                    STATE.warn_once(
                        logger,
                        f"gcs:oversize:{self.uri}:{name}",
                        "Skipping oversized pricing snapshot %s in %s.",
                        name,
                        self.uri,
                    )
                    return
            except (TypeError, ValueError):
                pass
        encoded_obj = urllib.parse.quote(name, safe="")
        dl_url = f"{_http.GCS_STORAGE_API}/b/{encoded_bucket}/o/{encoded_obj}?alt=media"
        resp = session.get(dl_url, timeout=self._timeout)
        resp.raise_for_status()
        raw_bytes = getattr(resp, "content", None)
        if isinstance(raw_bytes, bytes) and len(raw_bytes) > _http.GCS_SNAPSHOT_MAX_BYTES:
            STATE.warn_once(
                logger,
                f"gcs:oversize:{self.uri}:{name}",
                "Skipping oversized pricing snapshot %s in %s.",
                name,
                self.uri,
            )
            return
        snap = _parse_snapshot_payload(resp.json())
        if snap is None or snap["snapshot_date"] != day:
            return
        self.local.save(snap)

    def _upload_snapshot(self, snapshot: Mapping[str, Any]) -> None:
        if self._parsed is None or is_offline():
            return
        import google.auth.exceptions
        import requests

        bucket, prefix = self._parsed
        day = str(snapshot["snapshot_date"])
        filename = f"catalog-{day}.json"
        object_name = f"{prefix}/{filename}" if prefix else filename
        encoded_bucket = urllib.parse.quote(bucket, safe="")
        query = urllib.parse.urlencode({"uploadType": "media", "name": object_name})
        url = f"{_http.GCS_UPLOAD_API}/b/{encoded_bucket}/o?{query}"
        payload = (json.dumps(snapshot, indent=2, sort_keys=True) + "\n").encode("utf-8")
        try:
            session = self._session_factory()
            resp = session.post(
                url,
                data=payload,
                headers={"Content-Type": "application/json"},
                timeout=self._timeout,
            )
            resp.raise_for_status()
        except (
            google.auth.exceptions.GoogleAuthError,
            requests.RequestException,
            OSError,
            ValueError,
        ) as exc:
            STATE.warn_once(
                logger,
                f"gcs:upload:{self.uri}",
                "Could not upload pricing snapshot to %s (%s); kept local copy only.",
                self.uri,
                type(exc).__name__,
            )
