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

"""BigQuery objects behind the BigQuery analytics writer, created by the deployer.

`agents-cli deploy` creates the dataset `<agent>_telemetry`, the `agent_events` table
and the `trajectory_summaries` view from the SQL the template ships, then adds the
agent's runtime identity to the dataset's access list as WRITER. It never edits project
IAM. Everything is check-then-create, so a second deploy changes nothing. A step the
deployer may not take is reported, never raised: the deploy still finishes.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import click

BIGQUERY_API = "https://bigquery.googleapis.com/bigquery/v2"
ANALYTICS_ENABLED_ENV = "BQ_ANALYTICS"
DATASET_ENV = "BQ_ANALYTICS_DATASET_ID"
# The plugin's table first, then the 1:1 ATIF-E view, then the summary MV over it.
OBJECTS = ("agent_events", "atif_events", "trajectory_summaries")
_MV_OBJECTS = frozenset({"trajectory_summaries"})
SQL_DIR = (
    Path(__file__).resolve().parents[1]
    / "scaffold/agents/adk_python/app/app_utils/bq_analytics"
)
_PLUGIN_RE = re.compile(r"\bBigQueryAgentAnalyticsPlugin\s*\(")
_OPT_IN_ENV_RE = re.compile(r"""["']BQ_ANALYTICS["']""")
_QUERY_WAIT_SECONDS = 120


def dataset_name(agent: str) -> str:
    """`<agent>_telemetry`, the default dataset name used when provisioning telemetry."""
    safe = re.sub(r"[^a-zA-Z0-9_]", "_", agent).strip("_") or "agent"
    if safe[0].isdigit():
        safe = f"a_{safe}"
    return f"{safe}_telemetry"


def uses_bq_analytics(agent_directory: str | Path) -> bool:
    """Whether the agent source attaches the BigQuery Agent Analytics plugin.

    The plugin call in the agent's code is the one signal every project with
    the writer has, including those scaffolded before the manifest could say so. Comment
    lines and hidden or cache folders (`.venv`) do not count.
    """
    return _scan_bq_plugin(agent_directory)[0]


def uses_legacy_bq_analytics(agent_directory: str | Path) -> bool:
    """Whether the agent source has an un-upgraded 1.x BQAA plugin (no `BQ_ANALYTICS` gate).

    2.0 `adk_python` scaffolds include a dormant `BigQueryAgentAnalyticsPlugin` hook
    gated on `BQ_ANALYTICS=on`. Only pre-2.0 repos that attach the plugin unconditionally
    (without reading `BQ_ANALYTICS`) should default to enabled on `deploy` when the
    manifest has no `observability` entry.
    """
    has_plugin, has_opt_in_gate = _scan_bq_plugin(agent_directory)
    return has_plugin and not has_opt_in_gate


def _scan_bq_plugin(agent_directory: str | Path) -> tuple[bool, bool]:
    root = Path(agent_directory)
    if not root.exists():
        return False, False
    has_plugin = False
    has_opt_in_gate = False
    for path in root.rglob("*.py"):
        parts = path.relative_to(root).parts[:-1]
        if any(p.startswith(".") or p == "__pycache__" for p in parts):
            continue
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            continue
        code = "\n".join(line for line in lines if not line.lstrip().startswith("#"))
        if _PLUGIN_RE.search(code):
            has_plugin = True
        if _OPT_IN_ENV_RE.search(code):
            has_opt_in_gate = True
    return has_plugin, has_opt_in_gate


_DATASET_RE = re.compile(r"[A-Za-z0-9_]{1,1024}")
_PROJECT_RE = re.compile(r"[A-Za-z0-9_.:-]{1,200}")


def valid_dataset_id(name: str) -> bool:
    """A BigQuery dataset id; also what is safe to put between backticks in DDL."""
    return bool(_DATASET_RE.fullmatch(name))


class BigQueryError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class BigQueryApi(Protocol):
    """The calls provisioning needs; tests pass a fake."""

    def get_dataset(self, project: str, dataset: str) -> dict[str, Any] | None: ...

    def create_dataset(
        self, project: str, dataset: str, location: str
    ) -> dict[str, Any]: ...

    def set_access(
        self,
        project: str,
        dataset: str,
        access: list[dict[str, Any]],
        etag: str | None,
    ) -> None: ...

    def run_ddl(self, project: str, sql: str, location: str) -> None: ...

    def get_table(
        self, project: str, dataset: str, table: str
    ) -> dict[str, Any] | None: ...

    def set_clustering(
        self, project: str, dataset: str, table: str, fields: list[str]
    ) -> None: ...


class BigQueryRest:
    """`BigQueryApi` over the REST API with the caller's Google credentials."""

    def __init__(self, token: str | None = None) -> None:
        self._token = token

    def _headers(self) -> dict[str, str]:
        if self._token is None:
            from google.agents.cli.auth import get_access_token

            self._token = get_access_token()
        return {"Authorization": f"Bearer {self._token}"}

    def _call(
        self, method: str, url: str, *, ok_404: bool = False, **kw: Any
    ) -> dict[str, Any] | None:
        import requests  # lazy: `deployments` imports this module and keeps startup light

        headers = {**self._headers(), **kw.pop("headers", {})}
        resp = requests.request(method, url, headers=headers, timeout=60, **kw)
        if resp.status_code == 404 and ok_404:
            return None
        if resp.status_code >= 400:
            try:
                message = resp.json()["error"]["message"]
            except (ValueError, KeyError, TypeError):
                message = resp.text[:200]
            raise BigQueryError(resp.status_code, message)
        return resp.json() if resp.content else {}

    def get_dataset(self, project: str, dataset: str) -> dict[str, Any] | None:
        url = f"{BIGQUERY_API}/projects/{project}/datasets/{dataset}"
        return self._call("GET", url, ok_404=True)

    def create_dataset(self, project: str, dataset: str, location: str) -> dict[str, Any]:
        body = {
            "datasetReference": {"projectId": project, "datasetId": dataset},
            "location": location,
        }
        url = f"{BIGQUERY_API}/projects/{project}/datasets"
        return self._call("POST", url, json=body) or {}

    def set_access(
        self,
        project: str,
        dataset: str,
        access: list[dict[str, Any]],
        etag: str | None,
    ) -> None:
        # If-Match: a concurrent edit of the access list fails instead of being overwritten.
        headers = {"If-Match": etag} if etag else {}
        url = f"{BIGQUERY_API}/projects/{project}/datasets/{dataset}"
        self._call("PATCH", url, json={"access": access}, headers=headers)

    def get_table(self, project: str, dataset: str, table: str) -> dict[str, Any] | None:
        url = f"{BIGQUERY_API}/projects/{project}/datasets/{dataset}/tables/{table}"
        return self._call("GET", url, ok_404=True)

    def set_clustering(
        self, project: str, dataset: str, table: str, fields: list[str]
    ) -> None:
        # Safe while the table is written: only rows written later are clustered this way.
        url = f"{BIGQUERY_API}/projects/{project}/datasets/{dataset}/tables/{table}"
        self._call("PATCH", url, json={"clustering": {"fields": fields}})

    def run_ddl(self, project: str, sql: str, location: str) -> None:
        body = {
            "query": sql,
            "useLegacySql": False,
            "location": location,
            "timeoutMs": 30000,
        }
        url = f"{BIGQUERY_API}/projects/{project}/queries"
        result = self._call("POST", url, json=body) or {}
        job = result.get("jobReference", {})
        deadline = time.monotonic() + _QUERY_WAIT_SECONDS
        while not result.get("jobComplete", True):
            if time.monotonic() > deadline:
                raise BigQueryError(504, "the DDL did not finish in time")
            result = (
                self._call(
                    "GET",
                    f"{url}/{job['jobId']}",
                    params={
                        "location": job.get("location", location),
                        "timeoutMs": 30000,
                    },
                )
                or {}
            )


SESSION_CLUSTERING = ["session_id", "timestamp"]
# BigQuery REST `tables.get` returns `maxStaleness` in canonical "Y-M D H:M:S" form.
MV_MAX_STALENESS = "0-0 0 0:30:0"
MV_MAX_STALENESS_SQL = "INTERVAL 30 MINUTE"


@dataclass
class Outcome:
    """What a provisioning pass could not do: step name -> why."""

    problems: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.problems


def _why(exc: Exception) -> str:
    if isinstance(exc, BigQueryError):
        kind = "denied" if exc.status in (401, 403) else "failed"
        return f"{kind}: {exc}"
    return f"failed: {type(exc).__name__}: {exc}"


def render_sql(name: str, project: str, dataset: str) -> str:
    sql = (SQL_DIR / f"{name}.sql").read_text(encoding="utf-8")
    return sql.replace("${project_id}", project).replace("${dataset_id}", dataset)


def _is_legacy_agent_events_mv(meta: Mapping[str, Any] | None) -> bool:
    """True when an existing `trajectory_summaries` MV still queries `agent_events` directly."""
    if not isinstance(meta, Mapping):
        return False
    mv = meta.get("materializedView")
    query = mv.get("query") if isinstance(mv, Mapping) else None
    return (
        isinstance(query, str) and "agent_events" in query and "atif_events" not in query
    )


def provision_objects(
    api: BigQueryApi,
    *,
    project: str,
    dataset: str,
    location: str,
) -> Outcome:
    """Create the dataset, `agent_events`, `atif_events`, and `trajectory_summaries` if missing."""
    out = Outcome()
    if not valid_dataset_id(dataset) or not _PROJECT_RE.fullmatch(project):
        out.problems["dataset"] = f"failed: {dataset!r} is not a valid dataset id"
        return out
    try:
        existing = api.get_dataset(project, dataset)
        if existing is None:
            existing = api.create_dataset(project, dataset, location)
    except Exception as e:
        out.problems["dataset"] = _why(e)
        return out
    # The DDL must run where the dataset is, which is not always where we would put it.
    ddl_location = existing.get("location") or location
    for name in OBJECTS:
        try:
            existing_mv = (
                api.get_table(project, dataset, name) if name in _MV_OBJECTS else None
            )
            if name in _MV_OBJECTS and _is_legacy_agent_events_mv(existing_mv):
                api.run_ddl(
                    project,
                    f"DROP MATERIALIZED VIEW IF EXISTS `{project}.{dataset}.{name}`",
                    ddl_location,
                )
                existing_mv = None
            api.run_ddl(project, render_sql(name, project, dataset), ddl_location)
            if (
                existing_mv is not None
                and existing_mv.get("type") in (None, "MATERIALIZED_VIEW")
                and existing_mv.get("maxStaleness") != MV_MAX_STALENESS
            ):
                api.run_ddl(
                    project,
                    f"ALTER MATERIALIZED VIEW `{project}.{dataset}.{name}` "
                    f"SET OPTIONS (max_staleness = {MV_MAX_STALENESS_SQL})",
                    ddl_location,
                )
        except Exception as e:
            out.problems[name] = _why(e)
            if name in ("agent_events", "atif_events"):
                break  # downstream views read the table/view that failed
    return out


PLUGIN_CLUSTERING = ["event_type", "agent", "user_id"]


def ensure_clustering(
    api: BigQueryApi, *, project: str, dataset: str, table: str = "agent_events"
) -> tuple[Outcome, str]:
    """Move `table` to session clustering in place, only from none or the plugin default.

    Returns the outcome and "switched", "other" (a clustering someone chose, left alone)
    or "". A missing table is left to `provision_objects`. A failure is a problem.
    """
    out = Outcome()
    try:
        current = api.get_table(project, dataset, table)
        if current is None:
            return out, ""
        have = (current.get("clustering") or {}).get("fields") or []
        if have == SESSION_CLUSTERING:
            return out, ""
        if have and have != PLUGIN_CLUSTERING:
            return out, "other"
        api.set_clustering(project, dataset, table, SESSION_CLUSTERING)
        return out, "switched"
    except Exception as e:
        out.problems["clustering"] = _why(e)
        return out, ""


_MEMBER_KINDS = ("serviceAccount", "user")


def access_entry(member: str) -> dict[str, str]:
    """A WRITER access-list entry for `serviceAccount:x@y`, `user:x@y`, `group:x@y`, `principal://...` or an email."""
    if member.startswith(("principal://", "principalSet://")):
        return {"role": "WRITER", "iamMember": member}
    kind, _, rest = member.partition(":")
    if kind == "group":
        return {"role": "WRITER", "groupByEmail": rest}
    return {"role": "WRITER", "userByEmail": rest if kind in _MEMBER_KINDS else member}


def _same_member(entry: Mapping[str, Any], wanted: Mapping[str, str]) -> bool:
    return any(
        str(entry.get(k, "")).lower() == v.lower()
        for k, v in wanted.items()
        if k != "role"
    )


def grant_writer(api: BigQueryApi, *, project: str, dataset: str, member: str) -> Outcome:
    """Make `member` a WRITER of the dataset: add it, or raise a READER entry, once."""
    out = Outcome()
    wanted = access_entry(member)
    for attempt in (1, 2):
        try:
            current = api.get_dataset(project, dataset)
            if current is None:
                out.problems["access"] = "failed: the dataset does not exist"
                return out
            access = [dict(e) for e in current.get("access", [])]
            mine = [e for e in access if _same_member(e, wanted)]
            if any(e.get("role") in ("WRITER", "OWNER") for e in mine):
                return out
            if mine:  # a READER entry becomes the WRITER one, not a second entry
                for e in mine:
                    e["role"] = "WRITER"
            else:
                access.append(wanted)
            api.set_access(project, dataset, access, current.get("etag"))
            return out
        except BigQueryError as e:
            # 412: the access list changed since we read it; read it again once.
            if e.status == 412 and attempt == 1:
                continue
            out.problems["access"] = _why(e)
            return out
        except Exception as e:
            out.problems["access"] = _why(e)
            return out
    return out


def setup_command(
    *,
    agent: str,
    project: str,
    region: str,
    writers: list[str],
    dataset: str | None = None,
) -> str:
    """The command for someone with BigQuery rights to finish what a deploy could not."""
    parts = [
        "agents-cli observability enable",
        "--provision-only",
        f"--agent {agent}",
        f"--project {project}",
        f"--region {region}",
    ]
    if dataset and dataset != dataset_name(agent):
        parts.append(f"--dataset {dataset}")
    parts += [f"--writer {w}" for w in writers]
    return " ".join(parts)


ADMIN_ROLES = (
    "roles/bigquery.dataOwner on the dataset or project and roles/bigquery.jobUser "
    "on the project"
)


def _what(outcome: Outcome) -> str:
    return ", ".join(f"{k} ({v})" for k, v in outcome.problems.items())


def missing_line(outcome: Outcome, *, project: str, dataset: str, command: str) -> str:
    """One line naming what is missing and the command that fixes it."""
    tail = (
        "The agent is unaffected; Traces reads Cloud Trace until setup finishes "
        "and you re-run deploy or `agents-cli hub add`. "
        if "dataset" in outcome.problems
        else "The agent is unaffected. "
    )
    return (
        f"BigQuery telemetry for {project}.{dataset} is incomplete: {_what(outcome)}. "
        f"{tail}"
        f"Someone with BigQuery admin on {project} can run: {command}"
    )


def needs_line(outcome: Outcome, *, project: str, dataset: str) -> str:
    """For `telemetry setup`, which is the fix itself: name the roles it needs."""
    return (
        f"BigQuery telemetry for {project}.{dataset} is incomplete: {_what(outcome)}. "
        f"Run this as someone holding {ADMIN_ROLES}."
    )


@dataclass
class DeployTelemetry:
    """The telemetry step of one deploy: `prepare` before it, `finish` after it.

    Neither raises: whatever goes wrong is a problem to report, not a failed deploy.
    """

    api: BigQueryApi
    project: str
    region: str
    agent: str
    dataset: str
    # `hub add` and `telemetry setup` also move an old table to session clustering.
    cluster: bool = False
    err: bool = False
    outcome: Outcome = field(default_factory=Outcome)

    def prepare(self) -> None:
        click.echo(
            f"\n📊 BigQuery telemetry: {self.project}.{self.dataset}", err=self.err
        )
        try:
            self.outcome = provision_objects(
                self.api,
                project=self.project,
                dataset=self.dataset,
                location=self.region,
            )
        except Exception as e:  # provision_objects reports its own; this is the last net
            self.outcome = Outcome({"dataset": _why(e)})
        if self.cluster and "dataset" not in self.outcome.problems:
            fixed, status = ensure_clustering(
                self.api,
                project=self.project,
                dataset=self.dataset,
            )
            self.outcome.problems.update(fixed.problems)
            if status == "switched":
                click.echo(
                    "  Switched agent_events to session clustering (new rows only).",
                    err=self.err,
                )
            elif status == "other":
                click.echo(
                    "  agent_events has its own clustering, so it was left as it is. "
                    "Traces still reads it; to use session clustering run: bq update "
                    f"--clustering_fields=session_id,timestamp "
                    f"{self.project}:{self.dataset}.agent_events",
                    err=self.err,
                )

    def finish(
        self, writer: str | Callable[[], str | None] | None, *, admin: bool = False
    ) -> Outcome:
        """Let `writer` write to the dataset, then say what is done or missing.

        `writer` may be a function that looks the identity up; its failure is a problem
        like any other. `admin` is `telemetry setup`: it points at roles, not at itself,
        and having no writer is not a problem.
        """
        problems = dict(self.outcome.problems)
        try:
            member = writer if isinstance(writer, str | None) else writer()
            if "dataset" not in problems:
                if member:
                    problems.update(
                        grant_writer(
                            self.api,
                            project=self.project,
                            dataset=self.dataset,
                            member=member,
                        ).problems
                    )
                elif not admin:
                    problems["access"] = "skipped: the runtime identity is not known yet"
        except Exception as e:
            member = None
            problems["access"] = _why(e)
        result = Outcome(problems)
        if result.ok and member:
            click.echo(f"✅ BigQuery telemetry ready for {member}", err=self.err)
        elif result.ok:
            click.echo(
                "✅ BigQuery telemetry objects exist; no --writer was given, so no "
                "identity was granted write access.",
                err=self.err,
            )
        elif admin:
            click.secho(
                needs_line(result, project=self.project, dataset=self.dataset),
                fg="red",
                err=self.err,
            )
        else:
            command = setup_command(
                agent=self.agent,
                project=self.project,
                region=self.region,
                writers=[member] if member else [],
                dataset=self.dataset,
            )
            click.secho(
                missing_line(
                    result, project=self.project, dataset=self.dataset, command=command
                ),
                fg="yellow",
                err=self.err,
            )
        return result
