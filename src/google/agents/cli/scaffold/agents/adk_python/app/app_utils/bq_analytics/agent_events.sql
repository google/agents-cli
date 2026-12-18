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

-- The table BigQueryAgentAnalyticsPlugin writes (google-adk 2.14.0 schema), created ahead of the
-- first agent run. `agents-cli deploy` runs this file as the deployer, and the agent runs it at
-- startup if the table is missing. ${project_id} and ${dataset_id} are replaced before it runs.
-- Clustered by session so opening one session reads only that session's blocks.
CREATE TABLE IF NOT EXISTS `${project_id}.${dataset_id}.agent_events` (
  timestamp TIMESTAMP NOT NULL,
  event_id STRING,
  event_type STRING,
  agent STRING,
  session_id STRING,
  invocation_id STRING,
  user_id STRING,
  trace_id STRING,
  span_id STRING,
  parent_span_id STRING,
  content JSON,
  content_parts ARRAY<STRUCT<mime_type STRING, uri STRING, object_ref STRUCT<uri STRING, version STRING, authorizer STRING, details JSON>, text STRING, part_index INT64, part_attributes STRING, storage_mode STRING>>,
  attributes JSON,
  latency_ms JSON,
  status STRING,
  error_message STRING,
  is_truncated BOOL
)
PARTITION BY TIMESTAMP_TRUNC(timestamp, DAY)
CLUSTER BY session_id, timestamp
OPTIONS (labels = [("adk_schema_version", "2")]);
