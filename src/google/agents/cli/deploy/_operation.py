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

"""Read/write helpers for pending deploy operations in METADATA_FILE.

When a deployment starts (sync or ``--no-wait``), the long-running operation
claim and metadata are persisted as a ``pending_operation`` field inside
``METADATA_FILE`` with an owner token and state lifecycle.

Cross-process concurrency on the same machine/filesystem is protected by an
advisory file lock (``deployment_metadata.json.lock``) around read/claim/write
transitions, ensuring atomic ownership and preventing concurrent CLI mutations
from corrupting or overwriting deployment state.

Note on distributed environments: cross-machine / CI runners that do not share
a local filesystem are explicitly out of reach for local-file state. In such
environments, concurrency control relies on remote Agent Runtime revalidation
and target-side API conflict rejection.
"""

from __future__ import annotations

import contextlib
import datetime
import json
import logging
import os
import re
import socket
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

import click

from google.agents.cli._project import (
    DEPLOYMENT_METADATA_RELPATH,
    LEGACY_DEPLOYMENT_METADATA_FILENAME,
    deployment_metadata_write_path,
    resolve_deployment_metadata_path,
)

if TYPE_CHECKING:
    from filelock import FileLock

METADATA_FILE = DEPLOYMENT_METADATA_RELPATH
LEGACY_METADATA_FILE = LEGACY_DEPLOYMENT_METADATA_FILENAME
METADATA_LOCK_FILE = f"{METADATA_FILE}.lock"
DEFAULT_LOCK_TIMEOUT = 15.0

# The id format `agents-cli deploy` records: the engine's full resource name.
_AGENT_RUNTIME_ID_RE = re.compile(
    r"projects/[^/\s]+/locations/[^/\s]+/reasoningEngines/[^/\s]+"
)

_LOCKS: dict[str, FileLock] = {}


def metadata_relpath(project_dir: Path | None = None) -> str:
    """Relative POSIX path of the active or target deployment metadata file."""
    root = project_dir if project_dir is not None else Path.cwd()
    path = _metadata_read_path(root) or _metadata_write_path(root)
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.name


def _metadata_read_path(project_dir: Path | None = None) -> Path | None:
    return resolve_deployment_metadata_path(project_dir)


def _metadata_write_path(project_dir: Path | None = None) -> Path:
    return deployment_metadata_write_path(project_dir)


def _lock_path_for(metadata_path: Path) -> str:
    return f"{metadata_path}.lock"


@contextlib.contextmanager
def get_metadata_lock(
    lock_file: str | None = None,
    timeout: float = DEFAULT_LOCK_TIMEOUT,
) -> Iterator[FileLock]:
    """Yield a process-cached FileLock for the given path.

    Reusing the FileLock instance per absolute path ensures that reentrant
    lock acquisitions within the same thread/process do not self-deadlock,
    while cross-process callers serialize via OS-level file locks.
    """
    # Imported here: filelock and psutil take ~0.1 s to import, and the hub's
    # readers import this module only for METADATA_FILE.
    from filelock import FileLock, Timeout

    resolved_lock_file = lock_file or _lock_path_for(_metadata_write_path())
    abs_path = os.path.abspath(resolved_lock_file)
    Path(abs_path).parent.mkdir(parents=True, exist_ok=True)
    if abs_path not in _LOCKS:
        _LOCKS[abs_path] = FileLock(abs_path, timeout=timeout)
    lock = _LOCKS[abs_path]
    lock.timeout = timeout
    try:
        with lock:
            yield lock
    except Timeout as e:
        raise click.ClickException(
            f"Timed out waiting for file lock on {resolved_lock_file} ({timeout}s). "
            "Another agents-cli deploy process may be running in this directory."
        ) from e


def _atomic_write_json(file_path: str, data: dict[str, Any]) -> None:
    """Atomically write JSON data to file_path via a temporary file."""
    Path(file_path).parent.mkdir(parents=True, exist_ok=True)
    tmp_path = f"{file_path}.tmp.{uuid.uuid4().hex}"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp_path, file_path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _atomic_write_bytes(file_path: str, data: bytes) -> None:
    """Atomically write raw bytes to file_path via a temporary file."""
    Path(file_path).parent.mkdir(parents=True, exist_ok=True)
    tmp_path = f"{file_path}.tmp.{uuid.uuid4().hex}"
    try:
        with open(tmp_path, "wb") as f:
            f.write(data)
        os.replace(tmp_path, file_path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _read_metadata(
    root: str | os.PathLike[str] | None = None,
    *,
    metadata_path: Path | None = None,
) -> dict[str, Any]:
    """Read deployment metadata, tolerating a missing or corrupt file.

    A malformed or zero-byte file (left by an interrupted run, a partial
    write, or a manual edit) is treated as empty so a single bad file can't
    permanently block every subsequent deploy. Returns ``{}`` when the file
    is missing or unreadable.

    Args:
        root: The user's agent project folder (see ``_project.find_project_root``).
            The file is read from there. When ``None``, it's read from the cwd.
        metadata_path: Explicit metadata file path (overrides ``root``).
    """
    if metadata_path is not None:
        target: Path | None = metadata_path
    else:
        project_dir = Path(root) if root is not None else None
        target = _metadata_read_path(project_dir)
    if target is None or not target.exists():
        return {}
    try:
        with open(target, encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        logging.warning("Ignoring corrupt %s (%s); treating as empty.", target, e)
        return {}
    if not isinstance(data, dict):
        logging.warning(
            "Ignoring %s with unexpected top-level %s; treating as empty.",
            target,
            type(data).__name__,
        )
        return {}
    return data


def _read_raw_metadata_bytes(metadata_path: Path | None = None) -> bytes | None:
    """Read raw bytes of deployment metadata if present, otherwise None."""
    target = metadata_path if metadata_path is not None else _metadata_read_path()
    if target is None or not target.exists():
        return None
    try:
        with open(target, "rb") as f:
            return f.read()
    except OSError as e:
        logging.warning("Could not read raw %s: %s", target, e)
        return None


def _is_pid_alive(pid: int) -> bool:
    """Check if a process with the given PID is currently alive."""
    if pid <= 0:
        return False
    # Imported here: see `get_metadata_lock`.
    import psutil

    # os.kill(pid, 0) is unreliable on Windows (sends CTRL_C_EVENT), so use psutil.pid_exists.
    return psutil.pid_exists(pid)


STARTING_CLAIM_TTL_SECONDS = 600.0  # 10 minutes


def parse_started_at(value: Any) -> datetime.datetime | None:
    """A stored ``started_at`` timestamp as an aware UTC datetime, or None.

    Tolerates missing or placeholder values (e.g. "unknown"). Naive timestamps
    are treated as UTC.
    """
    if not value:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.UTC)
    return parsed


def is_starting_claim_stale(
    claim_dict: dict[str, Any],
    ttl_seconds: float = STARTING_CLAIM_TTL_SECONDS,
) -> bool:
    """Return True if a 'starting' deployment claim is stale.

    When host and PID are known and match the local host, process liveness
    is checked directly via the PID. When liveness cannot be checked
    (e.g., across different hosts or missing host/PID), the claim falls
    back to expiring after ttl_seconds.
    """
    if not isinstance(claim_dict, dict) or claim_dict.get("state") != "starting":
        return False

    owner_pid = claim_dict.get("owner_pid")
    owner_host = claim_dict.get("owner_host")
    if (
        isinstance(owner_pid, int)
        and owner_host is not None
        and owner_host == socket.gethostname()
    ):
        return not _is_pid_alive(owner_pid)

    started_at = parse_started_at(claim_dict.get("started_at"))
    if started_at is not None:
        return (
            datetime.datetime.now(tz=datetime.UTC) - started_at
        ).total_seconds() > ttl_seconds

    return False


class OperationClaim:
    """Represents an exclusive claim to perform a deployment mutation."""

    def __init__(
        self,
        *,
        owner_id: str,
        project: str,
        location: str,
        deployment_target: str,
        started_at: str,
        prior_bytes: bytes | None,
        owner_pid: int | None = None,
        owner_host: str | None = None,
        metadata_path: Path | None = None,
        persist: bool = True,
    ) -> None:
        self.owner_id = owner_id
        self.owner_pid = owner_pid
        self.owner_host = owner_host
        self.project = project
        self.location = location
        self.deployment_target = deployment_target
        self.started_at = started_at
        self.prior_bytes = prior_bytes
        self.metadata_path = metadata_path
        self.persist = persist
        self.mutation_started = False
        self.completed = False

    def _target_path(self) -> Path:
        return (
            self.metadata_path
            if self.metadata_path is not None
            else _metadata_write_path()
        )

    def mark_mutation_started(self) -> None:
        """Mark that remote mutation (identity creation or engine create/update) has started."""
        self.mutation_started = True

    def record_operation(self, operation_name: str) -> None:
        """Record the remote operation name once remote submission succeeds."""
        if not self.persist:
            return
        write_operation(
            operation_name=operation_name,
            project=self.project,
            location=self.location,
            deployment_target=self.deployment_target,
            owner_id=self.owner_id,
            state="running",
            metadata_path=self._target_path(),
        )

    def restore_prior_bytes(self) -> None:
        """Restore deployment metadata to its exact bytes prior to this claim.

        Used on pre-mutation failure (e.g. local SDK config build failure)
        to cleanly restore prior state byte-for-byte.
        """
        if not self.persist:
            return
        target = self._target_path()
        with get_metadata_lock(_lock_path_for(target)):
            current_op = _read_metadata(metadata_path=target).get("pending_operation")
            if (
                isinstance(current_op, dict)
                and current_op.get("owner_id") != self.owner_id
            ):
                logging.warning(
                    "Skipping restore of prior metadata: owner mismatch (expected %s, found %s).",
                    self.owner_id,
                    current_op.get("owner_id"),
                )
                return

            if self.prior_bytes is None:
                if target.exists():
                    try:
                        os.remove(target)
                    except OSError as e:
                        logging.warning("Could not remove %s: %s", target, e)
            else:
                try:
                    _atomic_write_bytes(str(target), self.prior_bytes)
                except OSError as e:
                    logging.warning("Could not restore %s: %s", target, e)

    def release_on_error(self) -> None:
        """Handle failure during deployment.

        If mutation has not started (pre-mutation failure), restore prior bytes
        byte-for-byte for a clean retry. If mutation has started (remote submission
        or identity creation), retain the fail-closed claim for manual reconciliation.
        """
        if self.completed or not self.persist:
            return
        if not self.mutation_started:
            self.restore_prior_bytes()
        else:
            logging.warning(
                "Deployment mutation may have been initiated remotely. "
                "Retaining pending_operation claim (owner=%s) in %s for manual reconciliation.",
                self.owner_id,
                self._target_path(),
            )

    def __enter__(self) -> OperationClaim:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: Any,
    ) -> None:
        if exc_type is not None:
            self.release_on_error()


def claim_operation(
    project: str,
    location: str,
    deployment_target: str = "agent_runtime",
    owner_id: str | None = None,
) -> OperationClaim:
    """Atomically claim ownership of a pending deploy operation.

    Acquires the file lock, checks whether an active pending operation or claim
    already exists, and refuses if one is found. If a previous claim is in 'starting'
    state and stale (owner PID dead or TTL expired), it is automatically cleared.
    Otherwise writes a new claim with state="starting" and records prior metadata
    bytes for exact rollback on pre-mutation failure.
    """
    target = _metadata_write_path()
    with get_metadata_lock(_lock_path_for(target)):
        data = _read_metadata(metadata_path=target)
        pending = data.get("pending_operation")
        stale_cleared = False
        if isinstance(pending, dict) and pending:
            if is_starting_claim_stale(pending):
                logging.warning(
                    "Auto-clearing stale 'starting' deployment claim (owner=%s, pid=%s, started at %s).",
                    pending.get("owner_id"),
                    pending.get("owner_pid"),
                    pending.get("started_at"),
                )
                del data["pending_operation"]
                pending = None
                stale_cleared = True
            else:
                owner = pending.get("owner_id", "unknown")
                state = pending.get("state", "unknown")
                op_name = pending.get("operation_name")
                started = pending.get("started_at", "unknown")
                detail = f"operation: {op_name}" if op_name else f"state: {state}"
                rel_meta = metadata_relpath()
                raise click.ClickException(
                    f"A deployment operation is already in progress ({detail}, started at {started}, owner: {owner}).\n"
                    "  Wait for the deployment to finish, check status with 'agents-cli deploy --status',\n"
                    f"  or resolve the pending operation in {rel_meta} if the previous process crashed."
                )

        if stale_cleared:
            clean_data = dict(data)
            clean_data.pop("pending_operation", None)
            prior_bytes = (
                json.dumps(clean_data, indent=2).encode("utf-8") if clean_data else None
            )
        else:
            prior_bytes = _read_raw_metadata_bytes(target)

        assigned_owner_id = owner_id or uuid.uuid4().hex
        started_at = datetime.datetime.now(tz=datetime.UTC).isoformat()
        current_pid = os.getpid()
        current_host = socket.gethostname()

        claim_record = {
            "owner_id": assigned_owner_id,
            "owner_pid": current_pid,
            "owner_host": current_host,
            "state": "starting",
            "project": project,
            "location": location,
            "deployment_target": deployment_target,
            "started_at": started_at,
        }
        data["pending_operation"] = claim_record
        _atomic_write_json(str(target), data)

        return OperationClaim(
            owner_id=assigned_owner_id,
            owner_pid=current_pid,
            owner_host=current_host,
            project=project,
            location=location,
            deployment_target=deployment_target,
            started_at=started_at,
            prior_bytes=prior_bytes,
            metadata_path=target,
        )


def write_operation(
    operation_name: str,
    project: str,
    location: str,
    deployment_target: str,
    *,
    owner_id: str | None = None,
    state: str = "running",
    metadata_path: Path | None = None,
) -> None:
    """Persist a pending deploy operation to deployment metadata."""
    target = metadata_path if metadata_path is not None else _metadata_write_path()
    with get_metadata_lock(_lock_path_for(target)):
        data = _read_metadata(metadata_path=target)
        existing_op = data.get("pending_operation")
        if (
            owner_id is not None
            and isinstance(existing_op, dict)
            and existing_op.get("owner_id") is not None
            and existing_op.get("owner_id") != owner_id
        ):
            logging.warning(
                "Not overwriting pending_operation: owner mismatch (expected %s, found %s).",
                owner_id,
                existing_op.get("owner_id"),
            )
            return

        effective_owner = owner_id
        if effective_owner is None and isinstance(existing_op, dict):
            effective_owner = existing_op.get("owner_id")
        if effective_owner is None:
            effective_owner = uuid.uuid4().hex

        started_at = (
            existing_op.get("started_at")
            if isinstance(existing_op, dict) and existing_op.get("started_at")
            else datetime.datetime.now(tz=datetime.UTC).isoformat()
        )

        pending = {
            "owner_id": effective_owner,
            "state": state,
            "operation_name": operation_name,
            "project": project,
            "location": location,
            "deployment_target": deployment_target,
            "started_at": started_at,
        }
        if isinstance(existing_op, dict):
            for key in ("owner_pid", "owner_host"):
                if key in existing_op:
                    pending[key] = existing_op[key]
        data["pending_operation"] = pending
        _atomic_write_json(str(target), data)


def read_operation() -> dict[str, Any] | None:
    """Read a pending operation from deployment metadata, or None."""
    target = _metadata_read_path()
    if target is None:
        return None
    with get_metadata_lock(_lock_path_for(target)):
        op = _read_metadata(metadata_path=target).get("pending_operation")
        if isinstance(op, dict):
            return op
        return None


def clear_operation(owner_id: str | None = None) -> bool:
    """Remove the pending_operation field from deployment metadata.

    If owner_id is specified, only removes pending_operation if its owner_id
    matches. A stale owner cannot clear a replacement owner's record.
    Returns True if cleared, False if skipped due to owner mismatch or missing.
    """
    target = _metadata_read_path()
    if target is None:
        return False
    with get_metadata_lock(_lock_path_for(target)):
        data = _read_metadata(metadata_path=target)
        if "pending_operation" in data:
            current_op = data["pending_operation"]
            if owner_id is not None and isinstance(current_op, dict):
                current_owner = current_op.get("owner_id")
                if current_owner is not None and current_owner != owner_id:
                    logging.warning(
                        "Not clearing pending_operation: owner mismatch (expected %s, found %s).",
                        owner_id,
                        current_owner,
                    )
                    return False
            del data["pending_operation"]
            _atomic_write_json(str(target), data)
            return True
        return False


def complete_operation(
    metadata_update: dict[str, Any],
    owner_id: str | None = None,
    *,
    metadata_path: Path | None = None,
) -> None:
    """Atomically merge metadata and remove the owned pending operation claim.

    Merges ``metadata_update`` into existing sibling metadata and removes
    ``pending_operation`` if owned by ``owner_id`` (or if owner_id is not
    provided) in a single atomic file update.
    """
    target = metadata_path if metadata_path is not None else _metadata_write_path()
    with get_metadata_lock(_lock_path_for(target)):
        data = _read_metadata(metadata_path=target)
        existing_deployments = data.get("deployments")
        incoming_deployments = metadata_update.get("deployments")
        data.update(metadata_update)
        if isinstance(existing_deployments, dict) and isinstance(
            incoming_deployments, dict
        ):
            data["deployments"] = {**existing_deployments, **incoming_deployments}
        if "pending_operation" in data:
            current_op = data["pending_operation"]
            if (
                owner_id is None
                or not isinstance(current_op, dict)
                or current_op.get("owner_id") is None
                or current_op.get("owner_id") == owner_id
            ):
                del data["pending_operation"]
            else:
                logging.warning(
                    "Retaining pending_operation during completion: owner mismatch (expected %s, found %s).",
                    owner_id,
                    current_op.get("owner_id"),
                )
        _atomic_write_json(str(target), data)


def deployment_target_key(project: str, location: str, service_name: str) -> str:
    """Stable key for one Agent Runtime deployment in ``METADATA_FILE``."""
    return f"{project}/{location.strip().lower()}/{service_name}"


def _clean_runtime_id(value: Any, *, label: str | None = None) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if cleaned.lower() in ("", "none", "null"):
        return None
    if not _AGENT_RUNTIME_ID_RE.fullmatch(cleaned):
        logging.warning(
            "Ignoring remote_agent_runtime_id %r in %s: expected "
            "projects/{project}/locations/{location}/reasoningEngines/{id}.",
            cleaned,
            label or metadata_relpath(),
        )
        return None
    return cleaned


def read_remote_agent_runtime_id(
    root: str | os.PathLike[str] | None = None,
) -> str | None:
    """Read the deployed Agent Runtime id that `agents-cli deploy` recorded.

    The id is the engine's full resource name, in the format
    ``projects/{project}/locations/{location}/reasoningEngines/{id}``.

    Args:
        root: The user's agent project folder (see ``_project.find_project_root``).
            When ``None``, deployment metadata is read from the cwd.

    Returns:
        The id with surrounding whitespace removed, or ``None`` when no valid
        id is recorded: the file or key is missing, the value is a
        placeholder (``"None"``, ``"null"`` or blank), or it isn't a string in
        the format above. Invalid values are logged as a warning.
    """
    value = _read_metadata(root).get("remote_agent_runtime_id")
    if value is None:
        return None
    label = metadata_relpath(Path(root) if root is not None else None)
    # The file is user-editable, so the value may not be a string at all.
    if not isinstance(value, str):
        logging.warning(
            "Ignoring remote_agent_runtime_id in %s: expected a string, got %s.",
            label,
            type(value).__name__,
        )
        return None
    # Older scaffolds shipped the literal string ``"None"`` as a placeholder, so
    # treat that (and blank values) as "no id recorded" — otherwise a first deploy
    # would try to update an engine literally named ``None`` and fail with a 404
    # instead of creating a new one.
    return _clean_runtime_id(value, label=label)


def read_remote_agent_runtime_id_for_target(
    project: str | None,
    location: str | None,
    service_name: str | None,
) -> tuple[str | None, bool]:
    """Look up a recorded engine ID for ``(project, location, service_name)``.

    Returns ``(runtime_id, has_deployments_map)``. When ``has_deployments_map``
    is True, the metadata file tracks deployments per target, so a ``None`` ID
    means this target has not been deployed yet (do not reuse another target's
    top-level ``remote_agent_runtime_id``).
    """
    data = _read_metadata()
    deployments = data.get("deployments")
    if isinstance(deployments, dict) and project and location and service_name:
        key = deployment_target_key(project, location, service_name)
        return _clean_runtime_id(deployments.get(key)), True
    return None, False


def read_deployment_metadata_service_name() -> str | None:
    """Read the recorded service_name from ``METADATA_FILE``, if present."""
    value = _read_metadata().get("service_name")
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


_VALID_REGION_RE = re.compile(r"[a-z]+-[a-z]+\d+")


def _extract_location_from_resource(resource: Any) -> str | None:
    _, loc = extract_project_and_location_from_resource(resource)
    return loc


def extract_project_and_location_from_resource(
    resource: Any,
) -> tuple[str | None, str | None]:
    """Extract ``(project, location)`` from a ``projects/<p>/locations/<l>/...`` path."""
    if not isinstance(resource, str):
        return None, None
    parts = resource.split("/")
    if len(parts) >= 6 and parts[0] == "projects" and parts[2] == "locations":
        proj = parts[1].strip() or None
        loc_raw = parts[3].strip().lower()
        loc = loc_raw if _VALID_REGION_RE.fullmatch(loc_raw) else None
        return proj, loc
    return None, None


def read_deployment_metadata_project() -> str | None:
    """Read the recorded GCP project ID from ``METADATA_FILE``, if present."""
    value = _read_metadata().get("project")
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


def read_deployment_metadata_region() -> str | None:
    """Read a valid GCP region from ``METADATA_FILE`` (direct key or resource path)."""
    data = _read_metadata()
    for key in ("region", "location"):
        value = data.get(key)
        if isinstance(value, str):
            loc = value.strip().lower()
            if _VALID_REGION_RE.fullmatch(loc):
                return loc
    for key in ("remote_agent_runtime_id", "resource", "service_resource"):
        loc = _extract_location_from_resource(data.get(key))
        if loc:
            return loc
    return None
