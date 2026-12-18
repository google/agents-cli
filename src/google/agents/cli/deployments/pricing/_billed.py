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

"""Narrow reader for BigQuery Cloud Billing export costs (`adk_agent` / `adk_env`)."""

from __future__ import annotations

import datetime
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml

from google.agents.cli.deployments._gcp import (
    BIGQUERY_API_BASE,
    GcpClient,
    GcpHttpError,
)
from google.agents.cli.extension._paths import user_config_root

from ._labels import ADK_AGENT_LABEL, ADK_ENV_LABEL
from ._types import VERTEX_AI_SERVICE_ID

BILLING_EXPORT_ENV = "AGENTS_CLI_BILLING_EXPORT"
DEFAULT_BILLING_MAX_BYTES_BILLED = 10 * 1024 * 1024 * 1024
_QUERY_TIMEOUT_MS = 20_000
_ALIGNED_ABS_USD = 0.01
_ALIGNED_REL_TOL = 0.10

_PROJECT_RE = re.compile(r"^[a-z0-9][a-z0-9.:-]{1,127}$")
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,1023}$")


ReconciliationStatus = Literal[
    "aligned",
    "underestimated",
    "overestimated",
    "unattributed",
    "unavailable",
]


@dataclass(frozen=True)
class BilledAgentCost:
    """Billed Vertex AI spend attributed to one `(project, adk_agent, adk_env)`."""

    agent: str
    env: str | None
    project: str
    gross_usd: float
    credits_usd: float
    net_usd: float
    currency: str
    top_skus: tuple[tuple[str, float], ...] = ()


@dataclass(frozen=True)
class BilledProjectSummary:
    """Project-level Vertex AI spend separating attributed and unattributed costs."""

    project: str
    gross_usd: float
    credits_usd: float
    net_usd: float
    attributed_gross_usd: float
    attributed_net_usd: float
    unattributed_gross_usd: float
    unattributed_net_usd: float
    currency: str


@dataclass(frozen=True)
class BilledCostReport:
    """Result returned by `BilledCostReader.query` over Cloud Billing BQ export."""

    table: str
    start: datetime.datetime
    until: datetime.datetime
    currency: str
    by_agent: tuple[BilledAgentCost, ...]
    by_project: tuple[BilledProjectSummary, ...]
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class SpendReconciliation:
    """Comparison between estimated trace spend and Cloud Billing export spend."""

    estimated_usd: float | None
    billed_usd: float | None
    variance_usd: float | None
    variance_pct: float | None
    status: ReconciliationStatus
    caveat: str


def _parse_billing_table_spec(raw: Any) -> tuple[str, str, str] | None:
    if not isinstance(raw, str):
        return None
    spec = raw.strip()
    if not spec:
        return None
    if spec.startswith("bq://"):
        spec = spec[5:]
    spec = spec.strip("/")
    parts = spec.split(".")
    if len(parts) != 3:
        raise ValueError(
            f"Invalid billing export table {raw!r}; expected `[bq://]project.dataset.table`."
        )
    project, dataset, table = (p.strip().strip("`") for p in parts)
    if (
        not _PROJECT_RE.fullmatch(project)
        or not _IDENT_RE.fullmatch(dataset)
        or not _IDENT_RE.fullmatch(table)
    ):
        raise ValueError(f"Invalid billing export table identifiers in {raw!r}.")
    return project, dataset, table


def resolve_billing_export_table(
    *,
    override: str | None = None,
    user_config_dir: Path | None = None,
) -> tuple[str, str, str] | None:
    """Resolve explicit Cloud Billing BQ export table `(project, dataset, table)`.

    Reads `override`, then `AGENTS_CLI_BILLING_EXPORT`, then `hub.yaml`
    (`billing_export` or `pricing.billing_export`). Never guesses datasets.
    """
    if override is not None and override.strip():
        return _parse_billing_table_spec(override)
    env_spec = os.environ.get(BILLING_EXPORT_ENV, "").strip()
    if env_spec:
        return _parse_billing_table_spec(env_spec)
    cfg_dir = user_config_dir or user_config_root()
    hub_yaml = cfg_dir / "hub.yaml"
    if not hub_yaml.is_file():
        return None
    try:
        loaded = yaml.safe_load(hub_yaml.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return None
    if not isinstance(loaded, Mapping):
        return None
    raw = loaded.get("billing_export")
    if raw is None and isinstance(loaded.get("pricing"), Mapping):
        raw = loaded["pricing"].get("billing_export")
    return _parse_billing_table_spec(raw)


def _iso_utc(dt: datetime.datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.UTC)
    return dt.astimezone(datetime.UTC).isoformat().replace("+00:00", "Z")


def _safe_float(value: Any) -> float:
    if value is None or isinstance(value, bool):
        return 0.0
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return 0.0
    return parsed


def _optional_str(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned or None


def _parse_bq_rows(resp: Mapping[str, Any]) -> list[dict[str, Any]]:
    schema = resp.get("schema")
    fields = schema.get("fields") if isinstance(schema, Mapping) else None
    if not isinstance(fields, list):
        return []
    names = [str(f.get("name") or "") for f in fields if isinstance(f, Mapping)]
    raw_rows = resp.get("rows")
    if not isinstance(raw_rows, list):
        return []
    parsed: list[dict[str, Any]] = []
    for row in raw_rows:
        if not isinstance(row, Mapping):
            continue
        cells = row.get("f")
        if not isinstance(cells, list):
            continue
        item: dict[str, Any] = {}
        for idx, name in enumerate(names):
            if idx < len(cells) and isinstance(cells[idx], Mapping):
                item[name] = cells[idx].get("v")
        parsed.append(item)
    return parsed


_BILLED_COST_SQL = f"""\
SELECT
  project.id AS project_id,
  (
    SELECT l.value
    FROM UNNEST(labels) AS l
    WHERE l.key = '{ADK_AGENT_LABEL}'
    LIMIT 1
  ) AS adk_agent,
  (
    SELECT l.value
    FROM UNNEST(labels) AS l
    WHERE l.key = '{ADK_ENV_LABEL}'
    LIMIT 1
  ) AS adk_env,
  COALESCE(currency, 'USD') AS currency,
  COALESCE(sku.description, sku.id, '') AS sku_desc,
  SUM(COALESCE(cost, 0.0)) AS gross_usd,
  SUM(
    IFNULL((SELECT SUM(c.amount) FROM UNNEST(credits) AS c), 0.0)
  ) AS credits_usd
FROM `{{project}}.{{dataset}}.{{table}}`
WHERE usage_start_time >= @start_ts
  AND usage_start_time < @end_ts
  AND service.id = @service_id
  AND project.id IN UNNEST(@project_ids)
GROUP BY project_id, adk_agent, adk_env, currency, sku_desc"""


class BilledCostReader:
    """Reads labeled Vertex AI billed costs from a Cloud Billing BQ export table."""

    def query(
        self,
        client: GcpClient,
        *,
        billing_project: str,
        table: tuple[str, str, str],
        project_ids: Sequence[str],
        start: datetime.datetime,
        until: datetime.datetime,
        service_id: str = VERTEX_AI_SERVICE_ID,
        max_bytes_billed: int = DEFAULT_BILLING_MAX_BYTES_BILLED,
        notes: list[str] | None = None,
    ) -> BilledCostReport | None:
        out_notes = notes if notes is not None else []
        clean_projects = sorted(
            {p.strip() for p in project_ids if isinstance(p, str) and p.strip()}
        )
        if not clean_projects:
            out_notes.append("No Google Cloud projects supplied for billing query.")
            return None
        bq_project, dataset, table_name = table
        table_ref = f"{bq_project}.{dataset}.{table_name}"
        location = self._dataset_location(
            client,
            billing_project=billing_project,
            bq_project=bq_project,
            dataset=dataset,
            notes=out_notes,
        )
        if location is None:
            return None

        sql = _BILLED_COST_SQL.format(
            project=bq_project, dataset=dataset, table=table_name
        )
        body: dict[str, Any] = {
            "query": sql,
            "useLegacySql": False,
            "parameterMode": "NAMED",
            "maximumBytesBilled": str(max_bytes_billed),
            "timeoutMs": _QUERY_TIMEOUT_MS,
            "location": location,
            "queryParameters": [
                {
                    "name": "start_ts",
                    "parameterType": {"type": "TIMESTAMP"},
                    "parameterValue": {"value": _iso_utc(start)},
                },
                {
                    "name": "end_ts",
                    "parameterType": {"type": "TIMESTAMP"},
                    "parameterValue": {"value": _iso_utc(until)},
                },
                {
                    "name": "service_id",
                    "parameterType": {"type": "STRING"},
                    "parameterValue": {"value": service_id},
                },
                {
                    "name": "project_ids",
                    "parameterType": {
                        "type": "ARRAY",
                        "arrayType": {"type": "STRING"},
                    },
                    "parameterValue": {
                        "arrayValues": [{"value": p} for p in clean_projects]
                    },
                },
            ],
        }
        url = f"{BIGQUERY_API_BASE}/projects/{billing_project}/queries"
        try:
            resp = client.post_json(billing_project, url, json_body=body)
        except GcpHttpError as exc:
            out_notes.append(self._format_http_error(exc, billing_project, table_ref))
            return None

        if not isinstance(resp, Mapping):
            out_notes.append(f"Unexpected BigQuery response reading `{table_ref}`.")
            return None
        if resp.get("jobComplete") is False:
            out_notes.append(f"BigQuery billing query on `{table_ref}` timed out.")
            return None

        rows = _parse_bq_rows(resp)
        return self._fold_rows(
            table_ref=table_ref,
            start=start,
            until=until,
            rows=rows,
            notes=out_notes,
        )

    @staticmethod
    def _dataset_location(
        client: GcpClient,
        *,
        billing_project: str,
        bq_project: str,
        dataset: str,
        notes: list[str],
    ) -> str | None:
        url = f"{BIGQUERY_API_BASE}/projects/{bq_project}/datasets/{dataset}"
        try:
            meta = client.get_json(billing_project, url)
        except GcpHttpError as exc:
            notes.append(
                BilledCostReader._format_http_error(
                    exc, billing_project, f"{bq_project}.{dataset}"
                )
            )
            return None
        if isinstance(meta, Mapping) and isinstance(meta.get("location"), str):
            loc = meta["location"].strip()
            if loc:
                return loc
        return "US"

    @staticmethod
    def _format_http_error(
        exc: GcpHttpError, billing_project: str, target_ref: str
    ) -> str:
        if exc.status_code == 401:
            return (
                f"Not signed in to read Cloud Billing export `{target_ref}` as "
                f"project '{billing_project}'."
            )
        if exc.status_code == 403:
            return (
                f"Access denied reading Cloud Billing export `{target_ref}` "
                "(grant roles/bigquery.jobUser and roles/bigquery.dataViewer)."
            )
        if exc.status_code == 404:
            return f"Cloud Billing export `{target_ref}` was not found."
        return f"Cloud Billing export query failed for `{target_ref}` ({exc.message})."

    @staticmethod
    def _fold_rows(
        *,
        table_ref: str,
        start: datetime.datetime,
        until: datetime.datetime,
        rows: Sequence[Mapping[str, Any]],
        notes: list[str],
    ) -> BilledCostReport:
        agent_totals: dict[tuple[str, str | None, str, str], list[float]] = {}
        agent_skus: dict[tuple[str, str | None, str, str], dict[str, float]] = {}
        proj_totals: dict[tuple[str, str], list[float]] = {}
        currencies: set[str] = set()

        for row in rows:
            project_id = _optional_str(row.get("project_id")) or "unknown"
            agent = _optional_str(row.get("adk_agent"))
            env = _optional_str(row.get("adk_env"))
            currency = _optional_str(row.get("currency")) or "USD"
            sku_desc = _optional_str(row.get("sku_desc")) or "Vertex AI"
            gross = _safe_float(row.get("gross_usd"))
            credits = _safe_float(row.get("credits_usd"))
            net = gross + credits
            currencies.add(currency)

            p_acc = proj_totals.setdefault(
                (project_id, currency), [0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
            )
            p_acc[0] += gross
            p_acc[1] += credits
            p_acc[2] += net
            if agent is not None:
                p_acc[3] += gross
                p_acc[4] += net
                a_key = (project_id, env, agent, currency)
                a_acc = agent_totals.setdefault(a_key, [0.0, 0.0, 0.0])
                a_acc[0] += gross
                a_acc[1] += credits
                a_acc[2] += net
                if sku_desc:
                    sku_map = agent_skus.setdefault(a_key, {})
                    sku_map[sku_desc] = sku_map.get(sku_desc, 0.0) + net
            else:
                p_acc[5] += gross

        if len(currencies) > 1:
            notes.append(
                f"Billing export contains multiple currencies ({', '.join(sorted(currencies))})."
            )
        report_currency = (
            next(iter(currencies))
            if len(currencies) == 1
            else ("USD" if not currencies else "MIXED")
        )

        by_agent: list[BilledAgentCost] = []
        for (project_id, env, agent, currency), (
            gross,
            credits,
            net,
        ) in agent_totals.items():
            skus_sorted = sorted(
                agent_skus.get((project_id, env, agent, currency), {}).items(),
                key=lambda kv: (-abs(kv[1]), kv[0]),
            )
            by_agent.append(
                BilledAgentCost(
                    agent=agent,
                    env=env,
                    project=project_id,
                    gross_usd=round(gross, 6),
                    credits_usd=round(credits, 6),
                    net_usd=round(net, 6),
                    currency=currency,
                    top_skus=tuple((k, round(v, 6)) for k, v in skus_sorted[:5]),
                )
            )
        by_agent.sort(
            key=lambda item: (-item.net_usd, item.project, item.agent, item.env or "")
        )

        by_project: list[BilledProjectSummary] = []
        for (project_id, currency), acc in sorted(proj_totals.items()):
            gross, credits, net, attr_gross, attr_net, unattr_gross = acc
            unattr_net = net - attr_net
            by_project.append(
                BilledProjectSummary(
                    project=project_id,
                    gross_usd=round(gross, 6),
                    credits_usd=round(credits, 6),
                    net_usd=round(net, 6),
                    attributed_gross_usd=round(attr_gross, 6),
                    attributed_net_usd=round(attr_net, 6),
                    unattributed_gross_usd=round(unattr_gross, 6),
                    unattributed_net_usd=round(unattr_net, 6),
                    currency=currency,
                )
            )

        return BilledCostReport(
            table=table_ref,
            start=start,
            until=until,
            currency=report_currency,
            by_agent=tuple(by_agent),
            by_project=tuple(by_project),
            notes=tuple(dict.fromkeys(notes)),
        )


def reconcile_spend(
    estimated_usd: float | None,
    billed_usd: float | None,
    *,
    attributed: bool = True,
) -> SpendReconciliation:
    """Compare catalog-estimated spend against Cloud Billing export spend."""
    if not attributed:
        return SpendReconciliation(
            estimated_usd=estimated_usd,
            billed_usd=billed_usd,
            variance_usd=None,
            variance_pct=None,
            status="unattributed",
            caveat="Project billing lacks matching `adk_agent` request labels.",
        )
    if estimated_usd is None or billed_usd is None:
        return SpendReconciliation(
            estimated_usd=estimated_usd,
            billed_usd=billed_usd,
            variance_usd=None,
            variance_pct=None,
            status="unavailable",
            caveat="Cannot reconcile until both estimated and billed spend are available.",
        )

    variance = round(estimated_usd - billed_usd, 6)
    abs_billed = abs(billed_usd)
    if abs_billed > 1e-9:
        variance_pct: float | None = round((variance / abs_billed) * 100.0, 2)
    elif abs(estimated_usd) <= 1e-9:
        variance_pct = 0.0
    else:
        variance_pct = None

    tol = max(_ALIGNED_ABS_USD, _ALIGNED_REL_TOL * abs_billed)
    if abs(variance) <= tol:
        return SpendReconciliation(
            estimated_usd=estimated_usd,
            billed_usd=billed_usd,
            variance_usd=variance,
            variance_pct=variance_pct,
            status="aligned",
            caveat="Estimated spend aligns with billed export within tolerance.",
        )
    if variance > 0:
        return SpendReconciliation(
            estimated_usd=estimated_usd,
            billed_usd=billed_usd,
            variance_usd=variance,
            variance_pct=variance_pct,
            status="overestimated",
            caveat="Estimated list-price spend exceeds net billed spend (discounts/credits may apply).",
        )
    return SpendReconciliation(
        estimated_usd=estimated_usd,
        billed_usd=billed_usd,
        variance_usd=variance,
        variance_pct=variance_pct,
        status="underestimated",
        caveat="Net billed spend exceeds estimated spend (check non-trace calls or unpriced models).",
    )
