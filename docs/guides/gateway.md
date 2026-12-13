# Gateway, budgets and residency

Applications call the edge guard (`:8081`) with an OpenAI-compatible request, a virtual
key in `Authorization: Bearer`, and attribution headers:

| Header | Required | Meaning |
|---|---|---|
| `x-llm-use-case` | yes (after the grace period) | Use case, for unit economics |
| `x-llm-workflow-id`, `x-llm-step`, `x-llm-attempt` | no | Agent workflows and retries |
| `x-llm-session-id`, `x-llm-end-user` | no | Hashed with the tenant salt before storage |
| `x-llm-prompt-id`, `x-llm-prompt-version` | no | Prompt lineage |
| `traceparent` | no | W3C trace context |

The Python SDK (`sdks/python`) sets them for you.

## Credentials

Create a virtual key per application and environment with `POST /v1/admin/credentials`
(optionally `allowed_models`, `allowed_regions`, `spend_limit_usd`). The spend limit is in
US dollars; the feed also carries it converted to the reporting currency
(`spend_limit.amount`), which is what the gateway compares with the counters. Without a
USD FX rate the limit counts as reached. The gateway fetches
the credential feed every 30 seconds with `If-None-Match`, keeps the last good copy on
disk, and keeps serving from it if the control plane is unreachable. Revoking a
credential takes effect at the next refresh.

## Budgets

Budgets (`PUT /v1/config/budgets/{id}` or `tenant.yaml`) apply per month, in the
reporting currency, to a tenant, application, use case or credential. The control plane
adds each call's effective cost to running counters in Valkey; the gateway reads them
before forwarding:

| Mode | At 80% | At 100% |
|---|---|---|
| `notify` | Alert on the dashboard | Alert |
| `throttle` | `X-Budget-Status: warn` | Dev/test calls rejected (429); production flagged `throttle` |
| `block` | `X-Budget-Status: warn` | Every call rejected (429) |

A credential's spend limit behaves like `throttle`. Budget amounts are in the reporting
currency (`currency` is shown on budgets; a PUT naming another currency is refused). If
Valkey is unreachable the gateway lets calls through, logs it and counts them on
`/health` (budgets fail open; usage is still recorded); with `BUDGET_FAIL_MODE=closed` it
refuses (503) calls subject to a `block` budget or a spend limit instead.
After restoring a backup run `llm-finops rebuild-spend-counters`.

## Residency

Set `PROVIDER_REGIONS` to where each provider processes calls in your Bifrost
configuration, for example `bedrock=ap-south-1,azure=centralindia,anthropic=us-east-1`.
A call is refused (403) when that region is not in the credential's allowed regions
(or the tenant's). For a provider without an entry the check fails closed (403) when
regions are restricted; `TRUST_CLIENT_REGION=true` (on in dev mode) uses the client's
`x-llm-region` header or the credential's home region instead. If Bifrost reports a
fallback provider in its response (`extra_fields.provider`), the event records the
provider that served it; a fallback outside the allowed regions is flagged
(`residency_violation`), logged as an error and counted on `/health`.

## Usage delivery

Each call produces one usage event, sent without delaying the response. Undelivered
events go to a bounded spool on disk (`SPOOL_MAX_BYTES`) and are replayed in batches of
500; an event leaves the spool only when the control plane has acknowledged it.
Ingestion is idempotent on the event ID, so replays never double count. Events the
control plane refuses for good (403: tenant suspended or offboarded) or keeps refusing
with 401 for a day move to `refused-events.<tenant>.jsonl` beside the spool, so they
cannot fill it. Request bodies over `MAX_REQUEST_BYTES` (20 MB) get 413.
