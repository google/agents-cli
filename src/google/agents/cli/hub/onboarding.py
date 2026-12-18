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

"""On-disk onboarding completion marker for the local hub (`<config>/hub/onboarded`)."""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path

logger = logging.getLogger(__name__)

ONBOARDING_MODES = frozenset({"builder", "manager"})
ONBOARDING_MARKER_RELPATH = Path("hub") / "onboarded"


def onboarding_marker_path(user_config_dir: Path) -> Path:
    """Path to the local hub's on-disk onboarding marker."""
    return user_config_dir / ONBOARDING_MARKER_RELPATH


def read_onboarding_completed(user_config_dir: Path) -> bool:
    """Whether onboarding has been recorded as completed on disk."""
    path = onboarding_marker_path(user_config_dir)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False
    except OSError as e:
        logger.warning("Could not read onboarding marker %s: %s", path, e)
        return False
    try:
        data = json.loads(raw)
    except ValueError as e:
        logger.warning("Ignoring invalid onboarding marker %s: %s", path, e)
        return False
    if not isinstance(data, dict):
        logger.warning(
            "Ignoring invalid onboarding marker %s: expected JSON object", path
        )
        return False
    if data.get("onboarded") is True:
        return True
    mode = data.get("mode")
    if isinstance(mode, str) and mode in ONBOARDING_MODES:
        return True
    logger.warning("Ignoring unrecognized onboarding marker %s", path)
    return False


def write_onboarding_completed(user_config_dir: Path, *, mode: str | None = None) -> None:
    """Atomically record onboarding completion on disk."""
    if mode is not None and mode not in ONBOARDING_MODES:
        raise ValueError(f"mode must be one of {sorted(ONBOARDING_MODES)}, got {mode!r}")
    payload: dict[str, object] = {"onboarded": True}
    if mode is not None:
        payload["mode"] = mode
    path = onboarding_marker_path(user_config_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        staged.write_text(json.dumps(payload) + "\n", encoding="utf-8")
        os.replace(staged, path)
    except OSError:
        staged.unlink(missing_ok=True)
        raise


def clear_onboarding(user_config_dir: Path) -> None:
    """Remove the on-disk onboarding marker if present."""
    onboarding_marker_path(user_config_dir).unlink(missing_ok=True)
