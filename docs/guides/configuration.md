# Configuration reference

All services read environment variables; `.env.example` lists them with comments.

## Control plane and worker

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | unset | PostgreSQL URL for the application role. Unset: in-memory demo store |
| `DEFAULT_TENANT_ID`, `DEFAULT_TENANT_NAME` | `org-default` | The tenant this deployment serves |
| `REPORTING_CURRENCY` | `USD` | Currency of every reported figure |
| `CONTROL_PLANE_API_KEY` | - | Bootstrap admin key (≥ 24 characters), registered as a digest at start |
| `GATEWAY_INGEST_KEY` | - | Bootstrap key with the `ingest` role for the gateway |
| `VALKEY_URL` | unset | Spend counters for budget enforcement |
| `CORS_ALLOW_ORIGINS` | `http://localhost:3000` | Origins allowed to call the API from a browser |
| `OIDC_ISSUER`, `OIDC_AUDIENCE`, `OIDC_ROLE_CLAIM`, `OIDC_ROLE_MAP`, `OIDC_DEFAULT_ROLE`, `OIDC_TENANT_CLAIM`, `OIDC_JWKS_URL` | - | Sign-in for people ([details](authentication.md)) |
| `USE_PRICE_CATALOGUE` | `true` | Price usage from the public catalogue when you have no price book |
| `PRICE_CATALOGUE_FILE` | bundled | Use your own catalogue file |
| `CONTROL_PLANE_DEMO_DATA` | `false` | Seed demo data into an empty in-memory tenant |
| `CONTROL_PLANE_AUTH_DISABLED` | `false` | Local development only; refused with `DATABASE_URL` |
| `ANTHROPIC_ADMIN_KEY` + `ANTHROPIC_COST_ACCOUNT_ID`, `OPENAI_ADMIN_KEY` + `OPENAI_COST_ACCOUNT_ID` | - | Cost connectors for the default tenant (worker); other tenants store theirs through `PUT /v1/admin/connectors/{source}` |
| `COST_PULL_INTERVAL_SECONDS`, `DETECTOR_INTERVAL_SECONDS` | 21600, 86400 | Worker schedule |
| `PLATFORM_ADMIN_KEY` | unset | Multi-tenant: platform operator key (≥ 24 characters) for tenant onboarding ([details](multi-tenancy.md)) |
| `TENANT_KEY_PROVIDER` | unset | `local`, `vault` or `aws-kms`: per-tenant data keys. Unset: `local` if `LOCAL_MASTER_KEY` is set, else off |
| `LOCAL_MASTER_KEY` | unset | 32 random bytes, base64 (`openssl rand -base64 32`), for the `local` provider |
| `VAULT_ADDR`, `VAULT_TOKEN`, `VAULT_TRANSIT_MOUNT`, `VAULT_KEY_PREFIX` | -, -, `transit`, `llm-finops-` | Vault Transit provider |
| `KMS_DELETION_WINDOW_DAYS` | 7 | AWS KMS provider: waiting period before an erased tenant's key is deleted |

Migrations (`python -m app.db.migrate`) use `DATABASE_ADMIN_URL`, `APP_DB_USER` and
`APP_DB_PASSWORD`.

## Edge guard

| Variable | Default | Meaning |
|---|---|---|
| `CONTROL_PLANE_URL`, `CONTROL_PLANE_API_KEY` | - | Where to send usage; the `ingest` key |
| `CREDENTIALS_SOURCE` | `file` (Compose: `control_plane`) | Where virtual keys come from |
| `CREDENTIALS_REFRESH_SECONDS` | 30 | Refresh interval in `control_plane` mode |
| `VIRTUAL_KEYS_FILE` | demo file | Key digests in `file` mode |
| `VALKEY_URL` | unset | Budget counters; unset disables Valkey-based budgets |
| `SPEND_CACHE_SECONDS` | 2 | How long a counter read is reused |
| `PROVIDER_REGIONS` | empty | `provider=region` pairs for the residency check |
| `TRUST_CLIENT_REGION` | dev mode | Let `x-llm-region` decide for a provider missing from `PROVIDER_REGIONS` (otherwise 403 when regions are restricted) |
| `BUDGET_FAIL_MODE` | `open` | `closed`: refuse calls under a `block` budget or spend limit while Valkey is down |
| `MAX_REQUEST_BYTES` | 20 MB | Larger request bodies get 413 |
| `REFUSED_MAX_BYTES`, `UNAUTHORIZED_RETRY_SECONDS` | spool cap, 86400 | Events the control plane refuses (403, or 401 for this long) go to a per-tenant file |
| `ATTRIBUTION_GRACE_UNTIL` | empty | Date until which a missing `x-llm-use-case` falls back to the credential's default |
| `TENANT_HASH_SALT` | - | Required secret; a tenant's own salt from the credential feed takes precedence |
| `SPOOL_MAX_BYTES`, `SPOOL_REPLAY_INTERVAL_SECONDS`, `SPOOL_REPLAY_BATCH_SIZE` | 50 MB, 30, 500 | Undelivered-event spool |

## Web UI

`CONTROL_PLANE_INTERNAL_URL`, `OIDC_ISSUER`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`,
`OIDC_SCOPES`, `SESSION_SECRET`, `PUBLIC_BASE_URL`, and for evaluation only
`UI_ALLOW_ANONYMOUS` with `UI_API_KEY`. For organisations' own sign-in providers:
`OIDC_PRIVATE_HOSTS` (hosts allowed although they resolve to private addresses) and
`OIDC_ENDPOINT_HOSTS` (endpoint hosts allowed besides the issuer's own; Google's
googleapis.com hosts by default).
