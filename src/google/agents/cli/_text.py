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

"""Shared control-character and identifier patterns for CLI arguments and contracts."""

from __future__ import annotations

import re
from typing import Any

# Strict set for identifiers, URLs, secrets, flags, and action text rules:
# C0, DEL, C1, Unicode line separators (JS treats as line ends), lone surrogates,
# zero-width characters (including ZWJ/ZWNJ), bidi controls, and BOM.
CONTROL_CHARS = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff\u200b-\u200f\u2060\u061c"
    r"\u202a-\u202e\u2066-\u2069\ufeff]"
)

# Free-text set for display names, descriptions, search queries, and label values:
# same as CONTROL_CHARS except U+200C (ZWNJ), U+200D (ZWJ), U+200E (LRM), U+200F (RLM),
# and U+061C (ALM) are allowed so Persian/Indic/Hebrew/Arabic text and ZWJ emoji pass,
# while bidi overrides/isolates (U+202A-202E, U+2066-2069) and other controls stay blocked.
FREE_TEXT_CONTROL_CHARS = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff\u200b\u2060"
    r"\u202a-\u202e\u2066-\u2069\ufeff]"
)
FREE_TEXT_CONTROL_CHARS_RUN = re.compile(f"{FREE_TEXT_CONTROL_CHARS.pattern}+")

# Canonical Google Cloud project ID (6 to 30 lowercase letters, digits, hyphens) and
# project ID or numeric project number (used in GCP resource names).
PROJECT_ID_PATTERN = r"[a-z][a-z0-9-]{4,28}[a-z0-9]"
PROJECT_ID = re.compile(PROJECT_ID_PATTERN)
PROJECT_ID_OR_NUMBER_PATTERN = rf"({PROJECT_ID_PATTERN}|[0-9]{{1,20}})"

# Canonical Material Symbols glyph name: lowercase letters, digits, and single
# underscores (e.g. `insights`, `account_tree`, `3p`), at most 40 characters.
# Shared across extension manifests (`acc.panels[].icon`), panel list hooks
# (`panels-hook.schema.json`), and `symbol:<name>` content icons (`hub/brand.py`).
MATERIAL_SYMBOL_PATTERN = r"^[a-z0-9]+(_[a-z0-9]+)*$"
MAX_MATERIAL_SYMBOL = 40
MATERIAL_SYMBOL_RE = re.compile(MATERIAL_SYMBOL_PATTERN)


def is_material_symbol(value: Any) -> bool:
    """Return True when `value` is a syntactically valid Material Symbols name."""
    return (
        isinstance(value, str)
        and len(value) <= MAX_MATERIAL_SYMBOL
        and MATERIAL_SYMBOL_RE.fullmatch(value) is not None
    )
