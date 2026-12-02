# Monitoring, alerts and dashboards

- [What to watch](#what-to-watch)
- [Metrics per target](#metrics-per-target)
- [Notification channel](#notification-channel)
- [Alert policies](#alert-policies)
- [Log-based metrics](#log-based-metrics)
- [Dashboards](#dashboards)

## What to watch

| Signal | Why | Source |
|---|---|---|
| Error rate | Failed requests | Platform request metric with a `response_code_class` label |
| p95 or p99 latency | Slow tools and long model calls | Platform latency metric; traces for the breakdown |
| Request volume | Traffic drops point at a broken client or auth | Platform request metric |
| Tokens per day | Cost and runaway loops | BigQuery token query (`verify-and-debug.md`), the model token metric |
| Quality scores | Bad answers that return 200 | Online monitors (`quality-loop.md`) |

Watch error rate, p95 latency, request volume and tokens per day first, then quality scores. The templates ship no alert policies: add them as Terraform under `deployment/terraform/` or with `gcloud monitoring policies create --policy-from-file`. Ask the user who gets notified.

Every alert gets an owner and an action written in its documentation field: what to check first and who decides. An alert without an action is a notification; drop it or make it a dashboard chart.

Done when `gcloud monitoring policies list` shows each policy with a notification channel, and the user has named its owner. <!-- remove when the templates ship alert policies and a dashboard -->

## Metrics per target

| Target | Requests and latency | Also |
|---|---|---|
| Agent Runtime | `aiplatform.googleapis.com/reasoning_engine/request_count` and `.../request_latencies` (ms), labels `response_code`, `response_code_class`; resource `aiplatform.googleapis.com/ReasoningEngine` | The Agent Runtime Overview dashboard; the agent's Observability tab (sessions, tokens, latency percentiles, errors, tools, models) |
| Cloud Run | `run.googleapis.com/request_count` and `.../request_latencies`, label `response_code_class`; resource `cloud_run_revision` | Application Monitoring for App Hub workloads |
| GKE | None from the template: alert on a log-based metric over the container's logs (*Log-based metrics*), or on load balancer or service mesh metrics if the service has them | Container CPU and memory |

Framework metrics sent over OTLP (agent and tool durations, token histograms) land in Cloud Monitoring as `prometheus.googleapis.com/<name>/<kind>`; find them in Metrics Explorer. They need `roles/monitoring.metricWriter` on the runtime identity (`setup.md`, *IAM and APIs*).

Model tokens project-wide: `aiplatform.googleapis.com/publisher/online_serving/token_count`, label `type` (input or output), resource `aiplatform.googleapis.com/PublisherModel`.

## Notification channel

```bash
gcloud beta monitoring channels create --display-name="Agent on-call" \
  --type=email --channel-labels=email_address=oncall@example.com
```

`gcloud beta monitoring channels list` prints its name, `projects/PROJECT_ID/notificationChannels/CHANNEL_ID`.

## Alert policies

Prefer Terraform under `deployment/terraform/`, so staging and prod get the same policies. A p99 latency alert on Agent Runtime:

```hcl
resource "google_monitoring_alert_policy" "agent_latency" {
  project      = var.project_id
  display_name = "${var.project_name} p99 latency over 10s"
  combiner     = "OR"

  conditions {
    display_name = "p99 request latency"
    condition_threshold {
      filter          = "resource.type = \"aiplatform.googleapis.com/ReasoningEngine\" AND metric.type = \"aiplatform.googleapis.com/reasoning_engine/request_latencies\""
      comparison      = "COMPARISON_GT"
      threshold_value = 10000
      duration        = "300s"
      aggregations {
        alignment_period   = "300s"
        per_series_aligner = "ALIGN_PERCENTILE_99"
      }
    }
  }

  notification_channels = [var.alert_channel] # a variable you add: the channel name from above
  documentation {
    content = "Owner: <team>. Check the slowest traces in Trace explorer (latency:10s) for the tool or model call that grew."
  }
}
```

Add `resource.labels.reasoning_engine_id = "<id>"` to the filter when the project holds more than one agent.

With gcloud, an error-rate alert on Cloud Run (more than 1% of requests return 5xx over 5 minutes), saved as `policy.yaml`:

```yaml
displayName: agent 5xx rate over 1%
combiner: OR
conditions:
- displayName: 5xx ratio
  conditionThreshold:
    filter: metric.type="run.googleapis.com/request_count" AND resource.type="cloud_run_revision" AND resource.labels.service_name="SERVICE" AND metric.labels.response_code_class="5xx"
    aggregations:
    - alignmentPeriod: 300s
      perSeriesAligner: ALIGN_DELTA
      crossSeriesReducer: REDUCE_SUM
    denominatorFilter: metric.type="run.googleapis.com/request_count" AND resource.type="cloud_run_revision" AND resource.labels.service_name="SERVICE"
    denominatorAggregations:
    - alignmentPeriod: 300s
      perSeriesAligner: ALIGN_DELTA
      crossSeriesReducer: REDUCE_SUM
    comparison: COMPARISON_GT
    thresholdValue: 0.01
    duration: 0s
notificationChannels:
- projects/PROJECT_ID/notificationChannels/CHANNEL_ID
documentation:
  content: "Owner: <team>. Read the errors with gcloud run services logs read SERVICE --log-filter='severity>=ERROR', then open the failing traces."
```

```bash
gcloud monitoring policies create --policy-from-file=policy.yaml
gcloud monitoring policies list --format="table(displayName,enabled,notificationChannels)"
```

For Agent Runtime, swap in `aiplatform.googleapis.com/reasoning_engine/request_count` and `resource.type="aiplatform.googleapis.com/ReasoningEngine"`.

Quality alerts: online monitor scores export as `aiplatform.googleapis.com/online_evaluator/scores` with the label `evaluation_metric_name`. Alert when a metric's mean drops below the bar the user agreed for evals.

Write the alert body for the person or coding agent who reads it: the query or command that shows the failing requests, not just the metric name.

## Log-based metrics

Count events the platform doesn't, from the agent's own logs:

```bash
gcloud logging metrics create agent_errors \
  --description="Agent ERROR log entries" \
  --log-filter='resource.type="aiplatform.googleapis.com/ReasoningEngine" AND severity>=ERROR'
```

It shows up as `logging.googleapis.com/user/agent_errors`. Terraform: `google_logging_metric`.

On GKE, where the template exposes no request metric, count the container's errors and alert on the count. The namespace is the project name:

```bash
gcloud logging metrics create agent_errors \
  --description="Agent ERROR log entries on GKE" \
  --log-filter='resource.type="k8s_container" AND resource.labels.namespace_name="PROJECT_NAME" AND severity>=ERROR'
```

Then a policy condition on it, in the YAML format above:

```yaml
- displayName: agent errors
  conditionThreshold:
    filter: metric.type="logging.googleapis.com/user/agent_errors" AND resource.type="k8s_container"
    aggregations:
    - alignmentPeriod: 300s
      perSeriesAligner: ALIGN_DELTA
      crossSeriesReducer: REDUCE_SUM
    comparison: COMPARISON_GT
    thresholdValue: 5
    duration: 0s
```

## Dashboards

Agent Runtime has the Agent Runtime Overview dashboard and the agent's Observability tab. For anything else, build a dashboard in the console with the signals above, then keep its JSON in Terraform (`google_monitoring_dashboard`, `dashboard_json`) or apply it with `gcloud monitoring dashboards create --config-from-file=dashboard.json`. For per-conversation views (tokens, tools, top questions), chart the BigQuery queries in `verify-and-debug.md` in Looker Studio or a BigQuery notebook.
