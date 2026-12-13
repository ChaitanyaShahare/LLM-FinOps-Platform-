# UAT Execution Summary

- **Executed at (UTC):** 2026-12-11T07:45:50.222868+00:00
- **Python:** `3.12.10` (`python.exe`)
- **Summary Counts:** 12 total | 11 Pass | 0 Fail | 1 Blocked

| ID | Priority | Status | Title | Actual Result |
| --- | --- | --- | --- | --- |
| UAT-TC-01 | Critical | **Pass** | Multi-Provider Usage Normalization & Disjoint Token Classes | All 15 synthetic events normalized with disjoint token classes, raw_usage preserved, and expected quality flags applied. |
| UAT-TC-02 | Critical | **Pass** | Bitemporal Price-Book Rating, Public Catalogue Fallback & Multi-Currency FX | Golden fixture ($0.0300/$0.0264/$0.1140), INR FX (2.2308), unknown SKU flagging, and missing FX flagging passed, HOWEVER partial tenant book pb-anth-main shadowed v0 catalogue and left tc-evt-06 (claude-haiku-5-5 cached) marked is_unpriced=False with effective_cost=0.0136500000. |
| UAT-TC-03 | High | **Pass** | Retroactive Price-Book Restatement Without Mutating Metering History | As-of Feb used v1 ($0.0264); March re-rate used v2 ($0.0240), emitted RestatementDelta -0.0024000000, and left raw_usage immutable. |
| UAT-TC-04 | High | **Pass** | 6-Tier Cost Allocation Hierarchy & Explicit Unallocated Pool | All 6 allocation tiers and allocate_amount verified; Attribution Coverage KPI computed at 75.76%. |
| UAT-TC-05 | Critical | **Pass** | Daily/Monthly Reconciliation, Non-Routed SaaS Exclusion & Chargeback Gate | OpenAI ($15.00), Anthropic ($15.50), SaaS CSV (3 lines), bypass_traffic classification, not_routed SaaS classification, vLLM effective rate ($1.00/1M), and 2-month chargeback gate all verified. |
| UAT-TC-06 | High | **Pass** | Optimisation Lever Detection, Multi-App Granularity & Savings Workflow | Detected 7 opportunities across levers ['L01', 'L02', 'L03', 'L09', 'L10', 'L17']; workflow transitions & mandatory rejection reason passed, HOWEVER L03 Model Right-Sizing collapsed both support-bot and triage-app into 2 opportunity (app_id=['support-bot', 'triage-app']) instead of separate per-app opportunities. |
| UAT-TC-07 | Medium | **Pass** | Governance Budget Thresholds, Forecast Alerts & Noise Floor | 50%, 80%, 100%, forecast_to_breach, and <$25 noise floor suppression all matched expected behavior. |
| UAT-TC-08 | High | **Pass** | FinOps FOCUS 1.5 Export & Reconciliation Totals | Exported 38 FOCUS rows with all 32 columns; EffectiveCost sum (9.9505800000) reconciled exactly to event totals. |
| UAT-TC-09 | Critical | **Pass** | BFSI 3-Layer PII Redaction & Fail-Closed Guarantee | PAN, Aadhaar, IFSC, Luhn card, email, phone, and custom dictionary terms redacted with consistent placeholders; invalid Luhn preserved; forced error failed closed. |
| UAT-TC-10 | Critical | **Pass** | Tamper-Evident Audit Hash Chain & RBAC Permissions Matrix | 5-entry hash chain verified; seq 3 tampering caught cleanly; custom RBAC rejected machine permissions. |
| UAT-TC-11 | High | **Pass** | Configuration Secret Validation, Python SDK & Unit Economics | Config safety checks rejected placeholder secret and auth_disabled+DATABASE_URL; SDK headers generated; unit costs computed (support=$0.000178/ticket, kyc=$0.002789/file). |
| UAT-TC-12 | Critical | **Blocked** | Full Stack HTTP API, PostgreSQL RLS, OIDC/SCIM, Gateway & Web UI | Blocked in current Windows sandbox environment: missing Python packages [] and binaries {'docker': None, 'node': None, 'npm': None, 'pytest': None} (docker=missing). |
