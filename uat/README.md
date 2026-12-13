# UAT Suite & Synthetic Test Data

This folder holds the **User Acceptance Testing (UAT)** specification, the synthetic
test data and the automated UAT suite for the Enterprise LLM Token Optimisation Platform.

## Folder contents

- `UAT_Test_Cases.md`: the UAT cases (`UAT-01` to `UAT-11` and `UAT-15` to `UAT-26`) mapped to CFO, FinOps,
  Engineering, Security and App Owner requirements.
- `uat_test_cases.csv`: the sign-off tracker. Its Status column stays `Pending` in the
  repository; each run writes a filled-in copy to the report folder.
- `data/`: synthetic datasets: 14 multi-provider usage events, bitemporal price books and
  FX rates, the org hierarchy and credential registry, OpenAI/Anthropic billing API
  responses, third-party SaaS invoices, PII samples and business outcomes.
- `test_uat.py`: the cases, as pytest tests tagged `@pytest.mark.uat("UAT-xx")`.
  UAT-01 drives the gateway edge guard over HTTP, and UAT-10 drives the control-plane
  API over HTTP; both use stub upstreams, so no provider keys are needed.
- `test_uat_cfo_dashboard.py`: UAT-16, the CFO dashboard over 101 days of generated data.
- `test_uat_extended.py`: UAT-17 to UAT-26 (SSO/SCIM, custom roles, the gateway credential
  feed, budgets at the edge, ingestion validation, maker-checker segregation, residency,
  URL vetting, export formats, multi-book pricing). Data in `test_data/ext_*`; detailed
  cases in `test_cases/UAT_Extended_Test_Cases.md`.
- `test_cases/`, `test_data/`, `test_results/`: the standalone review suite
  (`test_cases/execute_uat.py`, UAT-TC-01 to UAT-TC-12), the extended cases' definitions
  and data, and the latest execution evidence (`test_results/`).
- `cfo_dashboard/`: the UAT-16 scenario (`scenario.json`), its deterministic generator
  (`generate.py`), the run through the platform's engines and the view the dashboard shows
  (`build_dashboard.py`), and the page template (`template.html`).
- `conftest.py`: shared fixtures and the evidence report.
- `run_uat.py`: runs the suite and prints a per-case summary.

## Running the automated UAT suite

```bash
pip install -e "services/control-plane[dev]" -r services/gateway/requirements.txt
python uat/run_uat.py
```

Each case is PASS only if all of its checks pass; a failed assertion is FAIL and any other
exception is ERROR. The run writes to `build/uat/` (override with `UAT_REPORT_DIR`):

- `uat_report.json`: per-case status with the git commit, whether the working tree was
  clean, a SHA-256 of `data/`, the environment and timestamps. Set `UAT_TESTER` and
  `UAT_APPROVER` to record sign-off names.
- `uat_test_cases.results.csv`: the tracker with Status filled in from this run.
- `junit.xml`: for CI systems and test-management tools.

For sign-off evidence, run from a clean, committed working tree so that
`working_tree_clean` is `true`.

## Running manual UAT against Docker Compose

1. Start the platform: `docker compose up -d --build`
2. Replay `data/synthetic_gateway_events.jsonl` into `POST http://localhost:8090/v1/events/ingest`
   with the header `X-API-Key: <CONTROL_PLANE_API_KEY>`. The events belong to tenant
   `org-bfsi-india`, so set `DEFAULT_TENANT_ID=org-bfsi-india` in `.env` first.
3. Upload `data/third_party_saas_invoices.csv` via `POST http://localhost:8090/v1/invoices/upload`
4. Check the CFO, FinOps, Engineering and App Owner tabs at `http://localhost:3000`.
   Until Phase 1 only the savings register is live; the KPI cards are sample data.

## The CFO dashboard (UAT-16)

```bash
python uat/cfo_dashboard/build_dashboard.py
```

This generates the dataset (about 217,000 gateway events and 500 provider usage buckets
for a fictional 250-person company, 1 Sep to 10 Dec 2026), replays it day by day through
ingest, rating, allocation, the lever detectors, the savings workflow, budgets, anomalies
and reconciliation, and writes `build/cfo_dashboard/index.html`: a self-contained page
that opens in any browser. `dashboard_data.json` beside it holds the same figures;
`python uat/cfo_dashboard/generate.py` writes the raw dataset to `build/cfo_dashboard/dataset/`. Every figure is dummy data. The run takes
about a minute; the dataset's SHA-256 is identical on every run.
