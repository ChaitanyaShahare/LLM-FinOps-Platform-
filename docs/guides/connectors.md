# Cost connectors and reconciliation

The worker pulls daily costs from provider APIs and reconciles each day, per account
and model, with metered usage.

| Provider | Endpoint | Key | Enable with |
|---|---|---|---|
| Anthropic | `GET /v1/organizations/cost_report` | Admin API key (`sk-ant-admin...`) | `ANTHROPIC_ADMIN_KEY`, `ANTHROPIC_COST_ACCOUNT_ID` |
| OpenAI | `GET /v1/organization/costs` | Admin key | `OPENAI_ADMIN_KEY`, `OPENAI_COST_ACCOUNT_ID` |

The account ID is the provider account (from `tenant.yaml`) that metered usage is billed
to. The first run backfills 30 days; later runs resume from the last success and
re-read 3 days, because providers revise recent days. The current UTC day is never
pulled. Each run is recorded with its status and row count.

!!! warning "Check your first OpenAI pull"
    The OpenAI documentation gives `amount.value` as a number without stating the
    unit. It is read as dollars. Compare the first pull with your billing page.

## Connectors-first mode: usage without a gateway

A small organisation can start with no gateway at all. The worker then also reads each
provider's usage report and records every bucket (one day, API key or project, model and
tier) as usage, rated and allocated like gateway traffic. Applications change nothing.

| Provider | Endpoint | Grouped by |
|---|---|---|
| Anthropic | `GET /v1/organizations/usage_report/messages` | API key, workspace, model, service tier |
| OpenAI | `GET /v1/organization/usage/completions` | API key, project, model, batch |

Turn it on per tenant in the connector secret, with a map from API key, project or
workspace to application:

```json
PUT /v1/admin/connectors/openai
{
  "admin_key": "sk-admin-...",
  "provider_account_id": "pa-openai-marketing",
  "ingest_usage": true,
  "usage_mappings": {
    "proj_marketing": {"app_id": "sales-email-writer", "use_case_id": "uc-sales-email"},
    "key_campaigns": {"app_id": "campaign-insights", "environment": "prod"}
  }
}
```

For the default tenant the environment does the same: `ANTHROPIC_USAGE_INGEST=true` or
`OPENAI_USAGE_INGEST=true` with the admin key and account above, and
`USAGE_KEY_MAPPINGS` as JSON.

- **Attribution.** A mapped key or project is attributed directly, shown as *provider key
  or project mapping*. An unmapped one is ingested, flagged `untagged`, and lands in the
  unallocated pool, where the dashboard lists it as spend with no owner.
- **Idempotent.** Each bucket has a stable event id, so the 3-day re-read and any re-run
  add nothing twice.
- **No double counting.** The worker refuses usage ingestion on an account that is the
  gateway's default for its provider: that traffic is already metered per request.
- **What you lose without the gateway.** Buckets carry tokens and request counts, not
  single calls, so latency, retries, truncation and abandoned streams (levers L08 to L10)
  are seen only through the gateway. Right-sizing (L03) uses the bucket's output per call.
- **Mixing both.** Route your own applications through the gateway and leave
  third-party or legacy accounts on connectors; UAT-16 runs exactly that mix.

## Invoice upload

Finance users upload a CSV in the web UI or with `POST /v1/invoices/upload`:

```
period_start,period_end,model_or_meter,billed_cost,credits_applied,tax_amount
2026-11-01,2026-11-30,claude-sonnet-5-5,1532.40,0,0
```

Use this for providers without a cost API and for SaaS tools that do not go through the
gateway.

## Variance causes

| Cause | Meaning |
|---|---|
| `matched` | Within 2% |
| `bypass_traffic` | Billed more than metered on an account the gateway routes: some traffic avoids the gateway |
| `not_routed` | An account the gateway does not route (SaaS, other tools) |
| `unpriced_sku` | Metered usage with no price |
| `credits_or_tax` | Explained by credits or tax on the bill |
| `timing_lag` | Metered more than billed: usage not yet billed, or period boundaries |

The chargeback gate on the CFO dashboard passes after two consecutive month-end closes
within 2%.
