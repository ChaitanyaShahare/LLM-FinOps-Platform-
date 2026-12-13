# LLM FinOps Platform

**Open-source, provider-agnostic cost management and token optimisation for large language models.**
An OpenAI-compatible gateway edge guard meters every LLM call and enforces budgets and residency;
a control plane prices usage with contracted rates, reconciles it with provider invoices, allocates
spend to teams, and identifies concrete savings.

[![CI](https://github.com/ChaitanyaShahare/LLM-FinOps-Platform-/actions/workflows/ci.yml/badge.svg)](https://github.com/ChaitanyaShahare/LLM-FinOps-Platform-/actions/workflows/ci.yml)
[![Version](https://img.shields.io/badge/version-1.0.0.dev0-blue)](CHANGELOG.md)
[![License](https://img.shields.io/badge/license-Apache%202.0-green)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.12%2B-blue?logo=python)](services/control-plane/pyproject.toml)
[![Node](https://img.shields.io/badge/node-22-green?logo=node.js)](apps/web/package.json)

**Status:** `1.0.0.dev0`, a release candidate for self-hosting by a single organisation,
with multi-tenant SaaS foundations (per-tenant SSO and SCIM, maker-checker approvals,
hash-chained audit). Read [SECURITY.md](SECURITY.md) and the
[known limitations](PRODUCT_MANUAL.md#8-limitations-and-known-issues) before using real data.

## Who is it for?

- **Finance and FinOps teams** who need to know what LLM usage costs, who spent it, and
  whether the provider invoice agrees.
- **Platform and engineering teams** who want one OpenAI-compatible endpoint in front of
  every provider, with per-application keys, budgets, rate limits and residency rules.
- **Application teams** who want to see cost per business outcome (cost per resolved
  ticket, per reviewed file) and the savings they can make.

## How it fits together

```mermaid
flowchart LR
    App["Your applications<br/>(optional Python SDK)"] -->|OpenAI-compatible calls<br/>+ virtual key| Edge["Gateway edge guard<br/>:8081"]
    Edge -->|routes| Bifrost["Bifrost"] --> Providers["OpenAI · Anthropic · Azure OpenAI<br/>Bedrock · Vertex AI · vLLM"]
    Edge -->|usage events| CP["Control plane API<br/>:8090"]
    Connectors["Provider cost and<br/>usage reports"] --> CP
    CP --- DB[("PostgreSQL<br/>+ row-level security")]
    Edge --- Valkey[("Valkey<br/>budget counters")]
    UI["Web UI :3000<br/>dashboards, savings, approvals"] --> CP
```

| Component | Folder | What it is |
|---|---|---|
| Control plane | [`services/control-plane`](services/control-plane) | FastAPI service and worker: pricing, reporting, reconciliation, savings, approvals, audit |
| Gateway edge guard | [`services/gateway`](services/gateway) | FastAPI proxy in front of [Bifrost](https://github.com/maximhq/bifrost): virtual keys, budgets, residency, metering |
| Web UI | [`apps/web`](apps/web) | Next.js dashboard for people (month to date, spend by application, savings, approvals, exports) |
| Python SDK | [`sdks/python`](sdks/python) | Small client library for **your** applications: attribution headers and outcome reporting. It has no user interface |
| Deployment | [`docker-compose.yml`](docker-compose.yml), [`deploy/helm`](deploy/helm/llm-finops) | Single-host Compose stack and a Helm chart |

---

## Key features

- **Connectors-first start.** No gateway changes required on day one: Anthropic and OpenAI usage reports are ingested and mapped to applications by API key, project, or workspace ([guide](docs/guides/connectors.md)). Add the gateway later for per-call latency, stream, and retry detail.
- **Gateway metering & policy enforcement.** FastAPI edge guard in front of [Bifrost](https://github.com/maximhq/bifrost) supporting OpenAI, Anthropic, Azure OpenAI, AWS Bedrock, Google Vertex AI, and self-hosted vLLM. Tenant, application, and environment are derived from the virtual key—never from client headers.
- **Exact bitemporal pricing.** Usage is normalised into six disjoint token classes (`input_uncached`, `input_cache_read`, `input_cache_write_5m`, `input_cache_write_1h`, `output`, plus informational `reasoning`); bitemporal price books store rates to 10 decimal places (`Decimal`); FX converts to one reporting currency; a bundled public list-price catalogue serves as fallback.
- **Reporting & FOCUS 1.5 export.** CFO dashboard, spend breakdowns by application, use case, model, provider, or environment, and FOCUS 1.5 exports in JSON, CSV, and Parquet.
- **Automated reconciliation.** Anthropic and OpenAI cost APIs and uploaded invoice CSVs are reconciled against metered cost with named variance causes (`bypass_traffic`, `unpriced_model`, `timing_lag`, `not_routed`, etc.) and a 2% chargeback gate.
- **Savings register.** Seven optimisation detectors (prompt caching, batch API, model right-sizing, retry waste, truncation re-runs, abandoned streams, and non-production hygiene) with an approval and validation workflow.
- **Runtime guardrails.** Monthly budgets (`notify`, `throttle`, `block`), per-credential USD spend limits and RPM rate limits, model allow-lists, and data residency checks by provider route region (`PROVIDER_REGIONS`).
- **Enterprise security & multi-tenancy.** PostgreSQL row-level security (RLS), API keys and OIDC PKCE SSO, 20 fine-grained permissions with custom roles, SCIM 2.0 provisioning, maker-checker approvals (compared by person, not credential), tamper-evident SHA-256 hash-chained audit log, and per-tenant AES-256-GCM envelope encryption (local, HashiCorp Vault Transit, or AWS KMS) with crypto-shredding erasure.

---

## Quick start

New here? The [installation guide](docs/INSTALLATION.md) walks through every path with
screenshots of a working installation. The fastest look needs only Python (option 2).

### Option 1: Full stack with Docker Compose (recommended)

Requires Docker Engine 24+ with the Compose plugin, 2 CPUs, 4 GB RAM, and at least one upstream LLM provider API key.

```bash
git clone https://github.com/ChaitanyaShahare/LLM-FinOps-Platform-.git llm-finops && cd llm-finops
cp .env.example .env                 # fill every REQUIRED secret (e.g. openssl rand -hex 32)
docker compose up -d --build
curl -s http://localhost:8090/health # {"status":"ok","component":"control-plane",...}
curl -s http://localhost:8081/health # {"status":"ok","component":"gateway-edge-guard",...}
```

| Service | URL | Notes |
|---|---|---|
| Web UI | <http://localhost:3000> | OIDC sign-in (or evaluation mode with `UI_ALLOW_ANONYMOUS=true`) |
| Control-plane API & OpenAPI docs | <http://localhost:8090/docs> | Authenticate with `X-API-Key: <CONTROL_PLANE_API_KEY>` |
| Gateway Edge Guard (OpenAI-compatible) | <http://localhost:8081/v1> | Authenticate with `Authorization: Bearer <virtual_key>` |

### Option 2: Try locally without Docker (in-memory demo data)

Requires Python 3.12+.

**Linux / macOS (bash):**

```bash
python -m venv .venv && source .venv/bin/activate
pip install -c services/control-plane/constraints.txt -e "services/control-plane[dev]"
export CONTROL_PLANE_API_KEY=$(openssl rand -hex 32)
export CONTROL_PLANE_DEMO_DATA=true
uvicorn --factory app.api.main:create_app --port 8090
```

**Windows (PowerShell):**

```powershell
python -m venv .venv; .\.venv\Scripts\Activate.ps1
pip install -c services/control-plane/constraints.txt -e "services/control-plane[dev]"
$env:CONTROL_PLANE_API_KEY = -join ((1..32) | ForEach-Object { "{0:x2}" -f (Get-Random -Maximum 256) })
$env:CONTROL_PLANE_DEMO_DATA = "true"
uvicorn --factory app.api.main:create_app --port 8090
```

Verify in another terminal:

```bash
curl -s http://localhost:8090/health
curl -s -H "X-API-Key: $CONTROL_PLANE_API_KEY" http://localhost:8090/v1/dashboards/cfo
```

---

## Installation

| How | Use it for | Guide |
|---|---|---|
| Docker Compose | A full single-host installation | [Installation guide, path A](docs/INSTALLATION.md#a-docker-compose-single-host) |
| Python packages | Evaluation, development, CI, no Docker | [Installation guide, path B](docs/INSTALLATION.md#b-python-packages-without-docker) |
| Kubernetes (Helm) | Production clusters (`values-small-org.yaml`, `values-full-vpc.yaml`, `values-hybrid-data-plane.yaml`) | [Installation guide, path C](docs/INSTALLATION.md#c-kubernetes-helm), [Kubernetes guide](docs/guides/kubernetes.md) |

Before real use: pin container image digests in `.env`, enable
[backups](docs/operations/backup-restore.md), configure OIDC sign-in
([authentication guide](docs/guides/authentication.md)) and set `PROVIDER_REGIONS`.

### Development install (contributors)

Requires Python 3.12+ and, for the web UI, Node.js 22+.

```bash
python -m venv .venv
source .venv/bin/activate                              # Windows PowerShell: .\.venv\Scripts\Activate.ps1
pip install -c services/control-plane/constraints.txt -e "services/control-plane[dev]"
pip install -c services/gateway/constraints.txt -e "services/gateway[dev]"
pip install -e sdks/python
cd apps/web && npm ci && cd ../..                      # web UI (optional)
```

---

## Folder structure

```text
.
├── apps/
│   └── web/                         Next.js 15 TypeScript web UI (dashboard, savings, approvals, exports)
│       ├── src/app/                 App Router pages, styles, OIDC auth routes (/api/auth/*), and API proxy (/api/cp/*)
│       ├── src/lib/                 OIDC client flow, A256GCM session cookie sealing, and outbound SSRF URL policy
│       ├── Dockerfile               Multi-stage standalone Next.js container build
│       ├── next.config.mjs          Next.js standalone output configuration
│       └── package.json             Web UI dependencies and scripts (dev, build, start, typecheck)
├── services/
│   ├── control-plane/               Python package llm-finops-control-plane (import: app)
│   │   ├── src/app/api/             FastAPI app factory, auth, route modules, and Pydantic request models
│   │   ├── src/app/metering/        Provider usage normalisation into six disjoint token classes
│   │   ├── src/app/rating/          Bitemporal price books, FX conversion, and Decimal cost rating
│   │   ├── src/app/pricing/         Public list-price fallback catalogue (catalogue.yaml) and loader
│   │   ├── src/app/allocation/      Six-tier cost allocation engine and unallocated pool handling
│   │   ├── src/app/reconciliation/  Metered vs. provider cost comparison and variance classification
│   │   ├── src/app/optimisation/    Seven savings-lever detectors and status transition workflow
│   │   ├── src/app/governance/      Budget/anomaly alerts and FOCUS 1.5 row generation
│   │   ├── src/app/connectors/      Anthropic/OpenAI cost & usage API clients and SaaS invoice CSV parser
│   │   ├── src/app/security/        PII redaction, salted hashing, and outbound URL validation
│   │   ├── src/app/store/           Store protocol, MemoryStore, PostgresStore, and JSON/row codecs
│   │   ├── src/app/db/              Alembic migrations (0001–0005) and migrate CLI entrypoint
│   │   ├── src/app/*.py             Config, RBAC permissions, maker-checker, audit chain, keyring, worker, CLI, demo
│   │   ├── tests/                   Unit, HTTP API, deployment-config, and PostgreSQL store-contract tests
│   │   ├── pyproject.toml           Package metadata, dependencies, and llm-finops CLI entrypoint
│   │   ├── constraints.txt          Pinned runtime dependency versions for reproducible installs
│   │   └── Dockerfile               Non-root container image for control plane, worker, and migrations
│   └── gateway/                     Python package llm-finops-gateway-edge (import: edge_plugin)
│       ├── edge_plugin/             Edge guard: virtual-key auth, policy, budgets, usage events, and disk spool
│       ├── bifrost/                 Bifrost multi-provider upstream configuration (config.json)
│       ├── tests/                   Gateway edge-guard policy, streaming, spool, and budget tests
│       ├── pyproject.toml           Package metadata and demo_virtual_keys.json package-data config
│       ├── requirements.txt         Runtime dependencies for container and standalone installs
│       ├── constraints.txt          Pinned gateway runtime dependencies
│       └── Dockerfile               Non-root container image for the gateway edge guard
├── sdks/
│   └── python/                      Python SDK package llm-finops-sdk (FinOpsContext, traceparent, outcomes)
│       ├── llm_finops_sdk/          SDK module and py.typed marker
│       ├── tests/                   SDK header generation and outcome-reporting unit tests
│       └── pyproject.toml           SDK package metadata (Python >= 3.10)
├── deploy/
│   ├── helm/llm-finops/             Helm chart and small-org / full-vpc / hybrid-data-plane profiles
│   └── tenant.example.yaml          Configuration-as-code sample for llm-finops apply-config
├── docs/                            Documentation site (MkDocs)
│   ├── INSTALLATION.md              Installation guide with screenshots
│   ├── guides/, operations/         Topic guides and operations runbooks
│   ├── design/                      Engineering blueprint, telemetry and levers catalogue, executive briefing
│   ├── reports/                     Code, documentation and UAT review report (2026-12-11)
│   └── images/                      Screenshots used by the documentation
├── uat/                             User acceptance test suite (run_uat.py) and evidence
│   ├── cfo_dashboard/               Deterministic 101-day UAT-16 scenario generator and static CFO dashboard
│   ├── data/                        Synthetic UAT datasets (events, price books, provider costs, PII samples)
│   ├── test_data/                   Extended UAT-17..26 datasets (IAM, budgets, invalid events, invoices)
│   ├── test_cases/                  UAT test case specifications and standalone runner (execute_uat.py)
│   └── test_results/                Latest UAT execution evidence (summary, JUnit XML, JSON report)
├── bench/                           Gateway overhead benchmarks (in-process Python & k6 Compose overlay)
├── figures/                         Reference architecture and ER diagrams (.png, .svg)
├── .github/workflows/               CI validation (ci.yml) and signed OCI/Helm release pipeline (release.yml)
├── docker-compose.yml               Single-host stack (TimescaleDB, Valkey, Bifrost, Edge Guard, CP, Worker, UI)
├── .env.example                     Documented environment variable template (copy to .env)
├── pyproject.toml                   Repository-wide pytest, coverage, ruff, and mypy configuration
├── conftest.py                      Shared pytest fixtures (embedded pgserver / TEST_DATABASE_ADMIN_URL)
├── .pre-commit-config.yaml          Pre-commit hook definitions (ruff, mypy, hygiene checks)
├── .gitignore                       Ignored build artifacts, virtualenvs, secrets, and runtime spool files
├── mkdocs.yml                       MkDocs documentation site configuration
├── PRODUCT_MANUAL.md                End-user and operator manual
├── TECHNICAL_DOCUMENTATION.md       Developer architecture, data model, and API reference
├── CHANGELOG.md                     Versioned release history
├── CONTRIBUTING.md                  Contribution workflow and engineering invariants
├── CODE_OF_CONDUCT.md               Community code of conduct
├── SECURITY.md                      Vulnerability reporting process and security posture
└── LICENSE, NOTICE                  Apache 2.0 licence and third-party software notices
```

---

## How to use the product

### Basic: register an app, route a call, and inspect spend

```bash
export ADMIN="X-API-Key: <CONTROL_PLANE_API_KEY>"

# 1. Register an application and its use case (skip if CONTROL_PLANE_DEMO_DATA=true)
curl -s -X PUT -H "$ADMIN" -H 'Content-Type: application/json' \
  http://localhost:8090/v1/config/applications/support-assistant \
  -d '{"owner_node_id":"team-support","name":"Support assistant"}'

curl -s -X PUT -H "$ADMIN" -H 'Content-Type: application/json' \
  http://localhost:8090/v1/config/use-cases/uc-support-ticket \
  -d '{"app_id":"support-assistant","name":"Answer a support ticket","unit_of_work":"ticket"}'

# 2. Issue a virtual key for the application (secret shown once)
curl -s -H "$ADMIN" -H 'Content-Type: application/json' \
  http://localhost:8090/v1/admin/credentials \
  -d '{"credential_id":"cred-support-prod","app_id":"support-assistant","environment":"prod","default_use_case_id":"uc-support-ticket"}'

# 3. Call any model through the gateway (ensure PROVIDER_REGIONS is set in .env when regions are restricted)
curl -s http://localhost:8081/v1/chat/completions \
  -H "Authorization: Bearer <virtual_key>" \
  -H "x-llm-use-case: uc-support-ticket" \
  -H 'Content-Type: application/json' \
  -d '{"model":"claude-haiku-5-5","messages":[{"role":"user","content":"Hello"}]}'

# 4. Read month-to-date spend on the CFO dashboard
curl -s -H "$ADMIN" http://localhost:8090/v1/dashboards/cfo
```

With the Python SDK (`llm-finops-sdk`):

```python
from openai import OpenAI
from llm_finops_sdk import FinOpsContext

ctx = FinOpsContext(
    gateway_url="http://localhost:8081/v1",
    virtual_key="<virtual_key>",
    use_case="uc-support-ticket",
    control_plane_url="http://localhost:8090",
    control_plane_api_key="<ingest_api_key>",
)
client = OpenAI(base_url=ctx.gateway_url, api_key=ctx.virtual_key)
response = client.chat.completions.create(
    model="claude-haiku-5-5",
    messages=[{"role": "user", "content": "Hello"}],
    extra_headers=ctx.headers(workflow_id="wf-1", step="draft", end_user="user-42"),
)
ctx.record_outcome(workflow_id="wf-1", outcome="ticket_resolved", units_completed=1)
```

### Advanced: contracted pricing, FOCUS export, savings, approvals, and multi-tenancy

```bash
# Publish a contracted price book and re-rate a historical period
curl -s -H "$ADMIN" -H 'Content-Type: application/json' \
  http://localhost:8090/v1/price-books -d @price-book.json
curl -s -H "$ADMIN" -H 'Content-Type: application/json' \
  http://localhost:8090/v1/rating/runs \
  -d '{"period_start":"2026-12-01","period_end":"2026-12-10"}'

# Export FOCUS 1.5 cost rows as Parquet
curl -s -H "$ADMIN" -OJ \
  "http://localhost:8090/v1/exports/focus-1.5?start=2026-12-01&end=2026-12-10&format=parquet"

# Run savings detectors and inspect opportunities
curl -s -X POST -H "$ADMIN" "http://localhost:8090/v1/optimisations/detect?window_days=7"
curl -s -H "$ADMIN" http://localhost:8090/v1/optimisations

# Require maker-checker (two-person approval) for price, allocation, and settings changes
curl -s -X PUT -H "$ADMIN" -H 'Content-Type: application/json' \
  http://localhost:8090/v1/admin/settings -d '{"require_approval": true}'

# Verify the tamper-evident audit hash chain
curl -s -H "$ADMIN" http://localhost:8090/v1/audit/verify

# Onboard a new isolated tenant (requires PLATFORM_ADMIN_KEY and TENANT_KEY_PROVIDER)
curl -s -H "X-API-Key: $PLATFORM_ADMIN_KEY" -H 'Content-Type: application/json' \
  http://localhost:8090/v1/platform/tenants \
  -d '{"tenant_id":"bank-alpha","name":"Bank Alpha"}'
```

Operator CLI (`llm-finops` inside the control-plane environment or container):

- `llm-finops create-api-key --name NAME --role {admin,finance,viewer,auditor,ingest,scim} [--owner OWNER]`
- `llm-finops create-platform-key --name NAME`
- `llm-finops apply-config tenant.yaml`
- `llm-finops seed-demo`
- `llm-finops rebuild-spend-counters`

---

## Documentation

| Document | Purpose |
|---|---|
| [docs/INSTALLATION.md](docs/INSTALLATION.md) | Product installation guide with screenshots: Docker Compose, Python packages, Helm, configuration, verification, troubleshooting |
| [PRODUCT_MANUAL.md](PRODUCT_MANUAL.md) | End-user & operator manual: installation, workflows, troubleshooting, limitations, glossary |
| [TECHNICAL_DOCUMENTATION.md](TECHNICAL_DOCUMENTATION.md) | Developer guide: architecture, modules, configuration, data model, APIs, testing |
| [docs/index.md](docs/index.md) | Topic guides (`mkdocs serve` to browse locally) |
| [uat/README.md](uat/README.md) | User acceptance test suite (UAT-01 to UAT-26) |
| [uat/cfo_dashboard/](uat/cfo_dashboard) | Self-contained CFO dashboard builder over 101 days of UAT data (`python uat/cfo_dashboard/build_dashboard.py`) |
| [bench/README.md](bench/README.md) | Gateway overhead benchmarks (in-process synthetic and k6 Compose overlay) |
| [CHANGELOG.md](CHANGELOG.md) | Release notes and change history |
| [docs/reports/review-2026-12-11.md](docs/reports/review-2026-12-11.md) | Latest code, documentation and UAT review, with the status of every finding |
| [Engineering Blueprint](docs/design/engineering-blueprint.docx), [Telemetry & Levers](docs/design/telemetry-and-levers.xlsx), [Executive Briefing](docs/design/executive-briefing.pptx), [Architecture](figures/reference-architecture.png), [ER Diagram](figures/er-diagram.png) | Design specification and visual diagrams |

---

## Development & verification

```bash
pytest -m "not uat"                                    # unit and integration tests
python uat/run_uat.py                                  # acceptance tests (writes build/uat/)
ruff check . && ruff format --check . && mypy          # lint, format, and strict type check
mkdocs build --strict                                  # validate documentation build
cd apps/web && npm run typecheck && npm run build      # validate Web UI TypeScript & build
```

---

## Contributing

Contributions are welcome. Read [CONTRIBUTING.md](CONTRIBUTING.md) and the [Code of Conduct](CODE_OF_CONDUCT.md) before opening a pull request. In brief: branch from `main`, keep monetary amounts in `Decimal` end-to-end, keep token classes disjoint, ensure new tenant tables enforce PostgreSQL RLS, add tests, update [CHANGELOG.md](CHANGELOG.md), and make all checks above pass. Extension points are documented in [TECHNICAL_DOCUMENTATION.md § 9](TECHNICAL_DOCUMENTATION.md#9-extension-points-and-contributing).

## License

Licensed under the Apache License, Version 2.0: see [LICENSE](LICENSE). Third-party components and their licences are listed in [NOTICE](NOTICE). Note that the default TimescaleDB image includes Timescale License features; plain PostgreSQL 16 also works.

## Contact

- **Questions & bug reports:** [open an issue](https://github.com/ChaitanyaShahare/LLM-FinOps-Platform-/issues).
- **Security vulnerabilities:** report privately with GitHub's *Report a vulnerability* button (Security tab), as described in [SECURITY.md](SECURITY.md). Please do not open a public issue.
