"""Shared UAT fixtures and the evidence report.

Each test carries ``@pytest.mark.uat("UAT-xx")``. A case PASSES only if every test
for it passes; a failed assertion is FAIL and any other exception is ERROR.

After the run, ``UAT_REPORT_DIR`` (default ``build/uat``) receives:
- ``uat_report.json``: per-case status plus the code version, a SHA-256 of the test
  data, the environment and timestamps (the sign-off evidence);
- ``uat_test_cases.results.csv``: ``uat/uat_test_cases.csv`` with its Status column
  filled from this run, so the tracker never disagrees with the evidence.
The repository copy of the CSV is never modified.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import platform
import subprocess
import sys
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

os.environ.setdefault("EDGE_GUARD_DEV_MODE", "true")

from app.allocation.engine import AllocationRegistry  # noqa: E402
from app.metering.normalizer import NormalizedUsageEvent, normalize_gateway_payload  # noqa: E402
from app.rating.engine import FXRate, PriceBook, PriceRate, RatedUsage, RatingEngine  # noqa: E402

UAT_DIR = Path(__file__).resolve().parent
UAT_DATA = UAT_DIR / "data"
REPO_ROOT = UAT_DIR.parent

_STARTED_AT = datetime.now(UTC)
_RESULTS: dict[str, list[tuple[str, str, str]]] = {}  # case -> [(nodeid, outcome, detail)]


# ------------------------------------------------------------------ data fixtures


def _ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


@pytest.fixture(scope="session")
def tenants_cfg() -> dict[str, Any]:
    return json.loads((UAT_DATA / "tenants_and_org.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="session")
def price_books_and_fx() -> tuple[list[PriceBook], list[FXRate]]:
    raw = json.loads((UAT_DATA / "price_books_and_fx.json").read_text(encoding="utf-8"))
    pbs: list[PriceBook] = []
    for pb_raw in raw["price_books"]:
        pb = PriceBook(
            price_book_id=pb_raw["price_book_id"],
            version=pb_raw["version"],
            tenant_id=pb_raw["tenant_id"],
            provider=pb_raw["provider"],
            platform=pb_raw["platform"],
            pricing_currency=pb_raw["pricing_currency"],
            effective_from=_ts(pb_raw["effective_from"]),
            effective_to=_ts(pb_raw["effective_to"]),
            recorded_at=_ts(pb_raw["recorded_at"]),
            superseded_at=_ts(pb_raw["superseded_at"]) if pb_raw["superseded_at"] else None,
            status=pb_raw["status"],
            approved_by=pb_raw["approved_by"],
        )
        for r in pb_raw["rates"]:
            pb.add_rate(
                PriceRate(
                    sku_id=r["sku_id"],
                    provider=pb.provider,
                    platform=pb.platform,
                    model_version=r["model"],
                    token_class=r["token_class"],
                    service_tier=r["tier"],
                    region="global",
                    list_price=Decimal(r["list_price"]),
                    contracted_price=Decimal(r["contracted_price"]),
                )
            )
        pbs.append(pb)
    fx = [
        FXRate(
            fx_rate_id=f["fx_rate_id"],
            rate_date=date.fromisoformat(f["rate_date"]),
            from_currency=f["from_currency"],
            to_currency=f["to_currency"],
            rate_type=f["rate_type"],
            rate=Decimal(f["rate"]),
        )
        for f in raw["fx_rates"]
    ]
    return pbs, fx


@pytest.fixture(scope="session")
def raw_events() -> list[dict[str, Any]]:
    text = (UAT_DATA / "synthetic_gateway_events.jsonl").read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


@pytest.fixture(scope="session")
def events(raw_events: list[dict[str, Any]]) -> list[NormalizedUsageEvent]:
    seen: set[str] = set()
    out = []
    for raw in raw_events:
        ev = normalize_gateway_payload(raw, seen_event_ids=seen)
        seen.add(ev.event_id)
        out.append(ev)
    return out


@pytest.fixture(scope="session")
def by_id(events: list[NormalizedUsageEvent]) -> dict[str, NormalizedUsageEvent]:
    return {e.event_id: e for e in events}


@pytest.fixture(scope="session")
def rated_map(
    events: list[NormalizedUsageEvent], price_books_and_fx: tuple[list[PriceBook], list[FXRate]]
) -> dict[str, RatedUsage]:
    """Every event rated in USD as of 2026-12-31 (after the v2 Anthropic price book)."""
    pbs, fx = price_books_and_fx
    as_of = datetime(2026, 12, 31, tzinfo=UTC)
    engine = RatingEngine()
    return {e.event_id: engine.rate_event(e, pbs, fx, reporting_currency="USD", as_of_tx_time=as_of) for e in events}


@pytest.fixture(scope="session")
def registry(tenants_cfg: dict[str, Any]) -> AllocationRegistry:
    reg = tenants_cfg["allocation_registry"]
    return AllocationRegistry(
        app_to_node=reg["app_to_node"],
        provider_key_to_node=reg["provider_key_to_node"],
        cloud_resource_to_node=reg["cloud_resource_to_node"],
        service_principal_to_node=reg["service_principal_to_node"],
        approved_pct_splits={k: [(n, Decimal(w)) for n, w in v] for k, v in reg["approved_pct_splits"].items()},
    )


# ------------------------------------------------------------------ evidence report


def _case_id(item: pytest.Item) -> str | None:
    marker = item.get_closest_marker("uat")
    return str(marker.args[0]) if marker and marker.args else None


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[None]) -> Iterator[None]:
    outcome = yield
    report = outcome.get_result()
    case = _case_id(item)
    if case is None:
        return
    if report.when == "call" or (report.when == "setup" and not report.passed):
        if report.passed:
            status, detail = "PASS", ""
        elif report.skipped:
            status, detail = "NOT_RUN", "skipped"
        elif call.excinfo is not None and call.excinfo.errisinstance(AssertionError) and report.when == "call":
            status, detail = "FAIL", str(call.excinfo.value)[:500]
        else:
            status, detail = "ERROR", (str(call.excinfo.value)[:500] if call.excinfo else "error")
        _RESULTS.setdefault(case, []).append((item.nodeid, status, detail))


def _git(*args: str) -> str | None:
    try:
        return subprocess.run(  # noqa: S603 - fixed git arguments, no shell
            ["git", *args],  # noqa: S607 - git from PATH, as in any developer or CI shell
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None


def _data_sha256() -> str:
    digest = hashlib.sha256()
    for path in sorted(UAT_DATA.rglob("*")):
        if path.is_file():
            digest.update(path.relative_to(UAT_DATA).as_posix().encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    if not _RESULTS:
        return
    report_dir = Path(os.getenv("UAT_REPORT_DIR", str(REPO_ROOT / "build" / "uat")))
    report_dir.mkdir(parents=True, exist_ok=True)

    with (UAT_DIR / "uat_test_cases.csv").open(encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    case_ids = [r["Test_ID"] for r in rows]

    cases = []
    for case in case_ids + sorted(set(_RESULTS) - set(case_ids)):
        checks = _RESULTS.get(case, [])
        statuses = {s for _, s, _ in checks}
        if not checks:
            status = "NOT_RUN"
        elif "ERROR" in statuses:
            status = "ERROR"
        elif "FAIL" in statuses:
            status = "FAIL"
        elif statuses == {"PASS"}:
            status = "PASS"
        else:
            status = "NOT_RUN"
        cases.append(
            {
                "test_id": case,
                "status": status,
                "checks": [{"test": n, "status": s, "detail": d} for n, s, d in checks],
            }
        )

    status_by_case = {c["test_id"]: c["status"] for c in cases}
    dirty = _git("status", "--porcelain")
    report = {
        "report_version": "2",
        "started_at_utc": _STARTED_AT.isoformat(),
        "finished_at_utc": datetime.now(UTC).isoformat(),
        "code_version": {
            "git_commit": _git("rev-parse", "HEAD") or "uncommitted",
            "working_tree_clean": dirty == "" if dirty is not None else None,
        },
        "test_data_sha256": _data_sha256(),
        "environment": {
            "python": sys.version.split()[0],
            "platform": platform.platform(),
            "ci": os.getenv("CI") == "true",
        },
        "sign_off": {"tester": os.getenv("UAT_TESTER"), "approver": os.getenv("UAT_APPROVER")},
        "summary": {
            "total_cases": len(cases),
            **{k.lower(): sum(1 for c in cases if c["status"] == k) for k in ("PASS", "FAIL", "ERROR", "NOT_RUN")},
        },
        "cases": cases,
    }
    (report_dir / "uat_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")

    with (report_dir / "uat_test_cases.results.csv").open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        for row in rows:
            writer.writerow({**row, "Status": status_by_case.get(row["Test_ID"], "NOT_RUN")})
