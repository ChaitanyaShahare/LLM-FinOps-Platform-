# UAT execution summary: after the medium-term fixes (2026-12-11)

- Command: `UAT_REPORT_DIR=uat/test_results/2026-12-11_after_medium_term python uat/run_uat.py`
- Code: commit 75c006c plus uncommitted fixes for M-1 to M-7 of `docs/reports/review-2026-12-11.md`
- Test data SHA-256: 0b2051ebc57900a127c311a65d89d23cd6edee420c994294eb487c2293a0424c (unchanged)
- Environment: Python 3.12.10, Windows 11, in-memory store

**Result: 23 of 23 cases pass** (44 checks). `run_uat.py` exits 0.

| Case | Full run | After quick wins | Now | Note |
|---|---|---|---|---|
| UAT-01 to UAT-11, UAT-15 to UAT-17, UAT-23 to UAT-25 | Pass | Pass | Pass | UAT-15's maker and checker are now keys issued to two named people (see below) |
| UAT-18 | Fail | Pass | Pass | |
| UAT-19 | Fail | Pass | Pass | |
| UAT-20 Spend limit in USD for an INR tenant | Fail | Fail | **Pass** | M-4: feed sends the limit converted to INR |
| UAT-21 | Fail | Pass | Pass | |
| UAT-22 One person cannot turn off maker-checker | Fail | Fail | **Pass** | M-1: approvals compare key owners |
| UAT-26 Each negotiated book prices its own models | Fail | Pass (interim 409) | **Pass** | M-2: back to the original expectation, both books accepted |

## Test changes, and why

- **UAT-15 and UAT-22 setup:** maker and checker used to be two keys created by the same
  admin key. That is exactly the bypass UAT-22 checks for, so under the fix they are one
  person and cannot approve each other. They are now issued by the platform operator to
  `maker@…` and `checker@…`. The expected results are unchanged.
- **UAT-26:** restored to "both books accepted, gpt-4o-mini priced at $0.30 from
  `pb-openai-mini-commit`".

## Other checks in the same working tree

- `pytest -m "not uat"`: 273 passed, including PostgreSQL store-contract tests for
  migration 0005 (owners, people, atomic claim).
- `ruff check`, `ruff format --check`, `mypy`: clean.
- `uat/test_cases/execute_uat.py`: 11 pass, 1 blocked (needs Docker and Node).

## Not verified

- **Web UI (M-6):** `apps/web/src/lib/oidc.ts` and the new `url-policy.ts` were not
  type-checked, built or run: there is no Node.js on this machine. Run `npm run
  typecheck` and a sign-in against a tenant IdP before release.
- Concurrent approvals were tested through the store contract (claim once), not with
  two simultaneous HTTP requests against PostgreSQL.
