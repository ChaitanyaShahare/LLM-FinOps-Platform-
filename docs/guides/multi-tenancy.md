# Multi-tenancy

One deployment can serve several organisations (tenants). A small organisation can
ignore this page: the deployment's default tenant works as before.

## How tenants are kept apart

- **The credential decides the tenant.** Every API key, gateway key and sign-in token
  belongs to exactly one tenant; nothing in a request can choose another. Events that
  claim a different tenant are rejected.
- **Row-level security that fails closed.** Every tenant table in PostgreSQL has a
  forced row-level security policy on `app.current_tenant_id`, which the store sets in
  each transaction. A query with no tenant set returns no rows, and the application's
  database role cannot bypass the policies. The store contract tests check every tenant
  table in the schema for this, so a new table without a policy fails CI.
- **Per-tenant keys.** Each tenant has its own data key (see below) and its own salt
  for hashing user, session and prompt identifiers, delivered to the gateway with the
  tenant's credential feed. The same user ID hashes differently in each tenant.
- **Operators see no tenant data.** Platform keys can manage tenants and nothing else.
  What an operator does to a tenant is written to that tenant's own audit log.
- **An isolation test** calls every read route as one tenant and checks that none
  shows another tenant's data, and that IDs from another tenant return 404.

## Tenant keys

Tenant secrets (the hashing salt, provider admin keys for the cost connectors) are
encrypted with AES-256-GCM under a per-tenant data key. The data key is wrapped by a
key-encryption key from `TENANT_KEY_PROVIDER`:

| Provider | Key-encryption key | Settings |
|---|---|---|
| `local` | One master key for the deployment | `LOCAL_MASTER_KEY` (`openssl rand -base64 32`) |
| `vault` | HashiCorp Vault Transit, one key per tenant (`llm-finops-<tenant>`) | `VAULT_ADDR`, `VAULT_TOKEN`, `VAULT_TRANSIT_MOUNT`, `VAULT_KEY_PREFIX` |
| `aws-kms` | One AWS KMS customer managed key per tenant, tagged with the tenant ID | AWS credentials from the environment; `KMS_DELETION_WINDOW_DAYS` (7 to 30) |

With `vault` or `aws-kms`, a bank can be given its own key and the key policy can be
audited in its own cloud account logs. Each ciphertext is bound to its tenant and
name, so a secret copied to another tenant does not decrypt.

## Onboarding

Set `PLATFORM_ADMIN_KEY` (or create more with `llm-finops create-platform-key --name ops`)
and a tenant key provider, then:

```bash
curl -X POST $CP/v1/platform/tenants -H "X-API-Key: $PLATFORM" -d '{
  "tenant_id": "bank-b", "name": "Bank B", "reporting_currency": "INR",
  "home_region": "ap-south-1", "allowed_regions": ["ap-south-1"], "require_approval": true
}'
```

This creates the tenant, its data key, its hashing salt and a first `admin` API key,
which is returned once (add `"admin_owner": "<email>"` to record whose it is). Keys a
tenant creates belong to their creator, so for a tenant without SSO a second person
for maker-checker needs a key you issue by name:

```bash
curl -X POST $CP/v1/platform/tenants/bank-b/api-keys -H "X-API-Key: $PLATFORM" \
  -d '{"name": "ravi", "role": "finance", "owner": "ravi@bank-b.example"}'
```

Hand the first key to the tenant's administrator, who then:

1. creates named keys and revokes the first one (`/v1/admin/api-keys`);
2. sets up sign-in and SCIM ([guide](authentication.md));
3. stores connector keys: `PUT /v1/admin/connectors/anthropic` with
   `{"admin_key": "...", "provider_account_id": "..."}` (write-only, encrypted);
4. configures applications, accounts, budgets and rules, and creates the gateway's
   `ingest` key.

The worker runs connectors and detectors for every active tenant.

## Suspending, offboarding and erasing

| Call | Effect |
|---|---|
| `POST /v1/platform/tenants/{id}/suspend` | API keys and sign-in stop at once; the edge guard drops the tenant's virtual keys at its next credential refresh (30 s by default); data unchanged |
| `POST /v1/platform/tenants/{id}/resume` | Access returns |
| `POST /v1/platform/tenants/{id}/offboard` | Every API key and gateway credential is revoked; data is kept so it can still be exported |
| `POST /v1/platform/tenants/{id}/erase` with `{"confirm_tenant_id": "<id>"}` | Destroys the tenant's keys (crypto-shredding its secrets; Vault keys are deleted, KMS keys scheduled for deletion), then deletes its data. Cannot be undone. |

Erasure keeps the tenant record and its audit log, which records the erasure, so you
can show when and by whom it was done. Erasure is refused unless the tenant was
offboarded first. The deployment's default tenant cannot be offboarded.
