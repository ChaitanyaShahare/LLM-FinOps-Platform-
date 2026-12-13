# UAT coverage review and extended test cases (UAT-17 to UAT-26)

Review date: 2026-12-11. Code under test: branch `phase-2-saas-foundations`, commit
`1c6e6f2` plus the uncommitted typing change in `services/control-plane/src/app/store/base.py`.

## 1. Coverage review

The repository already had two UAT suites:

| Suite | Cases | Runner | What it exercises |
|---|---|---|---|
| Pytest UAT (canonical, run in CI) | UAT-01 to UAT-11, UAT-15, UAT-16 | `python uat/run_uat.py` | Edge guard policy, metering, rating/FX, allocation, reconciliation, levers, budgets alerts, FOCUS, PII redaction, SDK, HTTP API end to end, tenant isolation, maker-checker, CFO dashboard |
| Standalone review suite (2026-12-10) | UAT-TC-01 to UAT-TC-12 | `python uat/test_cases/execute_uat.py` | The same domain modules called directly; UAT-TC-12 is a prerequisites probe (Docker, Node) |

Mapping the documented features (PRODUCT_MANUAL sections 5 and 6, SECURITY.md, the
route list in `api/*.py`) against those cases showed these **gaps**:

| Feature / requirement | Where documented | Covered before? | New case |
|---|---|---|---|
| Per-tenant SSO, SCIM joiner/mover/leaver | PRODUCT_MANUAL 6.6, SECURITY.md | Unit tests only | UAT-17 |
| Custom roles, API key revocation, least privilege of key managers | PRODUCT_MANUAL 6.7 | Unit tests only (no escalation check) | UAT-18 |
| Virtual key issue, use, revoke through the control-plane feed; tenant suspension at the gateway | PRODUCT_MANUAL 5.2, 6.9; SECURITY.md "Gateway controls" | UAT-01 used a static key file | UAT-19 |
| Budget block / throttle / warn and rate limits at the edge; spend limit currency | PRODUCT_MANUAL 5.3; docs/guides/gateway.md | Unit tests only | UAT-20 |
| Ingestion validation (malformed, negative, spoofed, oversize batches) | TECHNICAL_DOCUMENTATION 6.3 | Duplicate and spoofing only | UAT-21 |
| Maker-checker reject / withdraw / expiry; segregation of duties | PRODUCT_MANUAL 6.5; SECURITY.md | Approve path only (UAT-15) | UAT-22 |
| Residency by route region | SECURITY.md "Gateway controls" | UAT-01 (region header path only) | UAT-23 |
| Outbound URL vetting (SSRF), write-only connector secrets | SECURITY.md "Identity providers" | Unit tests only | UAT-24 |
| FOCUS CSV/Parquet, spend report grouping and range validation | PRODUCT_MANUAL 5.6, 5.7 | JSON only | UAT-25 |
| FX/price-book immutability; several negotiated books per provider | PRODUCT_MANUAL 6.1, 6.2 | Single book per provider | UAT-26 |

Still **not covered by any UAT** (and why):

- PostgreSQL-specific behaviour through the API (RLS is covered by the store contract
  suite, `services/control-plane/tests/test_store_contract.py`, which ran against an
  embedded PostgreSQL in this review).
- Web UI (Next.js) flows and the `/api/cp` proxy: Node.js is not installed here.
- Docker Compose / Helm deployment, Bifrost, Valkey, Vault/KMS: Docker is not installed
  here; Valkey is replaced by `fakeredis`.
- Worker connector pulls against live provider APIs (covered by recorded responses in
  unit tests and by UAT-16's synthetic usage reports).

## 2. Test cases

Conventions: priority **Critical** = money, access or isolation can be wrong;
**High** = a documented control or workflow does not behave as stated; **Medium** =
validation and reporting. All data is synthetic (`example.test` domains, fictional
names, generated keys). Automated in `uat/test_uat_extended.py`.

### UAT-17: SSO with SCIM joiner, mover and leaver
- **Priority:** Critical
- **Preconditions:** Platform operator key; tenant `bank-delta` onboarded with maker-checker off; a local RSA key acts as the bank's identity provider.
- **Test data:** `uat/test_data/ext_identity_and_access.json` (`identity_provider`, `scim_users`, `unprovisioned_user`).
- **Steps:**
  1. `PUT /v1/admin/identity-provider` with the issuer, client ID and group-to-role map.
  2. Create a `scim` API key; `POST /scim/v2/Users` for the three users and `POST /scim/v2/Groups` for their groups.
  3. Call `GET /v1/me` with an ID token for the finance user; call `/v1/audit/verify`, `/v1/price-books` and `POST /v1/price-books` as the auditor user.
  4. Call `GET /v1/me` with a valid token for a user SCIM never provisioned.
  5. `PATCH /scim/v2/Users/{leaver}` with `active: "False"` (Entra ID style), then `GET /v1/me` as the leaver.
- **Expected result:** 1: 200. 2: 201 each. 3: tenant `bank-delta`, role `finance`, actor `user:<userName>`; the auditor verifies the chain (ok) and reads prices but gets 403 publishing. 4: 403. 5: 200 before, 403 after; `identity_provider.save`, `scim.user.create`, `scim.group.create` and `scim.user.patch` are in the audit log.

### UAT-18: Custom roles, least privilege and API key revocation
- **Priority:** Critical
- **Preconditions:** Tenant `bank-delta` onboarded; admin key.
- **Test data:** `ext_identity_and_access.json` → `custom_roles`.
- **Steps:**
  1. `PUT /v1/admin/roles/key-officer` and `/cost-analyst`; try `bad-machine-role` (`ingest`), `bad-unknown-perm` (`teleport`) and overriding built-in `admin`.
  2. With a `cost-analyst` key read the CFO dashboard and try to publish a price book.
  3. `DELETE /v1/admin/roles/cost-analyst` while a key uses it.
  4. Revoke the cost-analyst key and call `/v1/me` with it.
  5. With a `key-officer` key (`keys:manage` only) `POST /v1/admin/api-keys` with role `admin`.
- **Expected result:** 1: 200, 200, 422, 422, 422. 2: 200 / 403. 3: 409. 4: 401. 5: 403: a key manager cannot issue a key holding permissions it lacks.

### UAT-19: Virtual key lifecycle through the shared gateway
- **Priority:** Critical
- **Preconditions:** Tenant `bank-echo`; edge guard in `control_plane` credential mode with the tenant's ingest key, connected in-process to the control plane; stub upstream LLM gateway.
- **Test data:** `ext_gateway_and_budgets.json` → `applications`, `use_cases`, `credentials[cred-dispute-prod]`.
- **Steps:**
  1. Register the applications and use case; `POST /v1/admin/credentials`; refresh the edge feed.
  2. Call `claude-sonnet-5-5` (allowed) and `gpt-4o` (not on the allow-list); call with an unknown key.
  3. Wait for background shipping and read the tenant's rated events.
  4. `DELETE /v1/admin/credentials/cred-dispute-prod`; refresh; call again.
  5. Re-issue, then `POST /v1/platform/tenants/bank-echo/suspend`; refresh; call again.
- **Expected result:** 2: 200 (`X-Budget-Status: allow`), 403, 403. 3: one event in `bank-echo` with app `dispute-assistant`, use case `uc-dispute-triage`, credential `cred-dispute-prod`. 4: 403. 5: 403 — suspension "stops all access (keys, sign-in, gateway credential feed)".

### UAT-20: Budget enforcement and rate limits at the edge
- **Priority:** High
- **Preconditions:** Tenant `bank-echo` with budgets; Valkey replaced by `fakeredis` loaded with month-to-date spend; INR tenant `bank-foxtrot` with a USD→INR rate and a gpt-4o-mini price book.
- **Test data:** `ext_gateway_and_budgets.json` → `budgets`, `credentials`, `tenant_inr`, `fx_usd_inr`, `price_books[1]`, `rated_event_template`.
- **Steps:**
  1. Tenant spend 820 of a 1,000 throttle budget; call with the prod key.
  2. Tenant spend 1,200; call with the prod key.
  3. Application spend 50 of a 50 block budget; call.
  4. Four calls within a minute on a dev key with `rate_limit_rpm: 3`.
  5. INR tenant: ingest a gpt-4o-mini event worth $0.30 (₹25.35); load the counters that ingestion produced; call with the dev key whose `spend_limit_usd` is 1.00.
- **Expected result:** 1: 200, `warn`. 2: 200, `throttle`. 3: 429 naming `application:dispute-assistant`. 4: 200, 200, 200, 429. 5: 200 — $0.30 is under the $1.00 limit.

### UAT-21: Ingestion validation and ledger integrity
- **Priority:** High
- **Preconditions:** Tenant `bank-echo`; ingest key.
- **Test data:** `uat/test_data/ext_invalid_events.jsonl` (each line has `_case` and `_expect`).
- **Steps:**
  1. `POST /v1/events/ingest-batch` with the seven events.
  2. Ingest the valid event twice.
  3. Ingest an event naming tenant `org-operator`.
  4. Send 1,001 events in one batch.
  5. Ingest with the admin (person) key.
- **Expected result:** 1: only `valid_control` accepted; negative token counts (canonical and raw), missing ID, unknown provider, non-numeric tokens and a timestamp without zone are rejected per event. 2: second response `duplicate: true`. 3: 403. 4: 413. 5: 403.

### UAT-22: Maker-checker lifecycle and segregation of duties
- **Priority:** Critical
- **Preconditions:** Tenant `bank-delta` with `require_approval: true`; finance keys for two different people, `maker@…` and `checker@…`, issued by the platform operator (`POST /v1/platform/tenants/{id}/api-keys` with an `owner`; keys the tenant admin creates all belong to the admin since 2026-12-11); controllable clock.
- **Test data:** `price_books[1]` from `ext_gateway_and_budgets.json`; `settings_change` from `ext_identity_and_access.json`.
- **Steps:**
  1. Maker proposes v1; maker approves it; checker rejects without a reason, then with one.
  2. Maker proposes v2; checker withdraws it; maker withdraws it.
  3. Maker proposes v3; advance the clock 15 days; read and approve it.
  4. Admin creates a second admin key, proposes `require_approval: false` and approves it with the second key.
- **Expected result:** 1: 403, 403, `rejected`. 2: 403, `withdrawn`. 3: `expired`; approval 403. 4: 403 and `require_approval` stays `true` — one person with two keys is not a second person.

### UAT-23: Residency uses route regions, not client claims
- **Priority:** High
- **Preconditions:** Edge guard with `PROVIDER_REGIONS = {anthropic: us-east-1, openai: ap-south-1}`; credential allowed only `ap-south-1`.
- **Test data:** `ext_gateway_and_budgets.json` → `provider_regions`.
- **Steps:** 1. Call `claude-sonnet-5-5` with `x-llm-region: ap-south-1`. 2. Call `gpt-4o-mini`.
- **Expected result:** 1: 403 naming `us-east-1`. 2: 200.

### UAT-24: Outbound URL vetting and write-only connector secrets
- **Priority:** High
- **Preconditions:** Tenant `bank-delta`; synthetic DNS where one internal host resolves to `10.20.30.40`.
- **Test data:** `ext_identity_and_access.json` → `ssrf_issuers`; a synthetic `sk-admin-UAT-SYNTHETIC-...` connector key.
- **Steps:** 1. Register each unsafe issuer. 2. `PUT /v1/admin/connectors/openai` with the key and a usage mapping. 3. `PUT /v1/admin/connectors/acme`. 4. List connectors; read the audit log. 5. Read the stored ciphertext.
- **Expected result:** 1: 422 for all five. 2: 200. 3: 404. 4: the key appears in neither. 5: the key is not in plaintext.

### UAT-25: FOCUS export formats and report validation
- **Priority:** Medium
- **Preconditions:** Tenant `bank-echo`; `pb-openai-enterprise` published; five gpt-4o events on 1-5 December.
- **Test data:** `price_books[0]`; the valid event in `ext_invalid_events.jsonl` with five dates.
- **Steps:** 1. Export 1-10 December as JSON, CSV and Parquet. 2. Spend report grouped by `model_served`. 3. FOCUS for 1 Oct-1 Dec. 4. Spend report for 2025-01-01 to 2026-12-01. 5. `group_by=end_user`.
- **Expected result:** 1: same row count in all three; CSV header equals the FOCUS 1.5 columns; `Content-Disposition: attachment`. 2: one row `gpt-4o`, 5 events. 3-5: 422.

### UAT-26: Price book immutability and selection across several negotiated books
- **Priority:** Critical
- **Preconditions:** Tenant `bank-echo`, maker-checker off, no public catalogue.
- **Test data:** `ext_gateway_and_budgets.json` → `price_books` (`pb-openai-enterprise` v3 for gpt-4o; `pb-openai-mini-commit` v1 for gpt-4o-mini), `fx_usd_inr`, `rated_event_template` (1M input, 0.5M output gpt-4o-mini tokens).
- **Steps:** 1. Add the same FX rate twice. 2. Publish the same book version twice. 3. Publish a book with no rates. 4. Publish both books and ingest the gpt-4o-mini event.
- **Expected result:** 1: 201 then 409. 2: 201 then 409. 3: 422. 4: both books accepted; the event is priced, not unpriced, at $0.30 (1M × $0.10 + 0.5M × $0.40 per 1M) from `pb-openai-mini-commit`.
- **History:** failed on 2026-12-11 (only the highest-version book was consulted); an interim fix refused the second book (409); since the rating lookup chain ([review report](../../docs/reports/review-2026-12-11.md) M-2) both books are accepted.
