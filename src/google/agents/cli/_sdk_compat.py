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

"""Gemini platform SDK features that the public SDK doesn't expose.

Every private SDK module or member the CLI uses goes through here, so an SDK
bump that breaks one of them breaks only this module (and its contract tests in
``tests/unittests/cli/test_sdk_compat.py``). Other modules get the SDK types
through ``google.agents.cli._agent_platform_types``, which re-exports ``types``.
Private submodule imports are lazy, so commands that need only part of this
module don't load the rest of the SDK.
"""

from __future__ import annotations

import functools
import importlib.util
import json
import runpy
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    # The public `agentplatform.types` is served by an untyped module
    # `__getattr__`, which type checkers resolve to Unknown. Point them at the
    # module it returns so the SDK models stay type-checked.
    from agentplatform._genai import types
    from agentplatform._genai.runtimes import Runtimes

    from google.agents.cli._agent_platform import AgentPlatformClient
else:

    def __getattr__(name: str) -> Any:
        # Lazy: `agentplatform.types` takes ~2s to import, which callers that
        # need only the Agent Runtime or eval helpers shouldn't pay.
        if name == "types":
            from agentplatform import types

            return types
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

# --- Agent Runtime ------------------------------------------------------------
#
# The SDK's public ``create()`` / ``update()`` block until the deploy finishes and
# never return the operation, which ``--no-wait`` and ``deploy --status`` need.
# They also can't take a custom update mask.

POLL_INTERVAL_SECONDS = 10.0


def build_config(
    client: AgentPlatformClient, *, mode: str, **kwargs: Any
) -> types.UpdateRuntimeConfigDict:
    """Build the create/update request config, including its update mask."""
    return _runtimes(client)._create_config(mode=mode, **kwargs)


def start_create(
    client: AgentPlatformClient, *, config: types.CreateRuntimeConfigDict
) -> str:
    """Start creating an Agent Runtime agent and return the operation name without waiting."""
    return _operation_name(_runtimes(client)._create(config=config))


def start_update(
    client: AgentPlatformClient, *, name: str, config: types.UpdateRuntimeConfigDict
) -> str:
    """Start updating an Agent Runtime agent and return the operation name without waiting."""
    return _operation_name(_runtimes(client)._update(name=name, config=config))


def get_operation(
    client: AgentPlatformClient, *, operation_name: str
) -> types.RuntimeOperation:
    """Fetch the current state of an Agent Runtime operation."""
    return _runtimes(client)._get_agent_operation(operation_name=operation_name)


def wait_for_operation(
    client: AgentPlatformClient,
    *,
    operation_name: str,
    poll_interval_seconds: float = POLL_INTERVAL_SECONDS,
) -> types.RuntimeOperation:
    """Poll an Agent Runtime operation until it is done and return it."""
    operation = get_operation(client, operation_name=operation_name)
    while not operation.done:
        time.sleep(poll_interval_seconds)
        operation = get_operation(client, operation_name=operation_name)
    return operation


def _operation_name(operation: types.RuntimeOperation) -> str:
    name = getattr(operation, "name", None)
    if not name:
        raise RuntimeError("Gemini platform returned an operation without a name.")
    return name


def _runtimes(client: AgentPlatformClient) -> Runtimes:
    # AgentPlatformClient forwards attributes untyped; naming the SDK class lets
    # the type checker verify the private calls above against the SDK.
    return client.runtimes


# --- Eval ---------------------------------------------------------------------
#
# The SDK renders its loss-analysis HTML report, and lists its
# predefined metrics, only from private modules (b/512125999).


@functools.cache
def supported_predefined_metrics() -> frozenset[str]:
    """Versioned predefined metric names, e.g. ``general_quality_v1``.

    The public ``types.PrebuiltMetric`` loader drops the versions and adds legacy
    metrics, so it isn't a drop-in.
    """
    # Read the file directly so agentplatform/__init__.py does not load aiplatform.
    spec = importlib.util.find_spec("agentplatform")
    if spec and spec.origin:
        path = Path(spec.origin).with_name("_genai") / "_evals_constant.py"
        try:
            return frozenset(runpy.run_path(str(path))["SUPPORTED_PREDEFINED_METRICS"])
        except (OSError, ImportError, KeyError):
            pass  # layout changed: use the import below

    from agentplatform._genai._evals_constant import SUPPORTED_PREDEFINED_METRICS

    return frozenset(SUPPORTED_PREDEFINED_METRICS)


def loss_analysis_html(loss_analysis_json: str) -> str:
    """Render the SDK's HTML report for a serialized loss-analysis response."""
    return _visualization().get_loss_analysis_html(loss_analysis_json)


def dataset_rows(dataset: types.EvaluationDataset) -> list[dict[str, Any]]:
    """Flatten a dataset into per-case rows for the results JSON."""
    return _visualization()._extract_dataset_rows(dataset)


def install_eval_not_applicable_guard(
    client: Any,
    *,
    is_not_applicable: Callable[[BaseException], bool],
    explanation: str,
    is_cancelled: Callable[[], bool] | None = None,
    deadline_monotonic: float | None = None,
    before_evaluate_request: Callable[[], None] | None = None,
) -> None:
    """Prevent retries when EvaluateInstances reports no applicable rubrics or is cancelled.

    Both google-genai's ``BaseApiClient._retry`` and agentplatform's
    ``_evals_metric_handlers._call_with_retry`` retry HTTP 500 responses.
    Converting a matching ``:evaluateInstances`` error inside ``_request_once``
    into an empty ``metricResults`` payload avoids both retry loops and the
    SDK's error-traceback logging while leaving generic 500s retried.

    When ``is_cancelled`` returns True or ``deadline_monotonic`` has elapsed,
    raising a non-retryable ``RuntimeError`` stops ``_call_with_retry``
    immediately and clamps in-flight socket timeouts to the remaining budget so
    background SDK worker pools shut down cleanly.

    ``before_evaluate_request`` runs before every ``:evaluateInstances``
    attempt, retries included, so a caller can pace requests across clients.
    """
    from google.genai import _api_client as genai_api_client
    from google.genai import errors as genai_errors

    inner = getattr(client, "_client", client)
    api_client = getattr(inner, "_api_client", None)
    if not isinstance(api_client, genai_api_client.BaseApiClient):
        return
    if getattr(api_client, "_agents_cli_na_guard_installed", False):
        return

    # google-genai is unpinned: a renamed private method skips the guard instead of crashing eval.
    orig_request_once = getattr(api_client, "_request_once", None)
    if not callable(orig_request_once):
        return

    def _request_once_with_na_guard(
        http_request: Any,
        stream: bool = False,
    ) -> Any:
        if is_cancelled is not None and is_cancelled():
            raise RuntimeError("Evaluation request cancelled after timeout.")
        url = str(getattr(http_request, "url", ""))
        if before_evaluate_request is not None and ":evaluateInstances" in url:
            before_evaluate_request()
            if is_cancelled is not None and is_cancelled():
                raise RuntimeError("Evaluation request cancelled after timeout.")
        if deadline_monotonic is not None:
            remaining = deadline_monotonic - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("Evaluation request cancelled after timeout.")
            current_timeout = getattr(http_request, "timeout", None)
            if current_timeout is None or remaining < current_timeout:
                http_request.timeout = remaining
        try:
            return orig_request_once(http_request, stream)
        except genai_errors.APIError as exc:
            if (is_cancelled is not None and is_cancelled()) or (
                deadline_monotonic is not None and time.monotonic() >= deadline_monotonic
            ):
                raise RuntimeError("Evaluation request cancelled after timeout.") from exc
            if ":evaluateInstances" in url and is_not_applicable(exc):
                body = json.dumps({"metricResults": [{"explanation": explanation}]})
                return genai_api_client.HttpResponse({}, [body])
            raise

    api_client._request_once = _request_once_with_na_guard  # type: ignore[method-assign]
    api_client._agents_cli_na_guard_installed = True  # type: ignore[attr-defined]


def _visualization() -> Any:
    # Lazy: importing it loads the SDK's eval stack (litellm among others),
    # about 3s that `eval metric list` shouldn't pay.
    from agentplatform._genai import _evals_visualization

    return _evals_visualization
