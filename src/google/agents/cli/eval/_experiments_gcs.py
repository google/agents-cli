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

"""Home-catalog and remote GCS I/O helpers for saved evaluation experiments."""

from __future__ import annotations

import contextvars
import datetime
import json
import logging
import os
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import click

from google.agents.cli._gcp_client import (
    HTTP_POOL_SIZE,
    GcpClient,
    GcpHttpError,
    GcsObject,
    catalog_bucket_name,
)
from google.agents.cli._json_output import CommandError, OutputMode, output_mode
from google.agents.cli._project import ProjectConfig
from google.agents.cli.deployments._gcp import configured_catalog_projects
from google.agents.cli.eval import _bundles, _paths
from google.agents.cli.eval._publish import publish_enabled, resolve_eval_home
from google.agents.cli.hub import records as hub_records
from google.agents.cli.hub.local_store import is_team_host

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _GcsExperimentLocation:
    """Normalized remote GCS `<eval_source_prefix>/experiments/` location."""

    uri: str
    bucket: str
    experiments_prefix: str
    billing_project: str

    @property
    def experiments_uri(self) -> str:
        return f"gs://{self.bucket}/{self.experiments_prefix}"


def _parse_gcs_eval_source_uri(raw_uri: str) -> tuple[str, str, str] | None:
    cleaned = raw_uri.strip()
    if not cleaned.startswith("gs://") or any(
        ch.isspace() or ord(ch) < 32 for ch in cleaned
    ):
        return None
    rest = cleaned[len("gs://") :].strip("/")
    if not rest:
        return None
    segments = rest.split("/")
    if any(seg in ("", ".", "..") for seg in segments):
        return None
    bucket = segments[0]
    prefix = "/".join(segments[1:])
    experiments_prefix = (
        f"{prefix}/{_paths.EXPERIMENTS_SUBDIR}/"
        if prefix
        else f"{_paths.EXPERIMENTS_SUBDIR}/"
    )
    normalized = f"gs://{bucket}/{prefix}" if prefix else f"gs://{bucket}"
    return normalized, bucket, experiments_prefix


def _default_gcs_billing_project(
    *,
    catalog_project: str | None,
    user_config_dir: Path | None,
    notes: list[str],
) -> str | None:
    from google.agents.cli._local_repos import read_hub_config
    from google.agents.cli.extension._paths import user_config_root

    config_dir = user_config_dir or user_config_root()
    hub_cfg = read_hub_config(config_dir, notes)
    homes = configured_catalog_projects(
        explicit_catalog_project=catalog_project,
        hub_config=hub_cfg,
    )
    return (
        (homes[0] if homes else None)
        or hub_cfg.billing_project
        or (
            None
            if is_team_host()
            else (os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip() or None)
        )
    )


def _discover_remote_experiment_locations(
    *,
    repo_root: Path | None,
    agent_name: str | None,
    project: str | None,
    catalog_project: str | None,
    user_config_dir: Path | None,
    client: GcpClient | None,
    notes: list[str],
) -> tuple[list[_GcsExperimentLocation], bool]:
    """Discover remote GCS `<eval_source_prefix>/experiments/` locations for an agent."""
    locations: list[_GcsExperimentLocation] = []
    seen: set[tuple[str, str]] = set()
    had_configured_source = False

    def _add(raw_uri: str, billing_project: str | None) -> None:
        nonlocal had_configured_source
        parsed = _parse_gcs_eval_source_uri(raw_uri)
        if parsed is None:
            notes.append(f"Ignored invalid remote eval source URI '{raw_uri}'.")
            return
        normalized_uri, bucket, experiments_prefix = parsed
        had_configured_source = True
        if not billing_project:
            notes.append(
                f"Skipped saved experiments at {normalized_uri}: pass --project "
                "or configure a catalog project for viewer quota billing."
            )
            return
        key = (bucket, experiments_prefix)
        if key not in seen:
            seen.add(key)
            locations.append(
                _GcsExperimentLocation(
                    uri=normalized_uri,
                    bucket=bucket,
                    experiments_prefix=experiments_prefix,
                    billing_project=billing_project,
                )
            )

    if repo_root is not None:
        from google.agents.cli.eval._served_evals import repo_eval_results_location

        cfg_project, cfg_results = repo_eval_results_location(repo_root, notes)
        if cfg_results and cfg_results.strip().startswith("gs://"):
            billing = (
                project
                or cfg_project
                or _default_gcs_billing_project(
                    catalog_project=catalog_project,
                    user_config_dir=user_config_dir,
                    notes=notes,
                )
            )
            _add(cfg_results, billing)

    if (
        agent_name
        and hub_records.is_name(agent_name)
        and (repo_root is None or catalog_project is not None)
    ):
        from google.agents.cli.eval._served_evals import resolve_agent_eval_sources

        sources, billing = resolve_agent_eval_sources(
            agent_name,
            project=project,
            catalog_project=catalog_project,
            client=client,
            user_config_dir=user_config_dir,
            notes=notes,
        )
        for _extension, uri in sorted(sources.items()):
            _add(uri, billing)

    return locations, had_configured_source


def _load_gcs_experiments(
    client: GcpClient,
    loc: _GcsExperimentLocation,
    seen_ids: set[str],
    notes: list[str],
) -> list[dict[str, Any]]:
    from google.agents.cli.eval import _experiments

    max_files = _experiments.MAX_EXPERIMENT_FILES
    max_bytes = _experiments.MAX_EXPERIMENT_BYTES
    legacy_re = _experiments.LEGACY_EXPERIMENT_ID_RE
    try:
        items, _ = _bundles._gcs_list_level(
            client,
            billing_project=loc.billing_project,
            bucket=loc.bucket,
            prefix=loc.experiments_prefix,
        )
    except GcpHttpError as exc:
        if exc.status_code == 404:
            return []
        if exc.status_code == 403:
            notes.append(
                f"Cannot read saved experiments in {loc.experiments_uri} "
                "(grant roles/storage.objectViewer to the signed-in viewer)."
            )
            return []
        notes.append(
            f"Could not list saved experiments in {loc.experiments_uri}: {exc.message}"
        )
        return []
    except (click.ClickException, OSError) as exc:
        msg = exc.message if isinstance(exc, click.ClickException) else str(exc)
        notes.append(f"Could not read saved experiments in {loc.experiments_uri}: {msg}")
        return []

    candidates: list[tuple[str, GcsObject]] = []
    for obj in sorted(items, key=lambda o: o.name):
        if not obj.name.startswith(loc.experiments_prefix) or not obj.name.endswith(
            ".json"
        ):
            continue
        leaf = obj.name[len(loc.experiments_prefix) :]
        if not leaf or "/" in leaf:
            continue
        candidates.append((leaf, obj))

    if len(candidates) > max_files:
        notes.append(
            f"Found {len(candidates)} experiment files in "
            f"{loc.experiments_uri}; reading the first {max_files}."
        )
        candidates = candidates[:max_files]

    to_fetch: list[tuple[str, GcsObject]] = []
    for leaf, obj in candidates:
        obj_uri = f"gs://{loc.bucket}/{obj.name}"
        if obj.size > max_bytes:
            notes.append(f"Skipped {obj_uri}: file exceeds {max_bytes} bytes.")
            continue
        stem = leaf.removesuffix(".json")
        if not legacy_re.fullmatch(stem):
            notes.append(
                f"Skipped {obj_uri}: filename stem '{stem}' is not a valid experiment_id."
            )
            continue
        if stem in seen_ids:
            continue
        to_fetch.append((stem, obj))

    if not to_fetch:
        return []

    def _fetch_one(
        item: tuple[str, GcsObject],
    ) -> tuple[str, str, bytes | None, str | None]:
        stem, obj = item
        obj_uri = f"gs://{loc.bucket}/{obj.name}"
        try:
            data = _bundles._gcs_get_bytes(
                client,
                billing_project=loc.billing_project,
                bucket=loc.bucket,
                object_name=obj.name,
                max_bytes=max_bytes,
            )
            return stem, obj_uri, data, None
        except GcpHttpError as exc:
            if exc.status_code == 404:
                return stem, obj_uri, None, None
            if exc.status_code == 403:
                return (
                    stem,
                    obj_uri,
                    None,
                    f"Skipped {obj_uri}: access denied "
                    "(grant roles/storage.objectViewer to the signed-in viewer).",
                )
            return stem, obj_uri, None, f"Skipped {obj_uri}: {exc.message}."
        except click.ClickException as exc:
            return stem, obj_uri, None, f"Skipped {obj_uri}: {exc.message}."
        except OSError as exc:
            return stem, obj_uri, None, f"Skipped {obj_uri}: {exc}."

    records: list[dict[str, Any]] = []
    with ThreadPoolExecutor(
        max_workers=max(1, min(HTTP_POOL_SIZE, len(to_fetch)))
    ) as pool:
        contexts = [contextvars.copy_context() for _ in to_fetch]
        for stem, obj_uri, data, note in pool.map(
            lambda ctx, item: ctx.run(_fetch_one, item), contexts, to_fetch
        ):
            if note:
                notes.append(note)
                continue
            if data is None:
                continue
            record = _parse_catalog_experiment_bytes(
                data,
                expected_id=stem,
                label=obj_uri,
                notes=notes,
            )
            if record is not None:
                records.append(record)
    return records


def _show_gcs_experiment(
    client: GcpClient,
    locations: Sequence[_GcsExperimentLocation],
    clean_id: str,
) -> dict[str, Any] | None:
    from google.agents.cli.eval import _experiments

    max_bytes = _experiments.MAX_EXPERIMENT_BYTES
    read_errors: list[tuple[str, str]] = []
    for loc in locations:
        obj_name = f"{loc.experiments_prefix}{clean_id}.json"
        obj_uri = f"gs://{loc.bucket}/{obj_name}"
        try:
            data = _bundles._gcs_get_bytes(
                client,
                billing_project=loc.billing_project,
                bucket=loc.bucket,
                object_name=obj_name,
                max_bytes=max_bytes,
            )
        except GcpHttpError as exc:
            if exc.is_not_found:
                continue
            if exc.is_forbidden:
                read_errors.append(
                    (
                        "forbidden",
                        f"Cannot read saved experiment {obj_uri} "
                        "(grant roles/storage.objectViewer to the signed-in viewer).",
                    )
                )
                continue
            err_code = (
                "not_signed_in"
                if exc.status_code == 401
                else "rate_limited"
                if exc.status_code == 429
                else "failed"
            )
            read_errors.append(
                (
                    err_code,
                    f"Could not read saved experiment {obj_uri}: {exc.message}",
                )
            )
            continue
        except click.ClickException as exc:
            msg = exc.message
            if "exceeds size limit" in msg:
                raise CommandError(
                    "bad_param",
                    f"Experiment '{clean_id}' exceeds {max_bytes} bytes.",
                ) from exc
            read_errors.append(("failed", msg))
            continue
        except OSError as exc:
            read_errors.append(
                ("failed", f"Could not read saved experiment {obj_uri}: {exc}")
            )
            continue

        try:
            raw = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise CommandError(
                "bad_param",
                f"Experiment '{clean_id}' contains invalid JSON: {exc}",
            ) from exc

        record, err = _experiments._normalize_experiment_record(raw)
        if record is None:
            raise CommandError("bad_param", f"Experiment '{clean_id}' is invalid: {err}.")
        if record["experiment_id"] != clean_id:
            raise CommandError(
                "bad_param",
                f"Experiment object '{obj_uri}' has mismatched experiment_id "
                f"'{record['experiment_id']}'.",
            )
        return record

    if read_errors:
        codes = {code for code, _ in read_errors}
        err_code = next(iter(codes)) if len(codes) == 1 else "failed"
        raise CommandError(err_code, " ".join(msg for _, msg in read_errors))
    return None


def _experiment_object_name(agent: str, experiment_id: str) -> str:
    from google.agents.cli.eval import _experiments

    hub_records.check_name(agent, "agent")
    clean_id = _experiments.validate_existing_experiment_id(experiment_id)
    return f"evals/{agent}/experiments/{clean_id}.json"


def _emit_experiment_warning(message: str) -> None:
    if output_mode() is OutputMode.EVENTS:
        logger.warning("%s", message)
    else:
        click.echo(f"Warning: {message}", err=True)


def _warn_experiment_sync(
    action: str, *, experiment_id: str, home: str | None, exc: Exception
) -> None:
    cause = exc.message if isinstance(exc, click.ClickException) else str(exc)
    cause = " ".join(cause.split()) or type(exc).__name__
    bucket_ref = (
        f"gs://{catalog_bucket_name(home)}"
        if home and hub_records.PROJECT_ID.fullmatch(home)
        else "the catalog bucket"
    )
    if action == "remove":
        msg = (
            f"Could not remove saved experiment '{experiment_id}' from {bucket_ref} "
            f"({cause}). The local file was deleted."
        )
    else:
        msg = (
            f"Could not sync saved experiment '{experiment_id}' to {bucket_ref} "
            f"({cause}). The local file was kept."
        )
    _emit_experiment_warning(msg)


def _read_write_home_experiment(
    *,
    agent_name: str | None,
    repo_root: Path,
    config: ProjectConfig,
    experiment_id: str,
    client: GcpClient | None = None,
    store: hub_records.CatalogStore | None = None,
    catalog_project: str | None = None,
    no_publish: bool = False,
) -> tuple[str | None, dict[str, Any] | None, dict[str, Any] | None, str | None]:
    """Best-effort read of the write home's catalog copy before a local mutation.

    Returns `(home, raw_doc, normalized_record, error_note)`. Never raises so
    offline or read-denied callers still succeed locally.
    """
    from google.agents.cli.eval import _experiments

    if is_team_host() or not publish_enabled(no_publish=no_publish):
        return None, None, None, None
    home: str | None = None
    try:
        home = resolve_eval_home(catalog_project=catalog_project, config=config)
        if home is None:
            return None, None, None, None
        eff_agent = (agent_name or repo_root.name).strip()
        object_name = _experiment_object_name(eff_agent, experiment_id)
        if client is not None:
            read_client = client
        elif store is not None:
            read_client = store.client
        else:
            read_client = hub_records.open_store().client
        bucket = catalog_bucket_name(home)
        data = _bundles._gcs_get_bytes(
            read_client,
            billing_project=home,
            bucket=bucket,
            object_name=object_name,
            max_bytes=_experiments.MAX_EXPERIMENT_BYTES,
        )
    except GcpHttpError as exc:
        if exc.status_code == 404:
            return home, None, None, None
        err_notes: list[str] = []
        bucket_name = catalog_bucket_name(home) if home else ""
        _note_experiment_home_error(
            exc, bucket=bucket_name, home=home or "", notes=err_notes
        )
        return home, None, None, err_notes[0] if err_notes else str(exc)
    except Exception as exc:
        cause = exc.message if isinstance(exc, click.ClickException) else str(exc)
        cause = " ".join(cause.split()) or type(exc).__name__
        bucket_ref = (
            f"gs://{catalog_bucket_name(home)}"
            if home and hub_records.PROJECT_ID.fullmatch(home)
            else "the catalog bucket"
        )
        return (
            home,
            None,
            None,
            f"Could not read saved experiment '{experiment_id}' from {bucket_ref} "
            f"before writing ({cause}); using local copy.",
        )

    parse_notes: list[str] = []
    parsed = _parse_catalog_experiment_bytes_with_raw(
        data,
        expected_id=experiment_id,
        label=f"gs://{catalog_bucket_name(home)}/{object_name}",
        notes=parse_notes,
    )
    if parsed is None:
        return home, None, None, parse_notes[0] if parse_notes else None
    raw_doc, record = parsed
    return home, raw_doc, record, None


def _pick_newer_record(
    local_record: dict[str, Any] | None, catalog_record: dict[str, Any] | None
) -> dict[str, Any] | None:
    if local_record is None:
        return catalog_record
    if catalog_record is None:
        return local_record
    if _is_newer_experiment(catalog_record, local_record):
        return catalog_record
    return local_record


def _sync_experiment_to_catalog(
    *,
    agent_name: str | None,
    repo_root: Path,
    config: ProjectConfig,
    experiment_id: str,
    payload: Mapping[str, Any],
    store: hub_records.CatalogStore | None = None,
    catalog_project: str | None = None,
    no_publish: bool = False,
) -> bool:
    """Mirror one saved experiment to the write home catalog. Returns True on failure."""
    if is_team_host() or not publish_enabled(no_publish=no_publish):
        return False
    home: str | None = None
    try:
        home = resolve_eval_home(catalog_project=catalog_project, config=config)
        if home is None:
            return False
        eff_agent = (agent_name or repo_root.name).strip()
        object_name = _experiment_object_name(eff_agent, experiment_id)
        data = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
        active_store = store if store is not None else hub_records.open_store()
        active_store.ensure_bucket(home, location=hub_records.DEFAULT_BUCKET_LOCATION)
        active_store.upload_bytes(
            home,
            object_name,
            data,
            content_type="application/json",
            if_absent=False,
        )
        return False
    except Exception as exc:
        _warn_experiment_sync("sync", experiment_id=experiment_id, home=home, exc=exc)
        return True


def _delete_experiment_from_catalog(
    *,
    agent_name: str | None,
    repo_root: Path,
    config: ProjectConfig,
    experiment_id: str,
    store: hub_records.CatalogStore | None = None,
) -> None:
    if is_team_host() or not publish_enabled():
        return
    home: str | None = None
    try:
        home = resolve_eval_home(config=config)
        if home is None:
            return
        eff_agent = (agent_name or repo_root.name).strip()
        object_name = _experiment_object_name(eff_agent, experiment_id)
        active_store = store if store is not None else hub_records.open_store()
        active_store.delete_object(home, object_name, missing_ok=True)
    except Exception as exc:
        _warn_experiment_sync("remove", experiment_id=experiment_id, home=home, exc=exc)


def _delete_catalog_only_experiment(
    *,
    agent_name: str | None,
    repo_root: Path,
    config: ProjectConfig,
    experiment_id: str,
    store: hub_records.CatalogStore | None = None,
) -> bool:
    """Delete a catalog-only experiment when no local file exists.

    Returns True when a catalog object was deleted, False when absent or
    publishing is disabled / no home resolves. Raises `CommandError("failed")`
    if the catalog delete fails with an unexpected error.
    """
    if is_team_host() or not publish_enabled():
        return False
    home: str | None = None
    try:
        home = resolve_eval_home(config=config)
        if home is None:
            return False
        eff_agent = (agent_name or repo_root.name).strip()
        object_name = _experiment_object_name(eff_agent, experiment_id)
        active_store = store if store is not None else hub_records.open_store()
        return active_store.delete_object(home, object_name, missing_ok=True)
    except Exception as exc:
        cause = exc.message if isinstance(exc, click.ClickException) else str(exc)
        cause = " ".join(cause.split()) or type(exc).__name__
        bucket_ref = (
            f"gs://{catalog_bucket_name(home)}"
            if home and hub_records.PROJECT_ID.fullmatch(home)
            else "the catalog bucket"
        )
        raise CommandError(
            "failed",
            f"Could not delete saved experiment '{experiment_id}' from {bucket_ref}: {cause}",
        ) from exc


def _resolve_experiment_homes(
    *,
    agent: str | None,
    project: str | None = None,
    catalog_project: str | None = None,
    user_config_dir: Path | None,
    notes: list[str],
) -> list[str]:
    if not agent:
        return []
    home_projects = configured_catalog_projects(
        explicit_catalog_project=catalog_project,
        target_project=project,
        user_config_dir=user_config_dir,
        notes=notes,
    )
    if not home_projects:
        return []
    try:
        hub_records.check_name(agent, "agent")
    except click.ClickException as exc:
        notes.append(f"Skipped catalog saved experiments: {exc.message}")
        return []
    valid_homes: list[str] = []
    for home in home_projects:
        try:
            valid_homes.append(hub_records.check_project(home))
        except click.ClickException as exc:
            notes.append(f"Skipped catalog home project {home!r}: {exc.message}")
    return valid_homes


def _note_experiment_home_error(
    exc: Exception, *, bucket: str, home: str, notes: list[str]
) -> None:
    if isinstance(exc, GcpHttpError):
        if exc.status_code == 404:
            return
        if exc.status_code == 403:
            notes.append(
                f"Cannot read saved experiments in gs://{bucket} in project {home} "
                "(grant roles/storage.objectViewer)."
            )
            return
        notes.append(f"Could not read saved experiments in gs://{bucket}: {exc.message}")
        return
    if isinstance(exc, click.ClickException):
        notes.append(f"Could not read saved experiments in gs://{bucket}: {exc.message}")
        return
    notes.append(f"Could not read saved experiments in gs://{bucket}: {exc}")


def _parse_catalog_experiment_bytes_with_raw(
    data: bytes,
    *,
    expected_id: str,
    label: str,
    notes: list[str],
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    from google.agents.cli.eval import _experiments

    try:
        raw = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        notes.append(f"Skipped {label}: invalid JSON ({exc}).")
        return None
    record, err = _experiments._normalize_experiment_record(raw)
    if record is None:
        notes.append(f"Skipped {label}: {err}.")
        return None
    if record["experiment_id"] != expected_id:
        notes.append(
            f"Skipped {label}: experiment_id '{record['experiment_id']}' "
            f"does not match filename stem '{expected_id}'."
        )
        return None
    assert isinstance(raw, Mapping)
    return dict(raw), record


def _parse_catalog_experiment_bytes(
    data: bytes,
    *,
    expected_id: str,
    label: str,
    notes: list[str],
) -> dict[str, Any] | None:
    parsed = _parse_catalog_experiment_bytes_with_raw(
        data, expected_id=expected_id, label=label, notes=notes
    )
    return parsed[1] if parsed is not None else None


def _read_catalog_experiments(
    *,
    agent: str,
    homes: Sequence[str],
    client: GcpClient | None,
    notes: list[str],
) -> list[dict[str, Any]]:
    from google.agents.cli.eval import _experiments

    max_files = _experiments.MAX_EXPERIMENT_FILES
    max_bytes = _experiments.MAX_EXPERIMENT_BYTES
    legacy_re = _experiments.LEGACY_EXPERIMENT_ID_RE
    eff_client = client or GcpClient()
    if not homes:
        return []

    def _list_home(
        home: str,
    ) -> tuple[str, str, str, list[tuple[str, GcsObject]], list[str]]:
        home_notes: list[str] = []
        bucket = catalog_bucket_name(home)
        exp_prefix = f"evals/{agent}/experiments/"
        try:
            items, _ = _bundles._gcs_list_level(
                eff_client,
                billing_project=home,
                bucket=bucket,
                prefix=exp_prefix,
            )
        except (GcpHttpError, click.ClickException, OSError) as exc:
            _note_experiment_home_error(exc, bucket=bucket, home=home, notes=home_notes)
            return home, bucket, exp_prefix, [], home_notes

        candidates: list[tuple[str, GcsObject]] = []
        for obj in sorted(items, key=lambda o: o.name):
            if not obj.name.startswith(exp_prefix) or not obj.name.endswith(".json"):
                continue
            leaf = obj.name[len(exp_prefix) :]
            if "/" in leaf:
                continue
            stem = leaf[: -len(".json")]
            if not legacy_re.fullmatch(stem):
                continue
            candidates.append((stem, obj))

        if len(candidates) > max_files:
            home_notes.append(
                f"Found {len(candidates)} catalog experiment files in "
                f"gs://{bucket}/{exp_prefix}; reading the first {max_files}."
            )
            candidates = candidates[:max_files]

        to_fetch: list[tuple[str, GcsObject]] = []
        for stem, obj in candidates:
            if obj.size > max_bytes:
                home_notes.append(
                    f"Skipped gs://{bucket}/{obj.name}: file exceeds {max_bytes} bytes."
                )
                continue
            to_fetch.append((stem, obj))
        return home, bucket, exp_prefix, to_fetch, home_notes

    if len(homes) > 1:
        with ThreadPoolExecutor(
            max_workers=max(1, min(HTTP_POOL_SIZE, len(homes)))
        ) as pool:
            futures = [
                pool.submit(
                    lambda ctx, h: ctx.run(_list_home, h),
                    contextvars.copy_context(),
                    home,
                )
                for home in homes
            ]
            listed_homes = [fut.result() for fut in futures]
    else:
        listed_homes = [_list_home(homes[0])]

    home_items: list[tuple[str, str, list[tuple[str, GcsObject]]]] = []
    all_to_fetch: list[tuple[str, str, str, GcsObject]] = []
    for home, bucket, _exp_prefix, to_fetch, home_notes in listed_homes:
        notes.extend(home_notes)
        if not to_fetch:
            continue
        home_items.append((home, bucket, to_fetch))
        for stem, obj in to_fetch:
            all_to_fetch.append((home, bucket, stem, obj))

    if not all_to_fetch:
        return []

    def _fetch_one(
        home: str,
        bucket: str,
        stem: str,
        obj: GcsObject,
    ) -> tuple[str, str, str, bytes | None, str | None]:
        try:
            data = _bundles._gcs_get_bytes(
                eff_client,
                billing_project=home,
                bucket=bucket,
                object_name=obj.name,
                max_bytes=max_bytes,
            )
            return home, stem, obj.name, data, None
        except GcpHttpError as exc:
            if exc.status_code == 404:
                return home, stem, obj.name, None, None
            return (
                home,
                stem,
                obj.name,
                None,
                f"Could not read gs://{bucket}/{obj.name}: {exc.message}",
            )
        except click.ClickException as exc:
            return (
                home,
                stem,
                obj.name,
                None,
                f"Skipped gs://{bucket}/{obj.name}: {exc.message}",
            )
        except OSError as exc:
            return (
                home,
                stem,
                obj.name,
                None,
                f"Could not read gs://{bucket}/{obj.name}: {exc}",
            )

    fetched: dict[tuple[str, str], tuple[str, bytes | None, str | None]] = {}
    max_workers = max(1, min(HTTP_POOL_SIZE, len(all_to_fetch)))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [
            pool.submit(
                contextvars.copy_context().run,
                _fetch_one,
                home,
                bucket,
                stem,
                obj,
            )
            for home, bucket, stem, obj in all_to_fetch
        ]
        for fut in futures:
            home, stem, obj_name, data, err = cast(
                "tuple[str, str, str, bytes | None, str | None]",
                fut.result(),
            )
            fetched[home, stem] = (obj_name, data, err)

    records: list[dict[str, Any]] = []
    for home, bucket, to_fetch in home_items:
        for stem, _obj in to_fetch:
            obj_name, data, err = fetched[home, stem]
            if err is not None:
                notes.append(err)
                continue
            if data is None:
                continue
            record = _parse_catalog_experiment_bytes(
                data,
                expected_id=stem,
                label=f"gs://{bucket}/{obj_name}",
                notes=notes,
            )
            if record is not None:
                records.append(record)

    return records


def _read_catalog_experiment_one(
    *,
    agent: str,
    experiment_id: str,
    homes: Sequence[str],
    client: GcpClient | None,
    notes: list[str],
) -> dict[str, Any] | None:
    from google.agents.cli.eval import _experiments

    eff_client = client or GcpClient()
    object_name = _experiment_object_name(agent, experiment_id)
    if not homes:
        return None
    max_bytes = _experiments.MAX_EXPERIMENT_BYTES

    def _probe_home(home: str) -> tuple[str, bytes | None, Exception | None]:
        bucket = catalog_bucket_name(home)
        try:
            data = _bundles._gcs_get_bytes(
                eff_client,
                billing_project=home,
                bucket=bucket,
                object_name=object_name,
                max_bytes=max_bytes,
            )
            return bucket, data, None
        except (GcpHttpError, click.ClickException, OSError) as exc:
            return bucket, None, exc

    if len(homes) > 1:
        with ThreadPoolExecutor(
            max_workers=max(1, min(HTTP_POOL_SIZE, len(homes)))
        ) as pool:
            futures = [
                pool.submit(
                    lambda ctx, h: ctx.run(_probe_home, h),
                    contextvars.copy_context(),
                    home,
                )
                for home in homes
            ]
            probed = [
                (home, *fut.result()) for home, fut in zip(homes, futures, strict=True)
            ]
    else:
        probed = [(homes[0], *_probe_home(homes[0]))]

    best: dict[str, Any] | None = None
    for home, bucket, data, exc in probed:
        if exc is not None:
            _note_experiment_home_error(exc, bucket=bucket, home=home, notes=notes)
            continue
        if data is None:
            continue
        record = _parse_catalog_experiment_bytes(
            data,
            expected_id=experiment_id,
            label=f"gs://{bucket}/{object_name}",
            notes=notes,
        )
        if record is not None and (best is None or _is_newer_experiment(record, best)):
            best = record

    return best


def _parse_iso_ts(value: Any) -> float | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        dt = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.UTC)
    return dt.timestamp()


def _experiment_freshness(record: Mapping[str, Any]) -> tuple[int, float, str]:
    updated = record.get("updated_at")
    parsed_updated = _parse_iso_ts(updated)
    if parsed_updated is not None:
        return (3, parsed_updated, "")
    created = record.get("created_at")
    parsed_created = _parse_iso_ts(created)
    if parsed_created is not None:
        return (2, parsed_created, "")
    raw = updated or created
    if isinstance(raw, str) and raw.strip():
        return (1, 0.0, raw.strip())
    return (0, 0.0, "")


def _is_newer_experiment(
    candidate: Mapping[str, Any], incumbent: Mapping[str, Any]
) -> bool:
    return _experiment_freshness(candidate) > _experiment_freshness(incumbent)
