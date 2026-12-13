# LLM FinOps Platform: Technical Documentation

For developers and operators who change, extend or review the code. End users should read
[PRODUCT_MANUAL.md](PRODUCT_MANUAL.md). Topic guides live in [docs/](docs/index.md).

Version: `1.0.0.dev0` for every component (`1.0.0-dev.0` in SemVer for the Helm chart
and web UI; `test_deployment_config.py` keeps them in step). Licence: Apache 2.0.

---

## Contents

1. [Architecture overview](#1-architecture-overview)
2. [Code structure](#2-code-structure)
3. [Configuration](#3-configuration)
4. [Data models](#4-data-models)
5. [Key functions and APIs](#5-key-functions-and-apis)
6. [Data flow and control flow](#6-data-flow-and-control-flow)
7. [Error handling and logging](#7-error-handling-and-logging)
8. [Testing](#8-testing)
9. [Extension points and contributing](#9-extension-points-and-contributing)
10. [Open Questions](#10-open-questions)

---

## 1. Architecture overview

The system has three planes.

| Plane | Components | Technology |
|---|---|---|
| **Data plane** | Edge guard (`services/gateway/edge_plugin`) in front of Bifrost | Python 3.12, FastAPI, httpx; Bifrost (Go, third-party image) |
| **Control and analytics plane** | API (`app.api`), domain engines, store, worker, CLI, migrations (`services/control-plane`) | Python 3.12, FastAPI, Pydantic 2, psycopg 3, Alembic, PyJWT, cryptography, PyYAML (catalogue, `apply-config`), pyarrow (Parquet export) |
| **Presentation** | Web UI (`apps/web`), Python SDK (`sdks/python`) | Next.js (App Router, TypeScript), Node 22; Python |
| **State** | PostgreSQL 16 (+ optional TimescaleDB), Valkey | Row-level security, hypertables, continuous aggregates |

```mermaid
flowchart LR
    subgraph Apps["Applications"]
        A1["App + SDK<br/>(x-llm-* headers)"]
    end
    subgraph DP["Data plane"]
        EG["Edge guard :8081<br/>auth, policy, budgets,<br/>usage events, spool"]
        BF["Bifrost :8080<br/>(internal)"]
    end
    subgraph Providers["LLM providers"]
        P1["OpenAI / Anthropic / Azure /<br/>Bedrock / Vertex / vLLM"]
    end
    subgraph CP["Control plane"]
        API["Control-plane API :8090<br/>(FastAPI)"]
        WK["Worker<br/>(cost pull, detectors)"]
        CLI["llm-finops CLI"]
        MIG["migrate<br/>(Alembic)"]
    end
    subgraph State["State"]
        PG[("PostgreSQL 16<br/>+ TimescaleDB, RLS")]
        VK[("Valkey<br/>spend counters")]
        KMS[("Local KEK / Vault Transit /<br/>AWS KMS")]
    end
    UI["Web UI :3000<br/>(Next.js, OIDC)"]
    IDP["Identity providers<br/>(OIDC, SCIM)"]

    A1 -- "Bearer virtual key" --> EG
    EG --> BF --> P1
    EG -- "POST /v1/events/ingest(-batch)<br/>ingest key" --> API
    EG -- "GET /v1/gateway/credentials (ETag)" --> API
    EG -- "read counters" --> VK
    API -- "add spend" --> VK
    API --> PG
    WK --> PG
    WK -- "cost reports" --> P1
    CLI --> PG
    MIG --> PG
    API --> KMS
    UI -- "/api/cp/* proxy<br/>Bearer id_token or API key" --> API
    IDP -- "SCIM /scim/v2" --> API
    UI -- "OIDC PKCE" --> IDP
```

Design rules visible in the code:

- **Tenant from the credential, never from the request.** The edge guard resolves tenant,
  app and environment from the virtual key; the control plane from the API key or token.
  An event naming another tenant is rejected (`TenantMismatchError`).
- **Unknown is `NULL`, never zero.** Token classes a provider does not report stay empty.
- **Money is `Decimal`.** Rating quantises to 10 decimal places; the API returns money as
  strings.
- **Fail closed on isolation, open on availability.** RLS refuses rows when no tenant is
  set; budgets allow calls when Valkey is down; the gateway serves from its last
  credential snapshot when the control plane is down.
- **Append-only history.** Usage events, rating runs (one `is_current` row per event),
  FX rates and the audit log are never updated in place.

Diagrams: [figures/reference-architecture.png](figures/reference-architecture.png),
[figures/er-diagram.png](figures/er-diagram.png).

---

## 2. Code structure

### 2.1 Repository layout

| Path | Responsibility |
|---|---|
| `services/control-plane/` | Installable package `llm-finops-control-plane` (import name `app`) |
| `services/gateway/` | Edge guard (`edge_plugin/`), Bifrost configuration (`bifrost/`), Dockerfile |
| `apps/web/` | Next.js web UI |
| `sdks/python/` | `llm-finops-sdk` (import name `llm_finops_sdk`) |
| `deploy/helm/llm-finops/` | Helm chart and three value profiles |
| `deploy/tenant.example.yaml` | Configuration-as-code example for `apply-config` |
| `docs/` | MkDocs site (`mkdocs.yml`) |
| `uat/` | User acceptance tests, test data and runner |
| `bench/` | Gateway overhead benchmarks (in-process and k6) |
| `figures/` | Architecture and ER diagrams |
| `.github/workflows/` | CI (`ci.yml`) and image release (`release.yml`) |
| `docker-compose.yml`, `.env.example` | Single-host deployment |
| `pyproject.toml` (root) | Repository-wide pytest, coverage, ruff and mypy settings |

### 2.2 Control plane (`services/control-plane/src/app`)

| Module | Responsibility |
|---|---|
| `__init__.py` | Package marker; `__version__` read from installed package metadata |
| `config.py` | `Settings` and `OidcSettings`, read once from the environment; `Settings.validate()` refuses placeholder secrets |
| `authz.py` | Permission catalogue (`PERMISSIONS`), built-in roles, custom-role validation, `permissions_for()` |
| `service.py` | Application services: `PricingCache`, `ingest`, `cfo_dashboard`, `run_detectors`, `transition`, `rerate`, `reconcile_lines`, `focus_rows` |
| `approvals.py` | Maker-checker: change-request kinds, `propose`, `decide`, `apply`, expiry (14 days), price-book publishing, allocation-rule replacement, tenant settings |
| `audit_chain.py` | Canonical JSON, `entry_hash()` (SHA-256) and `verify()` for the per-tenant hash chain |
| `keyring.py` | Envelope encryption: `LocalKeyService`, `VaultTransitKeyService`, `AwsKmsKeyService`, `Keyring` (provision, put/get secret, destroy) |
| `spend.py` | `ValkeySpendCounters`: monthly spend per scope, read by the gateway for budgets |
| `worker.py` | Background jobs: cost-report pulls and reconciliation, detectors, for every active tenant |
| `cli.py` | `llm-finops` command: `create-api-key`, `create-platform-key`, `apply-config`, `seed-demo`, `rebuild-spend-counters` |
| `demo.py` | `seed_demo()`: sample applications, events and prices for the in-memory demo |
| `metering/normalizer.py` | `CanonicalTokenUsage`, `NormalizedUsageEvent`; per-provider usage mappers; data-quality flags |
| `rating/engine.py` | `PriceBook`, `PriceRate`, `FXRate`, `RatedUsage`, `RatingEngine` (bitemporal book selection, FX, per-class cost, re-rating) |
| `pricing/catalogue.py`, `pricing/catalogue.yaml` | Public list-price catalogue, loaded as synthetic approved price books |
| `allocation/engine.py` | Six-tier allocation (direct key, four rule types, unallocated pool) and coverage KPI |
| `optimisation/detectors.py` | `LeverDetectorEngine` (levers L01, L02, L03, L08, L09, L10, L17; one opportunity per application and use case), scoring, savings state machine |
| `reconciliation/engine.py` | Variance between rated and provider-reported cost, cause classification, chargeback gate |
| `governance/alerts_and_focus.py` | Budget alert evaluation; FOCUS 1.5 column set and row builder |
| `security/redaction.py` | PII redactor (PAN, Aadhaar, IFSC, email, phone, Luhn-checked cards) and salted hashing |
| `connectors/clients.py` | HTTP clients for the Anthropic and OpenAI cost APIs and usage reports (pagination capped at 100 pages) |
| `connectors/usage.py` | Connectors-first mode: provider usage buckets to `NormalizedUsageEvent` (`usage_source=connector_aggregated`), key/project/workspace to application mapping, stable event ids |
| `connectors/providers.py` | Parsers for provider cost payloads and invoice CSV; vLLM effective-rate helper |
| `store/base.py` | Domain dataclasses and the `Store` protocol |
| `store/memory.py` | `MemoryStore`: in-process store for demo and tests |
| `store/postgres.py` | `PostgresStore`: psycopg 3 pool; sets `app.current_tenant_id` per transaction for RLS |
| `store/codec.py` | Row ↔ dataclass conversion for events and rated usage |
| `store/variance.py` | Monthly reconciliation variance for the chargeback gate |
| `db/migrate.py` | `python -m app.db.migrate`: Alembic upgrade with the admin URL, then creates/updates the application login role |
| `db/migrations/` | Alembic environment and revisions `0001_baseline`, `0002_saas_foundations`, `0003_review_fixes`, `0004_usage_connectors`, `0005_people_and_claims` (API key owners, people on change requests, `approving` claims) |
| `api/main.py` | `create_app()` factory: wiring, authentication dependency, core routes (ingest, dashboards, reports, exports, savings, invoices, rating, prices, FX, config, keys, credentials) |
| `api/auth.py` | `Principal`, `IdpRegistry` (per-issuer JWKS, SCIM-aware), `authenticate()` |
| `api/context.py` | `Ctx`: shared dependencies passed to route modules |
| `api/models.py` | Pydantic request bodies |
| `api/platform.py` | Platform-operator routes: tenant onboarding and lifecycle |
| `api/identity.py` | Permissions, custom roles, identity provider, public sign-in lookup, tenant settings, connector secrets |
| `api/governance.py` | Change requests, audit log, chain verification, evidence export |
| `api/scim.py` | SCIM 2.0 Users and Groups |

### 2.3 Gateway (`services/gateway`)

| File | Responsibility |
|---|---|
| `edge_plugin/main.py` | FastAPI app: virtual-key auth, use-case, model and residency policy, budget check, salted hashing, proxy (JSON and streaming) to Bifrost, usage event build and delivery, disk spool and replay, credential feed refresh |
| `edge_plugin/demo_virtual_keys.json` | Demo key digests for `CREDENTIALS_SOURCE=file` |
| `bifrost/config.json` | Bifrost provider configuration; keys come from environment variables |
| `requirements.txt`, `constraints.txt` | Gateway dependencies and pinned versions |
| `tests/` | Edge-guard tests |

### 2.4 Web UI (`apps/web/src`)

| File | Responsibility |
|---|---|
| `app/page.tsx` | Single-page dashboard: KPIs, alerts, spend, savings register, approvals, exports, invoice upload, organisation sign-in form |
| `app/layout.tsx`, `app/globals.css` | Layout and styles |
| `app/api/auth/login/route.ts` | Starts OIDC (PKCE); `?org=` selects a tenant's provider |
| `app/api/auth/callback/route.ts` | Exchanges the code and stores an encrypted session cookie |
| `app/api/auth/logout/route.ts` | Clears the session |
| `app/api/cp/[...path]/route.ts` | Server-side proxy to the control plane with an allow-list of paths; adds the bearer token (or `UI_API_KEY` in anonymous mode) |
| `lib/oidc.ts` | Discovery cache per issuer, deployment and per-tenant configuration |
| `lib/session.ts` | Session cookie encryption with `SESSION_SECRET` |
| `lib/base-url.ts` | Public base URL for redirects |

### 2.5 Python SDK (`sdks/python/llm_finops_sdk/__init__.py`)

`FinOpsContext` builds attribution headers (`headers()`) and posts business outcomes
(`record_outcome()`); `generate_traceparent()` creates a W3C trace header.

---

## 3. Configuration

All services read environment variables. `.env.example` is the template; Compose and the
Helm chart pass the values through. Booleans accept `1`, `true`, `yes`, `on`.

### 3.1 Control plane and worker

| Variable | Default | Effect |
|---|---|---|
| `DATABASE_URL` | unset | PostgreSQL URL for the application role. Unset: in-memory `MemoryStore` (data lost on restart; the worker refuses to start) |
| `DEFAULT_TENANT_ID` | `org-default` (falls back to `CONTROL_PLANE_TENANT_ID`) | The deployment's own tenant, created at start |
| `DEFAULT_TENANT_NAME` | `Default organisation` | Its display name |
| `REPORTING_CURRENCY` | `USD` | Reporting currency of the default tenant |
| `CONTROL_PLANE_API_KEY` | unset | Bootstrap admin key (≥ 24 chars), registered as a SHA-256 digest at start |
| `GATEWAY_INGEST_KEY` | unset | Bootstrap `ingest` key for the gateway |
| `PLATFORM_ADMIN_KEY` | unset | Bootstrap platform-operator key (multi-tenant) |
| `CONTROL_PLANE_AUTH_DISABLED` | `false` | Every request acts as admin. In-memory only; refused with `DATABASE_URL` |
| `CONTROL_PLANE_DEMO_DATA` | `false` | Seed demo data into an empty default tenant at start |
| `CORS_ALLOW_ORIGINS` | `http://localhost:3000` | Comma-separated browser origins |
| `VALKEY_URL` | unset | Spend counters for budgets. Unset: no counters |
| `USE_PRICE_CATALOGUE` | `true` | Add the public catalogue as fallback price books |
| `PRICE_CATALOGUE_FILE` | bundled `pricing/catalogue.yaml` | Alternative catalogue |
| `OIDC_ISSUER` | unset | Enables OIDC for the default tenant |
| `OIDC_AUDIENCE` | `llm-finops` | Expected `aud` |
| `OIDC_JWKS_URL` | discovered | Override the JWKS endpoint |
| `OIDC_ROLE_CLAIM` | `groups` | Claim that holds group names |
| `OIDC_ROLE_MAP` | empty | `group=role,group=role` |
| `OIDC_TENANT_CLAIM` | unset | Claim naming the tenant (deployment provider only) |
| `OIDC_PRIVATE_HOSTS` | empty | Comma-separated hosts a tenant's identity provider may use although they resolve to private addresses. Tenant issuer and JWKS URLs must otherwise be `https` and resolve to public addresses |
| `OIDC_DEFAULT_ROLE` | unset | Role for users in no mapped group; unset refuses them |
| `TENANT_KEY_PROVIDER` | unset (`local` if `LOCAL_MASTER_KEY` is set) | `local`, `vault` or `aws-kms` |
| `LOCAL_MASTER_KEY` | unset | Base64 32-byte KEK for `local` |
| `VAULT_ADDR`, `VAULT_TOKEN` | unset | Vault Transit connection |
| `VAULT_TRANSIT_MOUNT` | `transit` | Transit mount path |
| `VAULT_KEY_PREFIX` | `llm-finops-` | Per-tenant key name prefix |
| `KMS_DELETION_WINDOW_DAYS` | `7` | AWS KMS key deletion waiting period on erasure |
| `ANTHROPIC_ADMIN_KEY`, `ANTHROPIC_COST_ACCOUNT_ID` | unset | Anthropic cost connector for the default tenant (worker) |
| `OPENAI_ADMIN_KEY`, `OPENAI_COST_ACCOUNT_ID` | unset | OpenAI cost connector for the default tenant (worker) |
| `ANTHROPIC_USAGE_INGEST`, `OPENAI_USAGE_INGEST` | `false` | Connectors-first mode: also ingest that provider's usage report as usage (default tenant). Refused for the gateway's default account |
| `USAGE_KEY_MAPPINGS` | empty | JSON: API key, project or workspace id to `{app_id, use_case_id?, environment?}` |
| `COST_PULL_INTERVAL_SECONDS` | `21600` | Worker cost-pull interval |
| `DETECTOR_INTERVAL_SECONDS` | `86400` | Worker detector interval |

Migration job (`python -m app.db.migrate`):

| Variable | Effect |
|---|---|
| `DATABASE_ADMIN_URL` | Superuser/owner URL used for Alembic |
| `APP_DB_USER`, `APP_DB_PASSWORD` | Login role created (or updated) and granted `finops_app_rw` |

### 3.2 Edge guard

| Variable | Default | Effect |
|---|---|---|
| `UPSTREAM_GATEWAY_URL` | `http://bifrost-gateway:8080` | Where calls are forwarded |
| `CONTROL_PLANE_URL` | `http://control-plane:8090` | Event and credential feed endpoint |
| `CONTROL_PLANE_API_KEY` | empty | The `ingest` key (Compose sets it from `GATEWAY_INGEST_KEY`) |
| `CONTROL_PLANE_API_KEYS` | `CONTROL_PLANE_API_KEY` | One ingest key per tenant, comma-separated (Compose: `GATEWAY_INGEST_KEYS`). The feeds are merged and each tenant's events go with its own key |
| `DISCONNECT_POLL_SECONDS` | `0.5` | How often a stream checks whether the client has left |
| `TENANT_HASH_SALT` | required | Fallback salt; a tenant's salt from the feed takes precedence. Placeholder refused unless dev mode |
| `EDGE_GUARD_DEV_MODE` | `false` | Allows a placeholder salt (local only) |
| `CREDENTIALS_SOURCE` | `file` | `file` or `control_plane` |
| `CREDENTIALS_REFRESH_SECONDS` | `30` | Feed refresh interval |
| `VIRTUAL_KEYS_FILE` | bundled demo file | Key digests in `file` mode |
| `BUFFER_DIR` | `/var/spool/llm-finops` | Spool and credential snapshot directory |
| `SPOOL_MAX_BYTES` | `52428800` | Spool size cap |
| `SPOOL_REPLAY_INTERVAL_SECONDS` | `30` | Replay interval |
| `SPOOL_REPLAY_BATCH_SIZE` | `500` | Events per replay batch |
| `VALKEY_URL` | empty | Budget counters |
| `SPEND_CACHE_SECONDS` | `2` | Counter read cache |
| `PROVIDER_REGIONS` | empty | `provider=region` pairs for residency |
| `TRUST_CLIENT_REGION` | `EDGE_GUARD_DEV_MODE` | Let `x-llm-region` (or the home region) stand in for a provider missing from `PROVIDER_REGIONS`; otherwise such calls fail closed |
| `BUDGET_FAIL_MODE` | `open` | `closed` refuses (503) calls subject to a `block` budget or spend limit while Valkey is unreachable |
| `MAX_REQUEST_BYTES` | `20971520` | Larger request bodies get 413 |
| `REFUSED_MAX_BYTES` | `SPOOL_MAX_BYTES` | Cap of each tenant's `refused-events.<tenant>.jsonl` |
| `UNAUTHORIZED_RETRY_SECONDS` | `86400` | How long events refused with 401 are retried before they are moved to the refused file |
| `ATTRIBUTION_GRACE_UNTIL` | empty | `YYYY-MM-DD` until which the credential's default use case is accepted |

### 3.3 Web UI

| Variable | Effect |
|---|---|
| `CONTROL_PLANE_INTERNAL_URL` | Control-plane URL from the UI server |
| `OIDC_ISSUER`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`, `OIDC_SCOPES` | Deployment sign-in client |
| `SESSION_SECRET` | Session cookie key (required with OIDC) |
| `SESSION_MAX_HOURS` | With a refresh token, the most a session lasts before signing in again (default 12). Add `offline_access` to `OIDC_SCOPES` where the provider needs it |
| `PUBLIC_BASE_URL` | Base for redirect URIs (default `http://localhost:3000` in `.env.example`) |
| `UI_ALLOW_ANONYMOUS`, `UI_API_KEY` | Evaluation mode: every visitor acts with this API key |

### 3.4 Compose-only

| Variable | Status |
|---|---|
| `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `VALKEY_PASSWORD` | Used by Compose to build URLs |
| `EDGE_PROXY_PORT`, `CONTROL_PLANE_PORT`, `WEB_UI_PORT` | Published ports (8081, 8090, 3000) |
| `TIMESCALEDB_IMAGE`, `VALKEY_IMAGE`, `BIFROST_IMAGE` | Image overrides; pin digests in production |
| `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `AZURE_OPENAI_*`, `AWS_*`, `GOOGLE_VERTEX_*`, `VLLM_BASE_URL` | Read by Bifrost only |

### 3.5 Hard-coded values worth knowing

| Value | Where | Note |
|---|---|---|
| Default region `ap-south-1` | `tenant`, `credential` defaults; `CredentialRequest`, `TenantCreateRequest` | Change per tenant/credential |
| Fallback region `global` | `normalize_gateway_payload` and the Python SDK when no region is given; price-rate lookup when no regional rate exists | Not a residency region |
| Approval expiry 14 days | `approvals.EXPIRY` | Constant |
| Chargeback tolerance 2% | `ReconciliationEngine.chargeback_gate_passed` | Constant |
| Detector saving rates | `LeverDetectorEngine` class constants | Planning assumptions |
| SCIM cache 30 s | `IdpRegistry.CACHE_SECONDS` | Deactivation latency |
| Pricing cache 30 s | `PricingCache(ttl_seconds=30)` | Invalidated on price changes |
| Valkey counter TTL 40 days | `spend.TTL_SECONDS` | |
| Worker restatement 3 days, backfill 30 days | `worker.RESTATEMENT_DAYS`, `BACKFILL_DAYS` | |
| Ingest batch ≤ 1000 events | `api/main.py` | |
| Demo keys `vk-demo-support-prod`, `vk-demo-agent-dev`, `vk-bench-key` | `demo_virtual_keys.json`, `bench/bench_keys.json` | Digests only; demo and benchmark use only |

No real secrets are committed: provider keys in `bifrost/config.json` are environment
references, and `.env` is ignored by git.

---

## 4. Data models

### 4.1 Database tables

Every table with `tenant_id` has row-level security
`USING (tenant_id = app_current_tenant()) WITH CHECK (same)`, where
`app_current_tenant()` reads the `app.current_tenant_id` setting. RLS is `FORCE`d except
where noted. The application connects as a login role in `finops_app_rw`
(`NOSUPERUSER NOBYPASSRLS`).

#### Tenancy and configuration

**`tenant`** (RLS not forced, so security-definer functions can list tenants)

| Column | Type | Constraints / default |
|---|---|---|
| `tenant_id` | TEXT | PK |
| `name` | TEXT | NOT NULL |
| `home_region` | TEXT | `ap-south-1` |
| `allowed_regions` | TEXT[] | `{ap-south-1}` |
| `reporting_currency` | CHAR(3) | `USD` |
| `fx_policy` | TEXT | `daily` \| `month_end` \| `budget` |
| `retention_days_meta` | INT | 395 |
| `grace_period_ends_at` | TIMESTAMPTZ | nullable |
| `status` | TEXT | `active` \| `suspended` \| `offboarded` \| `erased` |
| `require_approval` | BOOLEAN | `false` (maker-checker) |
| `status_changed_at`, `created_at` | TIMESTAMPTZ | |

**`org_node`**: PK (`tenant_id`, `node_id`, `valid_from`); `parent_id`, `node_type`
(`business_unit` \| `cost_centre` \| `team` \| `project`), `name`, `cost_centre_code`,
`owner`, `valid_to` (default 9999-12-31). Slowly changing hierarchy.

**`application`**: PK (`tenant_id`, `app_id`); `owner_node_id` (chargeback owner),
`name`, `app_type` (`internal` \| `third_party_byok` \| `vendor_embedded`), `created_at`.

**`use_case`**: PK (`tenant_id`, `use_case_id`); `app_id`, `name`, `unit_of_work`,
`batch_eligible` (nullable), `created_at`.

**`credential`** (gateway virtual keys)

| Column | Type | Constraints / default |
|---|---|---|
| `tenant_id`, `credential_id` | TEXT | PK; FK (`tenant_id`, `app_id`) → `application` |
| `app_id` | TEXT | NOT NULL |
| `key_sha256` | TEXT | UNIQUE (digest only) |
| `key_prefix` | TEXT | display |
| `environment` | TEXT | `prod` \| `staging` \| `dev` \| `test` |
| `default_use_case_id` | TEXT | nullable |
| `allowed_models`, `allowed_regions` | TEXT[] | empty = any |
| `home_region` | TEXT | `ap-south-1` |
| `rate_limit_rpm` | INT | 600 |
| `spend_limit_usd` | NUMERIC(14,4) | nullable |
| `status` | TEXT | `active` \| `revoked` \| `expired` |
| `created_at`, `updated_at` | TIMESTAMPTZ | |

**`provider_account`**: PK (`tenant_id`, `provider_account_id`); `provider`, `platform`,
`is_default_for_provider` (at most one per provider: partial unique index),
`billing_currency`.

**`allocation_rule`**: PK (`tenant_id`, `rule_type`, `match_key`, `org_node_id`);
`rule_type` `provider_key` \| `cloud_resource` \| `service_principal` \| `pct_split`;
`weight` NUMERIC(7,6) in (0, 1]. Replaced as a set.

**`budget`**: PK (`tenant_id`, `budget_id`), UNIQUE (`tenant_id`, `scope_type`,
`scope_id`); `scope_type` `tenant` \| `application` \| `use_case` \| `credential`;
`owner`; `amount_reporting` > 0; `enforcement_mode` `notify` \| `throttle` \| `block`.

#### Pricing

**`price_book`**: PK (`tenant_id`, `price_book_id`, `version`); `provider`, `platform`,
`pricing_currency`, `effective_from`, `effective_to` (valid time), `recorded_at`,
`superseded_at` (transaction time), `status` (`draft` \| `validated` \| `approved` \|
`superseded`), `source_ref`, `approved_by`, `approved_at`.

**`price_rate`**: PK (`tenant_id`, `price_book_id`, `version`, `model_version`,
`token_class`, `service_tier`, `region`); FK → `price_book` ON DELETE CASCADE;
`token_class` one of the five billable classes; `sku_id`; `unit` (`per_1m_tokens`);
`list_price`, `contracted_price` NUMERIC(20,10) ≥ 0.

**`fx_rate`** (shared reference data, no RLS, no UPDATE grant): PK `fx_rate_id`; UNIQUE
(`rate_date`, `from_currency`, `to_currency`, `rate_type`); `rate` NUMERIC(18,8) > 0;
`source`.

#### Metering and rating

**`usage_event_key`**: PK (`tenant_id`, `event_id`); `ts_start`, `first_seen_at`.
Idempotency, because hypertable unique indexes must include the time column.

**`usage_event`** (hypertable on `ts_start`, 1-day chunks, when TimescaleDB is present):
PK (`tenant_id`, `event_id`, `ts_start`). Columns:

| Group | Columns |
|---|---|
| Identity | `event_id`, `schema_version`, `request_id`, `provider_request_id`, `trace_id`, `span_id` |
| Attribution | `credential_id`, `provider_account_id`, `app_id`, `use_case_id`, `project_id`, `environment`, `workflow_id`, `agent_run_id`, `step_id`, `session_id_hash`, `end_user_id_hash` |
| Routing | `provider`, `platform`, `region`, `model_requested`, `model_served`, `service_tier`, `api_mode` (`sync` \| `batch`), `stream` |
| Tokens (BIGINT, nullable) | `input_uncached`, `input_cache_read`, `input_cache_write_5m`, `input_cache_write_1h`, `output_tokens`, `reasoning_tokens`; `non_token_units` JSONB |
| Provenance | `usage_source`, `mapper_version`, `raw_usage` JSONB |
| Outcome | `status_code`, `error_category`, `finish_reason`, `attempt_number`, `retry_of`, `fallback_from_model`, `billed_on_failure`, `client_disconnected`, `tokens_after_disconnect` |
| Performance | `latency_total_ms`, `latency_ttft_ms`, `gateway_overhead_ms` |
| Prompt | `prompt_id`, `prompt_version`, `prefix_hash`, `request_hash`, `context_window`, `context_utilization` |
| Controls | `budget_decision`, `content_captured`, `redaction_status` (`not_captured` \| `redacted` \| `dropped_backpressure` \| `dropped_fail_closed`), `data_quality_flags` TEXT[] |
| Time | `ts_start`, `ts_end`, `ingested_at` |

Configuration tables are deliberately not foreign keys here: events are accepted even
when their credential or account is unknown.

**`rating_run`**: PK (`tenant_id`, `rating_run_id`); `reason` (`ingest` \| `rerate`),
`period_start`, `period_end`, `as_of_tx_time`, `requested_by`, `events_rated`,
`restated_delta`, `started_at`, `completed_at`.

**`rated_usage`** (hypertable): PK (`tenant_id`, `event_id`, `ts_start`, `rating_run_id`);
exactly one `is_current` row per event. Copies of `app_id`, `use_case_id`,
`environment`, `provider`, `platform`, `model_served`, `provider_account_id`; `is_waste`;
`price_book_id`, `price_book_version`, `fx_rate_id`; `pricing_currency`,
`reporting_currency`; `list_cost`, `contracted_cost`, `effective_cost`,
`realised_cache_saving` and their `*_reporting` versions (NUMERIC(20,10)); `class_costs`
JSONB; `is_unpriced`; `fx_missing`; `rated_at`.

**Summaries**: `hourly_usage_summary` (from `usage_event`) and `daily_cost_summary` (from
current `rated_usage`) are continuous aggregates with TimescaleDB, plain views otherwise.
The application reads them only through `*_tenant` security-barrier views.

#### Reconciliation, savings, outcomes

**`connector_run`**: PK (`tenant_id`, `run_id`); `source` (`openai_costs` \|
`anthropic_cost_report` \| `invoice_csv` \| `cur_2_0` \| `azure_export` \|
`gcp_bigquery` \| `vllm_prometheus`), window, `status` (`running` \| `success` \|
`failed`), `row_count`, `error_message`.

**`invoice_line`**: PK (`tenant_id`, `invoice_line_id`); natural unique key (`tenant_id`,
`provider_account_id`, `source`, `period_start`, `period_end`, `model_or_meter`) so
re-imports replace; `billed_cost`, `billing_currency`.

**`reconciliation`**: PK (`tenant_id`, `recon_id`); `grain` (`daily_api` \|
`monthly_invoice`), period, `model_or_meter`, `rated_cost`, `provider_reported_cost`,
`variance_amount`, `variance_pct`, `variance_cause` (`matched` \| `bypass_traffic` \|
`not_routed` \| `unpriced_sku` \| `timing_lag` \| `credits_or_tax` \| `rounding`),
`status` (`within_tolerance` \| `open` \| `adjusted` \| `accepted`).

**`optimisation_opportunity`**: PK (`tenant_id`, `opportunity_id`), UNIQUE (`tenant_id`,
`natural_key`); lever, title, baseline and estimated monthly/annual saving, realised
saving, `confidence`, `effort`, `risk_level`, `priority_score`, `owner`,
`quality_tradeoff`, `status` (`identified` → `estimated` → `approved` → `in_progress` →
`realised` → `validated`, or `rejected`), `rejection_reason`.

**`business_outcome`**: PK (`tenant_id`, `outcome_id` BIGSERIAL); `use_case_id`,
`workflow_id`, `outcome`, `units_completed` ≥ 0.

#### Identity, keys and governance

| Table | Key | Purpose and notable columns |
|---|---|---|
| `api_key` | `key_id` | Tenant API keys: `key_sha256` UNIQUE, `key_prefix`, `role` (validated by the application), `status`, `expires_at`, `last_used_at`. RLS not forced; resolved by `auth_api_key()` (security definer) |
| `platform_api_key` | `key_id` | Platform-operator keys; not tenant data |
| `tenant_role` | (`tenant_id`, `name`) | Custom roles: `permissions` TEXT[], `description` |
| `tenant_idp` | `tenant_id`; UNIQUE (`issuer`, `audience`) | Per-tenant OIDC: `jwks_url`, `role_claim`, `role_map` JSONB, `default_role`, `enabled`. Looked up by `idp_lookup()` |
| `scim_user` | (`tenant_id`, `user_id`); unique lower(`user_name`) | `external_id`, names, `emails` TEXT[], `active` |
| `scim_group` | (`tenant_id`, `group_id`); unique lower(`display_name`) | `external_id` |
| `scim_group_member` | (`tenant_id`, `group_id`, `user_id`) | FKs to group and user, cascade |
| `tenant_key` | (`tenant_id`, `key_version`) | `provider`, `key_ref` (KEK reference), `wrapped_dek`, `status` (`active` \| `destroyed`); CHECK active ⇔ `wrapped_dek` present |
| `tenant_secret` | (`tenant_id`, `name`) | AES-256-GCM `ciphertext`, `key_version`, `updated_by` |
| `change_request` | (`tenant_id`, `request_id`) | `kind`, `summary`, `payload` JSONB, `requested_by/at`, `status`, `decided_by/at`, `decision_reason`. CHECK: approver ≠ requester |
| `audit_log` | (`tenant_id`, `audit_id`); UNIQUE (`tenant_id`, `seq`) | `actor`, `action`, `resource_type`, `resource_id`, `details` JSONB, `created_at`, `seq`, `prev_hash`, `entry_hash`. Triggers refuse UPDATE, DELETE, TRUNCATE |
| `audit_head` | `tenant_id` | `last_seq`, `last_hash` of each chain |

Database functions: `app_current_tenant()`, `auth_api_key(digest)`,
`platform_list_tenants()`, `idp_lookup(issuer, audience)`,
`erase_tenant_data(tenant)`, `audit_log_immutable()` (trigger).

```mermaid
erDiagram
    tenant ||--o{ org_node : "cost hierarchy"
    org_node ||--o{ org_node : parent
    org_node ||--o{ allocation_rule : "receives cost"
    tenant ||--o{ application : owns
    tenant ||--o{ provider_account : bills
    tenant ||--o{ price_book : prices
    price_book ||--|{ price_rate : contains
    application ||--o{ use_case : has
    application ||--o{ credential : "virtual keys"
    tenant ||--o{ usage_event : meters
    usage_event ||--|{ rated_usage : "rated by runs"
    rating_run ||--o{ rated_usage : produces
    tenant ||--o{ budget : limits
    tenant ||--o{ optimisation_opportunity : saves
    tenant ||--o{ reconciliation : reconciles
    tenant ||--o{ invoice_line : imports
    tenant ||--o{ audit_log : records
    tenant ||--|| audit_head : "chain head"
    tenant ||--o{ change_request : approves
    tenant ||--o{ tenant_key : "wraps DEK"
    tenant ||--o{ tenant_secret : stores
    tenant ||--o| tenant_idp : "signs in via"
    scim_group ||--o{ scim_group_member : has
    scim_user ||--o{ scim_group_member : "member of"
```

### 4.2 Domain classes (Python)

| Class | Module | Purpose |
|---|---|---|
| `Tenant`, `ApiKey`, `Credential`, `Application`, `UseCase`, `ProviderAccount`, `AllocationRule`, `Budget`, `RatingRun`, `AuditEntry`, `CustomRole`, `TenantIdp`, `ScimUser`, `ScimGroup`, `ChangeRequest`, `ConnectorRun`, `CostSummaryRow` | `store/base.py` | Mirror the tables above |
| `CanonicalTokenUsage` | `metering/normalizer.py` | Five billable classes plus reasoning; `total_input_tokens`, `total_billable_tokens`, `cache_hit_ratio` |
| `NormalizedUsageEvent` | `metering/normalizer.py` | One usage event (fields of `usage_event`) |
| `PriceBook`, `PriceRate`, `FXRate`, `ClassCost`, `RatedUsage`, `RestatementDelta` | `rating/engine.py` | Pricing input and rating output |
| `SavingsOpportunity` | `optimisation/detectors.py` | Register entry |
| `ProviderAggregateCost`, `ReconciliationResult` | `reconciliation/engine.py` | Provider-side cost and its comparison |
| `AllocationRegistry`, `AllocationRecord`, `AggregateAllocation` | `allocation/engine.py` | Allocation input and output |
| `SpendAlert` | `governance/alerts_and_focus.py` | Budget alert |
| `TenantKey`, `TenantSecret` | `keyring.py` | Wrapped data keys and encrypted secrets |
| `Principal` | `api/auth.py` | Authenticated caller: tenant, roles, actor, via, permissions |
| `Settings`, `OidcSettings` | `config.py` | Configuration |

### 4.3 API request bodies (`api/models.py`)

| Model | Fields (type, constraint) |
|---|---|
| `CredentialRequest` | `credential_id` (1–100), `app_id`, `environment` (`prod`\|`staging`\|`dev`\|`test`), `default_use_case_id?`, `allowed_models[]`, `allowed_regions[]`, `home_region` (`ap-south-1`), `rate_limit_rpm` (≥1, 600), `spend_limit_usd?` |
| `ApiKeyCreate` | `name` (1–100), `role` (2–40; built-in or custom) |
| `ApplicationRequest` | `owner_node_id`, `name`, `app_type` |
| `UseCaseRequest` | `app_id`, `name`, `unit_of_work`, `batch_eligible?` |
| `ProviderAccountRequest` | `provider`, `platform`, `is_default_for_provider`, `billing_currency` (3) |
| `AllocationRuleRequest` | `rule_type`, `match_key`, `org_node_id`, `weight` (Decimal, default 1) |
| `BudgetRequest` | `scope_type`, `scope_id`, `owner`, `amount` (>0), `enforcement_mode` |
| `PriceBookRequest` | `price_book_id`, `version` (≥1), `provider`, `platform`, `pricing_currency`, `effective_from`, `effective_to`, `rates[]` (≥1 `PriceRateRequest`) |
| `PriceRateRequest` | `model_version`, `token_class`, `service_tier` (`standard`), `region` (`global`), `list_price` ≥0, `contracted_price` ≥0 |
| `FxRateRequest` | `rate_date`, `from_currency`, `to_currency`, `rate_type`, `rate` (>0) |
| `RerateRequest` | `period_start`, `period_end` (inclusive), `as_of?` |
| `TransitionPayload` | `new_status`, `rejection_reason?` |
| `InvoiceCsvPayload` | `provider_account_id`, `csv_text` |
| `OutcomePayload` | `use_case_id`, `workflow_id`, `outcome`, `units_completed` (≥0) |
| `DecisionPayload` | `reason?` (≤1000) |
| `TenantSettingsRequest` | `name?`, `require_approval?`, `home_region?`, `allowed_regions?` |
| `TenantCreateRequest` | `tenant_id` (`^[a-z0-9][a-z0-9-]{2,62}$`), `name`, `reporting_currency`, `home_region`, `allowed_regions`, `require_approval` (default `true`), `admin_key_name` |
| `EraseRequest` | `confirm_tenant_id` |
| `IdpRequest` | `issuer` (https), `client_id`, `jwks_url?` (https), `role_claim`, `role_map`, `default_role?`, `enabled` |
| `RoleRequest` | `permissions[]`, `description` (≤500) |
| `ConnectorSecretRequest` | `admin_key` (≥10), `provider_account_id` |

---

## 5. Key functions and APIs

### 5.1 HTTP API (control plane, port 8090)

Authentication: `X-API-Key: <key>` or `Authorization: Bearer <API key | OIDC id_token>`.
Every route except `/health` and the public sign-in lookup needs a credential and the
listed permission. OpenAPI: `/docs`.

| Method and path | Permission | Returns |
|---|---|---|
| `GET /health` | none | `{status, component, version, storage}` |
| `GET /v1/me` | any | Tenant, roles, permissions, actor, `require_approval` |
| `POST /v1/events/ingest` | `ingest` | `{event_id, duplicate, ...}`; 422 if malformed |
| `POST /v1/events/ingest-batch` | `ingest` | Per-event results; ≤ 1000 events |
| `POST /v1/outcomes` | `ingest` | Recorded outcome |
| `GET /v1/gateway/credentials` | `ingest` | Credential feed with the tenant salt, per-credential budgets and `use_case_budgets`; `ETag`, 304 on `If-None-Match` |
| `GET /v1/dashboards/cfo` | `read` | KPIs and alerts for the current month |
| `GET /v1/reports/spend?start&end&group_by` | `read` | Grouped rows; ≤ 366 days |
| `GET /v1/exports/focus-1.5?start&end&format` | `read` | JSON rows or CSV/Parquet file; ≤ 31 days |
| `GET /v1/optimisations` | `read` | Savings register |
| `POST /v1/optimisations/detect?window_days` | `savings:manage` | `{changed}`; window 1–31 |
| `POST /v1/optimisations/{id}/transition` | `savings:manage` (+`savings:approve` to validate) | Updated opportunity, or 202 change request |
| `POST /v1/invoices/upload` | `invoice:upload` | Reconciliation results |
| `POST /v1/rating/runs` | `rating:run` | `{rating_run_id, events_rated, restated_delta}`; ≤ 92 days |
| `GET /v1/price-books` | `read` | Price books with rates |
| `POST /v1/price-books` | `pricebook:propose` (+`pricebook:approve` to publish directly) | 201 published or 202 change request |
| `POST /v1/fx-rates` | `fx:write` | 201; 409 if it exists |
| `GET /v1/config` | `read` | Applications, use cases, accounts, rules, budgets |
| `PUT /v1/config/applications/{id}`, `/use-cases/{id}`, `/provider-accounts/{id}` | `config:write` | Saved item |
| `PUT /v1/config/allocation-rules` | `allocation:propose` (+`allocation:approve`) | Rules replaced, or 202 |
| `PUT /v1/config/budgets/{id}` | `budget:write` | Saved budget |
| `GET/POST /v1/admin/api-keys`, `DELETE /v1/admin/api-keys/{id}` | `keys:manage` | Keys; POST returns the raw key once |
| `GET/POST /v1/admin/credentials`, `DELETE .../{id}` | `credentials:manage` | Credentials; POST returns `virtual_key` once |
| `GET /v1/permissions` | `read` | Permission catalogue |
| `GET /v1/admin/roles`, `PUT/DELETE /v1/admin/roles/{name}` | `roles:manage` | Custom roles; 409 when in use |
| `GET/PUT /v1/admin/identity-provider` | `identity:manage` | Tenant OIDC settings |
| `GET /v1/public/tenants/{id}/sign-in` | none | Issuer and client ID for the UI; 404 if no SSO |
| `GET/PUT /v1/admin/settings` | `settings:manage` | Tenant settings with `version`, or 202; PUT `base_version` → 409 when stale |
| `GET /v1/admin/connectors`, `PUT /v1/admin/connectors/{source}` | `settings:manage` | Connector status; secrets write-only (`anthropic`, `openai`) |
| `GET /v1/change-requests[?status]`, `GET .../{id}` | `read` | Change requests |
| `POST /v1/change-requests/{id}/approve` \| `reject` | the kind's approve permission | Decided request; 403 for self-approval |
| `POST /v1/change-requests/{id}/withdraw` | `read`; only the requester may withdraw (`approvals.decide`) | Withdrawn request |
| `GET /v1/admin/audit-log` | `audit:read` | Recent entries |
| `GET /v1/audit/verify` | `audit:read` | `{ok, entries_checked, head, problems, checked_at}` |
| `GET /v1/audit/evidence?start&end` | `audit:read` | Evidence pack with manifest SHA-256; ≤ 400 days |
| `GET/POST /v1/platform/tenants` | platform key | List; onboard (201, returns first admin key) |
| `POST /v1/platform/tenants/{id}/suspend` \| `resume` \| `offboard` \| `erase` | platform key | Updated tenant |
| `/scim/v2/ServiceProviderConfig`, `ResourceTypes`, `Schemas`, `Users[/{id}]`, `Groups[/{id}]` | `scim` | SCIM 2.0 resources (GET, POST, PUT, PATCH, DELETE) |

Edge guard (port 8081): `GET /health`; `POST /v1/{path}` proxies any OpenAI-compatible
POST to Bifrost.

### 5.2 Python functions

| Function | Parameters | Returns / effect |
|---|---|---|
| `app.api.main.create_app(settings=None, store=None, counters=None, jwks_factory=default_jwks_factory, key_service=None, clock=now_utc, url_policy=None)` | Optional injected dependencies (all have production defaults) | Configured `FastAPI` app; validates settings, bootstraps tenant and keys |
| `service.ingest(store, pricing, tenant, payload, counters=None)` | Gateway event dict | `IngestResult(event, rated, duplicate)`; raises `TenantMismatchError`, `KeyError`, `ValueError`, `TypeError` |
| `service.cfo_dashboard(store, tenant, today)` | | Totals, alerts, variances, pipeline |
| `service.run_detectors(store, tenant, now, window_days=7, max_events=200_000)` | | Number of opportunities changed |
| `service.rerate(store, pricing, tenant, start, end, actor, as_of)` | | `RatingRun` with `events_rated`, `restated_delta` |
| `service.reconcile_lines(...)` | Provider cost lines | `ReconciliationResult` list, saved |
| `service.focus_rows(store, tenant_id, start, end)` | | FOCUS 1.5 dicts |
| `normalize_provider_usage(provider, platform, raw_usage, model_served="")` | Provider usage block | `(CanonicalTokenUsage, mapper_version)` |
| `normalize_gateway_payload(payload, seen_event_ids=None)` | Event dict | `NormalizedUsageEvent` with data-quality flags (`untagged`, `estimated_usage`, `clock_skew`, `duplicate_event`, ...) |
| `RatingEngine.book_chain(books, tenant_id, provider, platform, usage_ts, as_of_tx_time=None)` | | Every approved book valid at `usage_ts` as known at `as_of_tx_time`, in lookup order (current version of each tenant book, newest first, then the catalogue) |
| `RatingEngine.rate_event(event, price_books, fx_rates, reporting_currency, fx_policy, ...)` | | `RatedUsage` |
| `RatingEngine.re_rate_period(...)` | | New rated rows and `RestatementDelta`s |
| `allocate_amount(app_id, provider, platform, amount, registry)` | Summary row values | Allocations used by the dashboard for attribution coverage and unallocated spend |
| `AllocationEngine.allocate_event(event, rated, registry, ...)` | | `AllocationRecord` list (tier 1 direct, tiers 2–5 rules, tier 6 `unallocated-pool`); per-event variant, used by tests only |
| `ReconciliationEngine.reconcile(...)` / `chargeback_gate_passed(variances, max_pct=2.0)` | | Results / bool |
| `LeverDetectorEngine.detect_all(events, ...)` | | `SavingsOpportunity` list |
| `transition_opportunity(opp, new_status, ...)` | | Validated state change per `ALLOWED_TRANSITIONS` |
| `approvals.propose / decide / apply` | | Change-request lifecycle; `ConflictError`, `DecisionError` |
| `audit_chain.entry_hash(...)` / `verify(entries, head=None, from_genesis=True)` | | SHA-256 hex / `ChainCheck` |
| `Keyring.provision(tenant_id)`, `put_secret`, `get_secret`, `destroy` | | Tenant key lifecycle; `KeyringUnavailableError` |
| `key_service_from_env()` | | `KeyService` or `None` |
| `authenticate(store, idps, authorization, x_api_key)` | Headers | `Principal`; raises 401/403 |
| `PIIRedactor.redact(text, ...)` / `salted_sha256(value, salt)` | | `RedactionResult` / hex digest |
| `worker.run_all_tenants(store, keyring, default_tenant_id, env_connectors, now, pull, detect)` | | Per-tenant job counts |
| `cli.apply_config(store, tenant_id, doc, actor="cli")` | Parsed YAML | Counts per section |

---

## 6. Data flow and control flow

### 6.1 An LLM call

```mermaid
sequenceDiagram
    participant App
    participant EG as Edge guard
    participant VK as Valkey
    participant BF as Bifrost
    participant P as Provider
    participant CP as Control plane
    participant DB as PostgreSQL

    App->>EG: POST /v1/chat/completions (Bearer vk, x-llm-use-case)
    EG->>EG: SHA-256(vk) → credential (tenant, app, env)
    EG->>EG: use case, model, residency checks (400/403)
    EG->>VK: month-to-date spend per scope (cached 2 s)
    VK-->>EG: totals → allow / warn / throttle, or 429
    EG->>BF: forward request
    BF->>P: provider call
    P-->>BF: response (JSON or SSE stream)
    BF-->>EG: response
    EG-->>App: response (+ X-Budget-Status)
    EG--)CP: POST /v1/events/ingest (background; spool on failure)
    CP->>CP: normalise → rate (price book + FX)
    CP->>DB: usage_event_key, usage_event, rated_usage (RLS)
    CP->>VK: add effective cost to tenant/app/use-case/credential counters (cost > 0 only)
```

1. **Authentication** at the edge guard uses the digest of the virtual key against the
   credential map (from the control-plane feed every 30 s, or a file; on a network error
   or 5xx the last good feed stays, on 401/403 that tenant's credentials are dropped). One edge guard
   can serve several tenants: it fetches one feed per ingest key in
   `CONTROL_PLANE_API_KEYS`, merges them, and snapshots them all to disk.
2. **Policy**: use case (or default during grace), `allowed_models`, region from
   `PROVIDER_REGIONS` against allowed regions; a provider with no entry is refused (403)
   when regions are restricted, unless `TRUST_CLIENT_REGION` (then client header, else
   home region). Request bodies over `MAX_REQUEST_BYTES` are refused (413) first.
3. **Budgets**: the credential's tenant, application and credential budgets, plus the
   budget of the use case the call names (the feed's `use_case_budgets`). `notify` never blocks; `throttle` rejects dev/test at 100%; `block`
   rejects all at 100%; warn at 80%. A credential's `spend_limit_usd` acts as `throttle`.
   Before that, the credential's `rate_limit_rpm` is enforced in one-minute windows
   (Valkey key `rpm:{tenant}:{credential}:{minute}`, shared by replicas; a per-process
   count without Valkey): over the limit is 429 with `Retry-After`.
4. **Event**: identifiers hashed with the tenant's salt; usage from the provider response
   (or estimated and flagged); `x-llm-retry-of` becomes `retry_of`. Streaming captures
   TTFT and client disconnects: the client is watched every `DISCONNECT_POLL_SECONDS`
   while the model is still generating, upstream is closed as soon as it leaves, and
   `tokens_after_disconnect` = reported output tokens minus those delivered (estimated
   at four characters a token; null when the provider reported no usage). If
   Bifrost does not answer, the client gets 502 `upstream_unavailable` and a 502 event
   is still metered.
5. **Delivery**: posted without delaying the response. Failures go to the spool
   (bounded by `SPOOL_MAX_BYTES`) and are replayed in batches; only acknowledged events
   leave the spool. Permanent rejections are dropped and logged; events refused with 403
   (or with 401 for longer than `UNAUTHORIZED_RETRY_SECONDS`) move to
   `refused-events.<tenant>.jsonl`, so they cannot fill the spool; a spool line that is not
   valid JSON is moved to `undelivered-events.bad.jsonl`. A replay interrupted by a
   restart resumes from `undelivered-events.replaying`.
6. **Ingestion** (`service.ingest`): tenant check, idempotency on `event_id`, normalise
   (token counts must be whole numbers ≥ 0, non-token units finite and ≥ 0, else 422),
   rate, store, update counters.

### 6.2 Rating

`RatingEngine.book_chain` lists every approved book for the provider/platform valid at the
event time, as known at the transaction time (bitemporal): the current version of each
tenant book (newest first), then the public catalogue (`approved_by = "public-catalogue"`).
The primary book is the newest tenant book that lists the served model (else the newest
tenant book, else the catalogue); it fixes the pricing currency. A model, token class,
tier or region the primary book does not list is looked up, rate by rate, in the rest of
the chain in the same currency. `RatedUsage` names the primary book whenever it priced
any class, else the first book that did. Each token class is priced
per million tokens at list and contracted rates; effective cost reflects cache pricing.
Non-token usage in `non_token_units` is rated too: `audio_input_tokens` and
`audio_output_tokens` per million, `web_search_calls` per thousand (the rate's `unit`:
`per_1m_tokens`, `per_1k_units` or `per_unit`). A unit with no rate marks the event
unpriced. The public catalogue has no audio or web search prices: add them to a tenant
price book.
FX converts to the reporting currency by the tenant's `fx_policy`. Missing price →
`is_unpriced`; missing FX → `fx_missing`. Re-rating writes a new `rating_run` and flips
`is_current`.

### 6.3 Request handling in the control plane

`create_app` builds `Settings`, the store (`PostgresStore` if `DATABASE_URL`, else
`MemoryStore`), `PricingCache`, `Keyring`, `IdpRegistry`, then registers routes. Each
route depends on `require(permission)`, which depends on `principal()`:

1. `authenticate()` resolves an API key digest (`auth_api_key()`), a platform key, or a
   JWT (issuer + audience → tenant provider → JWKS signature check → SCIM user/group
   roles if provisioned, else role map).
2. Inactive tenants get 403.
3. The permission is checked against the union of the principal's roles.
4. `PostgresStore` opens a transaction and sets `app.current_tenant_id`; RLS filters rows.
5. Controlled changes call `approvals.propose` when `require_approval` is on, returning
   202 with the change request; otherwise they apply and audit directly.
6. `audit()` appends a hash-chained entry (seq, prev_hash, entry_hash) and moves
   `audit_head`.

### 6.4 Worker

`python -m app.worker` loops two jobs: cost pull (every `COST_PULL_INTERVAL_SECONDS`) and
detectors (every `DETECTOR_INTERVAL_SECONDS`), for each active tenant. Where a connector
has `ingest_usage` (connectors-first mode), the cost pull first reads the provider's usage
report and ingests each bucket through `service.ingest`, so it is rated and allocated
before the day is reconciled; a failed usage pull is logged and the cost pull still runs. Connectors come
from environment variables for the default tenant, and from encrypted tenant secrets for
others. The pull re-fetches the last 3 days (restatement) and back-fills up to 30 days,
records a `connector_run`, and reconciles against rated usage. `--once` runs both and
exits.

### 6.5 Tenant lifecycle

Onboard (provision DEK, salt secret, first admin key) → `active` ⇄ `suspended` →
`offboarded` (keys and credentials revoked) → `erased` (`erase_tenant_data()` deletes data;
`Keyring.destroy` destroys the KEK/DEK, so any remaining ciphertext is unreadable). The
tenant row and audit log are kept.

---

## 7. Error handling and logging

### 7.1 Errors

| Layer | Strategy |
|---|---|
| Configuration | `Settings.validate()` and gateway module start-up raise `RuntimeError` with an actionable message; the process does not start |
| API input | Pydantic validation → 422 with field details; domain checks raise `HTTPException` (400/403/404/409/422) with plain-language `detail` |
| Authentication | 401 for missing/invalid credentials, 403 for missing permission, inactive tenant, unprovisioned or deactivated user |
| Maker-checker | 202 with a change request; `ConflictError` → 409 when state changed since proposal; `DecisionError` → 403/409 |
| Ingestion | Malformed event → 422; tenant mismatch → rejected; duplicates → success with `duplicate: true` |
| Unhandled | Global handler logs the stack trace and returns 500 `{"detail": "Internal error"}` (no internals leaked) |
| Gateway delivery | Retried through the spool; permanent 4xx rejections dropped with a log line |
| Budgets | Valkey errors are logged and the call allowed (fail open) unless `BUDGET_FAIL_MODE=closed` (503 for calls under a `block` budget or spend limit); spend counter update failures are logged as warnings |
| Connectors | Failures recorded in `connector_run.error_message`; the loop continues with other tenants |
| Database | RLS fails closed when no tenant is set; audit triggers raise on modification; `change_request` CHECK refuses self-approval |

### 7.2 Logging

Standard library `logging` with named loggers: `control_plane`, `worker`, `edge_guard`.
The worker configures `INFO` with `%(asctime)s %(levelname)s %(name)s %(message)s`; the
API and gateway use uvicorn's logging configuration. Logs go to stdout/stderr for the
container runtime to collect.

Never logged: raw API keys, virtual keys, provider keys, prompt or response content.
Secrets are stored as SHA-256 digests (keys) or AES-256-GCM ciphertext (tenant secrets).
Business events that matter for audit go to `audit_log`, not to logs.

---

## 8. Testing

### 8.1 Suites

| Suite | Location | What it covers |
|---|---|---|
| Control-plane unit and API tests | `services/control-plane/tests/` | API (auth, permissions, ingest, exports), SaaS features (`test_saas_api.py`), keyring fakes for Vault/KMS, CLI, connectors, price catalogue, spend counters, phase-0 regressions, platform core engines |
| Store contract | `test_store_contract.py`, `test_api_postgres.py` | Same behaviour for `MemoryStore` and `PostgresStore` (embedded PostgreSQL via `pgserver`; skipped if unavailable) |
| Gateway | `services/gateway/tests/` | Edge-guard auth, policy, budgets, spool, streaming, tenant salts |
| SDK | `sdks/python/tests/` | Header building and outcomes |
| UAT | `uat/` | UAT-01 to UAT-11 and UAT-15 to UAT-26, data in `uat/data/`, `uat/test_data/` and `uat/cfo_dashboard/`, evidence written to `build/uat/`. UAT-16 replays 101 generated days through the engines and renders the CFO dashboard page |

CI is the record of the current test results and coverage. Tests use `hypothesis` for property-based cases and `fakeredis` for
Valkey.

### 8.2 Running tests

```bash
python -m venv .venv && . .venv/bin/activate
pip install -c services/control-plane/constraints.txt -e "services/control-plane[dev]"
pip install -c services/gateway/constraints.txt -r services/gateway/requirements.txt
pip install -e sdks/python

pytest -m "not uat"                       # unit + integration (+ PostgreSQL if pgserver works)
pytest -m "not uat" --cov --cov-report=term
python uat/run_uat.py                     # UAT; run separately from the line above
ruff check . && ruff format --check .
mypy
mkdocs build --strict

cd apps/web && npm ci && npm run typecheck && npm run build
```

Run the UAT suite separately from the service tests: one pytest process over both trees
fails with a `conftest` import name collision.

CI (`.github/workflows/ci.yml`) runs lint, format, types, catalogue validation, tests
with coverage, UAT (evidence uploaded as an artifact), `pip-audit`, the web build and
`npm audit`, `docker compose config`, image builds, the docs build and Helm lint/render of
every profile.

---

## 9. Extension points and contributing

### 9.1 Extension points

| To add | Where | Steps |
|---|---|---|
| A storage backend | `store/base.py` | Implement the `Store` protocol; run `test_store_contract.py` against it |
| A provider's usage format | `metering/normalizer.py` | Add a branch in `normalize_provider_usage` returning disjoint classes and a new `mapper_version`; add gateway prefix in `MODEL_PROVIDER_PREFIXES` / `PROVIDER_PLATFORMS` |
| Catalogue prices | `pricing/catalogue.yaml` or `PRICE_CATALOGUE_FILE` | CI validates the file |
| A cost connector | `connectors/clients.py`, `connectors/providers.py` | Implement `CostApiClient.fetch(start, end_exclusive)`; register in `worker.CLIENTS`; extend `CONNECTOR_SOURCES` and the `connector_run.source` CHECK by migration |
| An optimisation lever | `optimisation/detectors.py` | Add detection in `LeverDetectorEngine.detect_all` with a stable `natural_key` |
| A permission or built-in role | `authz.py` | Add to `PERMISSIONS` / `BUILTIN_ROLES`; guard routes with `require("...")` |
| A controlled change kind | `approvals.py` | Add to `KINDS` (approve permission, apply function) and the `change_request.kind` CHECK |
| A key provider | `keyring.py` | Implement `KeyService` (`create_kek`, `wrap`, `unwrap`, `destroy_kek`); hook into `key_service_from_env` |
| A route module | `api/` | Write `register(app, ctx)` using `ctx.require`, `ctx.audit`; call it from `create_app` |
| Schema changes | `db/migrations/versions/` | New Alembic revision; enable RLS on new tenant tables; grant to `finops_app_rw`; no downgrade |
| UI sections | `apps/web/src/app/page.tsx` | Add the path to the proxy allow-list in `api/cp/[...path]/route.ts` |

### 9.2 Contributing

Read [CONTRIBUTING.md](CONTRIBUTING.md) and [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).
In short:

- Branch from `main`; one topic per pull request; update `CHANGELOG.md`.
- All checks in 8.2 must pass; add tests for behaviour changes, and a UAT case for
  user-visible acceptance criteria.
- Python 3.12, `ruff` (line length and rules in root `pyproject.toml`), strict `mypy`.
- Never commit secrets; `.env` is ignored. Report vulnerabilities as described in
  [SECURITY.md](SECURITY.md).
- New tenant tables must have forced RLS and appear in the erase order.
- Contributions are under Apache 2.0.

---

## 10. Open Questions

1. **Alert webhooks and content capture** (`SLACK_WEBHOOK_URL`, `TEAMS_WEBHOOK_URL`,
   `CONTENT_CAPTURE_ENABLED`) were removed from Compose because nothing read them. They
   return with alerting and Phase 2.5.
2. **`PIIRedactor`** exists and is tested but is not called by the gateway, because content
   is not captured. Where will it run once content capture exists?
3. **Unused model**: `ApiKeyRequest` in `api/models.py` is not used by any route
   (`ApiKeyCreate` is). Remove it?
4. **`org_node`** has a table but no API or `apply-config` section; allocation uses
   `owner_node_id` strings. Is the hierarchy meant to be managed?
5. **`rate_limit_rpm`** is enforced by the edge guard in fixed one-minute windows. Is a
   sliding window or a token bucket wanted?
6. **Allocation**: the dashboard allocates summary rows with `allocate_amount`; the
   per-event `AllocationEngine` is used only by tests, and allocation results are not
   persisted. Is a chargeback ledger planned?
7. **Versioning**: one version for every component, checked by a test. Should a release
   script bump them together?
8. **Gateway version**: the edge guard's `VERSION` constant is kept in step by the same test.
9. **Bifrost configuration** mixes `${VAR}` and `env:VAR` key syntax; needs checking against
   the Bifrost release in use.
10. **External services not tested live**: Vault Transit, AWS KMS, real IdPs and SCIM
    clients, and the TimescaleDB erase path (CI only).
