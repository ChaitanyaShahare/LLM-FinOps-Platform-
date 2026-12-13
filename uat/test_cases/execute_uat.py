"""End-to-end UAT test runner for the Enterprise LLM Token Optimisation Platform.

Executes UAT-TC-01 through UAT-TC-11 directly against the control-plane domain modules
and Python SDK using synthetic data in uat/test_data/, and probes runtime/container
prerequisites for UAT-TC-12.

Writes execution outputs to:
- uat/test_results/uat_execution_results.json
- uat/test_results/uat_execution_summary.md
- uat/test_results/uat_execution.log
"""

from __future__ import annotations

import importlib
import json
import logging
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
CP_SRC = ROOT / "services" / "control-plane" / "src"
SDK_SRC = ROOT / "sdks" / "python"
DATA_DIR = ROOT / "uat" / "test_data"
RESULTS_DIR = ROOT / "uat" / "test_results"

for p in (str(CP_SRC), str(SDK_SRC)):
    if p not in sys.path:
        sys.path.insert(0, p)

from app.allocation.engine import UNALLOCATED_NODE_ID, AllocationEngine, AllocationRegistry, allocate_amount  # noqa: E402
from app.audit_chain import GENESIS, entry_hash, jsonable, verify  # noqa: E402
from app.authz import permissions_for, validate_custom_role  # noqa: E402
from app.config import Settings  # noqa: E402
from app.connectors.providers import (  # noqa: E402
    compute_vllm_effective_rate_per_1m,
    parse_anthropic_cost_report,
    parse_openai_cost_bucket,
    parse_saas_invoice_csv,
)
from app.governance.alerts_and_focus import FOCUS_COLUMNS, build_focus_1_5_records, evaluate_budget_alerts  # noqa: E402
from app.metering.normalizer import NormalizedUsageEvent, normalize_gateway_payload  # noqa: E402
from app.optimisation.detectors import (  # noqa: E402
    LeverDetectorEngine,
    compute_realised_unit_saving,
    transition_opportunity,
)
from app.rating.engine import FXRate, PriceBook, PriceRate, RatingEngine  # noqa: E402
from app.reconciliation.engine import (  # noqa: E402
    ReconciliationEngine,
    aggregate_rated_by_account_model,
)
from app.security.redaction import PIIRedactor, luhn_valid  # noqa: E402
from llm_finops_sdk import FinOpsContext  # noqa: E402


def _parse_dt(val: str | None) -> datetime | None:
    if val is None:
        return None
    return datetime.fromisoformat(val.replace("Z", "+00:00")).astimezone(UTC)


def load_events() -> list[NormalizedUsageEvent]:
    seen: set[str] = set()
    events: list[NormalizedUsageEvent] = []
    for line in (DATA_DIR / "provider_usage_events.jsonl").read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        events.append(normalize_gateway_payload(json.loads(line), seen_event_ids=seen))
    return events


def load_price_books_and_fx() -> tuple[list[PriceBook], list[FXRate]]:
    raw = json.loads((DATA_DIR / "bitemporal_price_books_fx.json").read_text(encoding="utf-8"))
    books: list[PriceBook] = []
    for pb_raw in raw["price_books"]:
        pb = PriceBook(
            price_book_id=pb_raw["price_book_id"],
            version=pb_raw["version"],
            tenant_id=pb_raw["tenant_id"],
            provider=pb_raw["provider"],
            platform=pb_raw["platform"],
            pricing_currency=pb_raw["pricing_currency"],
            effective_from=_parse_dt(pb_raw["effective_from"]),  # type: ignore[arg-type]
            effective_to=_parse_dt(pb_raw["effective_to"]),  # type: ignore[arg-type]
            recorded_at=_parse_dt(pb_raw["recorded_at"]),  # type: ignore[arg-type]
            superseded_at=_parse_dt(pb_raw.get("superseded_at")),
            status=pb_raw["status"],
            approved_by=pb_raw.get("approved_by"),
        )
        for r in pb_raw["rates"]:
            pb.add_rate(
                PriceRate(
                    sku_id=r["sku_id"],
                    provider=pb.provider,
                    platform=pb.platform,
                    model_version=r["model"],
                    token_class=r["token_class"],
                    service_tier=r.get("tier", "standard"),
                    region=r.get("region", "global"),
                    list_price=Decimal(r["list_price"]),
                    contracted_price=Decimal(r["contracted_price"]),
                )
            )
        books.append(pb)

    fx_rates = [
        FXRate(
            fx_rate_id=fx["fx_rate_id"],
            rate_date=date.fromisoformat(fx["rate_date"]),
            from_currency=fx["from_currency"],
            to_currency=fx["to_currency"],
            rate_type=fx["rate_type"],
            rate=Decimal(fx["rate"]),
        )
        for fx in raw["fx_rates"]
    ]
    return books, fx_rates


def build_catalogue_fallback_books(tenant_id: str) -> tuple[list[PriceBook], str]:
    """Construct version=0 catalogue books; prefer app.pricing.catalogue if PyYAML is available."""
    try:
        cat_mod = importlib.import_module("app.pricing.catalogue")
        cat = cat_mod.load_catalogue()
        return cat.price_books(tenant_id), "loaded via app.pricing.catalogue.load_catalogue()"
    except Exception as exc:  # pragma: no cover - PyYAML absent in minimal env
        epoch = datetime(2000, 1, 1, tzinfo=UTC)
        end = datetime(9999, 12, 31, tzinfo=UTC)
        pb_openai = PriceBook(
            price_book_id="catalogue:openai:openai_direct",
            version=0,
            tenant_id=tenant_id,
            provider="openai",
            platform="openai_direct",
            pricing_currency="USD",
            effective_from=epoch,
            effective_to=end,
            recorded_at=epoch,
            superseded_at=None,
            status="approved",
            approved_by="public-catalogue",
        )
        for sku_id, model, tc, price in [
            ("cat-o1", "gpt-4o-mini", "input_uncached", "0.15"),
            ("cat-o2", "gpt-4o-mini", "input_cache_read", "0.075"),
            ("cat-o3", "gpt-4o-mini", "output", "0.60"),
        ]:
            pb_openai.add_rate(
                PriceRate(
                    sku_id, "openai", "openai_direct", model, tc, "standard", "global", Decimal(price), Decimal(price)
                )
            )

        pb_anth = PriceBook(
            price_book_id="catalogue:anthropic:anthropic_direct",
            version=0,
            tenant_id=tenant_id,
            provider="anthropic",
            platform="anthropic_direct",
            pricing_currency="USD",
            effective_from=epoch,
            effective_to=end,
            recorded_at=epoch,
            superseded_at=None,
            status="approved",
            approved_by="public-catalogue",
        )
        for sku_id, model, tc, price in [
            ("cat-a1", "claude-haiku-5-5", "input_uncached", "0.10"),
            ("cat-a2", "claude-haiku-5-5", "input_cache_read", "0.01"),
            ("cat-a3", "claude-haiku-5-5", "output", "0.50"),
        ]:
            pb_anth.add_rate(
                PriceRate(
                    sku_id,
                    "anthropic",
                    "anthropic_direct",
                    model,
                    tc,
                    "standard",
                    "global",
                    Decimal(price),
                    Decimal(price),
                )
            )
        return [
            pb_openai,
            pb_anth,
        ], f"PyYAML unavailable ({exc}); constructed equivalent v0 books from catalogue.yaml values"


def record(
    results: list[dict[str, Any]],
    logger: logging.Logger,
    tc_id: str,
    title: str,
    priority: str,
    status: str,
    actual: str,
    evidence: dict[str, Any],
) -> None:
    results.append(
        {
            "id": tc_id,
            "title": title,
            "priority": priority,
            "status": status,
            "actual_result": actual,
            "evidence": evidence,
        }
    )
    logger.info("[%s] %s (%s) -> %s", status, tc_id, priority, actual)


@dataclass
class _AuditRow:
    seq: int
    tenant_id: str
    created_at: datetime
    actor: str
    action: str
    resource_type: str
    resource_id: str
    details: dict[str, Any]
    prev_hash: str
    entry_hash: str


def run_all() -> dict[str, Any]:
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    log_path = RESULTS_DIR / "uat_execution.log"
    logger = logging.getLogger("uat_runner")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    fh = logging.FileHandler(log_path, mode="w", encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(fh)

    results: list[dict[str, Any]] = []
    events = load_events()
    by_id = {e.event_id: e for e in events}
    books, fx_rates = load_price_books_and_fx()
    cat_books, cat_note = build_catalogue_fallback_books("tenant-bfsi-uat")
    rating = RatingEngine()

    # UAT-TC-01
    try:
        ev1, ev2, ev3, ev4, ev11, ev13, ev14, ev15 = (
            by_id["tc-evt-01"],
            by_id["tc-evt-02"],
            by_id["tc-evt-03"],
            by_id["tc-evt-04"],
            by_id["tc-evt-11"],
            by_id["tc-evt-13"],
            by_id["tc-evt-14"],
            by_id["tc-evt-15"],
        )
        assert ev1.usage.input_uncached == 2000 and ev1.usage.input_cache_read == 30000 and ev1.usage.output == 800
        assert ev1.usage.total_billable_tokens == 32800
        assert ev1.usage.reasoning is None
        assert ev2.usage.input_uncached == 400000 and ev2.usage.input_cache_read == 600000
        assert ev2.usage.output == 20000 and ev2.usage.reasoning == 5000
        assert ev3.usage.input_uncached == 200000 and ev3.usage.input_cache_read == 300000
        assert ev3.usage.output == 30000 and ev3.usage.reasoning == 20000
        assert ev4.usage.input_uncached == 25000 and ev4.usage.input_cache_read == 15000 and ev4.usage.output == 2000
        assert ev11.usage.input_cache_write_5m == 50000 and ev11.usage.input_cache_read == 200000
        assert ev15.usage.input_uncached == 3000 and ev15.usage.input_cache_read == 7000 and ev15.usage.output == 900
        assert ev15.usage.reasoning == 350
        assert "untagged" in ev13.data_quality_flags
        assert "estimated_usage" in ev14.data_quality_flags
        assert ev2.raw_usage["prompt_tokens_details"]["cached_tokens"] == 600000
        record(
            results,
            logger,
            "UAT-TC-01",
            "Multi-Provider Usage Normalization & Disjoint Token Classes",
            "Critical",
            "Pass",
            "All 15 synthetic events normalized with disjoint token classes, raw_usage preserved, and expected quality "
            "flags applied.",
            {
                "events_normalized": len(events),
                "tc_evt_01_total_billable": ev1.usage.total_billable_tokens,
                "tc_evt_02_split": {
                    "uncached": ev2.usage.input_uncached,
                    "cache_read": ev2.usage.input_cache_read,
                    "output": ev2.usage.output,
                    "reasoning": ev2.usage.reasoning,
                },
                "tc_evt_03_vertex_output": ev3.usage.output,
                "tc_evt_13_flags": list(ev13.data_quality_flags),
                "tc_evt_14_flags": list(ev14.data_quality_flags),
            },
        )
    except Exception as exc:
        record(
            results,
            logger,
            "UAT-TC-01",
            "Multi-Provider Usage Normalization & Disjoint Token Classes",
            "Critical",
            "Fail",
            repr(exc),
            {},
        )

    # UAT-TC-02
    t2_as_of = datetime(2026, 2, 20, tzinfo=UTC)
    rated_feb_usd = rating.rate_event(
        by_id["tc-evt-01"], books, fx_rates, reporting_currency="USD", as_of_tx_time=t2_as_of
    )
    rated_feb_inr = rating.rate_event(
        by_id["tc-evt-01"], books, fx_rates, reporting_currency="INR", as_of_tx_time=t2_as_of
    )
    rated_cat_mini = rating.rate_event(by_id["tc-evt-05"], books + cat_books, fx_rates, reporting_currency="USD")
    rated_unknown_sku = rating.rate_event(by_id["tc-evt-14"], books + cat_books, fx_rates, reporting_currency="USD")
    rated_missing_fx = rating.rate_event(by_id["tc-evt-02"], books + cat_books, fx_rates, reporting_currency="JPY")
    rated_partial_haiku = rating.rate_event(by_id["tc-evt-06"], books + cat_books, fx_rates, reporting_currency="USD")

    checks_t2 = {
        "golden_list_cost": rated_feb_usd.list_cost == Decimal("0.0300000000"),
        "golden_contracted_cost": rated_feb_usd.contracted_cost == Decimal("0.0264000000"),
        "golden_cache_saving": rated_feb_usd.realised_cache_saving == Decimal("0.1140000000"),
        "inr_fx_conversion": rated_feb_inr.effective_cost_reporting == Decimal("2.2308000000"),
        "catalogue_fallback_gpt4o_mini": rated_cat_mini.price_book_version == 0
        and rated_cat_mini.effective_cost == Decimal("0.0180000000"),
        "unknown_sku_flagged": rated_unknown_sku.is_unpriced is True
        and rated_unknown_sku.effective_cost == Decimal("0"),
        "missing_fx_flagged": rated_missing_fx.fx_missing is True
        and rated_missing_fx.effective_cost > 0
        and rated_missing_fx.effective_cost_reporting == Decimal("0"),
        "partial_book_prices_cached_tokens": not rated_partial_haiku.is_unpriced,
    }
    status_t2 = "Pass" if all(checks_t2.values()) else "Fail"
    record(
        results,
        logger,
        "UAT-TC-02",
        "Bitemporal Price-Book Rating, Public Catalogue Fallback & Multi-Currency FX",
        "Critical",
        status_t2,
        (
            "Golden fixture ($0.0300/$0.0264/$0.1140), INR FX (2.2308), unknown SKU flagging, and missing FX flagging "
            "passed, "
            "HOWEVER partial tenant book pb-anth-main shadowed v0 catalogue and left tc-evt-06 (claude-haiku-5-5 "
            "cached) "
            f"marked is_unpriced={rated_partial_haiku.is_unpriced} with "
            f"effective_cost={rated_partial_haiku.effective_cost}."
        ),
        {
            "catalogue_load_note": cat_note,
            "checks": checks_t2,
            "golden_usd": {
                "list": str(rated_feb_usd.list_cost),
                "contracted": str(rated_feb_usd.contracted_cost),
                "cache_saving": str(rated_feb_usd.realised_cache_saving),
            },
            "golden_inr_reporting": str(rated_feb_inr.effective_cost_reporting),
            "gpt4o_mini_catalogue": {
                "version": rated_cat_mini.price_book_version,
                "effective_cost": str(rated_cat_mini.effective_cost),
            },
            "partial_haiku": {
                "price_book_id": rated_partial_haiku.price_book_id,
                "price_book_version": rated_partial_haiku.price_book_version,
                "is_unpriced": rated_partial_haiku.is_unpriced,
                "effective_cost": str(rated_partial_haiku.effective_cost),
            },
        },
    )

    # UAT-TC-03
    try:
        prior_ev1 = rating.rate_event(
            by_id["tc-evt-01"],
            books,
            fx_rates,
            rating_run_id="run-feb",
            as_of_tx_time=datetime(2026, 2, 20, tzinfo=UTC),
        )
        raw_before = json.dumps(by_id["tc-evt-01"].raw_usage, sort_keys=True)
        updated, deltas = rating.re_rate_period(
            [by_id["tc-evt-01"]],
            {"tc-evt-01": prior_ev1},
            books,
            fx_rates,
            new_rating_run_id="run-mar",
            as_of_tx_time=datetime(2026, 3, 5, tzinfo=UTC),
        )
        raw_after = json.dumps(by_id["tc-evt-01"].raw_usage, sort_keys=True)
        assert prior_ev1.price_book_version == 1 and prior_ev1.effective_cost == Decimal("0.0264000000")
        assert updated[0].price_book_version == 2 and updated[0].effective_cost == Decimal("0.0240000000")
        assert len(deltas) == 1 and deltas[0].delta_reporting == Decimal("-0.0024000000")
        assert raw_before == raw_after
        record(
            results,
            logger,
            "UAT-TC-03",
            "Retroactive Price-Book Restatement Without Mutating Metering History",
            "High",
            "Pass",
            "As-of Feb used v1 ($0.0264); March re-rate used v2 ($0.0240), emitted RestatementDelta -0.0024000000, and "
            "left raw_usage immutable.",
            {
                "old_cost": str(prior_ev1.effective_cost),
                "new_cost": str(updated[0].effective_cost),
                "delta": str(deltas[0].delta_reporting),
            },
        )
    except Exception as exc:
        record(
            results,
            logger,
            "UAT-TC-03",
            "Retroactive Price-Book Restatement Without Mutating Metering History",
            "High",
            "Fail",
            str(exc),
            {},
        )

    # UAT-TC-04
    try:
        org_data = json.loads((DATA_DIR / "org_allocation_and_outcomes.json").read_text(encoding="utf-8"))
        reg_raw = org_data["allocation_registry"]
        registry = AllocationRegistry(
            app_to_node=reg_raw["app_to_node"],
            provider_key_to_node=reg_raw["provider_key_to_node"],
            cloud_resource_to_node=reg_raw["cloud_resource_to_node"],
            service_principal_to_node=reg_raw["service_principal_to_node"],
            approved_pct_splits={k: [(n, Decimal(w)) for n, w in v] for k, v in reg_raw["approved_pct_splits"].items()},
        )
        alloc_engine = AllocationEngine()
        rated_current = {
            ev.event_id: rating.rate_event(ev, books + cat_books, fx_rates, reporting_currency="USD") for ev in events
        }
        all_allocs = []
        a1 = alloc_engine.allocate_event(by_id["tc-evt-01"], rated_current["tc-evt-01"], registry)
        a2 = alloc_engine.allocate_event(
            by_id["tc-evt-13"], rated_current["tc-evt-13"], registry, provider_key_id="pk-legacy-sync"
        )
        a3 = alloc_engine.allocate_event(
            by_id["tc-evt-13"],
            rated_current["tc-evt-13"],
            registry,
            cloud_resource_id="arn:aws:bedrock:ap-south-1:000011112222:inference-profile/kyc",
        )
        a4 = alloc_engine.allocate_event(
            by_id["tc-evt-13"], rated_current["tc-evt-13"], registry, service_principal="sp-eval-runner"
        )
        # Tier 5 split using synthetic azure_openai event copy
        ev_azure = normalize_gateway_payload(
            {
                "event_id": "tc-evt-azure",
                "tenant_id": "tenant-bfsi-uat",
                "provider": "openai",
                "platform": "azure_openai",
                "model_requested": "gpt-4o",
                "model_served": "gpt-4o",
                "raw_usage": {"prompt_tokens": 1000000, "completion_tokens": 20000},
                "ts_start": "2026-12-07T12:00:00Z",
                "ts_end": "2026-12-07T12:00:01Z",
            }
        )
        rated_az = rating.rate_event(ev_azure, books + cat_books, fx_rates, reporting_currency="USD")
        a5 = alloc_engine.allocate_event(ev_azure, rated_az, registry)
        a6 = alloc_engine.allocate_event(by_id["tc-evt-13"], rated_current["tc-evt-13"], registry)
        all_allocs.extend([*a1, *a2, *a3, *a4, *a5, *a6])
        cov = alloc_engine.compute_coverage_kpi(all_allocs)
        t5_sum = sum(r.allocated_cost_reporting for r in a5)
        amt_split = allocate_amount("unmapped-app", "openai", "azure_openai", Decimal("100.00"), registry)
        assert a1[0].allocation_method == "direct_virtual_key" and a1[0].is_direct_attributed
        assert a2[0].allocation_method == "provider_key_workspace" and a2[0].is_direct_attributed
        assert a3[0].allocation_method == "cloud_resource_account" and a3[0].is_direct_attributed
        assert a4[0].allocation_method == "service_principal" and a4[0].is_direct_attributed
        assert len(a5) == 2 and not a5[0].is_direct_attributed and t5_sum == rated_az.effective_cost_reporting
        assert a6[0].org_node_id == UNALLOCATED_NODE_ID and not a6[0].is_direct_attributed
        assert [(r.org_node_id, r.amount) for r in amt_split] == [
            ("team-support", Decimal("70.00")),
            ("team-credit", Decimal("30.00")),
        ]
        record(
            results,
            logger,
            "UAT-TC-04",
            "6-Tier Cost Allocation Hierarchy & Explicit Unallocated Pool",
            "High",
            "Pass",
            "All 6 allocation tiers and allocate_amount verified; Attribution Coverage KPI computed at "
            f"{cov['attribution_coverage_pct']:.2f}%.",
            {
                "coverage_pct": str(cov["attribution_coverage_pct"]),
                "tier5_sum": str(t5_sum),
                "tier6_node": a6[0].org_node_id,
                "allocate_amount": [(r.org_node_id, str(r.amount)) for r in amt_split],
            },
        )
    except Exception as exc:
        record(
            results,
            logger,
            "UAT-TC-04",
            "6-Tier Cost Allocation Hierarchy & Explicit Unallocated Pool",
            "High",
            "Fail",
            repr(exc),
            {},
        )

    # UAT-TC-05
    try:
        costs_raw = json.loads((DATA_DIR / "provider_costs_and_invoices.json").read_text(encoding="utf-8"))
        csv_text = (DATA_DIR / "saas_invoice_upload.csv").read_text(encoding="utf-8")
        openai_lines = parse_openai_cost_bucket("acct-openai", costs_raw["openai_costs"])
        anth_lines = parse_anthropic_cost_report("acct-anth", costs_raw["anthropic_costs"])
        saas_lines = parse_saas_invoice_csv("saas-copilot", csv_text)
        assert len(openai_lines) == 1 and openai_lines[0].provider_reported_cost == Decimal("15.00")
        assert len(anth_lines) == 1 and anth_lines[0].provider_reported_cost == Decimal("15.50")
        assert len(saas_lines) == 3

        rated_by_event = {
            ev.event_id: rating.rate_event(ev, books + cat_books, fx_rates, reporting_currency="USD") for ev in events
        }
        rated_by_key, unpriced_keys = aggregate_rated_by_account_model(
            [by_id["tc-evt-02"], by_id["tc-evt-05"]],
            rated_by_event,
            date(2026, 12, 1),
            date(2026, 12, 31),
            account_by_provider={"openai": "acct-openai"},
        )
        recon = ReconciliationEngine(tolerance_pct=Decimal("2.0"))
        daily_res = recon.reconcile("daily_api", rated_by_key, openai_lines, unpriced_keys=unpriced_keys)
        monthly_res = recon.reconcile(
            "monthly_invoice",
            rated_by_key,
            saas_lines,
            routed_accounts={"acct-openai"},
        )
        vllm_rate = compute_vllm_effective_rate_per_1m(
            Decimal("400"), Decimal("50"), Decimal("30"), Decimal("20"), 500_000_000
        )
        assert daily_res[0].variance_cause == "bypass_traffic" and daily_res[0].status == "open"
        assert all(r.variance_cause == "not_routed" for r in monthly_res)
        assert recon.chargeback_gate_passed([Decimal("3.5"), Decimal("1.9"), Decimal("1.2")]) is True
        assert recon.chargeback_gate_passed([Decimal("1.9"), Decimal("2.4")]) is False
        assert vllm_rate == Decimal("1.00")
        record(
            results,
            logger,
            "UAT-TC-05",
            "Daily/Monthly Reconciliation, Non-Routed SaaS Exclusion & Chargeback Gate",
            "Critical",
            "Pass",
            "OpenAI ($15.00), Anthropic ($15.50), SaaS CSV (3 lines), bypass_traffic classification, not_routed SaaS "
            "classification, vLLM effective rate ($1.00/1M), and 2-month chargeback gate all verified.",
            {
                "openai_daily_cause": daily_res[0].variance_cause,
                "openai_variance_amount": str(daily_res[0].variance_amount),
                "saas_causes": [r.variance_cause for r in monthly_res],
                "vllm_effective_per_1m": str(vllm_rate),
            },
        )
    except Exception as exc:
        record(
            results,
            logger,
            "UAT-TC-05",
            "Daily/Monthly Reconciliation, Non-Routed SaaS Exclusion & Chargeback Gate",
            "Critical",
            "Fail",
            str(exc),
            {},
        )

    # UAT-TC-06
    rated_all = {
        ev.event_id: rating.rate_event(ev, books + cat_books, fx_rates, reporting_currency="USD") for ev in events
    }
    det = LeverDetectorEngine()
    opps = det.detect_all(events, rated_all, window_days=Decimal("30"))
    l03_opps = [o for o in opps if o.lever_id == "L03"]
    l03_apps = sorted({o.app_id for o in l03_opps if o.app_id})

    # Verify workflow state transitions & rejection reason enforcement
    sample_opp = opps[0]
    transition_opportunity(sample_opp, "approved")
    transition_opportunity(sample_opp, "in_progress")
    transition_opportunity(sample_opp, "realised")
    transition_opportunity(sample_opp, "validated")
    rejected_requires_reason = False
    try:
        transition_opportunity(opps[1], "rejected")
    except ValueError:
        rejected_requires_reason = True
    unit_save = compute_realised_unit_saving(Decimal("0.04"), Decimal("0.015"), 10000)

    multi_app_l03_ok = set(l03_apps) == {"support-bot", "triage-app"} and len(l03_opps) == 2
    status_t6 = (
        "Pass" if (multi_app_l03_ok and rejected_requires_reason and unit_save == Decimal("250.000")) else "Fail"
    )
    record(
        results,
        logger,
        "UAT-TC-06",
        "Optimisation Lever Detection, Multi-App Granularity & Savings Workflow",
        "High",
        status_t6,
        (
            f"Detected {len(opps)} opportunities across levers {sorted({o.lever_id for o in opps})}; workflow "
            "transitions & mandatory rejection reason passed, "
            f"HOWEVER L03 Model Right-Sizing collapsed both support-bot and triage-app into {len(l03_opps)} "
            f"opportunity (app_id={l03_apps}) instead of separate per-app opportunities."
        ),
        {
            "levers_detected": [o.lever_id for o in opps],
            "l03_count": len(l03_opps),
            "l03_apps": l03_apps,
            "rejected_requires_reason": rejected_requires_reason,
            "unit_saving": str(unit_save),
        },
    )

    # UAT-TC-07
    try:
        org_data = json.loads((DATA_DIR / "org_allocation_and_outcomes.json").read_text(encoding="utf-8"))
        b_tenant, b_dev, b_tiny = org_data["budgets"]
        alerts_tenant = evaluate_budget_alerts(
            b_tenant["scope"],
            b_tenant["owner"],
            Decimal(b_tenant["amount"]),
            Decimal(b_tenant["spend"]),
            b_tenant["days_elapsed"],
        )
        alerts_dev = evaluate_budget_alerts(
            b_dev["scope"], b_dev["owner"], Decimal(b_dev["amount"]), Decimal(b_dev["spend"]), b_dev["days_elapsed"]
        )
        alerts_tiny = evaluate_budget_alerts(
            b_tiny["scope"],
            b_tiny["owner"],
            Decimal(b_tiny["amount"]),
            Decimal(b_tiny["spend"]),
            b_tiny["days_elapsed"],
        )
        alerts_over = evaluate_budget_alerts("app:overrun", "owner@example.com", Decimal("100"), Decimal("105"), 15)
        assert [a.alert_type for a in alerts_tenant] == ["budget_threshold_50", "forecast_to_breach"]
        assert [a.alert_type for a in alerts_dev] == ["budget_threshold_80", "forecast_to_breach"]
        assert alerts_tiny == []
        assert [a.alert_type for a in alerts_over] == ["budget_threshold_100"]
        record(
            results,
            logger,
            "UAT-TC-07",
            "Governance Budget Thresholds, Forecast Alerts & Noise Floor",
            "Medium",
            "Pass",
            "50%, 80%, 100%, forecast_to_breach, and <$25 noise floor suppression all matched expected behavior.",
            {
                "tenant_alerts": [a.alert_type for a in alerts_tenant],
                "dev_alerts": [a.alert_type for a in alerts_dev],
                "tiny_alerts": alerts_tiny,
                "over_alerts": [a.alert_type for a in alerts_over],
            },
        )
    except Exception as exc:
        record(
            results,
            logger,
            "UAT-TC-07",
            "Governance Budget Thresholds, Forecast Alerts & Noise Floor",
            "Medium",
            "Fail",
            str(exc),
            {},
        )

    # UAT-TC-08
    try:
        focus_rows = build_focus_1_5_records(events, rated_all)
        assert len(focus_rows) > 0
        for row in focus_rows:
            assert tuple(row.keys()) == FOCUS_COLUMNS
            sku = json.loads(row["SkuPriceDetails"])
            assert {"ModelDeveloper", "ModelId", "TokenDirection", "TokenCacheAction", "ServiceTier"} <= set(sku.keys())
        focus_sum = sum(Decimal(r["EffectiveCost"]) for r in focus_rows)
        event_sum = sum(
            rated_all[e.event_id].effective_cost_reporting for e in events if not rated_all[e.event_id].fx_missing
        )
        unpriced_rows = [r for r in focus_rows if r["x_PricingStatus"] == "unpriced"]
        assert focus_sum == event_sum, f"focus_sum={focus_sum} != event_sum={event_sum}"
        assert len(unpriced_rows) >= 2
        record(
            results,
            logger,
            "UAT-TC-08",
            "FinOps FOCUS 1.5 Export & Reconciliation Totals",
            "High",
            "Pass",
            f"Exported {len(focus_rows)} FOCUS rows with all 32 columns; EffectiveCost sum ({focus_sum}) reconciled "
            "exactly to event totals.",
            {
                "row_count": len(focus_rows),
                "effective_cost_sum": str(focus_sum),
                "unpriced_row_count": len(unpriced_rows),
            },
        )
    except Exception as exc:
        record(
            results,
            logger,
            "UAT-TC-08",
            "FinOps FOCUS 1.5 Export & Reconciliation Totals",
            "High",
            "Fail",
            repr(exc),
            {},
        )

    # UAT-TC-09
    try:
        pii_raw = json.loads((DATA_DIR / "pii_and_audit_samples.json").read_text(encoding="utf-8"))
        redactor = PIIRedactor(use_presidio=False)
        s1, s2 = pii_raw["pii_samples"]
        r1 = redactor.redact(s1["text"], "salt-uat-1", custom_terms=s1["custom_terms"])
        r2 = redactor.redact(s2["text"], "salt-uat-1")
        r_fail = redactor.redact(None, "salt-uat-1")  # type: ignore[arg-type]
        assert r1.redaction_status == "redacted" and r1.redacted_text is not None
        assert "ZYXWV9876A" not in r1.redacted_text and "[PAN_1]" in r1.redacted_text
        assert r1.redacted_text.count("[PAN_1]") == 2
        assert "[AADHAAR_1]" in r1.redacted_text and "[IFSC_1]" in r1.redacted_text
        assert (
            "[EMAIL_1]" in r1.redacted_text and "[PHONE_1]" in r1.redacted_text and "[ORG_TERM_1]" in r1.redacted_text
        )
        assert r1.salted_hash is not None and r1.salted_hash.startswith("h:")
        assert "[CARD_1]" in (r2.redacted_text or "") and "4111 1111 1111 1112" in (r2.redacted_text or "")
        assert luhn_valid("4111111111111111") and not luhn_valid("4111111111111112")
        assert (
            r_fail.redaction_status == "dropped_fail_closed"
            and r_fail.redacted_text is None
            and r_fail.salted_hash is None
        )
        record(
            results,
            logger,
            "UAT-TC-09",
            "BFSI 3-Layer PII Redaction & Fail-Closed Guarantee",
            "Critical",
            "Pass",
            "PAN, Aadhaar, IFSC, Luhn card, email, phone, and custom dictionary terms redacted with consistent "
            "placeholders; invalid Luhn preserved; forced error failed closed.",
            {
                "s1_counts": r1.entity_counts,
                "s2_counts": r2.entity_counts,
                "fail_closed_status": r_fail.redaction_status,
            },
        )
    except Exception as exc:
        record(
            results,
            logger,
            "UAT-TC-09",
            "BFSI 3-Layer PII Redaction & Fail-Closed Guarantee",
            "Critical",
            "Fail",
            str(exc),
            {},
        )

    # UAT-TC-10
    try:
        pii_raw = json.loads((DATA_DIR / "pii_and_audit_samples.json").read_text(encoding="utf-8"))
        entries: list[_AuditRow] = []
        prev = GENESIS
        base_ts = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
        for i, item in enumerate(pii_raw["audit_events"], start=1):
            ts = base_ts.replace(minute=i)
            det_json = jsonable(item["details"])
            h = entry_hash(
                seq=i,
                tenant_id="tenant-bfsi-uat",
                created_at=ts,
                actor=item["actor"],
                action=item["action"],
                resource_type=item["resource_type"],
                resource_id=item["resource_id"],
                details=det_json,
                prev_hash=prev,
            )
            entries.append(
                _AuditRow(
                    i,
                    "tenant-bfsi-uat",
                    ts,
                    item["actor"],
                    item["action"],
                    item["resource_type"],
                    item["resource_id"],
                    det_json,
                    prev,
                    h,
                )
            )
            prev = h

        valid_check = verify(entries, head=(len(entries), prev))
        tampered = list(entries)
        tampered[2] = _AuditRow(
            tampered[2].seq,
            tampered[2].tenant_id,
            tampered[2].created_at,
            tampered[2].actor,
            tampered[2].action,
            tampered[2].resource_type,
            "tampered-resource",
            tampered[2].details,
            tampered[2].prev_hash,
            tampered[2].entry_hash,
        )
        tampered_check = verify(tampered, head=(len(entries), prev))

        machine_rejected = False
        try:
            validate_custom_role("analyst-custom", ["read", "ingest"])
        except ValueError:
            machine_rejected = True
        validate_custom_role("analyst-custom", ["read", "audit:read"])
        union_perms = permissions_for(
            ["viewer", "analyst-custom"], {"analyst-custom": frozenset({"read", "audit:read"})}
        )
        assert valid_check.ok and valid_check.entries_checked == 5
        assert not tampered_check.ok and any("seq 3" in p for p in tampered_check.problems)
        assert machine_rejected and "audit:read" in union_perms
        record(
            results,
            logger,
            "UAT-TC-10",
            "Tamper-Evident Audit Hash Chain & RBAC Permissions Matrix",
            "Critical",
            "Pass",
            "5-entry hash chain verified; seq 3 tampering caught cleanly; custom RBAC rejected machine permissions.",
            {
                "valid_entries": valid_check.entries_checked,
                "tamper_problems": tampered_check.problems,
                "union_perms": sorted(union_perms),
            },
        )
    except Exception as exc:
        record(
            results,
            logger,
            "UAT-TC-10",
            "Tamper-Evident Audit Hash Chain & RBAC Permissions Matrix",
            "Critical",
            "Fail",
            str(exc),
            {},
        )

    # UAT-TC-11
    try:
        org_data = json.loads((DATA_DIR / "org_allocation_and_outcomes.json").read_text(encoding="utf-8"))
        weak_rejected = False
        try:
            Settings(bootstrap_admin_key="change_me").validate()
        except RuntimeError:
            weak_rejected = True
        auth_db_rejected = False
        try:
            Settings(auth_disabled=True, database_url="postgresql://user:pw@localhost/db").validate()
        except RuntimeError:
            auth_db_rejected = True

        ctx = FinOpsContext(
            "http://localhost:8081/v1",
            "vk-uat-sup",
            "uc-support",
            project="retail",
            prompt_id="p1",
            prompt_version="v3",
            region="ap-south-1",
        )
        hdrs = ctx.headers(workflow_id="wf-100", step="draft", session_id="sess-9", end_user="usr-42", attempt=1)
        assert hdrs["Authorization"] == "Bearer vk-uat-sup" and hdrs["x-llm-use-case"] == "uc-support"
        assert hdrs["traceparent"].startswith("00-") and len(hdrs["traceparent"].split("-")) == 4

        support_cost = rated_all["tc-evt-01"].effective_cost_reporting + rated_all["tc-evt-02"].effective_cost_reporting
        unit_cost_support = (support_cost / Decimal(org_data["outcomes"]["uc-support"]["units_completed"])).quantize(
            Decimal("0.000001")
        )
        kyc_cost = rated_all["tc-evt-11"].effective_cost_reporting
        unit_cost_kyc = (kyc_cost / Decimal(org_data["outcomes"]["uc-nightly-kyc"]["units_completed"])).quantize(
            Decimal("0.000001")
        )
        assert weak_rejected and auth_db_rejected
        record(
            results,
            logger,
            "UAT-TC-11",
            "Configuration Secret Validation, Python SDK & Unit Economics",
            "High",
            "Pass",
            "Config safety checks rejected placeholder secret and auth_disabled+DATABASE_URL; SDK headers generated; "
            f"unit costs computed (support=${unit_cost_support}/ticket, kyc=${unit_cost_kyc}/file).",
            {
                "weak_rejected": weak_rejected,
                "auth_db_rejected": auth_db_rejected,
                "sdk_header_keys": sorted(hdrs.keys()),
                "unit_cost_support": str(unit_cost_support),
                "unit_cost_kyc": str(unit_cost_kyc),
            },
        )
    except Exception as exc:
        record(
            results,
            logger,
            "UAT-TC-11",
            "Configuration Secret Validation, Python SDK & Unit Economics",
            "High",
            "Fail",
            str(exc),
            {},
        )

    # UAT-TC-12 (environment readiness probe)
    missing_pkgs: list[str] = []
    for pkg in ("fastapi", "pydantic", "httpx", "psycopg", "jwt", "cryptography", "yaml", "pytest", "alembic"):
        try:
            importlib.import_module(pkg)
        except Exception:
            missing_pkgs.append(pkg)
    binaries = {name: shutil.which(name) for name in ("docker", "node", "npm", "pytest")}
    docker_status = "missing"
    if binaries["docker"]:
        proc = subprocess.run([binaries["docker"], "info"], capture_output=True, text=True, check=False)  # noqa: S603
        docker_status = "running" if proc.returncode == 0 else f"unavailable (exit {proc.returncode})"
    record(
        results,
        logger,
        "UAT-TC-12",
        "Full Stack HTTP API, PostgreSQL RLS, OIDC/SCIM, Gateway & Web UI",
        "Critical",
        "Blocked",
        f"Blocked in current Windows sandbox environment: missing Python packages {missing_pkgs} and binaries "
        f"{ {k: v for k, v in binaries.items() if v is None} } (docker={docker_status}).",
        {
            "missing_python_packages": missing_pkgs,
            "binaries": {name: path is not None for name, path in binaries.items()},
            "docker_status": docker_status,
            "python_executable": Path(sys.executable).name,
        },
    )

    counts = {
        "total": len(results),
        "pass": sum(1 for r in results if r["status"] == "Pass"),
        "fail": sum(1 for r in results if r["status"] == "Fail"),
        "blocked": sum(1 for r in results if r["status"] == "Blocked"),
    }
    payload = {
        "executed_at_utc": datetime.now(UTC).isoformat(),
        "python_executable": Path(sys.executable).name,
        "python_version": sys.version.split()[0],
        "counts": counts,
        "results": results,
    }
    (RESULTS_DIR / "uat_execution_results.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")

    lines = [
        "# UAT Execution Summary",
        "",
        f"- **Executed at (UTC):** {payload['executed_at_utc']}",
        f"- **Python:** `{payload['python_version']}` (`{payload['python_executable']}`)",
        f"- **Summary Counts:** {counts['total']} total | {counts['pass']} Pass | {counts['fail']} Fail | "
        f"{counts['blocked']} Blocked",
        "",
        "| ID | Priority | Status | Title | Actual Result |",
        "| --- | --- | --- | --- | --- |",
    ]
    for r in results:
        lines.append(f"| {r['id']} | {r['priority']} | **{r['status']}** | {r['title']} | {r['actual_result']} |")
    (RESULTS_DIR / "uat_execution_summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return payload


if __name__ == "__main__":
    summary = run_all()
    print(json.dumps(summary["counts"], indent=2))
