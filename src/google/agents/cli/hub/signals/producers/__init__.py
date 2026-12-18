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

"""The bundled signal producers, one module each.

A producer module defines `producers(context: ProducerContext) ->
Sequence[SignalProducer]`. Modules are found by listing this package, so adding,
swapping or retiring a source is one file and nothing else.
"""

from __future__ import annotations

import importlib
import pkgutil
from collections.abc import Callable, Sequence

from google.agents.cli.hub.contracts import SignalProducer
from google.agents.cli.hub.signals.context import ProducerContext

ProducerFactory = Callable[[ProducerContext], Sequence[SignalProducer]]


def discover_factories() -> tuple[ProducerFactory, ...]:
    """Every module's `producers` function, in module-name order."""
    factories: list[ProducerFactory] = []
    for info in sorted(pkgutil.iter_modules(__path__), key=lambda m: m.name):
        module = importlib.import_module(f"{__name__}.{info.name}")
        factory = getattr(module, "producers", None)
        if not callable(factory):
            raise TypeError(f"{module.__name__} must define producers(context)")
        factories.append(factory)
    return tuple(factories)
