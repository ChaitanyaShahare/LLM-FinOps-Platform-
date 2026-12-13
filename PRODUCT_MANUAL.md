# LLM FinOps Platform: Product Manual

Version 1.0.0.dev0 (Phase 1 release candidate with the Phase 2.1 to 2.3 SaaS foundations).
This manual is for people who install, run and use the platform. Developers should read
[TECHNICAL_DOCUMENTATION.md](TECHNICAL_DOCUMENTATION.md).

---

## Contents

1. [Product overview](#1-product-overview)
2. [Target users and use cases](#2-target-users-and-use-cases)
3. [System requirements](#3-system-requirements)
4. [Installation and setup](#4-installation-and-setup)
5. [Usage guide](#5-usage-guide)
6. [Common workflows](#6-common-workflows)
7. [Troubleshooting and FAQ](#7-troubleshooting-and-faq)
8. [Limitations and known issues](#8-limitations-and-known-issues)
9. [Glossary](#9-glossary)

---

## 1. Product overview

The LLM FinOps Platform measures, prices, allocates and reduces what an organisation
spends on large language models (LLMs). It works with any provider: OpenAI, Anthropic,
Azure OpenAI, AWS Bedrock, Google Vertex AI and self-hosted vLLM.

Your applications send their LLM calls through a **gateway**. The gateway attributes
each call to an application and use case, enforces policy and records token usage. The
**control plane** prices that usage with your contracted rates and reconciles it with
provider invoices. It then shows where the money goes and what could be saved.

### Key features

| Feature | What you get |
|---|---|
| Gateway metering | One usage event per call, attributed by virtual key (never by client-supplied tenant headers) |
| Token normalisation | Each provider's usage split into six disjoint token classes: uncached input, cache read, 5-minute cache write, 1-hour cache write and output are billed; reasoning tokens are recorded for information (providers bill them inside output). Unknown values stay empty, never zero |
| Price books | Your contracted rates, versioned and dated, at 10 decimal places. A bundled public list-price catalogue prices anything your own books do not cover |
| Multi-currency | FX rates (daily, month-end or budget) convert costs to one reporting currency |
| CFO dashboard | Month-to-date list and effective cost, discount, cache savings, waste, attribution coverage and budget alerts |
| Spend reports | Spend grouped by application, use case, model, provider or environment |
| FOCUS 1.5 export | Cost rows in the FinOps Open Cost and Usage Specification, as JSON, CSV or Parquet |
| Reconciliation | Compares provider cost reports and invoices with metered cost, and names the likely cause of each gap |
| Savings register | Detectors for seven optimisation levers, with run-rate savings and an approval workflow |
| Budgets | Monthly budgets per tenant, application, use case or credential, in `notify`, `throttle` or `block` mode |
| Residency | Calls refused when the provider's processing region is not allowed |
| Access control | API keys and single sign-on (OIDC), fine-grained permissions, custom roles, SCIM provisioning |
| Governance | Maker-checker approvals, a tamper-evident audit log, evidence export |
| Multi-tenancy | Onboard, suspend, offboard and erase organisations; per-tenant encryption keys |

---

## 2. Target users and use cases

| User | What they do with it |
|---|---|
| **CFO / finance lead** | Watch month-to-date AI spend, effective discount and savings; check that chargeback numbers reconcile with invoices |
| **FinOps analyst** | Publish price books and FX rates, upload invoices, re-rate periods, export FOCUS data, run the savings register |
| **Platform / ML engineer** | Run the gateway, issue virtual keys, set model and region policy, fix waste flagged by the detectors |
| **Application owner** | Send attribution headers, see their application's spend and unit economics |
| **Security / audit** | Review the audit log, verify its hash chain, export evidence packs |
| **Platform operator** (SaaS) | Onboard and offboard customer organisations |

Typical use cases:

- **Showback and chargeback**: attribute every LLM call to a team and cost centre.
- **Invoice assurance**: catch traffic that bypasses the gateway and unpriced models.
- **Cost reduction**: find prompts that should use caching, batch work on the interactive
  API, oversized models, retry waste and abandoned streams.
- **Guardrails**: stop non-production environments overspending; keep calls in approved
  regions.
- **Regulated environments (BFSI)**: maker-checker on financial settings, an append-only
  audit trail and per-tenant keys.

---

## 3. System requirements

### To run with Docker Compose (recommended)

| Item | Minimum |
|---|---|
| Host | Linux server or a laptop (Windows and macOS through Docker Desktop) |
| Docker | Docker Engine 24+ with the Compose plugin |
| CPU / memory | 2 CPUs, 4 GB RAM |
| Disk | 10 GB free for images and the database [Assumption: sized for evaluation volumes] |
| Network | Outbound HTTPS to your LLM providers |
| Provider access | At least one provider API key |
| Tools | `openssl` (or any random-secret generator), `curl` |

Optional:

- An OpenID Connect identity provider (Entra ID, Okta, Google, Keycloak) for sign-in.
- HashiCorp Vault Transit or AWS KMS for per-tenant keys.
- Kubernetes 1.27+ (the chart's `kubeVersion`) and Helm 3 for the Helm chart.

### To develop or run without Docker

| Item | Version |
|---|---|
| Python | 3.12 or later |
| Node.js | 22 (web UI; the web image builds on `node:22-alpine`) |
| PostgreSQL | 16 (TimescaleDB optional) |
| Valkey or Redis | 7+ (optional; budget enforcement) |

---

## 4. Installation and setup

### 4.1 Docker Compose

**Step 1. Get the code and create the configuration file.**

```bash
git clone https://github.com/ChaitanyaShahare/LLM-FinOps-Platform-.git llm-finops
cd llm-finops
cp .env.example .env
```

**Step 2. Fill every value marked `REQUIRED` in `.env`.** Generate each secret
separately:

```bash
openssl rand -hex 32
```

| Setting | Purpose |
|---|---|
| `POSTGRES_PASSWORD` | Database superuser (migrations only) |
| `APP_DB_PASSWORD` | The application's own database role (row-level security applies) |
| `VALKEY_PASSWORD` | Budget counters |
| `TENANT_HASH_SALT` | Secret used to hash end-user and session identifiers |
| `CONTROL_PLANE_API_KEY` | Bootstrap administrator key, at least 24 characters |
| `GATEWAY_INGEST_KEY` | The gateway's key; it can only send usage |
| `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, ... | Provider keys, held only by the gateway |

Compose refuses to start while a required value is empty.

**Step 3. Start the stack.**

```bash
docker compose up -d --build
docker compose ps
```

The `migrate` service creates the schema and the application database role, then exits.
The control plane starts after it. Check health:

```bash
curl -s localhost:8090/health
curl -s localhost:8081/health
```

Expected output (control plane):

```json
{"status": "ok", "component": "control-plane", "version": "1.0.0.dev0", "storage": "PostgresStore"}
```

**Step 4. Describe your organisation.** Copy and edit the tenant file, then apply it:

```bash
cp deploy/tenant.example.yaml my-tenant.yaml
# edit applications, use cases, provider accounts, budgets, allocation rules
docker compose cp my-tenant.yaml control-plane:/tmp/tenant.yaml
docker compose exec control-plane llm-finops apply-config /tmp/tenant.yaml
```

The command prints how many items of each kind were created or updated.

**Step 5. Issue credentials** (see [5.2](#52-issue-a-virtual-key-for-an-application)).

**Step 6. Set up sign-in for people** (see [6.6](#66-turn-on-single-sign-on)). To try the
UI without an identity provider, on a trusted machine only, set
`UI_ALLOW_ANONYMOUS=true` and `UI_API_KEY=<a viewer key>` in `.env`.

**Step 7. Open the UI** at <http://localhost:3000>. API documentation (OpenAPI) is at
<http://localhost:8090/docs>.

**Step 8. Before real use:**

- Pin container images to digests (`TIMESCALEDB_IMAGE`, `VALKEY_IMAGE`, `BIFROST_IMAGE`).
- Set up backups: [docs/operations/backup-restore.md](docs/operations/backup-restore.md).
- Check `services/gateway/bifrost/config.json` against your Bifrost version.
- Replace the demo virtual-key file, or keep `CREDENTIALS_SOURCE=control_plane`.

### 4.2 Kubernetes (Helm)

The chart in `deploy/helm/llm-finops` has three value profiles:

| Profile | File | For |
|---|---|---|
| Small organisation | `values-small-org.yaml` | One namespace, everything in-cluster |
| Full VPC | `values-full-vpc.yaml` | Managed database and cache inside your network |
| Hybrid data plane | `values-hybrid-data-plane.yaml` | Gateway on your premises, control plane elsewhere |

```bash
helm install llm-finops deploy/helm/llm-finops -f deploy/helm/llm-finops/values-small-org.yaml \
  --namespace llm-finops --create-namespace
```

Secrets are read from Kubernetes Secrets named in `values.yaml`. See
[docs/guides/kubernetes.md](docs/guides/kubernetes.md).

### 4.3 Local evaluation without Docker

Runs the control plane in memory with demo data. No database is needed; data is lost on
restart.

```bash
python -m venv .venv
. .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -c services/control-plane/constraints.txt -e "services/control-plane[dev]"
export CONTROL_PLANE_API_KEY=$(openssl rand -hex 32)
export CONTROL_PLANE_DEMO_DATA=true
uvicorn --factory app.api.main:create_app --port 8090
```

---

## 5. Usage guide

All API examples use the bootstrap key. Set it once:

```bash
export ADMIN="X-API-Key: <CONTROL_PLANE_API_KEY>"
export CP=http://localhost:8090
```

### 5.1 Check who you are

```bash
curl -s -H "$ADMIN" $CP/v1/me
```

```json
{
  "tenant_id": "org-default",
  "role": "admin",
  "roles": ["admin"],
  "permissions": ["allocation:approve", "allocation:propose", "audit:read", "...", "settings:manage"],
  "actor": "key:ak-6d9df1a9bbb2",
  "via": "api_key",
  "require_approval": false
}
```

### 5.2 Issue a virtual key for an application

The application must exist first (from `apply-config` or `PUT /v1/config/applications/{id}`).

```bash
curl -s -H "$ADMIN" -H 'Content-Type: application/json' $CP/v1/admin/credentials -d '{
  "credential_id": "cred-support-prod",
  "app_id": "support-assistant",
  "environment": "prod",
  "default_use_case_id": "uc-support-ticket",
  "allowed_models": ["claude-haiku-5-5", "claude-sonnet-5-5"],
  "allowed_regions": ["us-east-1"],
  "spend_limit_usd": 500
}'
```

The response contains `virtual_key`, shown **once**. Give it to the application owner.
The gateway picks up new and revoked credentials within 30 seconds. `spend_limit_usd` is
in US dollars; the gateway compares it with month-to-date spend in your reporting
currency, converted at the latest USD FX rate (6.2). Without such a rate the limit
counts as reached. A limit of `0` stops dev/test calls and flags production ones.

Residency: the gateway checks the region each provider processes calls in, from
`PROVIDER_REGIONS`. A call to a provider with no entry is refused (403) when the
credential or organisation restricts regions; set `PROVIDER_REGIONS` before relying on
`allowed_regions`.

### 5.3 Send an LLM call through the gateway

The gateway is OpenAI-compatible:

```bash
curl -s localhost:8081/v1/chat/completions \
  -H "Authorization: Bearer <virtual key>" \
  -H "x-llm-use-case: uc-support-ticket" \
  -H 'Content-Type: application/json' \
  -d '{"model":"claude-haiku-5-5","messages":[{"role":"user","content":"Hello"}]}'
```

The provider's response is returned unchanged, with an `X-Budget-Status` header when a
budget is near its limit. The call appears in month-to-date spend.

Attribution headers:

| Header | Required | Meaning |
|---|---|---|
| `Authorization: Bearer <virtual key>` | yes | Identifies tenant, application and environment |
| `x-llm-use-case` | yes, after the grace period | Use case, for unit economics |
| `x-llm-project` | no | Project tag |
| `x-llm-workflow-id`, `x-llm-step`, `x-llm-attempt` | no | Agent workflows and retries |
| `x-llm-session-id`, `x-llm-end-user` | no | Hashed with the tenant's salt before storage |
| `x-llm-prompt-id`, `x-llm-prompt-version` | no | Prompt lineage |
| `x-llm-region` | no | Processing region when `PROVIDER_REGIONS` has no entry; used only with `TRUST_CLIENT_REGION=true` (otherwise such calls fail closed, 403, when regions are restricted) |
| `traceparent` | no | W3C trace context |

### 5.4 Use the Python SDK

```python
from openai import OpenAI
from llm_finops_sdk import FinOpsContext

ctx = FinOpsContext(
    gateway_url="http://localhost:8081/v1",
    virtual_key="<virtual key>",
    use_case="uc-support-ticket",
    prompt_id="support-reply",
    prompt_version="v14",
    control_plane_url="http://localhost:8090",
)
client = OpenAI(base_url=ctx.gateway_url, api_key=ctx.virtual_key)
reply = client.chat.completions.create(
    model="claude-haiku-5-5",
    messages=[{"role": "user", "content": "Summarise ticket 42"}],
    extra_headers=ctx.headers(workflow_id="wf-42", step="draft", end_user="user-7"),
)
```

Install it with `pip install -e sdks/python`. `ctx.headers()` returns the attribution
headers and a fresh `traceparent`.

### 5.5 Read the CFO dashboard

```bash
curl -s -H "$ADMIN" $CP/v1/dashboards/cfo
```

Example (demo data):

```json
{
  "reporting_currency": "USD",
  "period_start": "2026-12-01",
  "period_end": "2026-12-31",
  "kpis": {
    "total_list_cost": "0.1152",
    "total_effective_cost": "0.1014",
    "effective_discount_pct": "12.00",
    "realised_cache_saving": "0.1003",
    "waste_ratio_pct": "22.57",
    "attribution_coverage_pct": "100.00",
    "unallocated_spend": "0.0000",
    "chargeback_gate_passed": false,
    "latest_reconciliation_variance_pct": null,
    "savings_pipeline_identified_monthly": "2.0223",
    "savings_validated_monthly": "0.0000",
    "event_count": 4,
    "unpriced_event_count": 0,
    "fx_missing_event_count": 0
  },
  "alerts": []
}
```

Money values are strings to keep exact decimals.

To see a full CFO dashboard page without real data, run
`python uat/cfo_dashboard/build_dashboard.py`: it replays 101 days of dummy data for a
fictional company through the platform and writes `build/cfo_dashboard/index.html`.

### 5.6 Report spend for a period

```bash
curl -s -H "$ADMIN" "$CP/v1/reports/spend?start=2026-12-01&end=2026-12-10&group_by=model_served"
```

```json
{
  "group_by": "model_served",
  "rows": [
    {"key": "claude-opus-5-5", "list_cost": "0.0672", "effective_cost": "0.0591", "events": 3},
    {"key": "claude-sonnet-5-5", "list_cost": "0.0480", "effective_cost": "0.0422", "events": 1}
  ]
}
```

`group_by` is one of `app_id`, `use_case_id`, `model_served`, `provider`,
`environment`. The window is at most 366 days.

### 5.7 Export FOCUS 1.5 data

```bash
curl -s -H "$ADMIN" -OJ "$CP/v1/exports/focus-1.5?start=2026-12-01&end=2026-12-10&format=csv"
```

Saves `focus-1.5_org-default_2026-12-01_2026-12-10.csv`. Formats: `json` (default),
`csv`, `parquet`. At most 31 days per export; the default is the current month.

### 5.8 Find savings

```bash
curl -s -X POST -H "$ADMIN" "$CP/v1/optimisations/detect?window_days=7"
curl -s -H "$ADMIN" $CP/v1/optimisations
```

Each opportunity looks like:

```json
{
  "opportunity_id": "opp-846ffddc290f",
  "lever_id": "L10",
  "lever_name": "Abandoned stream waste",
  "title": "Cancel upstream generation on 1 client-disconnected streams",
  "baseline_monthly_usd": "0.0981",
  "est_monthly_saving_usd": "0.0377",
  "est_annual_saving_usd": "0.4524",
  "confidence": "high", "effort": "low", "risk_level": "low",
  "priority_score": 100.0,
  "status": "identified"
}
```

Opportunities are per application and use case, so each owner sees their own. The L10
saving is the cost of output generated after the client left (`tokens_after_disconnect`,
measured by the edge guard); where the provider reported no usage, the whole output cost
is used as an upper bound. The L09 (truncation) saving counts a truncated call in full
only if it was run again (named by a later call's `x-llm-retry-of`, or a higher
`x-llm-attempt` in the same session within 15 minutes); otherwise only its output cost.
`window_days` must be given: it is the period the savings are scaled up from.

When you mark an opportunity realised you can record the measured monthly saving
(`"realised_monthly_saving_usd"` in the transition body, or the prompt in the web UI).
The dashboard's validated savings use it in place of the estimate.

The worker also runs the detectors daily.

### 5.9 Use the web UI

Sign in at <http://localhost:3000>. What you see depends on your permissions:

| Section | Shows | Needs |
|---|---|---|
| Month to date | KPI tiles and budget alerts | `read` |
| Spend by application | Effective and list cost per application | `read` |
| Savings register | Opportunities with Approve, Start, Mark realised, Validate saving buttons | `read`; buttons need `savings:manage` |
| Approvals | Pending change requests with Approve and Reject, and Withdraw for the person who asked | the kind's approve permission; the requester can withdraw their own |
| Exports and invoices | FOCUS download; invoice CSV upload | `read`; upload needs `invoice:upload` |

---

## 6. Common workflows

### 6.1 Publish your contracted prices

Until you publish a price book, usage is priced from the public list-price catalogue.
A price book does not have to be complete: a model, token class, tier or region it does
not list is priced from the catalogue, in the same currency only. The example below sets
contracted rates for two Haiku token classes; cache reads, cache writes and every other
Anthropic model keep catalogue prices.

```bash
curl -s -H "$ADMIN" -H 'Content-Type: application/json' $CP/v1/price-books -d '{
  "price_book_id": "pb-anthropic", "version": 1,
  "provider": "anthropic", "platform": "anthropic_direct",
  "pricing_currency": "USD", "effective_from": "2026-12-01T00:00:00Z",
  "rates": [
    {"model_version": "claude-haiku-5-5", "token_class": "input_uncached", "list_price": 1, "contracted_price": 0.85},
    {"model_version": "claude-haiku-5-5", "token_class": "output", "list_price": 5, "contracted_price": 4.25}
  ]
}'
```

Prices are per million tokens. A version cannot be changed; publish version 2 instead.
You can hold **several price books for one provider and platform** (an enterprise
agreement for one model, a commitment for another): each model is priced from the
newest current book that lists it, and anything no book lists falls back to the public
catalogue. The rated event names the book that priced it.
To re-price past usage, re-rate the period (6.3). When the tenant requires approval, the
call returns **202** with a change request; another person approves it (6.5).

### 6.2 Record FX rates

```bash
curl -s -H "$ADMIN" -H 'Content-Type: application/json' $CP/v1/fx-rates \
  -d '{"rate_date":"2026-12-01","from_currency":"USD","to_currency":"INR","rate_type":"daily","rate":84.2}'
```

Rates are immutable. A correction is a new rate for another type or date.

### 6.3 Re-rate a period

```bash
curl -s -H "$ADMIN" -H 'Content-Type: application/json' $CP/v1/rating/runs \
  -d '{"period_start":"2026-12-01","period_end":"2026-12-10"}'
```

At most 92 days. The response reports events re-rated and the restated difference.
Earlier ratings are kept for audit.

### 6.4 Reconcile an invoice

```bash
curl -s -H "$ADMIN" -H 'Content-Type: application/json' $CP/v1/invoices/upload \
  -d '{"provider_account_id":"pa-openai-main","csv_text":"period_start,period_end,model_or_meter,billed_cost,credits_applied,tax_amount\n2026-11-01,2026-11-30,gpt-4o,1234.50,0,0\n"}'
```

Columns `period_start`, `period_end`, `model_or_meter` and `billed_cost` are required;
`credits_applied` and `tax_amount` are optional (default 0) and are stored with each
line. Amounts are in the provider account's billing currency (or a `currency` column);
they are converted to your reporting currency with your FX policy before reconciling,
and the upload is refused (422) if a rate is missing. Re-uploading the same period
replaces the earlier lines. Each result has a `variance_cause`: `matched`, `bypass_traffic`, `not_routed`,
`unpriced_sku`, `timing_lag`, `credits_or_tax` or `rounding`. For Anthropic and OpenAI,
the worker pulls daily cost reports automatically when connector keys are set.

### 6.5 Approve a change (maker-checker)

Turn approvals on for the tenant (this change is itself audited):

```bash
curl -s -X PUT -H "$ADMIN" -H 'Content-Type: application/json' $CP/v1/admin/settings \
  -d '{"require_approval": true}'
```

From then on, price books, allocation rules, saving validations and settings changes
create a pending change request. Someone else with the approve permission decides it:

```bash
curl -s -H "$CHECKER" $CP/v1/change-requests?status=pending
curl -s -X POST -H "$CHECKER" -H 'Content-Type: application/json' \
  $CP/v1/change-requests/<request_id>/approve -d '{"reason":"Matches the signed contract"}'
```

You cannot approve or reject your own request, and **an API key counts as the person
who owns it**: a key you create belongs to you, so it cannot approve your requests
either. Two people need two identities: their own SSO sign-ins, keys they each created
while signed in, or keys a platform operator issued to each by name (6.9). Requests
expire after 14 days. If two people approve the same request at once, only the first
applies it; the other gets 403.

`GET /v1/admin/settings` returns a `version`. Send it back as `base_version` in the PUT
and the change is refused (409) if someone else changed the settings since you read
them. A pending settings request is likewise refused at approval if the settings
changed after it was made; submit a new one.

### 6.6 Turn on single sign-on

For the deployment's own organisation, set in `.env`: `OIDC_ISSUER`, `OIDC_CLIENT_ID`,
`OIDC_CLIENT_SECRET`, `SESSION_SECRET`, `OIDC_ROLE_CLAIM` and `OIDC_ROLE_MAP` (for example
`finops-admins=admin,finance=finance,engineering=viewer`). Register the redirect URI
`<PUBLIC_BASE_URL>/api/auth/callback` with your identity provider.

Other tenants register their own provider through the API:

```bash
curl -s -X PUT -H "$TENANT_ADMIN" -H 'Content-Type: application/json' $CP/v1/admin/identity-provider -d '{
  "issuer": "https://login.example.com/tenant-id/v2.0",
  "client_id": "llm-finops-web",
  "role_map": {"finops-admins": "admin", "finance": "finance"},
  "default_role": "viewer"
}'
```

People then sign in at `http://localhost:3000` with their organisation ID. Details:
[docs/guides/authentication.md](docs/guides/authentication.md).

### 6.7 Create a custom role

```bash
curl -s -X PUT -H "$ADMIN" -H 'Content-Type: application/json' $CP/v1/admin/roles/budget-owner \
  -d '{"permissions":["read","budget:write"],"description":"Owns team budgets"}'
curl -s -H "$ADMIN" $CP/v1/permissions      # every permission and what it allows
```

You can only grant what you hold: a key, role or SSO mapping that carries a permission
you do not have is refused (403). Holders of `keys:manage` can always issue the machine
roles `ingest` and `scim`.

### 6.8 Verify the audit log and export evidence

```bash
curl -s -H "$AUDITOR" $CP/v1/audit/verify
curl -s -H "$AUDITOR" "$CP/v1/audit/evidence?start=2026-01-01&end=2026-12-31" > evidence.json
```

`verify` returns `"ok": true` when the hash chain is intact; otherwise `problems` lists
the first broken entries. The evidence pack holds the entries, the verification result
and a manifest with a SHA-256 digest.

### 6.9 Onboard another organisation (multi-tenant)

Needs `PLATFORM_ADMIN_KEY` and a key provider (`TENANT_KEY_PROVIDER` plus
`LOCAL_MASTER_KEY`, or Vault, or AWS KMS).

```bash
curl -s -H "X-API-Key: $PLATFORM_ADMIN_KEY" -H 'Content-Type: application/json' \
  $CP/v1/platform/tenants -d '{"tenant_id":"bank-alpha","name":"Bank Alpha","reporting_currency":"INR"}'
```

The response includes the new tenant's first admin key (shown once); add
`"admin_owner": "ana@bank-alpha.example"` to record whose it is. For an organisation
without single sign-on, issue a key to each further person by name, so maker-checker
can tell them apart:

```bash
curl -s -H "X-API-Key: $PLATFORM_ADMIN_KEY" -H 'Content-Type: application/json' \
  $CP/v1/platform/tenants/bank-alpha/api-keys -d '{"name":"ravi","role":"finance","owner":"ravi@bank-alpha.example"}'
```

Suspend, resume,
offboard and erase with `POST /v1/platform/tenants/{id}/{action}`; erasing needs
`{"confirm_tenant_id": "<id>"}` and crypto-shreds the tenant's keys. Details:
[docs/guides/multi-tenancy.md](docs/guides/multi-tenancy.md).

### 6.10 Start without a gateway (connectors-first)

A small organisation can see its spend before any application changes. Give the worker a
read-only admin key and turn on usage ingestion, mapping each API key or project to the
application that owns it:

```bash
curl -s -X PUT -H "$ADMIN" -H 'Content-Type: application/json' $CP/v1/admin/connectors/openai \
  -d '{"admin_key":"sk-admin-...","provider_account_id":"pa-openai-marketing","ingest_usage":true,
       "usage_mappings":{"proj_marketing":{"app_id":"sales-email-writer"}}}'
```

The next worker run backfills 30 days of usage, prices it with your price books and
reconciles it with the provider's cost report. Keys you have not mapped appear on the
dashboard as spend with no owner. Use a separate provider account (or project) for
traffic that goes through the gateway; the worker refuses usage ingestion on the
gateway's default account so nothing is counted twice. See
[docs/guides/connectors.md](docs/guides/connectors.md).

### 6.11 Day-to-day operations

| Task | Command |
|---|---|
| Create an API key from the shell | `docker compose exec control-plane llm-finops create-api-key --name bi --role viewer` |
| Create a platform key | `docker compose exec control-plane llm-finops create-platform-key --name ops` |
| Load demo data into an empty tenant | `docker compose exec control-plane llm-finops seed-demo` |
| Rebuild budget counters after a restore | `docker compose exec control-plane llm-finops rebuild-spend-counters` |
| Run the worker jobs once | `docker compose exec worker python -m app.worker --once` |
| Revoke a virtual key | `curl -X DELETE -H "$ADMIN" $CP/v1/admin/credentials/<id>` |
| Back up | [docs/operations/backup-restore.md](docs/operations/backup-restore.md) |
| Upgrade | [docs/operations/upgrades.md](docs/operations/upgrades.md) |

---

## 7. Troubleshooting and FAQ

### Start-up errors

| Message | Cause | Fix |
|---|---|---|
| `CONTROL_PLANE_API_KEY is a placeholder or shorter than 24 characters` (also for `GATEWAY_INGEST_KEY`, `PLATFORM_ADMIN_KEY`) | Weak or example key | Generate one with `openssl rand -hex 32` |
| `No way to sign in: set CONTROL_PLANE_API_KEY ... and/or OIDC_ISSUER` | No credential configured | Set the bootstrap key or OIDC |
| `CONTROL_PLANE_AUTH_DISABLED is for the in-memory demo only` | Auth disabled together with `DATABASE_URL` | Remove `CONTROL_PLANE_AUTH_DISABLED` |
| `TENANT_HASH_SALT is unset or a placeholder` (gateway) | Salt missing | Set a random salt |
| `CREDENTIALS_SOURCE must be 'file' or 'control_plane'` | Typo | Fix the value |
| `DATABASE_URL is not set; the worker needs the database.` | Worker run without PostgreSQL | Set `DATABASE_URL` |
| Compose: `required variable ... is missing a value` | A `REQUIRED` value in `.env` is empty | Fill it |
| `Onboarding needs a tenant key service: set TENANT_KEY_PROVIDER` (503) | No key provider | Set `TENANT_KEY_PROVIDER` and its settings |

### API errors

| Status and message | Meaning | Fix |
|---|---|---|
| 401 `Missing credentials` | No `X-API-Key` or `Authorization` header | Send a key or token |
| 401 `Invalid API key` | Unknown, revoked or expired key | Create a new key |
| 401 `Invalid or expired token` / `Token issuer is not registered` | Bad OIDC token, or the issuer/audience pair is unknown | Sign in again; check the tenant's identity provider settings |
| 403 `Your role (viewer) does not allow this (budget:write)` | Missing permission | Use a role that has it (`GET /v1/permissions`) |
| 403 `Signed in, but no role is assigned to this user` | No group maps to a role and no default role | Fix `OIDC_ROLE_MAP` or set `OIDC_DEFAULT_ROLE` |
| 403 `Signed in, but not provisioned for this organisation` / `This user has been deactivated` | SCIM is in charge and the user is missing or inactive | Assign the user in the identity provider |
| 403 `This organisation is not active` | Tenant suspended, offboarded or erased | Ask the platform operator |
| 202 with a `change_request` | Approval required | Have another person approve it |
| 403 `Publishing directly needs pricebook:approve` (also allocation) | You can propose but not apply | Ask an approver, or turn on approvals |
| 409 `This price book version exists; publish a new version` | Versions are immutable | Increase `version` |
| 409 `A rate for this date, currency pair and type exists; rates are immutable` | Duplicate FX rate | Nothing to do, or use another rate type |
| 409 `Credential exists; revoke it and create a new one to rotate` | Same `credential_id` | Revoke, then create a new ID |
| 422 `Register the application first` | Credential for an unknown application | Create the application |
| 422 `end must be on or after start, at most 31 days later` | Export window too long | Split the export |
| 422 `Invalid usage event: ...` | Malformed event from a custom sender | Match the gateway event format |

### Gateway errors

| Status and message | Fix |
|---|---|
| 401 `Missing virtual key in Authorization header` | Send `Authorization: Bearer <virtual key>` |
| 403 `Invalid or revoked virtual key` | Check the key; new keys take up to 30 s to arrive |
| 400 `x-llm-use-case header is mandatory after grace period` | Send the header, or extend `ATTRIBUTION_GRACE_UNTIL` |
| 403 `Model '...' is not allowed in environment '...'` | Add the model to the credential's `allowed_models` |
| 403 `Region '...' violates tenant residency policy` | Route to an allowed region or change the policy |
| 429 `Budget exhausted for ...` | A `block` budget (or `throttle` in dev/test) is spent; raise it or wait for next month |

### FAQ

**Why are my costs zero or "unpriced"?** No price book or catalogue entry matches the
model, token class, tier and region, in the price book's currency. Publish a price book
or add the missing rate, or check that `USE_PRICE_CATALOGUE` is `true`. A non-USD price
book gets no catalogue fallback, since the catalogue is in USD. The dashboard counts these as `unpriced_event_count`.

**Why is `fx_missing_event_count` above zero?** The pricing currency differs from the
reporting currency and no FX rate exists for that day. Record one, then re-rate.

**The dashboard shows no data.** Check that calls go through the gateway (port 8081),
that the gateway's `CONTROL_PLANE_API_KEY` is the ingest key, and the gateway logs. If
the control plane was down, events wait in the spool and are replayed every 30 seconds.

**Budgets are not enforced.** Budgets need Valkey (`VALKEY_URL`) on both the control
plane and the gateway. If Valkey is unreachable, calls are allowed (fail open) and the
gateway logs it and counts them on `/health` (`budgets.unenforced_calls`); set
`BUDGET_FAIL_MODE=closed` to refuse (503) calls subject to a `block` budget or a spend
limit instead. After restoring a backup run `llm-finops rebuild-spend-counters`.

**`chargeback_gate_passed` is false.** Reconciliation variance must stay within 2% for
the recent months. With no reconciliations yet it stays false.

**Is prompt content stored?** No. Only token counts, metadata and salted hashes are
stored. Content capture is not built yet.

**Can I run without TimescaleDB?** Yes. Plain PostgreSQL 16 works; summaries are then
ordinary views instead of continuous aggregates.

**`/health` shows `"version": "0.0.0+unknown"`.** The control plane runs from source
without being installed. Install it with `pip install -e services/control-plane`.

---

## 8. Limitations and known issues

- **Not yet built (Phase 2.4 to 2.7):** budget approvals and other financial controls,
  data protection controls (content capture, retention), security hardening and the
  hybrid deployment work.
- **Alert webhooks:** not built yet. Alerts are shown on the dashboard only.
- **Audio and web search prices** are not in the public catalogue. Add
  `audio_input_tokens`, `audio_output_tokens` or `web_search_calls` rates to a price book;
  until then those calls are flagged unpriced.
- **Connectors-first mode** covers Anthropic and OpenAI usage reports. Their buckets are
  daily totals, so retries, truncation, abandoned streams and latency are seen only for
  traffic through the gateway.
- **Cost connectors:** only Anthropic and OpenAI cost APIs are pulled automatically. Azure,
  AWS, Google and vLLM costs need invoice CSV upload.
- **Detector savings rates are planning assumptions** (caching 55%, batch 50%,
  right-sizing 75%, non-production 70%), not measured from your price books.
- **Budgets fail open** when Valkey is unreachable, unless `BUDGET_FAIL_MODE=closed`.
- **Spend report window** is 366 days; FOCUS export 31 days; re-rating 92 days; evidence
  export 400 days.
- **The public sign-in endpoint** (`/v1/public/tenants/{id}/sign-in`) reveals whether an
  organisation ID exists and uses SSO.
- **Not tested against live services:** HashiCorp Vault, AWS KMS, real identity providers
  and SCIM clients (tests use request shapes and fakes).
- **Gateway configuration:** `services/gateway/bifrost/config.json` must be checked
  against the Bifrost release you deploy.
- **Licences:** the default TimescaleDB image includes Timescale License features; see
  `NOTICE`.
- **Downgrades** of the database schema are not supported; restore a backup instead.

---

## 9. Glossary

| Term | Meaning |
|---|---|
| **Allocation rule** | Rule that assigns spend that cannot be attributed directly (shared keys, cloud resources) to org units, optionally split by weight |
| **Attribution coverage** | Share of effective cost attributed directly to an application's owner |
| **Bitemporal** | Price books record both when a price is valid and when it was recorded, so past costs can be re-created "as of" a date |
| **Change request** | A proposed controlled change waiting for a second person's approval |
| **Chargeback gate** | Pass/fail check that reconciliation variance is within 2% before chargeback is trusted |
| **Connector** | Worker job that pulls a provider's daily cost report |
| **Contracted cost** | Cost at your negotiated rates |
| **Control plane** | The API and services that store, price and report usage |
| **Credential / virtual key** | Key an application uses at the gateway instead of a provider key |
| **Crypto-shredding** | Erasing data by destroying the key that encrypts it |
| **Data plane** | The gateway (edge guard plus Bifrost) that carries LLM traffic |
| **Effective cost** | What the call really costs after discounts and cache pricing |
| **Envelope encryption** | Data encrypted with a per-tenant data key, which is encrypted by a master key (KEK) |
| **FOCUS** | FinOps Open Cost and Usage Specification, a standard cost-data format |
| **FX policy** | Which FX rate applies: `daily`, `month_end` or `budget` |
| **Hash chain** | Each audit entry includes the hash of the previous one, so any edit breaks the chain |
| **Lever** | A kind of optimisation (L01 caching, L02 batch, L03 right-sizing, L08 retries, L09 truncation, L10 abandoned streams, L17 non-production hygiene) |
| **List cost** | Cost at the provider's public prices |
| **Maker-checker** | Control where the person who proposes a change cannot approve it |
| **OIDC** | OpenID Connect, the single sign-on protocol used |
| **Price book** | A versioned set of per-token prices for a provider and platform |
| **Rating** | Turning token counts into money with a price book and FX rate |
| **Reconciliation** | Comparing metered cost with provider-reported cost |
| **Reporting currency** | The one currency all figures are shown in |
| **Residency** | Rule about which regions may process a tenant's calls |
| **RLS** | Row-level security: PostgreSQL feature that keeps each tenant's rows separate |
| **SCIM** | System for Cross-domain Identity Management: how an identity provider creates and removes users |
| **Spool** | On-disk queue of usage events the gateway could not deliver yet |
| **Tenant** | One customer organisation and all of its data |
| **Token class** | `input_uncached`, `input_cache_read`, `input_cache_write_5m`, `input_cache_write_1h`, `output` (plus `reasoning`, informational) |
| **Unallocated pool** | Spend with no owner after all allocation rules |
| **Use case** | A business task (for example "support ticket") used for unit economics |
| **Valkey** | Open-source Redis-compatible store used for budget counters |
| **Waste** | Spend on retries, billed failures, truncation re-runs and abandoned streams |
