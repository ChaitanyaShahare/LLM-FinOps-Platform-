# LLM Token Optimisation Platform

Open-source (Apache 2.0) LLM FinOps for small organisations, built to grow into a
regulated multi-tenant service.

- **Meter every call** at a gateway: Bifrost routes to OpenAI, Anthropic, Azure OpenAI,
  AWS Bedrock, Google Vertex AI or vLLM; the edge guard in front of it authenticates
  each application, enforces model, region and budget policy, and records usage.
- **Price it correctly**: usage is split into token classes and rated against
  versioned (bitemporal) price books in exact decimal arithmetic, with your contracted
  rates over a public list-price catalogue.
- **Prove it against the bill**: daily pulls from the OpenAI and Anthropic cost APIs and
  invoice uploads are reconciled with metered usage; bypass traffic is flagged.
- **Find savings**: detectors for caching, batch, model right-sizing, retries,
  truncation, abandoned streams and non-production use feed a savings register with an
  approval workflow and audit log.
- **Report** month-to-date KPIs for the CFO and export FOCUS 1.5 data as CSV or Parquet.

## Components

| Component | What it does | Port |
|---|---|---|
| Edge guard | Authenticates virtual keys, applies policy, ships usage events | 8081 |
| Bifrost | Routes calls to providers (internal only) | 8080 |
| Control plane | API, rating, reconciliation, savings register | 8090 |
| Worker | Cost pulls, daily reconciliation, detectors | - |
| Web UI | Dashboards, savings workflow, exports, invoice upload | 3000 |
| PostgreSQL 16 | System of record, row-level security per tenant (TimescaleDB optional) | internal |
| Valkey | Running spend counters for budget enforcement | internal |

Start with [Self-host in under an hour](getting-started.md).
