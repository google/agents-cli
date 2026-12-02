# Batch inference from BigQuery (Cloud Run)

Run batch inference over BigQuery table rows by exposing the Cloud Run agent as a [BigQuery remote function](https://cloud.google.com/bigquery/docs/remote-functions). BigQuery invokes the Cloud Run service over HTTPS, one call per table row (batched into HTTP requests).

## BigQuery remote function contract

This HTTP contract is defined by BigQuery remote functions and is only needed for calling the agent from BigQuery SQL. BigQuery sends `{"calls": [["row1"], ["row2"], ...], "caller": "..."}` and expects `{"replies": ["...", "..."]}` in the same order. Mount the handler on a dedicated `POST` path (for example `POST /bq`) and point `remote_function_options.endpoint` at that URL so it doesn't collide with the agent's root routes.

The framework's skill gives the invocation call for `invoke_agent` below. On ADK, call the Skill tool with `google-agents-cli-adk-code` and read `references/adk-deploy.md`: it has the handler in Python and Go.

## Python handler

Add the route to the FastAPI `app` in `app/fast_api_app.py` and fill `invoke_agent` with your framework's invocation call:

```python
import asyncio
import json

from fastapi import Request


async def invoke_agent(text: str, user_id: str) -> str:
    """Send one prompt to the agent and return its final reply."""
    raise NotImplementedError


@app.post("/bq")
async def bigquery_remote_function(request: Request) -> dict:
    body = await request.json()
    user_id = body.get("caller") or "bq"

    async def one_row(row: list) -> str:
        text = row[0] if len(row) == 1 and isinstance(row[0], str) else json.dumps(row)
        try:
            return await invoke_agent(text, user_id)
        except Exception as e:
            return f"Error: {e}"

    replies = await asyncio.gather(*(one_row(row) for row in body.get("calls", [])))
    return {"replies": list(replies)}
```

Return an error string per failed row instead of failing the request, so one bad row doesn't drop the batch.

## Terraform

Create a BigQuery connection, grant its service account `roles/run.invoker` on the service, then define the function:

```hcl
resource "google_bigquery_routine" "my_fn" {
  routine_type    = "SCALAR_FUNCTION"
  language        = "SQL"
  definition_body = ""
  arguments {
    name          = "message"
    argument_kind = "FIXED_TYPE"
    data_type     = jsonencode({ typeKind = "STRING" })
  }
  return_type = jsonencode({ typeKind = "STRING" })
  remote_function_options {
    endpoint   = "${google_cloud_run_v2_service.app.uri}/bq"
    connection = google_bigquery_connection.my_conn.name
  }
}
```

For event triggers (Pub/Sub, Eventarc), see `references/terraform.md`.
