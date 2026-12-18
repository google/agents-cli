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

-- 1:1 ATIF-E (RFC 0004 `EventRecord`) logical View over `agent_events`.
-- Strictly 1:1 (no window functions, joins, or ARRAY_AGG) with top-level `timestamp` passed
-- through unmodified so the partitioned incremental Materialized View (`trajectory_summaries`)
-- sits directly on top of this View. Uses IF NOT EXISTS so re-deploys do not invalidate
-- `trajectory_summaries`. Each row populates at most one RFC 0004 `oneof payload` branch
-- (`trajectory`, `step`, or `action`).
CREATE VIEW IF NOT EXISTS `${project_id}.${dataset_id}.atif_events`
AS
SELECT
  'event' AS type,
  session_id,
  session_id AS trajectory_id,
  timestamp,
  user_id,
  STRUCT(
    COALESCE(event_id, CONCAT(event_type, ':', COALESCE(span_id, ''), ':', CAST(UNIX_MICROS(timestamp) AS STRING))) AS event_id,
    FORMAT_TIMESTAMP('%Y-%m-%dT%H:%M:%E6SZ', timestamp) AS timestamp,
    IF(event_type IN ('LLM_REQUEST', 'LLM_RESPONSE', 'LLM_ERROR'), span_id, NULL) AS response_id,
    -- Payload branch 1: `trajectory` patch (agent / model / principal metadata)
    IF(
      event_type IN ('AGENT_STARTING', 'LLM_REQUEST'),
      STRUCT(
        STRUCT(
          COALESCE(JSON_VALUE(attributes, '$.root_agent_name'), agent, 'unknown') AS name,
          IF(
            COALESCE(NULLIF(JSON_VALUE(attributes, '$.model_version'), ''), NULLIF(JSON_VALUE(attributes, '$.model'), '')) IS NOT NULL,
            STRUCT(COALESCE(NULLIF(JSON_VALUE(attributes, '$.model_version'), ''), NULLIF(JSON_VALUE(attributes, '$.model'), '')) AS name),
            NULL
          ) AS model
        ) AS agent,
        IF(user_id IS NOT NULL, STRUCT(user_id AS id), NULL) AS principal
      ),
      NULL
    ) AS trajectory,
    -- Payload branch 2: `step` (user message, terminal model response, node output, or direct error)
    IF(
      event_type = 'USER_MESSAGE_RECEIVED'
      OR (
        event_type = 'LLM_RESPONSE'
        AND (
          JSON_VALUE(attributes, '$.finish_reason') IS NOT NULL
          OR JSON_VALUE(attributes, '$.cache_type') IS NOT NULL
        )
      )
      OR event_type = 'NODE_OUTPUT'
      OR event_type IN ('LLM_ERROR', 'INVOCATION_ERROR', 'NODE_ERROR', 'AGENT_ERROR'),
      STRUCT(
        CASE
          WHEN event_type = 'USER_MESSAGE_RECEIVED' THEN 'user'
          WHEN event_type = 'INVOCATION_ERROR' THEN 'system'
          ELSE 'agent'
        END AS source,
        agent AS agent_name,
        IF(
          event_type = 'LLM_RESPONSE'
          AND COALESCE(NULLIF(JSON_VALUE(attributes, '$.model_version'), ''), NULLIF(JSON_VALUE(attributes, '$.model'), '')) IS NOT NULL,
          STRUCT(COALESCE(NULLIF(JSON_VALUE(attributes, '$.model_version'), ''), NULLIF(JSON_VALUE(attributes, '$.model'), '')) AS name),
          NULL
        ) AS model,
        CASE
          WHEN event_type = 'USER_MESSAGE_RECEIVED' AND JSON_VALUE(content, '$.text_summary') IS NOT NULL
            THEN [STRUCT('text' AS type, JSON_VALUE(content, '$.text_summary') AS text)]
          WHEN event_type = 'LLM_RESPONSE' AND JSON_VALUE(content, '$.response') IS NOT NULL
            AND NOT STARTS_WITH(JSON_VALUE(content, '$.response'), 'call: ')
            THEN [STRUCT(
              'text' AS type,
              CASE
                WHEN STARTS_WITH(JSON_VALUE(content, '$.response'), "text: '")
                  AND STRPOS(JSON_VALUE(content, '$.response'), "' | call: ") > 0
                  THEN SUBSTR(JSON_VALUE(content, '$.response'), 8, STRPOS(JSON_VALUE(content, '$.response'), "' | call: ") - 8)
                WHEN STARTS_WITH(JSON_VALUE(content, '$.response'), "text: '")
                  AND ENDS_WITH(JSON_VALUE(content, '$.response'), "'")
                  THEN SUBSTR(JSON_VALUE(content, '$.response'), 8, LENGTH(JSON_VALUE(content, '$.response')) - 8)
                ELSE JSON_VALUE(content, '$.response')
              END AS text
            )]
          WHEN event_type = 'NODE_OUTPUT' AND COALESCE(JSON_VALUE(content, '$.text_summary'), JSON_VALUE(content, '$.output')) IS NOT NULL
            THEN [STRUCT('text' AS type, COALESCE(JSON_VALUE(content, '$.text_summary'), JSON_VALUE(content, '$.output')) AS text)]
          ELSE NULL
        END AS content,
        CASE
          WHEN event_type IN ('LLM_ERROR', 'INVOCATION_ERROR', 'NODE_ERROR', 'AGENT_ERROR') THEN 'errored'
          WHEN LOWER(COALESCE(JSON_VALUE(attributes, '$.finish_reason'), '')) IN ('max_tokens', 'length') THEN 'max_tokens'
          WHEN LOWER(COALESCE(JSON_VALUE(attributes, '$.finish_reason'), '')) IN ('safety', 'blocklist', 'prohibited_content', 'spii', 'recitation', 'image_safety') THEN 'refused'
          WHEN event_type = 'LLM_RESPONSE' AND STRPOS(COALESCE(JSON_VALUE(content, '$.response'), ''), 'call: ') > 0 THEN 'tools'
          WHEN event_type IN ('LLM_RESPONSE', 'NODE_OUTPUT') THEN 'completed'
          ELSE NULL
        END AS stop_reason,
        IF(
          event_type IN ('LLM_ERROR', 'INVOCATION_ERROR', 'NODE_ERROR', 'AGENT_ERROR'),
          STRUCT(event_type AS code, COALESCE(error_message, status, event_type) AS message),
          NULL
        ) AS error,
        IF(
          event_type = 'LLM_RESPONSE',
          STRUCT(
            COALESCE(
              SAFE_CAST(JSON_VALUE(attributes, '$.usage_metadata.prompt_token_count') AS INT64),
              SAFE_CAST(JSON_VALUE(content, '$.usage.prompt') AS INT64),
              0
            ) + IFNULL(SAFE_CAST(JSON_VALUE(attributes, '$.usage_metadata.tool_use_prompt_token_count') AS INT64), 0) AS input_tokens,
            COALESCE(
              SAFE_CAST(JSON_VALUE(attributes, '$.usage_metadata.candidates_token_count') AS INT64),
              SAFE_CAST(JSON_VALUE(content, '$.usage.completion') AS INT64),
              0
            ) + IFNULL(SAFE_CAST(JSON_VALUE(attributes, '$.usage_metadata.thoughts_token_count') AS INT64), 0) AS output_tokens,
            IFNULL(SAFE_CAST(JSON_VALUE(attributes, '$.usage_metadata.cached_content_token_count') AS INT64), 0) AS cache_read_tokens,
            IFNULL(SAFE_CAST(JSON_VALUE(attributes, '$.usage_metadata.thoughts_token_count') AS INT64), 0) AS reasoning_tokens,
            SAFE_CAST(JSON_VALUE(latency_ms, '$.total_ms') AS INT64) AS duration_ms
          ),
          NULL
        ) AS metrics
      ),
      NULL
    ) AS step,
    -- Payload branch 3: `action` (tool starting, completed, or errored)
    IF(
      event_type IN ('TOOL_STARTING', 'TOOL_COMPLETED', 'TOOL_ERROR'),
      STRUCT(
        COALESCE(span_id, event_id, CONCAT(COALESCE(invocation_id, ''), ':', COALESCE(JSON_VALUE(content, '$.tool'), 'tool'))) AS action_id,
        'tool' AS type,
        JSON_VALUE(content, '$.tool') AS name,
        IF(event_type = 'TOOL_STARTING', JSON_QUERY(content, '$.args'), NULL) AS arguments,
        IF(
          event_type = 'TOOL_COMPLETED' AND JSON_QUERY(content, '$.result') IS NOT NULL,
          [STRUCT('text' AS type, TO_JSON_STRING(JSON_QUERY(content, '$.result')) AS text)],
          NULL
        ) AS output,
        IF(event_type = 'TOOL_ERROR', TRUE, NULL) AS errored,
        IF(
          event_type = 'TOOL_ERROR',
          STRUCT('TOOL_ERROR' AS code, COALESCE(error_message, status, 'TOOL_ERROR') AS message),
          NULL
        ) AS error,
        IF(event_type = 'TOOL_STARTING', FORMAT_TIMESTAMP('%Y-%m-%dT%H:%M:%E6SZ', timestamp), NULL) AS start_time,
        IF(event_type IN ('TOOL_COMPLETED', 'TOOL_ERROR'), FORMAT_TIMESTAMP('%Y-%m-%dT%H:%M:%E6SZ', timestamp), NULL) AS end_time,
        IF(
          event_type IN ('TOOL_COMPLETED', 'TOOL_ERROR') AND SAFE_CAST(JSON_VALUE(latency_ms, '$.total_ms') AS INT64) IS NOT NULL,
          STRUCT(SAFE_CAST(JSON_VALUE(latency_ms, '$.total_ms') AS INT64) AS duration_ms),
          NULL
        ) AS metrics
      ),
      NULL
    ) AS action
  ) AS event
FROM `${project_id}.${dataset_id}.agent_events`
WHERE session_id IS NOT NULL;
