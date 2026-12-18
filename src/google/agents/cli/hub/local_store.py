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

"""Local catalog record store: `user_config_root()/registry/<agent>~<env>.json`.

Folder adapter for the same `RecordStore` interface as `CatalogStore`:
read -> (record, version), write(if_version), check_eval_source_conflicts.
Never makes network calls, and is never read on the team instance
(`ACC_HOST=remote`).
"""

from __future__ import annotations

import builtins
import hashlib
import json
import os
import threading
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol

import click

from google.agents.cli._local_repos import _locked, parse_eval_sources
from google.agents.cli.extension._hook_dispatch import HOST_ENV
from google.agents.cli.extension._paths import user_config_root
from google.agents.cli.hub import marker
from google.agents.cli.hub.record_check import is_deployment_id, local_record_problem
from google.agents.cli.hub.records import (
    CatalogRecord,
    RecordConflictError,
    check_name,
)

REGISTRY_DIR = "registry"
# Stored as `resource` on a local no-endpoint (`target: none`) record.
LOCAL_NONE_RESOURCE = "none"


class RecordStore(Protocol):
    """Store interface shared by the remote GCS catalog and the local folder store."""

    def read(
        self, agent: str, env: str, *, deployment_id: str | None = None
    ) -> tuple[CatalogRecord | None, str]: ...

    def write(
        self, record: Mapping[str, Any], *, if_version: str | None = None
    ) -> str: ...

    def check_eval_source_conflicts(
        self, agent: str, env: str, eval_sources: Mapping[str, str]
    ) -> None: ...


def is_team_host(environ: Mapping[str, str] | None = None) -> bool:
    """Whether this process runs on the team instance (`ACC_HOST=remote`)."""
    env = os.environ if environ is None else environ
    return env.get(HOST_ENV) == "remote"


def local_registry_dir(user_config_dir: Path | None = None) -> Path:
    """Folder holding local `acc-record/v1` files: `<user_config_root>/registry`."""
    return (user_config_dir or user_config_root()) / REGISTRY_DIR


def safe_record_path(root: Path, filename: str) -> Path:
    """Resolve `filename` directly inside `root`, refusing traversal, separators, and symlinks."""
    if (
        not filename
        or not filename.endswith(".json")
        or ".." in filename
        or "/" in filename
        or "\\" in filename
        or "\x00" in filename
        or os.sep in filename
        or (os.altsep is not None and os.altsep in filename)
    ):
        raise click.ClickException(
            f"Refused local record file name {filename!r}: must be a plain "
            "<agent>~<env>.json file directly inside the registry folder."
        )
    candidate = root / filename
    if candidate.is_symlink():
        raise click.ClickException(
            f"Refused local record path {candidate}: symlinks are not allowed."
        )
    root_resolved = root.resolve()
    joined = candidate.resolve()
    if joined.parent != root_resolved or joined.name != filename:
        raise click.ClickException(
            f"Refused local record path {filename!r}: must stay directly inside "
            f"{root_resolved}."
        )
    return joined


def _version_of_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _write_json_atomic(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        staged.write_text(
            json.dumps(dict(data), indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(staged, path)
    except OSError:
        staged.unlink(missing_ok=True)
        raise


class LocalRecordStore:
    """Folder adapter storing `acc-record/v1` files at `<root>/<agent>~<env>.json`."""

    def __init__(self, root: Path) -> None:
        self._root = root

    @property
    def root(self) -> Path:
        return self._root

    def path_for(self, agent: str, env: str, *, deployment_id: str | None = None) -> Path:
        check_name(agent, "agent")
        check_name(env, "env")
        if deployment_id is not None and not is_deployment_id(deployment_id):
            raise click.ClickException(
                f"deployment_id {deployment_id!r} must be 1 to 64 lowercase letters, "
                "digits, '_' or '-', starting with a letter or digit."
            )
        return safe_record_path(
            self._root,
            f"{marker.entry_name(agent, env, deployment_id=deployment_id)}.json",
        )

    def read(
        self, agent: str, env: str, *, deployment_id: str | None = None
    ) -> tuple[CatalogRecord | None, str]:
        """Read `<agent>~<env>[~<deployment_id>].json` and its content-hash version (`"0"` if absent)."""
        path = self.path_for(agent, env, deployment_id=deployment_id)
        if not path.exists():
            return None, "0"
        remove_cmd = f"agents-cli hub remove --local {agent} --environment {env}"
        if not path.is_file():
            raise click.ClickException(
                f"The local record {path} can't be used: not a regular file. "
                f"Remove it first with `{remove_cmd}`."
            )
        try:
            raw_bytes = path.read_bytes()
        except OSError as exc:
            raise click.ClickException(
                f"Could not read local record {path}: {exc}. "
                f"Remove it first with `{remove_cmd}`."
            ) from exc
        version = _version_of_bytes(raw_bytes)
        try:
            doc = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise click.ClickException(
                f"The local record {path} can't be used: invalid JSON ({exc}). "
                f"Remove it first with `{remove_cmd}`."
            ) from exc
        if not isinstance(doc, Mapping):
            raise click.ClickException(
                f"The local record {path} can't be used: it is not acc-record/v1. "
                f"Remove it first with `{remove_cmd}`."
            )
        problem = local_record_problem(doc, path.name)
        if problem is not None:
            raise click.ClickException(
                f"The local record {path} can't be used: {problem}. "
                f"Remove it first with `{remove_cmd}`."
            )
        return (
            CatalogRecord(
                home_project="",
                agent=str(doc["agent"]),
                env=str(doc["env"]),
                target=str(doc["target"]),
                resource=str(doc["resource"]),
                raw=dict(doc),
                object_name=path.name,
            ),
            version,
        )

    def write(self, record: Mapping[str, Any], *, if_version: str | None = None) -> str:
        """Atomically write a local record with file locking and optimistic version check."""
        agent = str(record.get("agent") or "")
        env = str(record.get("env") or "")
        dep_id_raw = record.get("deployment_id")
        dep_id = dep_id_raw if isinstance(dep_id_raw, str) and dep_id_raw else None
        path = self.path_for(agent, env, deployment_id=dep_id)
        problem = local_record_problem(record, path.name)
        if problem is not None:
            raise click.ClickException(f"Cannot write local record {path}: {problem}.")
        with _locked(path):
            if path.is_symlink():
                raise click.ClickException(
                    f"Refused local record path {path}: symlinks are not allowed."
                )
            if path.exists():
                current_version = _version_of_bytes(path.read_bytes())
            else:
                current_version = "0"
            if if_version is not None and current_version != if_version:
                raise RecordConflictError(str(path))
            _write_json_atomic(path, record)
        return str(path)

    def delete(self, agent: str, env: str, *, deployment_id: str | None = None) -> bool:
        """Delete `<agent>~<env>[~<deployment_id>].json`; False if absent."""
        path = self.path_for(agent, env, deployment_id=deployment_id)
        if not path.parent.exists():
            return False
        # Leave the .lock file: deleting a flock file after unlock lets two processes hold the lock.
        with _locked(path):
            if path.is_symlink() or path.exists():
                path.unlink()
                return True
            return False

    def list_for(self, agent: str, env: str) -> builtins.list[CatalogRecord]:
        """All valid local records for `(agent, env)` sorted by object filename."""
        return [r for r in self.list() if r.agent == agent and r.env == env]

    def list(
        self, notes: builtins.list[str] | None = None
    ) -> builtins.list[CatalogRecord]:
        """List all valid local records directly inside `self.root`, sorted by file name."""
        if not self._root.is_dir():
            return []
        root_resolved = self._root.resolve()
        found: list[CatalogRecord] = []
        try:
            entries = sorted(self._root.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            if notes is not None:
                notes.append(f"Could not read local registry {self._root}: {exc}")
            return []
        for entry in entries:
            if not entry.name.endswith(".json"):
                continue
            if entry.is_symlink():
                if notes is not None:
                    notes.append(f"Ignored {entry}: symlinks are not allowed.")
                continue
            try:
                resolved = entry.resolve()
            except OSError as exc:
                if notes is not None:
                    notes.append(f"Ignored {entry}: {exc}")
                continue
            if resolved.parent != root_resolved or not entry.is_file():
                if notes is not None:
                    notes.append(f"Ignored {entry}: not a file inside {root_resolved}.")
                continue
            try:
                doc = json.loads(entry.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                if notes is not None:
                    notes.append(f"Ignored {entry}: {exc}")
                continue
            if not isinstance(doc, Mapping):
                if notes is not None:
                    notes.append(f"Ignored {entry}: it is not acc-record/v1.")
                continue
            problem = local_record_problem(doc, entry.name)
            if problem is not None:
                if notes is not None:
                    notes.append(f"Ignored {entry}: {problem}.")
                continue
            found.append(
                CatalogRecord(
                    home_project="",
                    agent=str(doc["agent"]),
                    env=str(doc["env"]),
                    target=str(doc["target"]),
                    resource=str(doc["resource"]),
                    raw=dict(doc),
                    object_name=entry.name,
                )
            )
        return found

    def check_eval_source_conflicts(
        self, agent: str, env: str, eval_sources: Mapping[str, str]
    ) -> None:
        """Refuse if another local env of `agent` names a different location for an extension."""
        if not eval_sources:
            return
        for rec in self.list():
            if rec.agent != agent or rec.env == env:
                continue
            other_sources = rec.raw.get("eval_sources")
            if not isinstance(other_sources, Mapping):
                continue
            for ext, location in eval_sources.items():
                existing_loc = other_sources.get(ext)
                if isinstance(existing_loc, str) and existing_loc != location:
                    raise click.ClickException(
                        f"Agent '{agent}' already sets eval source '{ext}' to "
                        f"{existing_loc} in local env '{rec.env}', which conflicts "
                        f"with {location} for env '{env}'. Eval sources apply per "
                        f"agent across envs: use the same location, update env "
                        f"'{rec.env}', or remove it first with "
                        f"`agents-cli hub remove --local {agent} --environment {rec.env}`."
                    )

    def eval_sources(
        self,
        agent: str,
        notes: builtins.list[str],
        *,
        exclude_envs: Collection[str] = (),
        records: Sequence[CatalogRecord] | None = None,
    ) -> dict[str, str]:
        """Local `eval_sources` (`extension -> location`) for `agent`, skipping `exclude_envs`."""
        excluded = set(exclude_envs)
        sources: dict[str, str] = {}
        items = self.list(notes) if records is None else records
        for rec in items:
            if rec.agent != agent or rec.env in excluded:
                continue
            raw = rec.raw.get("eval_sources")
            if not raw:
                continue
            parsed = parse_eval_sources(
                {agent: raw},
                f"the local record {self._root / rec.object_name}",
                notes,
            ).get(agent, {})
            for extension, results in parsed.items():
                sources.setdefault(extension, results)
        return sources


def open_local_store(user_config_dir: Path | None = None) -> LocalRecordStore:
    """Open the local folder record store under `user_config_root()/registry`."""
    return LocalRecordStore(local_registry_dir(user_config_dir))
