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

"""Google Cloud credentials for reads and writes: the one place they are resolved.

`LocalCredentials` is the person-only path for reads. `WriterCredentials` is for
deploy and catalog writes, which must also work from a pipeline. Hub and
deployments both use this module on top of `auth.py`.

The local hub reads as the person, with their user Application Default
Credentials from `google.auth.default()`. `gcloud auth print-access-token` is
blocked on some managed machines, so it is never used. Local mode refuses any
non-user identity, such as the GCE metadata server's, which `google.auth`
falls back to silently on a VM with no ADC file. Every read against project P
binds P as the quota project; the default project `google.auth.default()`
returns is the VM's on a cloud workstation and is ignored. The person's email is
resolved once per hub, from the token's tokeninfo.

The team instance (`host: remote`) reads as the person too, with the access
token they signed in with: `RequestCredentials` takes it from the request being
served, and a child `agents-cli` process gets it in `ACCESS_TOKEN_ENV`. The
instance's own service account is never used for reads. On Cloud Run it calls
deployed agents, once the person's own token shows they may
(`hub.runtime.remote.instance`); the sign-in ID token below goes to agents only
when the instance runs elsewhere.

The person's sign-in ID token (`Person.id_token`) is never put in any response.
The hub sends it as `X-Serverless-Authorization`; Cloud Run verifies it and
passes it on without its signature (the unsigned claims email, sub and aud still
reach the agent), and only to a `*.run.app` service that the Cloud Run Admin API
reports in one of the team's home projects. It carries no service audience, so
someone who intercepts it can replay it until it expires (about an hour).

One more place gets it, on the team instance only: the hooks that list fleet
rows, tabs, traces, actions and eval runs, and run an action (`hub <ext> agents
list`, `tabs`, `traces`, `actions`, `evals`), of the user-scope extensions the
admin opted in with `hub deploy --pass-id-token NAME` (`ID_TOKEN_EXTENSIONS_ENV`),
so an extension can call a service of its own that Cloud Run guards the same way
and act there as the person. Cloud Run ignores a user token's `aud`, so the token
works as an invoker credential for any service the person may call: the opt-in
is the admin's trust in that extension. The hub puts it in `ID_TOKEN_ENV` for the
child that runs those hooks (`hub agents list`, `hub tabs`, `hub actions`,
`deployments traces|trace`, `eval runs`), and that child passes it to those hooks alone
(`hub.runner.hook_env`), with the team's home projects in `HOME_PROJECTS_ENV`,
the only projects the hook may send it to: never to a repo-scope extension or to
any other command. An actions hook runs there only for the owner of the row's
extension target, and core runs only the actions it marks `"remote": true`
(`hub.actions`). Locally the variables are never set.
"""

from __future__ import annotations

import logging
import os
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger(__name__)

SIGN_IN_COMMAND = "gcloud auth application-default login"
CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
TOKENINFO_URL = "https://oauth2.googleapis.com/tokeninfo"

# `credential_source` values in contracts/proposed-cli/hub-session-v1.schema.json.
ADC_USER = "adc_user"
ADC_NOT_USER = "adc_not_user"
ADC_MISSING = "adc_missing"
ADC_INVALID = "adc_invalid"
IAP_USER = "iap_user"
# Set by the team instance for the child commands it runs for a signed-in person.
ACCESS_TOKEN_ENV = "ACC_ACCESS_TOKEN"
ACCESS_EMAIL_ENV = "ACC_ACCESS_EMAIL"
# The person's sign-in ID token, for the hooks the module docstring names.
ID_TOKEN_ENV = "ACC_ID_TOKEN"
# Set by `hub deploy --pass-id-token`: the extensions whose hooks may get it.
ID_TOKEN_EXTENSIONS_ENV = "ACC_ID_TOKEN_EXTENSIONS"
# Next to the ID token: the team's home projects, the only ones a hook may send it to.
HOME_PROJECTS_ENV = "ACC_HOME_PROJECTS"
# Stop using an ID token this long before it expires, so it does not lapse in flight.
ID_TOKEN_SKEW_SECONDS = 60


class NotSignedInError(RuntimeError):
    """The hub has no user credentials to read with."""


@dataclass(frozen=True)
class Identity:
    """Who the hub reads as, or why it cannot read."""

    source: str
    email: str | None = None
    notes: tuple[str, ...] = ()

    @property
    def signed_in(self) -> bool:
        return self.source in (ADC_USER, IAP_USER)


@dataclass(frozen=True)
class Person:
    """Who the team instance is serving: the IAP-verified email and, once they
    have signed in to ACC, their short-lived access token."""

    email: str
    token: str | None = field(default=None, repr=False)
    # Unix seconds at which `token` stops working.
    expires_at: float = 0.0
    # The verified sign-in ID token, for Cloud Run agents only; see the module docstring.
    id_token: str | None = field(default=None, repr=False)
    # Unix seconds, the ID token's `exp`.
    id_expires_at: float = 0.0
    # The ADK user id their chat sessions belong to, set by the team host.
    chat_user_id: str = ""

    def cloud_run_token(self) -> str | None:
        """The ID token while it is still good, else None."""
        if self.id_token and self.id_expires_at - ID_TOKEN_SKEW_SECONDS > time.time():
            return self.id_token
        return None


_current_person: ContextVar[Person | None] = ContextVar("acc_person", default=None)


def current_person() -> Person | None:
    """The person whose request this thread is serving, if on the team instance."""
    return _current_person.get()


@contextmanager
def acting_as(person: Person) -> Iterator[None]:
    """Serve the code inside as `person`, so reads use their token."""
    reset = _current_person.set(person)
    try:
        yield
    finally:
        _current_person.reset(reset)


def _load_adc() -> tuple[Any, str | None]:
    # Imported here to keep `google.auth` off the CLI's cold start.
    from google.agents.cli.auth import default_credentials, user_credentials_from_file

    # google.auth.default() runs `gcloud config config-helper` for the project
    # of a user ADC file (about 0.6 s per process), and that project is ignored
    # here, so a user ADC file is read directly. Anything else goes through
    # google.auth.default(), which reports it.
    path = _adc_file()
    creds = user_credentials_from_file(path) if path is not None else None
    if creds is not None:
        return creds, None
    return default_credentials(scopes=[CLOUD_PLATFORM_SCOPE])


def _adc_file() -> str | None:
    """The ADC file google.auth.default() would read first, if it exists.

    GOOGLE_APPLICATION_CREDENTIALS, else gcloud's file under CLOUDSDK_CONFIG,
    ~/.config/gcloud or %APPDATA%\\gcloud
    (https://cloud.google.com/docs/authentication/application-default-credentials).
    An explicit path that does not exist is left to google.auth.default() to report.
    """
    explicit = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    if explicit:
        return explicit if os.path.isfile(explicit) else None
    config = os.environ.get("CLOUDSDK_CONFIG")
    if not config:
        if os.name == "nt":
            config = os.path.join(os.environ.get("APPDATA", ""), "gcloud")
        else:
            config = os.path.join(os.path.expanduser("~"), ".config", "gcloud")
    path = os.path.join(config, "application_default_credentials.json")
    return path if os.path.isfile(path) else None


def adc_file_stamp() -> tuple[str | None, tuple[int, int, int] | None]:
    """Stat stamp of the active local ADC file, or `(None, None)` when absent."""
    path = _adc_file()
    if path is None:
        return (None, None)
    try:
        st = os.stat(path)
    except OSError:
        return (path, None)
    return (path, (st.st_ino, st.st_size, st.st_mtime_ns))


def _refresh(creds: Any) -> None:
    from google.auth.transport.requests import Request

    creds.refresh(Request())


def _tokeninfo_email(creds: Any) -> str | None:
    import requests

    try:
        response = requests.get(
            TOKENINFO_URL, params={"access_token": creds.token}, timeout=10
        )
        response.raise_for_status()
        email = response.json().get("email")
    except (requests.RequestException, ValueError) as e:
        logger.warning("Could not look up the ADC account: %s", type(e).__name__)
        return None
    return email if isinstance(email, str) and email else None


def _gcloud_account() -> str | None:
    from google.agents.cli._runner import run_resolved
    from google.agents.cli._tools import ToolNotFoundError

    try:
        result = run_resolved(
            ["gcloud", "config", "get-value", "account"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (ToolNotFoundError, OSError, subprocess.SubprocessError) as e:
        logger.warning("Could not read the gcloud account: %s", type(e).__name__)
        return None
    account = result.stdout.strip() if result.returncode == 0 else ""
    return account or None


class LocalCredentials:
    """The person's user ADC, checked on first use and reused for every read.

    Only a fully resolved sign-in is kept, so a person who signs in after the
    hub starts is picked up on the next call.
    """

    # False for single-user ADC; True for multi-tenant `RequestCredentials`.
    per_request_auth: bool = False

    def __init__(self, compare_gcloud: bool = False) -> None:
        self._lock = threading.Lock()
        self._identity: Identity | None = None
        self._creds: Any = None
        self._adc_stamp: tuple[str | None, tuple[int, int, int] | None] | None = None
        self._generation = 0
        # Running `gcloud` costs about a second, so only the session check
        # compares its account with the ADC one; reads look it up only when
        # tokeninfo gives no email.
        self._compare_gcloud = compare_gcloud

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    def reset(self) -> None:
        """Clear cached local identity and credentials so the next call reloads."""
        with self._lock:
            self._identity = None
            self._creds = None
            self._adc_stamp = None
            self._generation += 1

    def _ensure_identity_locked(
        self, stamp: tuple[str | None, tuple[int, int, int] | None] | None
    ) -> tuple[Identity, bool]:
        if self._identity is not None:
            if stamp is None or stamp == self._adc_stamp:
                return self._identity, False
            self._identity = None
            self._creds = None
            self._adc_stamp = None
            self._generation += 1
        identity, creds = self._resolve()
        self._creds = creds
        if identity.signed_in:
            self._identity = identity
            self._adc_stamp = stamp
            self._generation += 1
        return identity, True

    def identity(self) -> Identity:
        stamp = None if os.environ.get(ACCESS_TOKEN_ENV) else adc_file_stamp()
        with self._lock:
            identity, _ = self._ensure_identity_locked(stamp)
            return identity

    def _fresh_creds_locked(
        self,
        stamp: tuple[str | None, tuple[int, int, int] | None] | None,
        *,
        force_refresh: bool = False,
    ) -> Any:
        import google.auth.exceptions

        identity, resolved_now = self._ensure_identity_locked(stamp)
        creds = self._creds
        if not identity.signed_in or creds is None:
            raise NotSignedInError(f"Not signed in. Run `{SIGN_IN_COMMAND}`.")
        if (
            not resolved_now
            and getattr(creds, "refresh_token", None)
            and (
                force_refresh
                or not getattr(creds, "valid", False)
                or not getattr(creds, "token", None)
            )
        ):
            try:
                _refresh(creds)
            except google.auth.exceptions.GoogleAuthError as e:
                logger.warning("Could not refresh ADC: %s", type(e).__name__)
                self._identity = None
                self._creds = None
                self._adc_stamp = None
                self._generation += 1
                raise NotSignedInError(
                    f"Could not refresh your Google Cloud sign-in ({type(e).__name__}). "
                    f"If it expired, run `{SIGN_IN_COMMAND}`."
                ) from e
            self._generation += 1
        return creds

    def for_project(self, project: str, *, force_refresh: bool = False) -> Any:
        """The person's credentials with `project` as the quota project."""
        stamp = None if os.environ.get(ACCESS_TOKEN_ENV) else adc_file_stamp()
        with self._lock:
            creds = self._fresh_creds_locked(stamp, force_refresh=force_refresh)
            copy = creds.with_quota_project(project)
            # `with_quota_project()` calls `_make_copy()` which drops `expiry`.
            if hasattr(creds, "expiry"):
                copy.expiry = creds.expiry
            return copy

    def unbound(self, *, force_refresh: bool = False) -> Any:
        """The person's credentials with no quota project, for a call that targets no project.

        Listing the projects someone can see is the one such call: there is no
        project yet to bill, so the request goes out as their ADC was issued.
        """
        stamp = None if os.environ.get(ACCESS_TOKEN_ENV) else adc_file_stamp()
        with self._lock:
            return self._fresh_creds_locked(stamp, force_refresh=force_refresh)

    def peek_adc(self) -> Any | None:
        """Return cached or on-disk user ADC credentials without network I/O, or None.

        Avoids triggering OAuth refresh, tokeninfo (10 s timeout), or gcloud
        subprocesses on hot paths that only need to know whether local user ADC
        exists and what `quota_project_id` it carries.
        """
        if os.environ.get(ACCESS_TOKEN_ENV):
            return None
        stamp = adc_file_stamp()
        with self._lock:
            if (
                self._identity is not None
                and self._identity.source == ADC_USER
                and stamp == self._adc_stamp
            ):
                return self._creds
        # Lazy: keeps google.auth off CLI cold start.
        from google.agents.cli.auth import user_credentials_from_file

        path = _adc_file()
        return user_credentials_from_file(path) if path is not None else None

    def _resolve(self) -> tuple[Identity, Any]:
        import google.auth.exceptions
        from google.oauth2.credentials import Credentials as UserCredentials

        token = os.environ.get(ACCESS_TOKEN_ENV)
        if token:
            # A team-instance child process: the person's token, never ADC.
            email = os.environ.get(ACCESS_EMAIL_ENV) or None
            return Identity(IAP_USER, email), UserCredentials(token=token)
        try:
            # The second value is ignored: on a cloud workstation it is the VM's project.
            creds, _ = _load_adc()
        except google.auth.exceptions.DefaultCredentialsError:
            note = f"No Google Cloud sign-in found. Run `{SIGN_IN_COMMAND}`."
            return Identity(ADC_MISSING, notes=(note,)), None
        if not isinstance(creds, UserCredentials):
            cred_type = _describe_credential_type(creds)
            article = "an" if cred_type[:1].lower() in "aeiou" else "a"
            note = (
                f"Application Default Credentials are {article} {cred_type}, not "
                "your own sign-in, and the local hub reads only as you. "
                f"Run `{SIGN_IN_COMMAND}`."
            )
            return Identity(ADC_NOT_USER, notes=(note,)), None
        try:
            _refresh(creds)
        except google.auth.exceptions.GoogleAuthError as e:
            logger.warning("Could not refresh ADC: %s", type(e).__name__)
            note = (
                f"Could not refresh your Google Cloud sign-in ({type(e).__name__}). "
                f"If it expired, run `{SIGN_IN_COMMAND}`."
            )
            return Identity(ADC_INVALID, notes=(note,)), None

        adc_email = _tokeninfo_email(creds)
        gcloud_email = (
            _gcloud_account() if self._compare_gcloud or adc_email is None else None
        )
        notes: list[str] = []
        if adc_email and gcloud_email and adc_email != gcloud_email:
            notes.append(
                f"The hub reads as {adc_email} (Application Default Credentials), "
                f"but gcloud is signed in as {gcloud_email}."
            )
        # User ADC lacks email scope so /tokeninfo omits it; cache even without email.
        identity = Identity(ADC_USER, adc_email or gcloud_email, tuple(notes))
        return identity, creds


class WriterCredentials(LocalCredentials):
    """Whoever runs the command: a person's sign-in or a CI service account.

    The hub's own credentials refuse anything but a person. Writing a record
    must also work from a pipeline.
    """

    def for_project(self, project: str, *, force_refresh: bool = False) -> Any:
        import google.auth.exceptions

        from google.agents.cli.auth import get_adc_credentials

        del force_refresh
        try:
            creds, _ = get_adc_credentials()
        except google.auth.exceptions.DefaultCredentialsError as e:
            raise NotSignedInError(
                "No Google Cloud credentials found. "
                "Run `gcloud auth application-default login`."
            ) from e
        with_quota = getattr(creds, "with_quota_project", None)
        if not with_quota:
            return creds
        copy = with_quota(project)
        if hasattr(creds, "expiry"):
            copy.expiry = creds.expiry
        return copy

    def email(self) -> str | None:
        """The service account's email, else the signed-in person's."""
        import google.auth.exceptions

        from google.agents.cli.auth import get_adc_credentials

        try:
            creds, _ = get_adc_credentials()
        except google.auth.exceptions.GoogleAuthError:
            return None
        account = getattr(creds, "service_account_email", None)
        if account and account != "default":
            return str(account)
        return self.identity().email


class RequestCredentials(LocalCredentials):
    """The team instance's reads: the access token of the person being served.

    Nothing is cached on the object, so two people's requests never share a
    token. With no signed-in person, reads fail; there is no fallback to the
    instance's service account.
    """

    per_request_auth: bool = True

    def identity(self) -> Identity:
        person = current_person()
        if person is None:
            return Identity(ADC_MISSING, notes=("Sign in at /auth/login.",))
        if person.token is None:
            return Identity(
                ADC_MISSING, person.email, ("Sign in at /auth/login to read as you.",)
            )
        return Identity(IAP_USER, person.email)

    def peek_adc(self) -> Any | None:
        """Remote hubs serve per-request tokens, never local disk ADC."""
        return None

    def for_project(self, project: str, *, force_refresh: bool = False) -> Any:
        from google.oauth2.credentials import Credentials as UserCredentials

        del force_refresh
        person = current_person()
        if person is None or person.token is None:
            raise NotSignedInError("Not signed in. Open /auth/login to sign in.")
        creds = UserCredentials(token=person.token).with_quota_project(project)
        if person.expires_at <= time.time():
            # Only a lapsed token gets an expiry: `google.auth` counts a token expired
            # minutes before `expiry` (3m45s in google-auth 2.53) so it can refresh
            # it, and a cookie token has no refresh token but works until then.
            # Set after the copy: `with_quota_project` drops the expiry.
            creds.expiry = datetime.fromtimestamp(person.expires_at, UTC).replace(
                tzinfo=None
            )
        return creds


def _describe_credential_type(creds: Any) -> str:
    """Human-readable label for a non-user ADC object's class."""
    # Lazy import keeps google.auth out of CLI startup.
    from google.auth import compute_engine

    if isinstance(creds, compute_engine.Credentials):
        return "compute/metadata credential"
    name = type(creds).__name__
    if name == "Credentials":
        module = type(creds).__module__
        if module.startswith("google."):
            parts = [p for p in module.split(".") if p != "credentials"]
            label = parts[-1].removesuffix("_credentials").replace("_", " ")
            return f"{label} credential"
        return "non-user credential"
    return name
