# Self-host in under an hour

You need a Linux host (or a laptop) with Docker Engine 24+ and the Compose plugin,
2 CPUs and 4 GB of memory, and at least one provider API key.

## 1. Configure (10 minutes)

```bash
git clone <this repository> llm-finops && cd llm-finops
cp .env.example .env
```

Fill every value marked REQUIRED. Generate each secret separately:

```bash
openssl rand -hex 32
```

| Setting | Purpose |
|---|---|
| `POSTGRES_PASSWORD`, `APP_DB_PASSWORD` | Database admin (migrations only) and application role |
| `VALKEY_PASSWORD` | Budget counters |
| `TENANT_HASH_SALT` | Hashes end-user and session identifiers |
| `CONTROL_PLANE_API_KEY` | Bootstrap administrator key, at least 24 characters |
| `GATEWAY_INGEST_KEY` | The gateway's own key: it can send usage, nothing else |
| `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, ... | Provider keys, held only by Bifrost |

For people to sign in to the web UI, set `OIDC_ISSUER`, `OIDC_CLIENT_ID`,
`OIDC_CLIENT_SECRET` and `SESSION_SECRET` ([details](guides/authentication.md)). To
evaluate without an identity provider, set `UI_ALLOW_ANONYMOUS=true` and `UI_API_KEY`
to a viewer key (step 4), on a trusted machine only.

## 2. Start (10 minutes, mostly image builds)

```bash
docker compose up -d --build
docker compose ps
```

The `migrate` service creates the schema and the application database role, then
exits; the control plane starts after it. Check:

```bash
curl -s localhost:8090/health
curl -s localhost:8081/health
```

## 3. Describe your organisation (10 minutes)

Copy `deploy/tenant.example.yaml`, edit applications, use cases, provider accounts and
budgets, and apply it:

```bash
docker compose cp my-tenant.yaml control-plane:/tmp/tenant.yaml
docker compose exec control-plane llm-finops apply-config /tmp/tenant.yaml
```

## 4. Issue credentials (5 minutes)

```bash
export ADMIN="X-API-Key: <CONTROL_PLANE_API_KEY>"
# A virtual key for an application (shown once):
curl -s -H "$ADMIN" -H 'Content-Type: application/json' localhost:8090/v1/admin/credentials \
  -d '{"credential_id":"cred-support-prod","app_id":"support-assistant","environment":"prod","default_use_case_id":"uc-support-ticket"}'
# A read-only key, e.g. for the UI in evaluation mode or a BI tool:
curl -s -H "$ADMIN" -H 'Content-Type: application/json' localhost:8090/v1/admin/api-keys \
  -d '{"name":"bi","role":"viewer"}'
```

The gateway picks up new credentials within 30 seconds.

## 5. Send traffic (5 minutes)

Point an OpenAI-compatible client at the gateway:

```bash
curl -s localhost:8081/v1/chat/completions \
  -H "Authorization: Bearer <virtual key>" -H "x-llm-use-case: uc-support-ticket" \
  -H 'Content-Type: application/json' \
  -d '{"model":"claude-haiku-5-5","messages":[{"role":"user","content":"Hello"}]}'
```

Open http://localhost:3000: the call appears in month-to-date spend. Usage is priced
from the public catalogue until you publish your contracted rates
([pricing](guides/pricing.md)).

## 6. Before real use

- Pin images to digests (`TIMESCALEDB_IMAGE`, `VALKEY_IMAGE`, `BIFROST_IMAGE`).
- Set up [backups](operations/backup-restore.md).
- Check `services/gateway/bifrost/config.json` against the Bifrost documentation for
  your version.
- Review the `NOTICE` file for licences: the default TimescaleDB image
  includes Timescale License features; plain PostgreSQL 16 also works.
