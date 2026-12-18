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

"""Shared contracts and protocols for hub metrics, signals and source readiness."""

from __future__ import annotations

from google.agents.cli.hub.contracts.signals import (
    SecurityClass,
    SignalCategory,
    SignalEvidence,
    SignalLinks,
    SignalProducer,
    SignalRecord,
    SignalScope,
    SignalSeverity,
    SignalSourceSummary,
    SignalState,
    SignalStateEntry,
    SignalStateStore,
    SignalVulnerability,
)
from google.agents.cli.hub.contracts.sources import (
    RequirementHow,
    RequirementKind,
    RequirementWho,
    SourceCategory,
    SourceDeclaration,
    SourceRequirement,
    SourceScope,
    SourceStatus,
    SourceStatusEntry,
)

__all__ = [
    "RequirementHow",
    "RequirementKind",
    "RequirementWho",
    "SecurityClass",
    "SignalCategory",
    "SignalEvidence",
    "SignalLinks",
    "SignalProducer",
    "SignalRecord",
    "SignalScope",
    "SignalSeverity",
    "SignalSourceSummary",
    "SignalState",
    "SignalStateEntry",
    "SignalStateStore",
    "SignalVulnerability",
    "SourceCategory",
    "SourceDeclaration",
    "SourceRequirement",
    "SourceScope",
    "SourceStatus",
    "SourceStatusEntry",
]
