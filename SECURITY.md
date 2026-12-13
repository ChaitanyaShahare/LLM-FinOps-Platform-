# Security policy

## Reporting a vulnerability

Please report suspected vulnerabilities privately, using GitHub's
**Report a vulnerability** button on this repository's Security tab (private
vulnerability reporting). Do not open a public issue.

Include the affected component, version or commit, reproduction steps and the impact
you expect. Do not include real customer data or live API keys.

We aim to acknowledge reports within 3 working days and to agree a disclosure date with
you. Please give us 90 days before public disclosure.

## Supported versions

| Version | Security fixes |
|---|---|
| Latest release on `main` (currently `1.0.0.dev0`, release candidate) | Yes |
| Older releases and pre-releases | No; upgrade to the latest release |

## Security model

This section describes the controls in the current code (Phase 1 with the Phase 2.1 to
2.3 SaaS foundations). Details: [TECHNICAL_DOCUMENTATION.md](TECHNICAL_DOCUMENTATION.md).

### Tenant isolation

- Every tenant table has PostgreSQL row-level security on `tenant_id`, forced for the
  application. The application connects as a role without `BYPASSRLS`; with no tenant
  set, queries return no rows (fail closed).
- The tenant comes from the credential (API key, OIDC token or gateway virtual key),
  never from a request header or body. An ingested event that names another tenant is
  rejected.
- Platform-operator keys can onboard, suspend, offboard and erase tenants but cannot read
  tenant data.

### Authentication and authorisation

- Every API route except `/health` and the public sign-in lookup needs a credential.
- API keys and virtual keys are stored only as SHA-256 digests and shown once at
  creation. Bootstrap keys shorter than 24 characters or set to known placeholders are
  refused at start-up.
- People sign in with OpenID Connect: per tenant, tokens routed by issuer and audience,
  signatures checked against the provider's JWKS. When SCIM has provisioned users, SCIM
  decides who may sign in and with which roles; deactivation takes effect within 30
  seconds.
- Each route checks one of 20 permissions. Built-in roles (`viewer`, `finance`, `admin`,
  `auditor`, plus machine roles `ingest` and `scim`) and tenant-defined custom roles; a
  custom role cannot include machine permissions. Nobody can grant a permission they do
  not hold: issuing an API key, writing a custom role and mapping SSO groups to roles are
  refused otherwise (issuing machine `ingest` and `scim` keys is part of `keys:manage`).
- The web UI keeps the session in an encrypted (A256GCM), HTTP-only, `SameSite=Lax`
  cookie, `Secure` in production, and calls the API through a server-side proxy with an
  allow-list of paths.

### Governance and audit

- Maker-checker: when a tenant sets `require_approval`, price-book publishing,
  allocation-rule changes, saving validation and settings changes need a second person.
  People, not credentials, are compared: an API key belongs to its owner (the person who
  created it, or the person a platform operator issued it to), so one person's keys
  cannot approve each other's requests. Self-approval is refused by the API and by a
  database constraint on the people recorded. A decision first claims the request in one
  statement (`pending` -> `approving`), so concurrent approvals cannot both apply it, and
  a decided request is never overwritten. Requests expire after
  14 days; expiry is applied when a request is read or decided (there is no background
  sweep, so an expired request stays `pending` in the database until then).
- The audit log is append-only (database triggers refuse UPDATE, DELETE and TRUNCATE)
  and hash-chained per tenant (SHA-256). `GET /v1/audit/verify` checks the chain;
  `GET /v1/audit/evidence` exports an evidence pack with a SHA-256 manifest digest (not a digital signature).

### Secrets and data protection

- Tenant secrets (such as cost-connector keys) use envelope encryption: an AES-256-GCM
  data key per tenant, wrapped by a local master key, HashiCorp Vault Transit or AWS KMS.
  Erasing a tenant destroys its keys (crypto-shredding).
- Provider API keys are held only by the gateway (Bifrost), never by applications or the
  control plane.
- Prompt and response content is not stored. End-user and session identifiers are hashed
  with a per-tenant secret salt before they leave the gateway.
- Unhandled errors return a generic 500 response; details go only to the server log.

### Identity providers

- A tenant's identity provider issuer and key-set URLs must be `https` and resolve to
  public addresses; loopback, private, link-local (including cloud metadata) and other
  special addresses are refused when the provider is saved and again before keys are
  fetched. An operator can allow named on-premises hosts with `OIDC_PRIVATE_HOSTS`.
- OIDC discovery documents must name the issuer they were fetched for (control plane
  and web UI). Redirects are not followed. For an organisation's own provider the web UI
  checks the discovery URL and every endpoint it names again at sign-in: https, public
  addresses only (or `OIDC_PRIVATE_HOSTS`), and the issuer's host (or
  `OIDC_ENDPOINT_HOSTS`). A DNS answer can still change between the check and the
  request.
- The web UI's control-plane proxy refuses cross-site writes (`Origin` and
  `Sec-Fetch-Site` checks) in addition to the `SameSite=Lax` session cookie.

### Gateway controls

- Virtual keys are scoped to a tenant, application and environment, with optional model
  and region allow-lists and spend limits. Revocation takes effect within 30 seconds, and
  so does suspending or offboarding a tenant: the edge guard drops a tenant's keys when
  the control plane refuses that tenant's ingest key (an outage keeps the last good keys).
- Residency uses the region configured for each provider route (`PROVIDER_REGIONS`).
  For a provider with no entry the check fails closed (403) when the credential or tenant
  restricts regions; the client's `x-llm-region` header is used only with
  `TRUST_CLIENT_REGION=true` (dev mode turns it on). A Bifrost fallback served from a
  region outside policy cannot be undone: it is flagged on the event
  (`residency_violation`), logged as an error and counted on `/health`.
- The edge guard refuses request bodies over `MAX_REQUEST_BYTES` (20 MB) with 413 before
  reading them whole.

### Supply chain and deployment

- CI runs `pip-audit` on pinned Python constraints and `npm audit` on the web UI, plus
  lint, type checks and tests.
- Images run as non-root users; Compose sets `no-new-privileges`; the Helm chart sets
  pod security contexts and a NetworkPolicy so Bifrost is reachable only from the edge
  guard. PostgreSQL, Valkey and Bifrost are not published by Compose.

## Known limitations

Know these before running with real data:

- **No TLS by default.** Compose publishes the gateway (8081), control plane (8090) and UI
  (3000) over plain HTTP on all interfaces. Put a TLS-terminating proxy or ingress in
  front, or bind the ports to localhost.
- **Container images use floating tags** (`TIMESCALEDB_IMAGE`, `VALKEY_IMAGE`,
  `BIFROST_IMAGE`). Pin them to digests for production.
- **Demo and benchmark virtual keys** ship in
  `services/gateway/edge_plugin/demo_virtual_keys.json` and `bench/bench_keys.json`.
  Keep `CREDENTIALS_SOURCE=control_plane`, or replace the file (`VIRTUAL_KEYS_FILE`).
- **Budgets fail open** by default: if Valkey is unreachable, calls are allowed, logged
  and counted on `/health`. `BUDGET_FAIL_MODE=closed` refuses (503) calls subject to a
  `block` budget or a credential spend limit instead.
- **API-key-only tenants have one person until an operator issues more.** Keys a tenant
  creates belong to their creator. Without SSO, a second person for maker-checker needs a
  key issued by a platform operator (`POST /v1/platform/tenants/{id}/api-keys` with an
  `owner`, or `llm-finops create-api-key --owner`), which the operator must check.
- **A shared edge guard holds every tenant's ingest key.** One edge guard can serve
  several tenants (`CONTROL_PLANE_API_KEYS`); it ships each tenant's events with that
  tenant's key, but whoever controls it can send events for all of them. Run one per
  tenant where tenants must not share a data plane.
- **No API rate limiting or brute-force lockout** in the control plane. The edge guard
  enforces each credential's `rate_limit_rpm` (fixed one-minute windows; per process
  when Valkey is unavailable).
- **Web UI sessions** with a refresh token last up to `SESSION_MAX_HOURS` (default 12);
  the refresh token is sealed in the encrypted session cookie, revoked at sign-out where
  the provider offers a revocation endpoint, and sign-out also ends the provider session
  (`end_session_endpoint`).
- **The public sign-in lookup** (`/v1/public/tenants/{id}/sign-in`) reveals whether an
  organisation ID exists and uses single sign-on.
- **`CONTROL_PLANE_AUTH_DISABLED=true`** turns off authentication. It is refused with a
  database, but never set it outside local development.
- **Not tested against live services**: HashiCorp Vault, AWS KMS, real identity
  providers and SCIM clients are covered by fakes and recorded request shapes only.
- **Not yet built** (Phase 2.4 to 2.7): budget approvals and other financial controls,
  data protection controls (content capture with redaction, retention enforcement),
  further security hardening and the hybrid deployment work.
