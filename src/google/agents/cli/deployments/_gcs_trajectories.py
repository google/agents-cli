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

"""Read deployed trajectories stored as JSON objects under a `gs://` prefix."""

from __future__ import annotations

import contextvars
import datetime
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

import click

from google.agents.cli._gcp_client import HTTP_POOL_SIZE
from google.agents.cli._json_output import CommandError, ErrorCode
from google.agents.cli.deployments._atif import (
    UNREADABLE,
    InvalidTrajectoryError,
    TrajectoryDocument,
    TurnSummary,
    unreadable_reason,
)
from google.agents.cli.deployments._atif2_ndjson import (
    is_trajectory_filename,
    parse_trajectory_bytes,
    relpath_for_trace_id,
    trace_id_for_relpath,
)
from google.agents.cli.deployments._gcp import (
    GcpClient,
    GcpHttpError,
    ResolvedDeployment,
    list_gcs_objects,
    read_gcs_bytes,
)
from google.agents.cli.deployments._telemetry_cache import current_telemetry_cache

# Each GCS trajectory in a series chart is one object read.
MAX_GCS_OBJECTS = 200
_LIST_MAX_OBJECTS = 500
_LIST_MAX_BYTES = 2 * 1024 * 1024


_GET_MAX_BYTES = 16 * 1024 * 1024
_TRACE_LIST_SCHEMA = "trace-list/v1"


@dataclass(frozen=True)
class GcsTurns:
    """Turn summaries distilled from GCS trajectories within a time window."""

    turns: tuple[TurnSummary, ...]
    complete: bool
    notes: tuple[str, ...] = ()


def list_gcs_traces(
    client: GcpClient,
    *,
    resolved: ResolvedDeployment,
    gs_uri: str,
    limit: int,
    since: datetime.datetime | None = None,
    until: datetime.datetime | None = None,
    page_token: str | None = None,
    notes: Sequence[str] = (),
    atif: str = "2",
) -> dict[str, Any]:
    """List ATIF trajectories under `gs_uri`, newest first, as `trace-list/v1`."""
    raw_capped: list[bool] = []
    bucket, prefix, json_objs = _list_json_objects(
        client,
        billing_project=resolved.project,
        gs_uri=gs_uri,
        max_objects=_LIST_MAX_OBJECTS,
        capped_out=raw_capped,
    )
    all_notes = list(notes)
    if raw_capped and raw_capped[0]:
        all_notes.append(
            f"Scanned the first {_LIST_MAX_OBJECTS} objects under {gs_uri}; older or later trajectories may be omitted."
        )
    json_objs.sort(key=lambda o: str(o.get("updated") or ""), reverse=True)
    if since is not None or until is not None:
        in_window: list[dict[str, Any]] = []
        for obj in json_objs:
            updated = _parse_optional_time(obj.get("updated"))
            if updated is None:
                continue
            if since is not None and updated < since:
                continue
            if until is not None and updated >= until:
                continue
            in_window.append(obj)
        json_objs = in_window
    offset = int(page_token) if page_token and page_token.isdigit() else 0
    window = json_objs[offset : offset + limit]
    has_more = offset + limit < len(json_objs)

    def _read_list_obj(
        obj: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, list[str]]:
        name = str(obj["name"])
        rel = name[len(prefix) :].lstrip("/") if name.startswith(prefix) else name
        trace_id = trace_id_for_relpath(rel)
        obj_notes: list[str] = []
        try:
            raw_doc, parse_notes = _read_gcs_trajectory(
                client,
                billing_project=resolved.project,
                bucket=bucket,
                object_name=name,
                max_bytes=_LIST_MAX_BYTES,
            )
            loaded = TrajectoryDocument.load(
                raw_doc,
                source="gcs",
                bigquery_provisioned=False,
                target_version=atif,
                reader_notes=parse_notes,
            )
            row = loaded.summary_row(
                trace_id=trace_id,
                source_kind="deployed",
                fallback_start=str(obj.get("updated") or "1970-01-01T00:00:00Z"),
            )
            obj_notes.extend(f"gs://{bucket}/{name}: {n}" for n in loaded.reader_notes)
            return row, obj_notes
        except (GcpHttpError, click.ClickException, *UNREADABLE) as exc:
            obj_notes.append(f"Skipped gs://{bucket}/{name}: {unreadable_reason(exc)}")
            return None, obj_notes

    traces: list[dict[str, Any]] = []
    if len(window) <= 1:
        list_results = [_read_list_obj(obj) for obj in window]
    else:
        workers = min(HTTP_POOL_SIZE, len(window))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [
                pool.submit(
                    lambda ctx, o: ctx.run(_read_list_obj, o),
                    contextvars.copy_context(),
                    obj,
                )
                for obj in window
            ]
            list_results = [f.result() for f in futs]
    for row, obj_notes in list_results:
        all_notes.extend(obj_notes)
        if row is not None:
            traces.append(row)

    out: dict[str, Any] = {
        "schema": _TRACE_LIST_SCHEMA,
        "agent": resolved.agent,
        "env": resolved.env,
        "source": "gcs",
        "content_captured": True,
        "bigquery_provisioned": False,
        "location": {"kind": "gcs", "uri": gs_uri},
        "traces": traces,
    }
    if has_more:
        out["next_page_token"] = str(offset + limit)
    if all_notes:
        out["notes"] = all_notes
    return out


def get_gcs_trace(
    client: GcpClient,
    *,
    resolved: ResolvedDeployment,
    gs_uri: str,
    trace_id: str,
    atif: str = "2",
) -> dict[str, Any]:
    """Read and normalize one ATIF trajectory object under `gs_uri`."""
    bucket, prefix = _split_gs_uri(gs_uri)
    rel = relpath_for_trace_id(trace_id)
    object_name = f"{prefix.rstrip('/')}/{rel}" if prefix else rel
    try:
        raw_doc, parse_notes = _read_gcs_trajectory(
            client,
            billing_project=resolved.project,
            bucket=bucket,
            object_name=object_name,
            max_bytes=_GET_MAX_BYTES,
        )
    except GcpHttpError as exc:
        if exc.status_code == 404:
            raise CommandError(
                ErrorCode.NOT_FOUND,
                f"Trajectory '{trace_id}' not found under {gs_uri}.",
            ) from exc
        if exc.status_code == 403:
            raise CommandError(ErrorCode.FORBIDDEN, exc.message) from exc
        raise click.ClickException(exc.message) from exc
    try:
        return TrajectoryDocument.load(
            raw_doc,
            source="gcs",
            bigquery_provisioned=False,
            target_version=atif,
            reader_notes=parse_notes,
        ).as_dict()
    except InvalidTrajectoryError as exc:
        raise click.ClickException(str(exc)) from exc


def read_gcs_turns(
    client: GcpClient,
    *,
    billing_project: str,
    gs_uri: str,
    start: datetime.datetime,
    until: datetime.datetime,
    max_objects: int = MAX_GCS_OBJECTS,
) -> GcsTurns:
    """Read up to `max_objects` trajectories updated in `[start, until]` as `TurnSummary` items."""
    bucket, _, json_objs = _list_json_objects(
        client, billing_project=billing_project, gs_uri=gs_uri
    )
    # An object is written when its turn ends, so `updated` bounds the turn's start.
    in_window: list[tuple[datetime.datetime | None, str, str]] = []
    for obj in json_objs:
        raw_updated = str(obj.get("updated") or "")
        updated = _parse_optional_time(raw_updated)
        if updated is not None and (updated < start or updated > until):
            continue
        in_window.append((updated, str(obj["name"]), raw_updated))
    in_window.sort(key=lambda item: item[0] or until, reverse=True)

    read_notes: list[str] = []
    complete = len(in_window) <= max_objects
    if not complete:
        read_notes.append(
            f"Read the newest {max_objects} of {len(in_window)} trajectories under "
            f"{gs_uri}; earlier buckets undercount."
        )

    selected = in_window[:max_objects]
    tel_cache = current_telemetry_cache()

    def _read_turn_obj(
        item: tuple[datetime.datetime | None, str, str],
    ) -> tuple[TurnSummary | None, str | None]:
        updated, name, raw_updated = item
        if tel_cache is not None and raw_updated:
            found, cached_turn = tel_cache.get_gcs_turn(bucket, name, raw_updated)
            if found:
                return cached_turn, None
        try:
            raw, parse_notes = _read_gcs_trajectory(
                client,
                billing_project=billing_project,
                bucket=bucket,
                object_name=name,
                max_bytes=_LIST_MAX_BYTES,
            )
            doc = TrajectoryDocument.load(
                raw,
                source="gcs",
                bigquery_provisioned=False,
                target_version="1",
                reader_notes=parse_notes,
            )
            turn = doc.turn_summary(fallback_time=updated)
        except (GcpHttpError, click.ClickException, *UNREADABLE) as exc:
            return None, f"Skipped gs://{bucket}/{name}: {unreadable_reason(exc)}"
        if tel_cache is not None and raw_updated:
            tel_cache.put_gcs_turn(bucket, name, raw_updated, turn)
        return turn, None

    turns: list[TurnSummary] = []
    if len(selected) <= 1:
        turn_results = [_read_turn_obj(item) for item in selected]
    else:
        workers = min(HTTP_POOL_SIZE, len(selected))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [
                pool.submit(
                    lambda ctx, it: ctx.run(_read_turn_obj, it),
                    contextvars.copy_context(),
                    item,
                )
                for item in selected
            ]
            turn_results = [f.result() for f in futs]
    for turn, err_note in turn_results:
        if err_note is not None:
            read_notes.append(err_note)
        elif turn is not None:
            turns.append(turn)

    return GcsTurns(turns=tuple(turns), complete=complete, notes=tuple(read_notes))


def _list_json_objects(
    client: GcpClient,
    *,
    billing_project: str,
    gs_uri: str,
    max_objects: int | None = None,
    capped_out: list[bool] | None = None,
) -> tuple[str, str, list[dict[str, Any]]]:
    tel_cache = current_telemetry_cache() if max_objects is None else None
    if tel_cache is not None:
        hit = tel_cache.get_gcs_list(billing_project, gs_uri)
        if hit is not None:
            return hit
    bucket, prefix = _split_gs_uri(gs_uri)
    kwargs: dict[str, Any] = {
        "billing_project": billing_project,
        "bucket": bucket,
        "prefix": prefix,
        "fields": "items(name,updated,size),nextPageToken",
    }
    if max_objects is not None:
        kwargs["max_objects"] = max_objects
    try:
        objects = list_gcs_objects(client, **kwargs)
    except GcpHttpError as exc:
        if exc.status_code == 403:
            raise click.ClickException(
                f"Access denied listing {gs_uri} (grant roles/storage.objectViewer)."
            ) from exc
        raise click.ClickException(exc.message) from exc
    if capped_out is not None:
        capped_out.append(max_objects is not None and len(objects) >= max_objects)
    json_objs = [
        o
        for o in objects
        if isinstance(o.get("name"), str) and is_trajectory_filename(str(o["name"]))
    ]
    if tel_cache is not None:
        tel_cache.put_gcs_list(billing_project, gs_uri, bucket, prefix, json_objs)
    return bucket, prefix, json_objs


def _read_gcs_trajectory(
    client: GcpClient,
    *,
    billing_project: str,
    bucket: str,
    object_name: str,
    max_bytes: int,
) -> tuple[dict[str, Any], tuple[str, ...]]:
    raw = read_gcs_bytes(
        client,
        billing_project=billing_project,
        bucket=bucket,
        object_name=object_name,
        max_bytes=max_bytes,
    )
    try:
        return parse_trajectory_bytes(raw, source_label=f"gs://{bucket}/{object_name}")
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc


def _split_gs_uri(gs_uri: str) -> tuple[str, str]:
    rest = gs_uri.removeprefix("gs://")
    if "/" not in rest:
        return rest, ""
    bucket, prefix = rest.split("/", 1)
    return bucket, prefix.strip("/")


def _parse_optional_time(value: Any) -> datetime.datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=datetime.UTC)
