# Changelog

All notable changes are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased] - Connectors-first mode and CFO dashboard

### Repository clean-up before publication
- Design documents moved to `docs/design/` with plain file names; the review report
  moved from `IMPROVEMENTS.md` to `docs/reports/review-2026-12-11.md`.
- Removed superseded material: early drafts at the root (now ignored), `uat/archive/`
  and the two earlier UAT runs (the latest run stays in `uat/test_results/`; all remain
  in git history). Machine names removed from JUnit evidence.
- Removed unused code: `Ctx.approval_required`, `Ctx.json_time`, `api.context.iso`,
  `RatingEngine.select_price_book` (rating uses `book_chain`), an unused detector helper
  and an unused UAT generator helper.
- Security and conduct reports go through GitHub private vulnerability reporting
  instead of placeholder e-mail addresses. README rewritten for new users.
- Repository URLs filled in (clone commands, CI badge, package and chart metadata,
  container registry `ghcr.io/chaitanyashahare`).

### Fixed (installation review)
- `POST /v1/outcomes` returned `total_outcomes: 0` for every outcome except one named
  `success`; it now returns the units recorded so far for the posted use case and
  outcome (both stores).
- Python SDK: `FinOpsContext.region` defaults to `None` and `x-llm-region` is sent only
  when set. The old default `"global"` was refused by the residency check wherever the
  gateway trusts the client's region. `record_outcome()` is typed `dict[str, Any]` and
  passes `mypy --strict`.
- Packaging: the three `pyproject.toml` files use the SPDX `license = "Apache-2.0"` form
  and `setuptools>=77`, which removes the build deprecation warning.

### Documentation
- New [docs/INSTALLATION.md](docs/INSTALLATION.md): product installation guide with
  screenshots (Docker Compose, Python packages, Helm, configuration, verification,
  troubleshooting), linked from the README and the MkDocs navigation.

### Security (review follow-up, medium-term items)
- Maker-checker compares people, not credentials. API keys record an `owner` (the person
  who created them, or the person a platform operator names), SSO users are their
  sign-in name, and approvals or rejections by the requester's person are refused by the
  API and a database constraint. New: `POST /v1/platform/tenants/{id}/api-keys` (key for
  a named person), `admin_owner` at onboarding, `llm-finops create-api-key --owner`.
  **Behaviour change:** keys an administrator creates can no longer approve that
  administrator's requests.
- Change-request decisions are atomic: a request is claimed (`pending` -> `approving`)
  in one statement before the change is applied, and a decided request is never
  overwritten, so concurrent approvals on PostgreSQL cannot both apply a change.
  Migration `0005_people_and_claims`.
- Residency fails closed: for a provider missing from `PROVIDER_REGIONS`, a call by a
  credential or tenant that restricts regions is refused (403) instead of trusting the
  client's `x-llm-region` header (`TRUST_CLIENT_REGION=true`, on in dev mode, restores
  the old behaviour). Fallbacks served outside policy are flagged
  (`residency_violation`), logged and counted on `/health`.
  **Behaviour change:** set `PROVIDER_REGIONS` before upgrading.
- The web UI vets an organisation's OIDC discovery document and the endpoints it names at
  sign-in (https, public addresses, issuer's host or `OIDC_ENDPOINT_HOSTS`) and follows no
  redirects.
- The edge guard refuses request bodies over `MAX_REQUEST_BYTES` (20 MB) with 413.

### Fixed (review follow-up)
- A tenant may hold several price books for one provider and platform: rating looks each
  model up in the current version of every tenant book (newest first), then the
  catalogue. This replaces the interim refusal of a second book.
- Credential spend limits (USD) are compared in the reporting currency of the spend
  counters: the credential feed carries `spend_limit` converted at the latest USD FX
  rate (unconvertible limits count as reached). `spend_limit_usd` must be ≥ 0, and `0` is
  a limit, not "no limit". Budgets show their `currency` (the reporting currency); a PUT
  naming another currency is refused.
- Events the control plane refuses with 403 (or 401 for longer than
  `UNAUTHORIZED_RETRY_SECONDS`) move to a per-tenant `refused-events.<tenant>.jsonl`
  instead of filling the spool and crowding out valid events.
- `BUDGET_FAIL_MODE=closed` refuses (503) calls subject to a `block` budget or spend
  limit while Valkey is unreachable; `/health` reports the fail mode and unenforced calls.

### Security
- Nobody can grant permissions they do not hold: issuing an API key, writing a custom
  role and mapping SSO groups to roles are refused (403) when the role carries a
  permission the caller lacks. A `keys:manage`-only role could previously issue an admin
  key. Issuing machine keys (`ingest`, `scim`) is unchanged.
- The edge guard drops a tenant's virtual keys when the control plane refuses that
  tenant's ingest key (401/403: key revoked, tenant suspended or offboarded), within one
  credential refresh. Previously it kept the last good feed, so a suspended tenant's
  applications kept working. Network errors and 5xx still keep the last good feed.

### Fixed
- Usage events with negative, fractional or boolean token counts (or negative audio/web
  search units) are rejected (422 per event) instead of lowering recorded spend.
- (Superseded by the multi-book rating above.) A second live price book for the same
  provider and platform was briefly refused (409) because its rates were ignored.
- UAT-17 to UAT-26 cover SSO/SCIM, custom roles, the gateway credential feed, budgets at
  the edge, ingestion validation, maker-checker, residency, URL vetting, exports and price
  books (`uat/test_uat_extended.py`).

### Added
- Connectors-first mode: the worker ingests Anthropic and OpenAI usage reports as usage
  (`connector_aggregated`), mapped to applications by API key, project or workspace, with
  stable event ids; turned on per tenant (`ingest_usage`, `usage_mappings` on the
  connector secret) or by `ANTHROPIC_USAGE_INGEST` / `OPENAI_USAGE_INGEST` and
  `USAGE_KEY_MAPPINGS`. Refused on an account the gateway fronts by default.
- Allocation labels connector usage as `provider_key_workspace`.
- `evaluate_daily_anomalies`: a day's spend above its 14-day baseline by 30% and $25.
- UAT-16: a deterministic 101-day dataset for a fictional company (11 applications, five
  providers, gateway and connector capture, contracts, invoices), replayed through the
  platform to build a self-contained CFO dashboard page
  (`python uat/cfo_dashboard/build_dashboard.py`).

### Fixed
- L01 raised one opportunity per cached prefix, all with the same register key, so each
  detector run overwrote the others; it now raises one per application and use case.
- L01 flagged calls that write to the prompt cache as uncached.
- L02 offered the Batch API discount for self-hosted (vLLM) traffic.
- L03 judges a provider usage bucket by its output per call.

## [Unreleased] - Review fixes

### Added
- One edge guard can serve several tenants: `CONTROL_PLANE_API_KEYS` (one ingest key per
  tenant); feeds are merged and each tenant's events, including spool replays, are sent
  with its own key.
- The edge guard enforces each credential's `rate_limit_rpm` (429 with `Retry-After`).
- `x-llm-retry-of` header, recorded as the event's `retry_of`.
- Rating of `non_token_units`: audio input/output tokens and web search calls, with a
  `unit` on price rates (migration `0003_review_fixes`).
- Web UI refreshes the ID token with the refresh token (rotation supported) and signs out
  of the identity provider too (`end_session_endpoint`, refresh token revoked).
- Settings carry a `version`; `base_version` on PUT refuses stale changes (409), and a
  pending settings request is refused at approval if the settings changed since.

### Changed
- Detectors need an explicit `window_days`. L09 counts a truncated call in full only when
  it was run again; L10 uses `tokens_after_disconnect` where measured.
- Reconciliation converts provider amounts to the reporting currency with the tenant's
  FX policy; invoice lines keep their currency, credits and tax.
- One version (`1.0.0.dev0`) for every component, checked by a test.

### Removed
- Unused `CONTENT_CAPTURE_ENABLED`, `CONTENT_RETENTION_DAYS`, `SLACK_WEBHOOK_URL` and
  `TEAMS_WEBHOOK_URL` from Compose and `.env.example`.

### Fixed
- The edge guard notices a client disconnect while the model is still generating, not
  only between chunks, and records `tokens_after_disconnect`.
- Anthropic cost amounts follow the currency's minor unit (JPY has none).
- SCIM user lookup at sign-in is an indexed query instead of a scan of every user.
- `docker-compose.yml` lost the `web-ui:` service key, merging the web UI into the
  worker. Restored, with a test that parses the file strictly (duplicate keys fail).
- Rating falls back to the public catalogue rate by rate: a tenant price book no longer
  leaves models or token classes it does not list unpriced (same currency only).
- Savings levers are split per application and use case; the L10 (abandoned stream)
  saving is the output cost only.
- Use-case budgets apply to every call that names the use case, not only to credentials
  whose default use case it is (`use_case_budgets` in the gateway credential feed).
- Edge guard: a Bifrost outage returns a metered 502 `upstream_unavailable` instead of a
  500; `x-llm-attempt` is at least 1; the spend cache is bounded; a corrupt spool line is
  quarantined instead of blocking replay, and an interrupted replay resumes.
- Merged provider cost lines keep credits and tax; reconciliation reports rated spend
  with no provider line (`timing_lag`, open).
- Store queries and updates name the tenant explicitly as well as relying on RLS; the
  detector's event/rating join is bounded by the events returned.

### Security
- Tenant identity provider URLs must be `https` and resolve to public addresses
  (server-side request forgery); `OIDC_PRIVATE_HOSTS` allows named on-premises hosts.
  OIDC discovery documents must name the expected issuer (control plane and web UI).
- The web UI proxy refuses cross-site writes (`Origin` / `Sec-Fetch-Site`).

### Added
- Record the measured monthly saving when marking an opportunity realised
  (`realised_monthly_saving_usd`; prompted in the web UI).

### Removed
- Unused `ApiKeyRequest` model.

## [Unreleased] - Phase 2.1 to 2.3 (SaaS foundations: tenancy, identity, audit)

### Added
- **Multi-tenancy**: platform API to onboard, suspend, resume, offboard and erase
  tenants (`/v1/platform/tenants`), called with platform keys (`PLATFORM_ADMIN_KEY`,
  `llm-finops create-platform-key`) that can read no tenant data. Operator actions are
  written to the tenant's own audit log. Erasure crypto-shreds the tenant's keys and
  deletes its data, keeping the tenant record and audit log.
- **Per-tenant keys**: envelope encryption of tenant secrets (AES-256-GCM data key per
  tenant) wrapped by a local master key, HashiCorp Vault Transit or AWS KMS
  (`TENANT_KEY_PROVIDER`). Each tenant gets its own hashing salt, delivered to the
  gateway in the credential feed. Cost connector keys can be stored per tenant
  (`PUT /v1/admin/connectors/{source}`, write-only); the worker runs every active
  tenant.
- **Fine-grained permissions**: every route checks one permission; built-in roles
  `viewer`, `finance`, `admin`, the new `auditor` and `scim`, plus custom roles per
  tenant (`/v1/admin/roles`). `/v1/me` returns the caller's permissions.
- **Per-tenant single sign-on**: each tenant registers its own OpenID Connect provider
  (`/v1/admin/identity-provider`); tokens are routed by issuer and audience. The web UI
  signs people in with their organisation ID (public PKCE client). SAML through a
  broker such as Keycloak.
- **SCIM 2.0 provisioning** (`/scim/v2` Users and Groups, tested with Entra ID and Okta
  request shapes). Once users are provisioned, SCIM decides who may sign in and their
  roles; deactivation takes effect within 30 seconds.
- **Maker-checker** for price books, allocation rules, saving validation and tenant
  settings (`require_approval`): change requests with approve, reject (reason
  required), withdraw and 14-day expiry; self-approval refused by the API and the
  database; stale requests fail instead of overwriting. Approvals panel in the web UI.
- **Tamper-evident audit log**: append-only (database triggers refuse update, delete
  and truncate for every role) and SHA-256 hash-chained per tenant;
  `/v1/audit/verify`; `/v1/audit/evidence` exports an evidence pack with an access
  review, change requests, approvals and a SHA-256 manifest.
- UAT-11 (tenant isolation and lifecycle) and UAT-15 (authorisation, maker-checker
  and audit evidence); a route-by-route isolation test; a check that every tenant
  table enforces row-level security and returns nothing without a tenant.

### Changed
- Migration `0002_saas_foundations`: tenant status, new tables (platform keys, roles,
  identity providers, SCIM users and groups, tenant keys and secrets, change requests,
  audit head) under forced row-level security; existing audit entries are chained in
  place.
- `create_app(oidc=...)` is replaced by `jwks_factory` and `key_service` parameters.
- Users in several SSO groups get the union of their roles' permissions instead of the
  highest role.

## [Unreleased] - Phase 1 (small-organisation v1.0)

### Added
- **Persistence**: PostgreSQL store (psycopg 3, connection pool) behind the same `Store`
  interface as the in-memory store; Alembic migrations run by a one-shot `migrate`
  service (Compose) or a pre-install/pre-upgrade Job (Helm). TimescaleDB is optional.
  Data survives restarts.
- **Authentication and roles**: API keys stored as SHA-256 digests with roles `admin`,
  `finance`, `viewer` and `ingest`; OpenID Connect sign-in for people (ID token
  verification, group-to-role mapping). Every endpoint except `/health` needs a
  credential, and the tenant always comes from the credential. Admin endpoints for API
  keys, gateway credentials and the audit log.
- **Configuration API and config-as-code**: applications, use cases, provider accounts,
  allocation rules and budgets over the API, or from a YAML file with
  `llm-finops apply-config`. CLI commands `create-api-key`, `seed-demo` and
  `rebuild-spend-counters`.
- **Gateway**: virtual keys fetched from the control plane (ETag, on-disk snapshot,
  revocation within 30 seconds); monthly budgets in `block`, `throttle` or `notify` mode
  from Valkey counters; residency checked against where each provider actually processes
  (`PROVIDER_REGIONS`), including Bifrost fallbacks; spool replay in acknowledged
  batches; upstream status passed through for streams; overhead reported in fractional
  milliseconds.
- **Prices**: a public list-price catalogue (YAML, with sources and check dates,
  validated in CI) used when no tenant price book exists; price books can be published
  over the API and re-rating uses the requested point in time.
- **Cost connectors and worker**: daily Anthropic and OpenAI cost API pulls with
  backfill, restatement window and run records; daily reconciliation; scheduled
  detectors.
- **Web UI on live data**: OIDC sign-in with PKCE and an encrypted session cookie; KPIs,
  spend by application, savings register with approval workflow, FOCUS export (CSV and
  Parquet) and invoice upload, all from the API.
- **Exports**: FOCUS 1.5 as JSON, CSV or Parquet; batch ingest (up to 1,000 events, per
  event results).
- **Packaging**: Helm chart with small-org, full-VPC and hybrid data-plane profiles;
  documentation site (MkDocs) with a one-hour self-host guide and a backup and restore
  guide; release workflow publishing cosign-signed images with SPDX SBOMs and the chart
  to GHCR on `v*` tags; gateway overhead benchmark (in-process and k6).

### Changed
- The control plane is built by an app factory (`app.api.main:create_app`).
- FX rates are immutable: posting a second rate for the same date, pair and type
  returns 409 instead of being silently ignored.
- Daily reconciliation treats a provider account the gateway routes as routed even on
  days without metered usage.
- The OpenAI cost parser uses UTC dates and an exclusive end time.

### Removed
- The SQL files in `services/control-plane/db/` (replaced by Alembic migrations) and the
  placeholder Helm values file.

## Phase 0 ("correct and honest")

### Security
- The control-plane API requires `CONTROL_PLANE_API_KEY` (`X-API-Key` or Bearer) on every
  route except `/health`, and refuses to start with a blank or placeholder key.
- Ingest rejects events for any tenant other than the deployment's tenant.
- Database: row-level security is forced and fails closed on every tenant table; the
  application connects as a non-superuser role; the audit log is append-only; tenant
  dashboards read the hourly aggregate through a tenant-filtered view.
- Compose: PostgreSQL, Valkey and Bifrost are no longer published on host ports (Bifrost
  could be called directly, bypassing the edge guard); Valkey requires a password;
  required secrets must be set; containers run as non-root with `no-new-privileges`,
  health checks and resource limits.
- The web UI calls the API through a server-side proxy, so the API key never reaches the
  browser.
- The edge guard refuses to start without `TENANT_HASH_SALT`, and loads virtual keys
  from a file of SHA-256 digests.

### Fixed
- The CFO dashboard endpoint always returned HTTP 500.
- vLLM prefix-cache hits were counted twice (as uncached and as cache-read input).
- Invoice reconciliation compared invoices with nothing and reported every line as
  bypass traffic. It now compares against rated usage per account and model, and
  reports accounts the gateway never routes as `not_routed`.
- Duplicate events were stored and costed twice; ingest is now idempotent on `event_id`.
- The edge guard labelled all traffic as OpenAI, recorded every stream as HTTP 200,
  and wrote every event to disk as well as sending it.
- FOCUS export split cost across token classes by token count; each class is now
  priced at its own rate, and rows sum exactly to the rated total. Added the missing
  required columns (`BilledCost`, billing period, charge and provider columns).
- Banked cache savings now use contracted rates and the reporting currency.
- A missing FX rate no longer fails rating; the event is flagged `fx_missing`.
- Retry, truncation and abandoned-stream waste (L08, L09, L10) are separate levers and
  each event is counted once; savings are 30-day run rates over the observed window.
- UI: approving or rejecting an opportunity shows API errors instead of failing silently,
  and rejection asks for the mandatory reason.

### Changed
- API money fields are decimal strings instead of JSON numbers.
- Tests and UAT run under pytest. `python uat/run_uat.py` writes an evidence report
  with the git commit and a hash of the test data to `build/uat/`.
- Python dependencies are pinned with constraints files.
- Web: Next.js 15.1.0 -> 15.5.29 and React 19.0.0 -> 19.0.9, to take the security fixes
  for React Server Components published since 15.1.0.

### Added
- CI (lint, types, tests with coverage, UAT, web build, image builds, secret scan,
  dependency audit), pre-commit hooks, and the contributor and security documents.

### Known limitations
- The control plane keeps state in memory; the database schema is not yet used by the
  API (Phase 1).
- Gateway budgets in Valkey are not implemented yet.
- Image tags are not pinned to digests, and the web app has no lock file yet.
