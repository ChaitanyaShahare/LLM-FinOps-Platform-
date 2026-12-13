# Product installation guide

This guide installs the LLM FinOps Platform (`1.0.0.dev0`) and checks that it works. It
covers three ways to run it, explains each setting you must supply, and shows what a
working installation looks like.

| Path | Use it for | Needs |
|---|---|---|
| [A. Docker Compose](#a-docker-compose-single-host) | A full single-host installation (recommended) | Docker Engine 24+ with Compose |
| [B. Python packages, no Docker](#b-python-packages-without-docker) | Evaluation, development, CI | Python 3.12+ |
| [C. Kubernetes with Helm](#c-kubernetes-helm) | Production clusters | Kubernetes cluster, Helm 3 |

The screenshots in this guide were taken from a real local installation made with path B
(13 December 2026, Windows 11, Python 3.12) using demo data. The web UI (Next.js) is not
pictured because the machine used had no Node.js; the API, the gateway, the Python SDK
and the sample CFO dashboard are.

---

## 1. What gets installed

| Component | Package / image | Port | Role |
|---|---|---|---|
| Control plane | `llm-finops-control-plane` (Python, import `app`, CLI `llm-finops`) | 8090 | API, pricing, reporting, reconciliation, savings, approvals, audit |
| Worker | same package, `python -m app.worker` | — | Scheduled jobs: cost connectors, reconciliation, detectors |
| Gateway edge guard | `llm-finops-gateway-edge` (Python, import `edge_plugin`) | 8081 | OpenAI-compatible entry point: virtual keys, budgets, residency, usage events |
| Bifrost | `maximhq/bifrost` container | internal | Routes calls to the LLM providers |
| Web UI | `apps/web` (Next.js 15, Node 22) | 3000 | Dashboard, savings register, approvals, exports, sign-in |
| PostgreSQL 16 + TimescaleDB | container | internal | System of record, row-level security per tenant |
| Valkey 8 | container | internal | Budget counters and key cache |
| Python SDK | `llm-finops-sdk` (import `llm_finops_sdk`) | — | Installed **in your applications**: attribution headers and outcome reporting |

### Is the dashboard part of the SDK?

No. The SDK (`sdks/python`) is a small client library with one class, `FinOpsContext`
(attribution headers and `record_outcome()`), and one function, `generate_traceparent()`.
It has no user interface. The dashboards are served elsewhere:

- **Web UI** (`apps/web`): the product dashboard for people (month to date, spend by
  application, savings register, approvals, exports).
- **Control-plane API**: `GET /v1/dashboards/cfo` returns the same figures as JSON
  ([screenshot 4](#step-b5-call-the-api)).
- **Sample CFO dashboard** (`uat/cfo_dashboard`): a static HTML page generated from 101
  days of synthetic UAT data, used for acceptance testing and demonstrations. It is not
  shipped in any package.

---

## 2. Prerequisites

| Requirement | Path A | Path B | Path C |
|---|---|---|---|
| CPU / memory | 2 CPUs, 4 GB RAM | 1 CPU, 1 GB RAM | per chart profile |
| Python | — | 3.12 or later (SDK alone: 3.10+) | — |
| Docker Engine + Compose plugin | 24+ | — | — |
| Node.js | — | 22 (only for the web UI) | — |
| Kubernetes + Helm | — | — | a cluster and Helm 3 |
| PostgreSQL | bundled | optional (in-memory store otherwise) | external or bundled |
| LLM provider key | at least one | optional | at least one |

Generate each secret with a cryptographic random generator, for example:

```bash
openssl rand -hex 32
```

```powershell
-join ((1..32) | ForEach-Object { "{0:x2}" -f (Get-Random -Maximum 256) })
```

---

## A. Docker Compose (single host)

1. **Get the code and create the configuration file**

   ```bash
   git clone https://github.com/ChaitanyaShahare/LLM-FinOps-Platform-.git llm-finops && cd llm-finops
   cp .env.example .env
   ```

2. **Fill every `REQUIRED` value in `.env`** (Compose refuses to start while one is empty):

   | Variable | What it is |
   |---|---|
   | `POSTGRES_PASSWORD` | Database superuser password (migrations only) |
   | `APP_DB_PASSWORD` | Password of `finops_app`, the non-superuser role the services use |
   | `VALKEY_PASSWORD` | Valkey password |
   | `TENANT_HASH_SALT` | Salt for hashing end-user, session and prompt identifiers |
   | `CONTROL_PLANE_API_KEY` | Bootstrap admin key (24+ characters). Use it to create named keys, then vault it |
   | `GATEWAY_INGEST_KEY` | The gateway's key (`ingest` permission only) |
   | `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, … | Upstream provider keys. Only the gateway holds them |

   Recommended before real use: `PROVIDER_REGIONS` (where each provider processes calls,
   for the residency check), `REPORTING_CURRENCY`, and OIDC sign-in (`OIDC_ISSUER`,
   `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`, `SESSION_SECRET`). For a first look without an
   identity provider, set `UI_ALLOW_ANONYMOUS=true` and `UI_API_KEY` to a read key.

3. **Start the stack**

   ```bash
   docker compose up -d --build
   docker compose ps
   ```

   The one-shot `migrate` container applies the database migrations (`0001`–`0005`) and
   creates the `finops_app` role with row-level security; then the control plane,
   worker, Bifrost, gateway edge guard and web UI start.

4. **Check health** (expected output is shown in [step B.4](#step-b4-check-health)):

   ```bash
   curl -s http://localhost:8090/health
   curl -s http://localhost:8081/health
   ```

5. **Describe your organisation** (applications, use cases, provider accounts, budgets):

   ```bash
   cp deploy/tenant.example.yaml my-tenant.yaml      # edit it
   docker compose cp my-tenant.yaml control-plane:/tmp/tenant.yaml
   docker compose exec control-plane llm-finops apply-config /tmp/tenant.yaml
   ```

6. **Issue a virtual key** for each application ([step B.6](#step-b6-issue-a-virtual-key-and-send-a-call))
   and open the web UI at <http://localhost:3000>.

---

## B. Python packages without Docker

This path runs the control plane with an in-memory store and demo data, and the gateway
edge guard in front of any OpenAI-compatible upstream. Nothing is written to a database:
data is lost when the process stops.

### Step B.1: Create a virtual environment

```bash
python -m venv .venv
source .venv/bin/activate
```

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

### Step B.2: Install the packages

From the repository root:

```bash
pip install -c services/control-plane/constraints.txt services/control-plane
pip install -c services/gateway/constraints.txt services/gateway
pip install sdks/python
```

Use `pip install -e "<path>[dev]"` instead to develop on the code (adds pytest, ruff, mypy).
Optional extras: `services/control-plane[aws]` for AWS KMS tenant keys.

To build distributable wheels instead:

```bash
pip wheel --no-deps services/control-plane services/gateway sdks/python -w dist/
```

This produces `llm_finops_control_plane-1.0.0.dev0-py3-none-any.whl` (includes the
migrations and the price catalogue), `llm_finops_gateway_edge-1.0.0.dev0-py3-none-any.whl`
and `llm_finops_sdk-1.0.0.dev0-py3-none-any.whl`.

### Step B.3: Start the control plane and the gateway

Terminal 1, control plane:

```bash
export CONTROL_PLANE_API_KEY=<admin secret>
export GATEWAY_INGEST_KEY=<ingest secret>
export CONTROL_PLANE_DEMO_DATA=true
uvicorn --factory app.api.main:create_app --port 8090
```

Terminal 2, gateway edge guard:

```bash
export UPSTREAM_GATEWAY_URL=http://127.0.0.1:8080      # Bifrost or another OpenAI-compatible endpoint
export CONTROL_PLANE_URL=http://127.0.0.1:8090
export CONTROL_PLANE_API_KEY=<ingest secret>          # the gateway authenticates with the ingest key
export TENANT_HASH_SALT=<salt secret>
export CREDENTIALS_SOURCE=control_plane
export BUFFER_DIR=./spool
export PROVIDER_REGIONS="anthropic=ap-south-1,openai=ap-south-1"
uvicorn edge_plugin.main:app --port 8081
```

On Windows PowerShell write each `export NAME=value` as `$env:NAME = "value"`.

Optional, terminal 3, the web UI (needs Node.js 22):

```bash
cd apps/web && npm ci
CONTROL_PLANE_INTERNAL_URL=http://127.0.0.1:8090 UI_ALLOW_ANONYMOUS=true UI_API_KEY=<read key> npm run dev
```

### Step B.4: Check health

```bash
curl -s http://localhost:8090/health
curl -s http://localhost:8081/health
```

![Control-plane health response](images/installation/01-control-plane-health.png)

*Screenshot 1: control plane `/health`. `storage` says `MemoryStore` here; with
`DATABASE_URL` set it says `PostgresStore`.*

![Gateway edge guard health response](images/installation/02-gateway-health.png)

*Screenshot 2: gateway `/health`. Check `credentials.last_error` is `null` (the gateway
reached the control plane and cached one credential), `residency.provider_regions` lists
your providers, and `budgets.fail_mode` is what you chose.*

### Step B.5: Call the API

Open <http://localhost:8090/docs> for the interactive OpenAPI documentation. Every `/v1`
endpoint needs the header `X-API-Key`.

![OpenAPI documentation page](images/installation/03-api-docs.png)

*Screenshot 3: the control-plane API documentation.*

```bash
curl -s -H "X-API-Key: $CONTROL_PLANE_API_KEY" http://localhost:8090/v1/dashboards/cfo
```

![CFO dashboard API response](images/installation/04-api-cfo-dashboard-response.png)

*Screenshot 4: `GET /v1/dashboards/cfo` on the demo data, after the SDK call in step B.6
(`event_count` 5: four demo calls plus that one). Costs are decimal strings in the
reporting currency.*

### Step B.6: Issue a virtual key and send a call

Create a gateway credential for a registered application (the demo data registers
`support-assistant`). The response contains the `virtual_key` **once**; store it in your
secret manager.

```bash
curl -s -X POST http://localhost:8090/v1/admin/credentials \
  -H "X-API-Key: $CONTROL_PLANE_API_KEY" -H "Content-Type: application/json" \
  -d '{"credential_id": "cred-support-prod", "app_id": "support-assistant",
       "environment": "prod", "default_use_case_id": "uc-support-ticket",
       "allowed_regions": ["ap-south-1"], "spend_limit_usd": 500}'
```

The gateway picks the new credential up within `CREDENTIALS_REFRESH_SECONDS`. Then call
it from an application with the SDK:

```python
import httpx
from llm_finops_sdk import FinOpsContext

ctx = FinOpsContext(
    gateway_url="http://localhost:8081/v1",
    virtual_key="<virtual key>",
    use_case="uc-support-ticket",
    project="retail-support",
    control_plane_url="http://localhost:8090",
    control_plane_api_key="<ingest key>",
)
resp = httpx.post(
    f"{ctx.gateway_url}/chat/completions",
    headers=ctx.headers(workflow_id="wf-1001", step="draft"),
    json={"model": "claude-haiku-5-5", "messages": [{"role": "user", "content": "Where is my order?"}]},
)
print(resp.status_code, resp.headers.get("x-budget-status"))
print(ctx.record_outcome(workflow_id="wf-1001", outcome="ticket_resolved"))
```

The OpenAI and Anthropic client libraries work the same way: point `base_url` at the
gateway, use the virtual key as the API key and pass `ctx.headers(...)` as extra headers.

![SDK end-to-end run](images/installation/07-sdk-end-to-end.png)

*Screenshot 5: the three packages installed in a clean virtual environment, and the SDK
call above going through the gateway (HTTP 200, budget status `allow`) and recording an
outcome. For the screenshot the upstream was a local stub that returns a fixed reply, so
no provider key was used.*

### Step B.7 (optional): Build the sample CFO dashboard

```bash
pip install -e "services/control-plane[dev]"
python uat/cfo_dashboard/build_dashboard.py      # about 4–6 minutes
```

Open `build/cfo_dashboard/index.html` in a browser. All figures come from the platform's
own code paths run over 101 days of synthetic data (“Acme Retail Co (UAT)”).

![Sample CFO dashboard, first screen](images/installation/05-cfo-dashboard-sample-top.png)

*Screenshot 6: first screen of the sample CFO dashboard. The
[full page](images/installation/06-cfo-dashboard-sample.png) adds budgets, savings, unit
costs, model mix, invoices, attribution, engineering and audit sections.*

---

## C. Kubernetes (Helm)

```bash
helm install llm-finops deploy/helm/llm-finops \
  -f deploy/helm/llm-finops/values-small-org.yaml \
  --namespace llm-finops --create-namespace
```

Profiles: `values-small-org.yaml` (everything in one cluster, one replica each),
`values-full-vpc.yaml` (everything inside your network, highly available, with ingress)
and `values-hybrid-data-plane.yaml` (only the edge guard and Bifrost, reporting to a
control plane elsewhere). Put secrets in Kubernetes Secrets, never in values
files. See [guides/kubernetes.md](guides/kubernetes.md).

---

## 3. Configuration reference (most used)

The full list is in [guides/configuration.md](guides/configuration.md) and `.env.example`.

**Control plane**

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | unset (in-memory) | PostgreSQL connection as `finops_app` |
| `CONTROL_PLANE_API_KEY` | — | Bootstrap admin key |
| `GATEWAY_INGEST_KEY` | — | Bootstrap ingest key for the gateway |
| `PLATFORM_ADMIN_KEY` | unset | Multi-tenant operator key (onboard, suspend, erase tenants) |
| `DEFAULT_TENANT_ID` | `org-default` | The deployment's own tenant |
| `REPORTING_CURRENCY` | `USD` | Currency of every report |
| `CONTROL_PLANE_DEMO_DATA` | `false` | Load demo applications and four sample calls |
| `TENANT_KEY_PROVIDER` | unset | `local`, `vault` or `aws-kms` envelope keys for tenant secrets |
| `OIDC_ISSUER`, `OIDC_AUDIENCE`, `OIDC_ROLE_CLAIM`, `OIDC_ROLE_MAP` | — | Bearer-token sign-in |
| `VALKEY_URL` | unset | Budget counters |

**Gateway edge guard**

| Variable | Default | Meaning |
|---|---|---|
| `UPSTREAM_GATEWAY_URL` | — | Bifrost (or other OpenAI-compatible) base URL |
| `CONTROL_PLANE_URL`, `CONTROL_PLANE_API_KEY` | — | Where to send usage events, with the ingest key |
| `CREDENTIALS_SOURCE` | `control_plane` | `control_plane` feed or `file` (`VIRTUAL_KEYS_FILE`, demo only) |
| `TENANT_HASH_SALT` | — | Same salt as the control plane |
| `PROVIDER_REGIONS` | empty | `provider=region,...` for the residency check |
| `TRUST_CLIENT_REGION` | `false` | Let the `x-llm-region` header decide when a provider is not listed (development only) |
| `BUDGET_FAIL_MODE` | `open` | While Valkey is down: `open` lets calls through, `closed` refuses budgeted calls (503) |
| `MAX_REQUEST_BYTES` | `20971520` | Larger request bodies get 413 |
| `BUFFER_DIR`, `SPOOL_MAX_BYTES` | — | Disk spool for events while the control plane is unreachable |
| `ATTRIBUTION_GRACE_UNTIL` | unset | Until this date a credential's default use case replaces a missing `x-llm-use-case` |

**Web UI**: `CONTROL_PLANE_INTERNAL_URL`, `PUBLIC_BASE_URL`, `OIDC_ISSUER`,
`OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`, `OIDC_SCOPES`, `SESSION_SECRET`,
`SESSION_MAX_HOURS`, `OIDC_ENDPOINT_HOSTS`, `OIDC_PRIVATE_HOSTS`, `UI_ALLOW_ANONYMOUS`,
`UI_API_KEY`.

**Python SDK** (`FinOpsContext` arguments): `gateway_url`, `virtual_key`, `use_case`
(required); `project`, `prompt_id`, `prompt_version`, `region` (sent as `x-llm-region`
only when set), `control_plane_url` and `control_plane_api_key` (needed for
`record_outcome`, key with the `ingest` permission).

---

## 4. After installation

1. Create named API keys for people and services (`POST /v1/admin/api-keys`, or
   `llm-finops create-api-key --owner <person>`), then put the bootstrap key in a vault.
2. Load your contracted prices (`POST /v1/price-books`) and FX rates (`POST /v1/fx-rates`);
   until then the public list-price catalogue is used.
3. Set budgets and connect provider cost reports for reconciliation
   ([guides/connectors.md](guides/connectors.md)).
4. Enable backups ([operations/backup-restore.md](operations/backup-restore.md)) and pin
   container image digests in `.env`.

---

## 5. Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `docker compose up` stops with “set POSTGRES_PASSWORD in .env” (or another name) | That `REQUIRED` value in `.env` is empty. Fill it. |
| `401` from the control plane | Missing or wrong `X-API-Key` header. |
| `403 permission` from the control plane | The key's role lacks the permission; for example usage and outcomes need `ingest`. |
| Gateway `/health` shows `credentials.last_error` | The gateway cannot reach `CONTROL_PLANE_URL` or its key lacks `ingest`. It keeps serving the last cached credentials and retries. |
| Gateway answers `401` for a new virtual key | The credential feed has not refreshed yet; wait `CREDENTIALS_REFRESH_SECONDS` or check the key was copied in full. |
| Gateway answers `403` residency | The provider is missing from `PROVIDER_REGIONS` or its region is not in the credential's `allowed_regions`. |
| Gateway answers `413` | Request body over `MAX_REQUEST_BYTES`. |
| Gateway answers `503` budget | Valkey is unreachable and `BUDGET_FAIL_MODE=closed`. |
| `pip install` fails with “No module named setuptools” | You used `--no-build-isolation`; drop that flag or `pip install "setuptools>=77"`. |
| Windows: `python` opens the Microsoft Store | Install Python from python.org, or use the `py` launcher. |

More: [PRODUCT_MANUAL.md](../PRODUCT_MANUAL.md) (operation and limitations),
[TECHNICAL_DOCUMENTATION.md](../TECHNICAL_DOCUMENTATION.md) (architecture and APIs) and
[SECURITY.md](../SECURITY.md).
