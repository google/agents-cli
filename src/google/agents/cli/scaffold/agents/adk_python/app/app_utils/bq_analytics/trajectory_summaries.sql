-- Copyright 2026 Google LLC
--
-- Licensed under the Apache License, Version 2.0 (the "License");
-- you may not use this file except in compliance with the License.
-- You may obtain a copy of the License at
--
--     https://www.apache.org/licenses/LICENSE-2.0
--
-- Unless required by applicable law or agreed to in writing, software
-- distributed under the License is distributed on an "AS IS" BASIS,
-- WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
-- See the License for the specific language governing permissions and
-- limitations under the License.

-- Incremental MV over the 1:1 ATIF-E View (`atif_events`): one row per session per day,
-- for the Traces list and charts. `agents-cli deploy` runs this file as the deployer, and
-- the agent runs it at startup if the view is missing. ${project_id} and ${dataset_id} are
-- replaced before it runs.
--
-- Built directly on `atif_events` (RFC 0004 `EventRecord`) so ACC reads ATIF-E rather than
-- ADK-specific `agent_events` columns; if BQAA emits ATIF-E natively later, only the View
-- drops away. `max_staleness` keeps overview queries on the MV snapshot instead of scanning
-- unrefreshed base-table deltas (#2295); `refresh_interval_minutes = 5` is best-effort,
-- bounded at 30 minutes by `max_staleness`.
CREATE MATERIALIZED VIEW IF NOT EXISTS `${project_id}.${dataset_id}.trajectory_summaries`
PARTITION BY TIMESTAMP_TRUNC(day, DAY)
CLUSTER BY session_id
OPTIONS (
  enable_refresh = true,
  refresh_interval_minutes = 5,
  max_staleness = INTERVAL 30 MINUTE
)
AS
SELECT
  TIMESTAMP_TRUNC(timestamp, DAY) AS day,
  session_id,
  MIN(timestamp) AS started,
  MAX(timestamp) AS ended,
  COUNTIF(event.step.source = 'user') AS turns,
  COUNTIF(event.step.source IN ('user', 'agent')) AS approx_steps,
  COUNTIF(event.step.error IS NOT NULL OR event.action.errored = TRUE) AS errors,
  MIN(event.trajectory.agent.name) AS agent,
  MIN(user_id) AS user_id,
  MIN_BY(
    event.trajectory.agent.model.name,
    IF(event.trajectory.agent.model.name IS NOT NULL, timestamp, NULL)
  ) AS model,
  SUM(IFNULL(event.step.metrics.input_tokens, 0)) AS in_tokens,
  SUM(IFNULL(event.step.metrics.output_tokens, 0)) AS out_tokens,
  MIN_BY(
    SUBSTR(event.step.content[SAFE_OFFSET(0)].text, 1, 300),
    IF(event.step.source = 'user', timestamp, NULL)
  ) AS title
FROM `${project_id}.${dataset_id}.atif_events`
WHERE session_id IS NOT NULL
GROUP BY day, session_id;
