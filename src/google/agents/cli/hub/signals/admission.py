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

"""The Needs attention admission rule, one rule for every source.

A signal is admitted only if all of these hold: it names one agent in scope; it
is open; it has a concrete fix (an in-app fix route); its source is not muted;
and it carries an admitted security class or, with no class, is one of the
admitted kinds (a glob list). The lists start strict and loosen through hub config.
"""

from __future__ import annotations

from collections.abc import Set
from fnmatch import fnmatchcase

from google.agents.cli.hub.contracts import SignalRecord
from google.agents.cli.hub.signals.config import SignalsConfig


def admitted(record: SignalRecord, agents: Set[str], config: SignalsConfig) -> bool:
    """Whether `record` (with its state already merged) belongs in Needs attention."""
    if record.state != "open" or record.agent not in agents:
        return False
    if not record.links.fix_route or config.is_muted(record.source):
        return False
    # A security signal gets in by its class alone, so a vulnerability never
    # rides in on a kind pattern such as `*.attention`.
    if record.security_class is not None:
        return record.security_class in config.admitted_classes
    return any(fnmatchcase(record.kind, pattern) for pattern in config.admitted_kinds)
