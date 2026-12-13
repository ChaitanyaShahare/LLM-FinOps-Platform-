# User Acceptance Testing (UAT) Test Case Definitions

These UAT test cases cover the core user workflows, financial accuracy invariants, security controls, and operational requirements across the **Enterprise LLM Token Optimisation Platform** codebase and documentation.

> **Layout:** `test_cases/`, `test_data/` and `test_results/` sit inside `uat/`, beside the pytest UAT harness (`uat/run_uat.py`). Run `python uat/test_cases/execute_uat.py` from anywhere: every path is resolved from the repository folder.

---

### UAT-TC-01: Multi-Provider Usage Normalization & Disjoint Token Classes
- **Priority:** Critical
- **Preconditions:** Control plane metering normalizer (`app.metering.normalizer`) available.
- **Test Data:** `uat/test_data/provider_usage_events.jsonl` (OpenAI, Azure OpenAI, Anthropic Direct, AWS Bedrock Claude, Google Vertex AI Gemini, self-hosted vLLM, OTel `gen_ai.*`).
- **Test Steps:**
  1. Load all synthetic provider events from `provider_usage_events.jsonl`.
  2. Run `normalize_gateway_payload()` on each event.
  3. Inspect `input_uncached`, `input_cache_read`, `input_cache_write_5m`, `input_cache_write_1h`, `output`, `reasoning`, `total_billable_tokens`, `raw_usage`, and `data_quality_flags`.
- **Expected Result:** Cached tokens are never double-counted; Vertex `thoughtsTokenCount` is billed inside `output` and tracked in `reasoning`; missing fields remain `None` (`NULL`); `raw_usage` is preserved verbatim; untagged and gateway-estimated events receive quality flags.

---

### UAT-TC-02: Bitemporal Price-Book Rating, Public Catalogue Fallback & Multi-Currency FX
- **Priority:** Critical
- **Preconditions:** `RatingEngine` (`app.rating.engine`) and `Catalogue` (`app.pricing.catalogue`) available.
- **Test Data:** `uat/test_data/bitemporal_price_books_fx.json` and `uat/test_data/provider_usage_events.jsonl`.
- **Test Steps:**
  1. Rate the Table 13 golden Anthropic request in USD and INR using the January price book (`v1`).
  2. Rate an event for a model with no tenant price book (`gpt-4o-mini`) using the public catalogue (`v0` fallback).
  3. Rate an event for an unknown SKU (`gpt-7-experimental`) and an event whose reporting currency lacks an FX rate (`JPY`).
  4. Rate a cached call (`claude-haiku-5-5`) after publishing a tenant `v1` price book containing only `input_uncached` and `output` (per `PRODUCT_MANUAL.md § 6.1` example), checking whether `input_cache_read` falls back cleanly or triggers an unpriced gap.
- **Expected Result:** Table 13 yields `list_cost=0.0300`, `contracted_cost=0.0264`, `realised_cache_saving=0.1140`; INR converts at `84.50`; unknown SKU and missing FX flag `is_unpriced` / `fx_missing` without raising; partial tenant price books should not silently drop catalogue cache-read rates (`$0` unpriced cache read).

---

### UAT-TC-03: Retroactive Price-Book Restatement Without Mutating Metering History
- **Priority:** High
- **Preconditions:** Bitemporal price books `v1` (recorded Jan 1) and `v2` (retroactive discount recorded Mar 1, effective Jan 1).
- **Test Data:** `uat/test_data/bitemporal_price_books_fx.json`.
- **Test Steps:**
  1. Rate February usage `as_of_tx_time = 2026-02-20`.
  2. Re-rate the same usage `as_of_tx_time = 2026-03-05`.
  3. Compare `RestatementDelta` and verify original `NormalizedUsageEvent.raw_usage` is unchanged.
- **Expected Result:** Historical "as-of Feb" query reproduces `v1` cost (`$0.0264`); March re-rating applies `v2` (`$0.0240`), emits `delta_reporting = -0.0024000000`, and leaves raw metering unaltered.

---

### UAT-TC-04: 6-Tier Cost Allocation Hierarchy & Explicit Unallocated Pool
- **Priority:** High
- **Preconditions:** `AllocationEngine` and `allocate_amount` (`app.allocation.engine`).
- **Test Data:** `uat/test_data/org_allocation_and_outcomes.json`.
- **Test Steps:**
  1. Allocate rated events across Tier 1 (direct app), Tier 2 (provider key), Tier 3 (cloud resource), Tier 4 (service principal), Tier 5 (approved `%` split), and Tier 6 (unattributed).
  2. Compute `Attribution Coverage KPI`.
- **Expected Result:** Tiers 1–4 count toward `direct_attributed_spend`; Tier 5 splits cost by exact weights; unattributed traffic goes to `unallocated-pool` (never forced onto an arbitrary team).

---

### UAT-TC-05: Daily/Monthly Reconciliation, Non-Routed SaaS Exclusion & Chargeback Gate
- **Priority:** Critical
- **Preconditions:** `ReconciliationEngine` (`app.reconciliation.engine`) and `connectors/providers.py`.
- **Test Data:** `uat/test_data/provider_costs_and_invoices.json`, `uat/test_data/saas_invoice_upload.csv`.
- **Test Steps:**
  1. Parse OpenAI Cost API, Anthropic Cost Report, and 3rd-party SaaS CSV invoice lines.
  2. Reconcile gateway-rated spend against OpenAI Costs API (with deliberate bypass spend).
  3. Reconcile 3rd-party SaaS CSV lines on an unrouted account (`pa-saas-vendors`).
  4. Verify `chargeback_gate_passed` across 2-close variance histories and verify `monthly_variance_pcts` excludes `not_routed`.
- **Expected Result:** OpenAI gap classifies as `bypass_traffic`; unrouted SaaS classifies as `not_routed` and does not block the chargeback gate; gate passes iff last 2 monthly closes are `<= 2.0%`.

---

### UAT-TC-06: Optimisation Lever Detection, Multi-App Granularity & Savings Workflow
- **Priority:** High
- **Preconditions:** `LeverDetectorEngine` and `transition_opportunity` (`app.optimisation.detectors`).
- **Test Data:** `uat/test_data/provider_usage_events.jsonl` (including multi-app `L03`/`L17` events).
- **Test Steps:**
  1. Run `detect_all()` over the synthetic event window.
  2. Check detected levers (`L01`, `L02`, `L03`, `L08`, `L09`, `L10`, `L17`) and verify whether distinct applications (`support-assistant` vs `ticket-classifier`) each receive their own opportunity for shared levers (`L03`, `L17`).
  3. Exercise valid transitions (`identified -> approved -> in_progress -> realised -> validated`), invalid transition rejection, and mandatory rejection reason.
- **Expected Result:** Each affected application should receive an attributed opportunity (not collapsed into `group[0].app_id`); state machine enforces valid transitions and mandatory rejection reasons.

---

### UAT-TC-07: Governance Budget Thresholds, Forecast Alerts & Noise Floor
- **Priority:** Medium
- **Preconditions:** `evaluate_budget_alerts` (`app.governance.alerts_and_focus`).
- **Test Data:** Synthetic budget scenarios (`$7,500`, `$400`, `$40` below `$25` threshold).
- **Test Steps:**
  1. Evaluate budgets at 50%, 80%, 100%, and forecast-to-breach on day 10.
  2. Evaluate a small `$24` spend on a `$40` budget (60%).
- **Expected Result:** Fires `budget_threshold_50`/`80`/`100` and `forecast_to_breach` appropriately; suppresses noise below `$25`.

---

### UAT-TC-08: FinOps FOCUS 1.5 Export & Reconciliation Totals
- **Priority:** High
- **Preconditions:** `build_focus_1_5_records` (`app.governance.alerts_and_focus`).
- **Test Data:** Rated synthetic events from `UAT-TC-01` & `UAT-TC-02`.
- **Test Steps:**
  1. Generate FOCUS 1.5 records across all rated events.
  2. Verify all 32 `FOCUS_COLUMNS`, `SkuPriceDetails` JSON (`ModelDeveloper`, `ModelId`, `TokenDirection`, `TokenCacheAction`), and sum of `EffectiveCost` equals sum of `effective_cost_reporting`.
- **Expected Result:** Every token class row sums exactly to event totals; unpriced / missing-FX rows retain `ConsumedQuantity` with `x_PricingStatus` set.

---

### UAT-TC-09: BFSI 3-Layer PII Redaction & Fail-Closed Guarantee
- **Priority:** Critical
- **Preconditions:** `PIIRedactor` (`app.security.redaction`).
- **Test Data:** `uat/test_data/pii_and_audit_samples.json` (synthetic PAN, Aadhaar, IFSC, Luhn-valid test card, invalid Luhn ID, email, phone, custom terms).
- **Test Steps:**
  1. Redact BFSI KYC and support ticket text with per-tenant salt and custom dictionary.
  2. Verify repeated identical entities map to identical placeholders (`[PAN_1]`), raw PII is absent, and non-Luhn numbers are preserved.
  3. Trigger a redactor failure (`text=None`) and verify fail-closed output.
- **Expected Result:** Consistent typed placeholders produced; salted SHA-256 hash computed post-redaction; error fails closed with `redacted_text=None` and `redaction_status="dropped_fail_closed"`.

---

### UAT-TC-10: Tamper-Evident Audit Hash Chain & RBAC Permissions Matrix
- **Priority:** Critical
- **Preconditions:** `audit_chain` (`app.audit_chain`) and `authz` (`app.authz`).
- **Test Data:** `uat/test_data/pii_and_audit_samples.json` (synthetic audit event sequence + custom role definitions).
- **Test Steps:**
  1. Build a 5-entry hash-chained audit sequence per tenant using `entry_hash()`.
  2. Verify intact chain with `verify()`.
  3. Mutate entry #3 (`details` tampered) and verify `verify()` detects the exact tampered sequence and breaks subsequent links.
  4. Test `validate_custom_role()` rejecting machine permissions (`ingest`, `scim`) and built-in role names.
- **Expected Result:** Intact chain passes (`ok=True`); tampered chain fails (`ok=False`) naming corrupted entries; custom roles cannot acquire machine permissions.

---

### UAT-TC-11: Configuration Secret Validation, Python SDK & Unit Economics
- **Priority:** High
- **Preconditions:** `Settings.validate()` (`app.config`) and `FinOpsContext` (`llm_finops_sdk`).
- **Test Data:** `uat/test_data/org_allocation_and_outcomes.json`.
- **Test Steps:**
  1. Validate `Settings` refuses short (`<24` chars) or placeholder keys and refuses `auth_disabled=True` with `DATABASE_URL`.
  2. Generate attribution headers and W3C `traceparent` via `FinOpsContext`.
  3. Compute unit cost per `ticket_resolved` and `kyc_file_reviewed`.
- **Expected Result:** Weak/unsafe configs raise `RuntimeError`; SDK emits valid W3C `traceparent` and `x-llm-*` headers; unit costs match hand-checked math.

---

### UAT-TC-12: Full Stack HTTP API, PostgreSQL RLS, OIDC/SCIM, Gateway & Web UI
- **Priority:** Critical
- **Preconditions:** Running FastAPI, Pydantic, PyJWT, Cryptography, PostgreSQL 16 (+ TimescaleDB), Valkey, Bifrost, Node.js 22, and Docker Compose.
- **Test Data:** Full `uat/test_data/` + `docker-compose.yml`.
- **Test Steps:**
  1. Boot stack via `docker compose up -d --build`.
  2. Run Alembic migrations and verify PostgreSQL RLS (`finops_app_rw`).
  3. Test Edge Guard `/v1/chat/completions`, OIDC login/callback, SCIM provisioning/deactivation, Maker-Checker HTTP endpoints, and Next.js Web UI.
- **Expected Result:** All services start healthy, RLS blocks cross-tenant queries, and E2E HTTP/UI flows succeed. *(Blocked in offline local Windows sandbox lacking FastAPI/psycopg/Docker/Node; additionally `docker-compose.yml:227` has a syntax/structure defect removing the `web-ui:` key.)*
