# Contributing

Thank you for helping. This project handles cost and usage data for regulated
organisations, so correctness and security come before features.

## Development setup

Python 3.12 and Node 22 are the supported versions.

```bash
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -c services/control-plane/constraints.txt -e "services/control-plane[dev]"
pip install -c services/gateway/constraints.txt -r services/gateway/requirements.txt
pre-commit install
```

## Checks (the same ones CI runs)

```bash
ruff check . && ruff format --check .
mypy
pytest -m "not uat" --cov
python uat/run_uat.py
cd apps/web && npm install && npm run typecheck && npm run build
```

## Rules for changes

- **Money is `Decimal`, never `float`**, end to end. The API returns money as strings.
- **Token classes stay disjoint.** A provider mapping must never count a token in two
  classes. Add a normaliser test, and a Hypothesis property where it fits.
- **Unknown is `None`, not `0`.** Never default a missing metric to zero.
- **Every tenant table has row-level security.** A migration that adds one must enable
  and force RLS with a `USING` and `WITH CHECK` policy on `tenant_id`.
- **Price changes are new price-book versions**, never edits to a rated row.
- **Behaviour changes need tests.** Bug fixes need a test that fails without the fix.
  A change to expected figures in `uat/` must say in the pull request why they changed.
- Keep pull requests small and focused, and update `CHANGELOG.md` under *Unreleased*.

## Commit sign-off

Sign off each commit (`git commit -s`) to certify the
[Developer Certificate of Origin](https://developercertificate.org/).

## Reporting security issues

Do not open a public issue. See [SECURITY.md](SECURITY.md).
