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

"""The team instance calling deployed agents as itself, after checking the person may.

On the team instance running on Cloud Run (`ACC_HOST=remote` and `K_SERVICE`
set), the deployed runtime proxy does not send the person's own token to an
agent. It first asks IAM, with the person's own access token, whether they hold
the permission that calling the agent takes (`AccessCheck`):

- Cloud Run: `run.routes.invoke`, from
  `POST run.googleapis.com/v2/{service}:testIamPermissions`.
- Agent Runtime: `aiplatform.reasoningEngines.query`, which `query`,
  `streamQuery` and the `/api/*` passthrough need, from
  `POST {region}-aiplatform.googleapis.com/v1/{engine}:testIamPermissions`.

An answer is kept per person and resource for `_ACCESS_CACHE_SECONDS`, never past
the person's token expiry; a failed check is not kept. Google documents
`testIamPermissions` as meant for permission-aware UIs, not authorization, and
says it may fail open; it is still the only check of the person, because the
real call runs as the instance and so applies none of the person's deny
policies, and Cloud Audit Logs name the instance (the hub's own audit line
names the person). When the person may, the
proxy calls with the instance's own service-account token from the metadata
server (`MetadataTokens`): an ID token whose audience is the service URL for
Cloud Run, an access token for Agent Runtime. A failed mint is `503`, never a
fallback to the person's token.

The instance's account then needs `instance_roles(project)` on each home
project: `roles/run.servicesInvoker`, which holds only `run.routes.invoke`, and a
custom role holding only `aiplatform.reasoningEngines.query` (every predefined
role with it also reads sessions and memories, or writes engines). `hub deploy`
prints the role and the grants. The proxy calls an Agent Runtime engine as the
instance only in a home project. Everywhere else (the local hub, or the team
instance off Cloud Run) the proxy calls as the person, as before.

Agent Runtime does not pass the caller's token to the agent: a probe engine
called with a person's token on `/api/*` and `:streamQuery` received a
Google-signed ID token naming a platform identity, with the engine's own
`*.run.app` URL as audience.
"""

from __future__ import annotations

import json
import os
import shlex
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import urlencode

from google.agents.cli._gcp_client import CLOUD_RUN_API_BASE
from google.agents.cli.hub.api import ApiResponse, error_response
from google.agents.cli.hub.runtime.remote.transport import (
    BodyTooLargeError,
    RemoteTransport,
)

if TYPE_CHECKING:
    from google.agents.cli._credentials import Person

CLOUD_RUN_INVOKE = "run.routes.invoke"
AGENT_RUNTIME_QUERY = "aiplatform.reasoningEngines.query"
# What a person is told to ask for: the common role that holds each permission.
PERSON_ROLES = {
    "cloud_run": "roles/run.invoker",
    "agent_runtime": "roles/aiplatform.user",
}
# Service Invoker holds only run.routes.invoke (not run.jobs.run).
CLOUD_RUN_INSTANCE_ROLE = "roles/run.servicesInvoker"
# A project custom role, so each home project gets its own.
AGENT_RUNTIME_ROLE_ID = "accAgentRuntimeQuery"
_AGENT_RUNTIME_ROLE_TITLE = "ACC Agent Runtime query"
_AGENT_RUNTIME_ROLE_DESCRIPTION = "Query Agent Runtime engines and nothing else."
_ACCESS_CACHE_SECONDS = 60.0
# Past this many answers, expired ones are dropped when a new one is kept.
_ACCESS_CACHE_PRUNE_AT = 1024
_IAM_TIMEOUT_SECONDS = 15.0
_IAM_MAX_BYTES = 64 * 1024
# A 403 with this ErrorInfo reason is IAM saying no; any other reason is a setup problem.
_IAM_DENIED_REASON = "IAM_PERMISSION_DENIED"


def agent_runtime_role(project: str) -> str:
    """The custom role's name in `project`, the one place a grant can reference it."""
    return f"projects/{project}/roles/{AGENT_RUNTIME_ROLE_ID}"


def instance_roles(project: str) -> tuple[str, str]:
    """The roles the instance's account calls deployed agents with, in `project`."""
    return (CLOUD_RUN_INSTANCE_ROLE, agent_runtime_role(project))


def calls_as_instance(host: str) -> bool:
    """Whether the proxy calls deployed agents as the instance: the team instance on Cloud Run."""
    return host == "remote" and bool(os.environ.get("K_SERVICE"))


class InstanceTokenError(RuntimeError):
    """The metadata server gave the instance no token."""


class InstanceTokens(Protocol):
    """The instance's own service-account tokens; each method raises `InstanceTokenError`."""

    def access_token(self) -> str: ...

    def id_token(self, audience: str) -> str: ...

    def email(self) -> str: ...


class MetadataTokens:
    """The instance's tokens from the Cloud Run metadata server, reused until they expire.

    `google.auth.compute_engine` reads only the metadata server, never an ADC
    file, so the token is always the service's own account. Its credentials
    count as expired a few minutes before `exp` and are minted again then.
    """

    def __init__(self) -> None:
        # Guards only the table; each credential has its own lock for its network calls.
        self._lock = threading.Lock()
        self._slots: dict[str, _Slot] = {}

    def access_token(self) -> str:
        from google.auth import compute_engine

        return self._slot("", compute_engine.Credentials).token()

    def id_token(self, audience: str) -> str:
        from google.auth import compute_engine

        return self._slot(
            audience,
            lambda: compute_engine.IDTokenCredentials(
                _request(), audience, use_metadata_identity_endpoint=True
            ),
        ).token()

    def email(self) -> str:
        from google.auth import compute_engine

        slot = self._slot("", compute_engine.Credentials)
        slot.token()
        return str(slot.creds.service_account_email)

    def _slot(self, key: str, make: Callable[[], Any]) -> _Slot:
        with self._lock:
            slot = self._slots.get(key)
            if slot is None:
                slot = self._slots[key] = _Slot(make)
            return slot


class _Slot:
    """One credential, made and refreshed under its own lock."""

    def __init__(self, make: Callable[[], Any]) -> None:
        self._make = make
        self._lock = threading.Lock()
        self.creds: Any = None

    def token(self) -> str:
        with self._lock:
            if self.creds is None:
                self.creds = _minting(self._make)
            creds = self.creds
            if not creds.valid:
                _minting(lambda: creds.refresh(_request()))
            return str(creds.token)


def _minting(make: Callable[[], Any]) -> Any:
    import google.auth.exceptions

    try:
        return make()
    except (google.auth.exceptions.GoogleAuthError, ValueError) as exc:
        raise InstanceTokenError(
            f"The metadata server gave no token ({type(exc).__name__})."
        ) from exc


def _request() -> Any:
    from google.auth.transport.requests import Request

    return Request()


class AccessCheck:
    """Whether a person may call one deployed agent, asked with their own token."""

    def __init__(
        self, transport: RemoteTransport, *, clock: Callable[[], float] = time.time
    ) -> None:
        self._transport = transport
        self._clock = clock
        self._lock = threading.Lock()
        # (email, resource) -> (keep until, allowed)
        self._answers: dict[tuple[str, str], tuple[float, bool]] = {}

    def check(
        self, person: Person, *, target: str, project: str, region: str, resource: str
    ) -> ApiResponse | None:
        """None when `person` may call `resource`, else the response that refuses them."""
        now = self._clock()
        if not person.token or person.expires_at <= now:
            return error_response(401, "not_signed_in", "Sign in at /auth/login.")
        key = (person.email, resource)
        with self._lock:
            kept = self._answers.get(key)
        if kept is not None and kept[0] > now:
            allowed = kept[1]
        else:
            answer = self._ask(person.token, target, project, region, resource)
            if isinstance(answer, ApiResponse):
                return answer
            allowed = answer
            until = min(now + _ACCESS_CACHE_SECONDS, person.expires_at)
            with self._lock:
                if len(self._answers) >= _ACCESS_CACHE_PRUNE_AT:
                    self._answers = {k: v for k, v in self._answers.items() if v[0] > now}
                self._answers[key] = (until, allowed)
        return None if allowed else _permission_denied(target, resource)

    def _ask(
        self, token: str, target: str, project: str, region: str, resource: str
    ) -> bool | ApiResponse:
        headers = {"Authorization": f"Bearer {token}", "x-goog-user-project": project}
        if target == "cloud_run":
            wanted = CLOUD_RUN_INVOKE
            url = f"{CLOUD_RUN_API_BASE}/{resource}:testIamPermissions"
            body = json.dumps({"permissions": [wanted]}).encode("utf-8")
            headers["Content-Type"] = "application/json"
        else:
            wanted = AGENT_RUNTIME_QUERY
            # The Agent Platform API takes the permissions as a query parameter.
            url = (
                f"https://{region}-aiplatform.googleapis.com/v1/{resource}"
                f":testIamPermissions?{urlencode({'permissions': wanted})}"
            )
            body = b""
        try:
            with self._transport(
                "POST", url, headers=headers, body=body, timeout=_IAM_TIMEOUT_SECONDS
            ) as resp:
                status, raw = resp.status, resp.read(_IAM_MAX_BYTES)
        except (OSError, BodyTooLargeError) as exc:
            return _check_failed(resource, str(exc))
        if status == 401:
            return error_response(
                401,
                "not_signed_in",
                "Google Cloud refused your sign-in. Sign in again at /auth/login.",
            )
        if status == 403:
            reason = _error_reason(raw)
            if reason and reason != _IAM_DENIED_REASON:
                return _check_failed(resource, reason)
            return False
        if status == 404:
            return False
        if status != 200:
            return _check_failed(resource, f"HTTP {status}")
        try:
            payload = json.loads(raw)
        except ValueError:
            return _check_failed(resource, "it returned invalid JSON")
        granted = payload.get("permissions") if isinstance(payload, Mapping) else None
        return isinstance(granted, list) and wanted in granted


def _error_reason(raw: bytes) -> str:
    """The `ErrorInfo.reason` of a Google API error body, else empty."""
    try:
        doc = json.loads(raw)
    except ValueError:
        return ""
    error = doc.get("error") if isinstance(doc, Mapping) else None
    details = error.get("details") if isinstance(error, Mapping) else None
    for detail in details if isinstance(details, list) else ():
        reason = detail.get("reason") if isinstance(detail, Mapping) else None
        if isinstance(reason, str) and reason:
            return reason
    return ""


def _check_failed(resource: str, why: str) -> ApiResponse:
    return error_response(
        502,
        "command_failed",
        f"Could not check your access to '{resource}': {why.rstrip('.')}.",
    )


def _permission_denied(target: str, resource: str) -> ApiResponse:
    role = PERSON_ROLES[target]
    if target == "cloud_run":
        permission = CLOUD_RUN_INVOKE
        what = f"Cloud Run service '{resource.rsplit('/', 1)[-1]}'"
    else:
        permission = AGENT_RUNTIME_QUERY
        what = f"Agent Runtime engine '{resource}'"
    return error_response(
        403,
        "permission_denied",
        f"You need {role} (or another role with {permission}) on {what}. "
        "Ask its owner for it.",
        role=role,
    )


def instance_refusal(target: str, project: str, email: str) -> ApiResponse:
    """The agent refused the instance's own token: the grant it lacks and the command that adds it.

    `project` is the home project's id. For Agent Runtime the custom role may not
    exist yet, so the answer also carries the command that creates it.
    """
    if target == "cloud_run":
        role = CLOUD_RUN_INSTANCE_ROLE
        extra: dict[str, str] = {}
        create_hint = ""
    else:
        role = agent_runtime_role(project)
        create = shlex.join(_role_create_command(project))
        undelete = shlex.join(role_undelete_command(project))
        extra = {"role_create": create}
        create_hint = (
            f" If the role does not exist yet, create it first: `{create}` "
            "(requires `iam.roles.create`, for example `roles/iam.roleAdmin`; "
            "ask a project or org IAM admin to run that step if permission is denied; "
            f"if it was deleted in the last 44 days, run `{undelete}` instead). "
            f"`{AGENT_RUNTIME_ROLE_ID}` is only needed for Vertex AI Agent Runtime "
            f"agents (Cloud Run agents only need `{CLOUD_RUN_INSTANCE_ROLE}`)."
        )
    fix = shlex.join(_grant_command(project, email, role))
    return error_response(
        502,
        "instance_not_authorized",
        f"The team instance's service account needs {role} on project {project}. "
        f"An admin can grant it: `{fix}`.{create_hint}",
        fix=fix,
        **extra,
    )


def _grant_command(project: str, email: str, role: str) -> list[str]:
    return [
        "gcloud", "projects", "add-iam-policy-binding", project,
        "--member", f"serviceAccount:{email}",
        "--role", role,
    ]  # fmt: skip


def _role_create_command(project: str) -> list[str]:
    return [
        "gcloud", "iam", "roles", "create", AGENT_RUNTIME_ROLE_ID,
        "--project", project,
        "--title", _AGENT_RUNTIME_ROLE_TITLE,
        "--description", _AGENT_RUNTIME_ROLE_DESCRIPTION,
        "--permissions", AGENT_RUNTIME_QUERY,
        "--stage", "GA",
    ]  # fmt: skip


def role_undelete_command(project: str) -> list[str]:
    """Bring back the custom role: a deleted role id can't be created again for 44 days."""
    return [
        "gcloud", "iam", "roles", "undelete", AGENT_RUNTIME_ROLE_ID,
        "--project", project,
    ]  # fmt: skip


def instance_setup_commands(
    email: str,
    projects: Iterable[str],
    include_agent_runtime: bool = True,
) -> list[list[str]]:
    """The custom role and grants the instance needs to call agents in each of `projects`."""
    commands: list[list[str]] = []
    for project in projects:
        if include_agent_runtime:
            commands.append(_role_create_command(project))
            roles: tuple[str, ...] = instance_roles(project)
        else:
            roles = (CLOUD_RUN_INSTANCE_ROLE,)
        commands += [_grant_command(project, email, r) for r in roles]
    return commands
