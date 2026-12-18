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

"""Where the built ACC UI lives, and what to tell users when it is missing."""

from __future__ import annotations

from importlib import resources
from pathlib import Path

# The UI build is unpacked here by `make ui-fetch` / `tools/release/fetch_acc_ui.py` (gitignored, shipped in the wheel).
PACKAGED_UI_DIRNAME = "_ui"


def packaged_ui_dir() -> Path | None:
    """The UI bundled in the installed package, or None when it was not built in."""
    assert __package__ is not None
    ui_dir = Path(str(resources.files(__package__) / PACKAGED_UI_DIRNAME))
    return ui_dir if (ui_dir / "index.html").is_file() else None


def in_source_checkout() -> bool:
    return any(
        (base / "ui" / "package.json").is_file()
        or (base / "tools" / "release" / "fetch_acc_ui.py").is_file()
        for base in Path(__file__).parents
    )


def no_ui_hint() -> str:
    """How to get a UI, for the user's situation: source checkout or released install."""
    if in_source_checkout():
        if any(
            (base / "ui" / "package.json").is_file() for base in Path(__file__).parents
        ):
            return "Build the UI with `make ui-build`, or pass --ui-dir."
        return "Fetch the UI with `make ui-fetch`, or pass --ui-dir."
    return (
        "Reinstall or upgrade agents-cli (the UI ships in the package), or pass --ui-dir."
    )
