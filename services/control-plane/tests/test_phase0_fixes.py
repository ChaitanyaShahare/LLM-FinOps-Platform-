"""Regression tests for the defects fixed in Phase 0 (D4-D6, D11-D13, D16), plus
property tests for the metering invariants."""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from app.governance.alerts_and_focus import FOCUS_COLUMNS, build_focus_1_5_records
from app.metering.normalizer import normalize_gateway_payload, normalize_provider_usage
from app.optimisation.detectors import LeverDetectorEngine, rerun_event_ids
from app.rating.engine import FXRate, PriceBook, PriceRate, RatingEngine
from app.reconciliation.engine import (
    ProviderAggregateCost,
    ReconciliationEngine,
    aggregate_rated_by_account_model,
)
from hypothesis import given
from hypothesis import strategies as st


def _price_book(currency: str = "USD") -> PriceBook:
    pb = PriceBook(
        "pb",
        1,
        "t1",
        "anthropic",
        "anthropic_direct",
        currency,
        datetime(2026, 1, 1, tzinfo=UTC),
        datetime(2099, 1, 1, tzinfo=UTC),
        datetime(2026, 1, 1, tzinfo=UTC),
        None,
        "approved",
        "finance",
    )
    for tclass, lp, cp in [
        ("input_uncached", "4.00", "3.52"),
        ("input_cache_read", "0.20", "0.176"),
        ("output", "20.00", "17.60"),
    ]:
        pb.add_rate(
            PriceRate(
                tclass, "anthropic", "anthropic_direct", "m1", tclass, "standard", "global", Decimal(lp), Decimal(cp)
            )
        )
    return pb


def _event(event_id: str = "e1", **overrides: Any):
    payload: dict[str, Any] = {
        "event_id": event_id,
        "tenant_id": "t1",
        "app_id": "app",
        "use_case_id": "uc",
        "provider": "anthropic",
        "platform": "anthropic_direct",
        "model_served": "m1",
        "raw_usage": {"input_tokens": 5000, "output_tokens": 100},
        "ts_start": "2026-12-01T00:00:00Z",
        "ts_end": "2026-12-01T00:00:01Z",
    }
    payload.update(overrides)
    return normalize_gateway_payload(payload)


# --- D11: vLLM prefix-cache hits are a subset of prompt_tokens -------------------


def test_vllm_cached_tokens_are_not_double_counted() -> None:
    usage, _ = normalize_provider_usage(
        "vllm", "vllm", {"prompt_tokens": 1000, "prefix_cache_hits": 800, "completion_tokens": 10}
    )
    assert usage.input_uncached == 200
    assert usage.input_cache_read == 800
    assert usage.total_input_tokens == 1000


def test_vllm_accepts_openai_style_cached_tokens() -> None:
    usage, _ = normalize_provider_usage(
        "vllm", "vllm", {"prompt_tokens": 500, "prompt_tokens_details": {"cached_tokens": 100}, "completion_tokens": 5}
    )
    assert (usage.input_uncached, usage.input_cache_read) == (400, 100)


@given(
    prompt=st.integers(min_value=0, max_value=10_000_000),
    cached_share=st.floats(min_value=0, max_value=1),
    completion=st.integers(min_value=0, max_value=1_000_000),
    reasoning_share=st.floats(min_value=0, max_value=1),
)
def test_openai_subset_invariants(prompt: int, cached_share: float, completion: int, reasoning_share: float) -> None:
    cached = int(prompt * cached_share)
    reasoning = int(completion * reasoning_share)
    usage, _ = normalize_provider_usage(
        "openai",
        "openai_direct",
        {
            "prompt_tokens": prompt,
            "prompt_tokens_details": {"cached_tokens": cached},
            "completion_tokens": completion,
            "completion_tokens_details": {"reasoning_tokens": reasoning},
        },
    )
    assert usage.total_input_tokens == prompt
    assert usage.total_billable_tokens == prompt + completion  # reasoning is never billed twice
    assert usage.input_cache_read is not None and usage.input_cache_read <= prompt


# --- D6 / D12 / D13: per-class costs, banked cache saving, missing FX -------------


def test_class_costs_sum_exactly_to_event_totals() -> None:
    rated = RatingEngine().rate_event(
        _event(raw_usage={"input_tokens": 5000, "cache_read_input_tokens": 777, "output_tokens": 123}),
        [_price_book()],
        [],
    )
    assert sum((c.list_cost_reporting for c in rated.class_costs), Decimal("0")) == rated.list_cost_reporting
    assert sum((c.effective_cost_reporting for c in rated.class_costs), Decimal("0")) == rated.effective_cost_reporting


def test_banked_cache_saving_uses_contracted_rates_and_fx() -> None:
    pb = _price_book("USD")
    fx = [FXRate("fx-inr", date(2026, 1, 1), "USD", "INR", "daily", Decimal("84.50"))]
    ev = _event(raw_usage={"input_tokens": 2000, "cache_read_input_tokens": 30000, "output_tokens": 800})
    rated = RatingEngine().rate_event(ev, [pb], fx, reporting_currency="INR")
    # Blueprint definition (list basis, pricing currency) is unchanged...
    assert rated.realised_cache_saving == Decimal("0.1140000000")
    # ...and the banked saving is contracted basis, converted: 30000 x (3.52 - 0.176) / 1M x 84.50
    assert rated.realised_cache_saving_reporting == Decimal("8.4770400000")


def test_missing_fx_flags_instead_of_failing() -> None:
    rated = RatingEngine().rate_event(_event(), [_price_book("USD")], [], reporting_currency="EUR")
    assert rated.fx_missing is True
    assert rated.effective_cost > 0
    assert rated.effective_cost_reporting == 0
    assert rated.fx_rate_id is None


def test_focus_rows_are_priced_per_class_and_complete() -> None:
    ev = _event(raw_usage={"input_tokens": 5000, "output_tokens": 100})
    rated = RatingEngine().rate_event(ev, [_price_book()], [])
    rows = build_focus_1_5_records([ev], {ev.event_id: rated})
    by_class = {json.loads(r["SkuPriceDetails"])["TokenDirection"]: r for r in rows}
    # 100 output tokens at $17.60/M contracted = $0.00176 (token-share split gave ~$0.0004)
    assert Decimal(by_class["output"]["EffectiveCost"]) == Decimal("0.0017600000")
    assert Decimal(by_class["input"]["EffectiveCost"]) == Decimal("0.0176000000")
    assert sum(Decimal(r["EffectiveCost"]) for r in rows) == rated.effective_cost_reporting
    for row in rows:
        assert set(FOCUS_COLUMNS) <= row.keys()
        assert row["BilledCost"] == row["EffectiveCost"]
        assert row["BillingPeriodStart"] == "2026-12-01T00:00:00+00:00"
        assert row["BillingPeriodEnd"] == "2027-01-01T00:00:00+00:00"


def test_focus_keeps_unpriced_quantities_with_status() -> None:
    ev = _event(model_served="unknown-model")
    rated = RatingEngine().rate_event(ev, [_price_book()], [])
    rows = build_focus_1_5_records([ev], {ev.event_id: rated})
    assert {r["x_PricingStatus"] for r in rows} == {"unpriced"}
    assert sum(r["ConsumedQuantity"] for r in rows) == 5100


# --- D5: reconciliation against rated usage; not_routed vs bypass ----------------


def test_reconciliation_aggregates_rated_usage_and_separates_not_routed() -> None:
    engine = RatingEngine()
    events = [_event("a"), _event("b", provider_account_id="pa-explicit")]
    rated = {e.event_id: engine.rate_event(e, [_price_book()], []) for e in events}
    totals, unpriced = aggregate_rated_by_account_model(
        events, rated, date(2026, 12, 1), date(2026, 12, 31), account_by_provider={"anthropic": "pa-anthropic"}
    )
    assert totals == {("pa-anthropic", "m1"): Decimal("0.0193600000"), ("pa-explicit", "m1"): Decimal("0.0193600000")}
    assert unpriced == set()

    lines = [
        ProviderAggregateCost("pa-anthropic", date(2026, 12, 1), date(2026, 12, 31), "m1", Decimal("0.0194")),
        ProviderAggregateCost("pa-anthropic", date(2026, 12, 1), date(2026, 12, 31), "m2", Decimal("5")),
        ProviderAggregateCost("pa-saas", date(2026, 12, 1), date(2026, 12, 31), "copilot-seats", Decimal("450")),
    ]
    results = {r.model_or_meter: r for r in ReconciliationEngine().reconcile("monthly_invoice", totals, lines)}
    assert results["m1"].variance_cause == "matched"
    assert results["m2"].variance_cause == "bypass_traffic"
    assert results["copilot-seats"].variance_cause == "not_routed"


def test_aggregation_respects_period() -> None:
    ev = _event()
    rated = {ev.event_id: RatingEngine().rate_event(ev, [_price_book()], [])}
    totals, _ = aggregate_rated_by_account_model(
        [ev], rated, date(2026, 11, 1), date(2026, 11, 30), {"anthropic": "pa"}
    )
    assert totals == {}


# --- D16: separate waste levers and 30-day run rate ------------------------------


def test_waste_levers_are_separate_and_not_double_counted() -> None:
    engine = RatingEngine()
    events = [
        _event("retry", attempt=2),
        _event("trunc", finish_reason="length"),
        _event("gone", client_disconnected=True, attempt=2, finish_reason="length"),
    ]
    rated = {e.event_id: engine.rate_event(e, [_price_book()], []) for e in events}
    opps = {o.lever_id: o for o in LeverDetectorEngine().detect_all(events, rated, window_days=Decimal("30"))}
    assert {"L08", "L09", "L10"} <= opps.keys()
    per_event = rated["retry"].effective_cost_reporting.quantize(Decimal("0.0001"))
    for lever in ("L08", "L09", "L10"):
        assert opps[lever].baseline_monthly_usd == per_event  # each event counted once


def test_run_rate_scales_to_30_days() -> None:
    engine = RatingEngine()
    events = [_event("x", attempt=2)]
    rated = {e.event_id: engine.rate_event(e, [_price_book()], []) for e in events}
    ten_day = LeverDetectorEngine().detect_all(events, rated, window_days=Decimal("10"))[0]
    thirty_day = LeverDetectorEngine().detect_all(events, rated, window_days=Decimal("30"))[0]
    cost = rated["x"].effective_cost_reporting
    assert thirty_day.baseline_monthly_usd == cost.quantize(Decimal("0.0001"))
    assert ten_day.baseline_monthly_usd == (cost * 3).quantize(Decimal("0.0001"))


def test_detectors_need_an_explicit_window() -> None:
    with pytest.raises(TypeError):
        LeverDetectorEngine().detect_all([_event()], {})  # type: ignore[call-arg]
    with pytest.raises(ValueError, match="positive"):
        LeverDetectorEngine().detect_all([_event()], {}, window_days=Decimal("0"))


def test_batch_eligibility_from_explicit_use_cases_is_high_confidence() -> None:
    engine = RatingEngine()
    events = [_event("k", use_case_id="uc-kyc-file")]
    rated = {e.event_id: engine.rate_event(e, [_price_book()], []) for e in events}
    heuristic = {o.lever_id: o for o in LeverDetectorEngine().detect_all(events, rated, window_days=Decimal("30"))}
    explicit = {
        o.lever_id: o
        for o in LeverDetectorEngine().detect_all(
            events, rated, window_days=Decimal("30"), batch_eligible_use_cases={"uc-kyc-file"}
        )
    }
    none = {
        o.lever_id
        for o in LeverDetectorEngine().detect_all(
            events, rated, window_days=Decimal("30"), batch_eligible_use_cases=set()
        )
    }
    assert heuristic["L02"].confidence == "medium"
    assert explicit["L02"].confidence == "high"
    assert "L02" not in none


def test_self_hosted_traffic_is_never_sent_to_a_batch_api() -> None:
    """A vLLM cluster has no provider batch discount: L02 must not price one."""
    engine = RatingEngine()
    priced = _event("v", use_case_id="uc-kyc-file")
    rated = {priced.event_id: engine.rate_event(priced, [_price_book()], [])}
    assert rated["v"].effective_cost_reporting > 0
    events = [dataclasses.replace(priced, provider="vllm", platform="vllm")]
    opps = LeverDetectorEngine().detect_all(
        events, rated, window_days=Decimal("30"), batch_eligible_use_cases={"uc-kyc-file"}
    )
    assert "L02" not in {o.lever_id for o in opps}


# --- Detectors: one opportunity per (application, use case) -----------------------


def test_levers_are_split_per_application_and_use_case() -> None:
    engine = RatingEngine()
    events = [
        _event("a1", app_id="support-bot", use_case_id="uc-a", attempt=2),
        _event("a2", app_id="support-bot", use_case_id="uc-a", attempt=2),
        _event("b1", app_id="triage-app", use_case_id="uc-b", attempt=2),
    ]
    rated = {e.event_id: engine.rate_event(e, [_price_book()], []) for e in events}
    l08 = [o for o in LeverDetectorEngine().detect_all(events, rated, window_days=Decimal("30")) if o.lever_id == "L08"]
    assert sorted((o.app_id, o.use_case_id) for o in l08) == [("support-bot", "uc-a"), ("triage-app", "uc-b")]
    per_event = rated["a1"].effective_cost_reporting
    by_app = {o.app_id: o for o in l08}
    assert by_app["support-bot"].baseline_monthly_usd == (2 * per_event).quantize(Decimal("0.0001"))
    assert by_app["triage-app"].baseline_monthly_usd == per_event.quantize(Decimal("0.0001"))


def test_abandoned_stream_saving_is_the_output_cost_only() -> None:
    engine = RatingEngine()
    events = [_event("gone", client_disconnected=True)]
    rated = {e.event_id: engine.rate_event(e, [_price_book()], []) for e in events}
    l10 = next(
        o for o in LeverDetectorEngine().detect_all(events, rated, window_days=Decimal("30")) if o.lever_id == "L10"
    )
    output_cost = next(c for c in rated["gone"].class_costs if c.token_class == "output").effective_cost_reporting
    assert l10.est_monthly_saving_usd == output_cost.quantize(Decimal("0.0001"))
    assert l10.est_monthly_saving_usd < l10.baseline_monthly_usd


def test_merged_provider_lines_keep_credits_and_tax() -> None:
    from datetime import date

    from app.connectors.providers import _merge
    from app.reconciliation.engine import ProviderAggregateCost

    day = date(2026, 12, 1)
    lines = [
        ProviderAggregateCost("acct", day, day, "m", Decimal("5"), Decimal("1"), Decimal("0.5")),
        ProviderAggregateCost("acct", day, day, "m", Decimal("3"), Decimal("2"), Decimal("0.25")),
    ]
    (merged,) = _merge(lines)
    assert (merged.provider_reported_cost, merged.credits_applied, merged.tax_amount) == (
        Decimal("8"),
        Decimal("3"),
        Decimal("0.75"),
    )


def test_rated_spend_without_a_provider_line_is_reported() -> None:
    from datetime import date

    from app.reconciliation.engine import ProviderAggregateCost, ReconciliationEngine

    day = date(2026, 12, 1)
    rated = {("acct", "billed"): Decimal("10"), ("acct", "unbilled"): Decimal("4"), ("other", "x"): Decimal("9")}
    results = ReconciliationEngine().reconcile(
        "daily_api", rated, [ProviderAggregateCost("acct", day, day, "billed", Decimal("10"))]
    )
    by_model = {r.model_or_meter: r for r in results}
    assert set(by_model) == {"billed", "unbilled"}  # an account these lines do not cover is left alone
    gap = by_model["unbilled"]
    assert (gap.rated_cost, gap.provider_reported_cost, gap.variance_cause, gap.status) == (
        Decimal("4"),
        Decimal("0"),
        "timing_lag",
        "open",
    )


def test_truncated_calls_cost_in_full_only_when_run_again() -> None:
    engine = RatingEngine()
    events = [
        _event("cut-a", request_id="req-a", finish_reason="length"),
        _event("again-a", request_id="req-a2", retry_of="req-a", attempt=2),
        _event("cut-b", request_id="req-b", finish_reason="length"),  # the partial answer was kept
    ]
    rated = {e.event_id: engine.rate_event(e, [_price_book()], []) for e in events}
    assert rerun_event_ids(events) == {"cut-a"}
    found = LeverDetectorEngine().detect_all(events, rated, window_days=Decimal("30"))
    l09 = next(o for o in found if o.lever_id == "L09")
    output_b = next(c for c in rated["cut-b"].class_costs if c.token_class == "output").effective_cost_reporting
    expected = rated["cut-a"].effective_cost_reporting + output_b
    assert l09.est_monthly_saving_usd == expected.quantize(Decimal("0.0001"))
    assert l09.confidence == "medium"


def test_rerun_by_session_and_higher_attempt() -> None:
    first = _event("s1", finish_reason="length", session_id_hash="h:s")
    second = _event(
        "s2", session_id_hash="h:s", attempt=2, ts_start="2026-12-01T00:05:00Z", ts_end="2026-12-01T00:05:01Z"
    )
    late = _event("s3", session_id_hash="h:t", finish_reason="length")
    later = _event(
        "s4", session_id_hash="h:t", attempt=2, ts_start="2026-12-01T01:00:00Z", ts_end="2026-12-01T01:00:01Z"
    )
    assert rerun_event_ids([first, second, late, later]) == {"s1"}


def test_abandoned_stream_saving_uses_measured_tokens_after_disconnect() -> None:
    engine = RatingEngine()
    events = [_event("gone", client_disconnected=True, tokens_after_disconnect=25)]  # of 100 output tokens
    rated = {e.event_id: engine.rate_event(e, [_price_book()], []) for e in events}
    found = LeverDetectorEngine().detect_all(events, rated, window_days=Decimal("30"))
    l10 = next(o for o in found if o.lever_id == "L10")
    output_cost = next(c for c in rated["gone"].class_costs if c.token_class == "output").effective_cost_reporting
    assert l10.est_monthly_saving_usd == (output_cost / 4).quantize(Decimal("0.0001"))


def test_web_searches_and_audio_tokens_are_rated_or_flagged() -> None:
    engine = RatingEngine()
    pb = _price_book()
    event = _event(
        "ws", raw_usage={"input_tokens": 1000, "output_tokens": 10, "server_tool_use": {"web_search_requests": 3}}
    )
    assert event.usage.non_token_units == {"web_search_calls": 3.0}
    unpriced = engine.rate_event(event, [pb], [])
    assert unpriced.is_unpriced  # a billed search with no rate is flagged, not free
    pb.add_rate(PriceRate("ws", "anthropic", "anthropic_direct", "m1", "web_search_calls", "standard", "global",
                          Decimal("10"), Decimal("10"), unit="per_1k_units"))  # fmt: skip
    priced = engine.rate_event(event, [pb], [])
    assert not priced.is_unpriced
    search = next(c for c in priced.class_costs if c.token_class == "web_search_calls")
    assert (search.quantity, search.list_cost_reporting) == (3, Decimal("0.0300000000"))
    assert priced.list_cost == unpriced.list_cost + Decimal("0.03")
    rows = build_focus_1_5_records([event], {"ws": priced})
    search_row = next(r for r in rows if r["ConsumedUnit"] == "Requests")
    assert (search_row["PricingUnit"], search_row["PricingQuantity"], search_row["x_PricingStatus"]) == (
        "1K Requests",
        "0.003000",
        "priced",
    )


def test_prompt_caching_is_one_opportunity_per_application_and_use_case() -> None:
    """Several cacheable prefixes in one use case share the register's natural key
    (lever, app, use case), so they must be one opportunity, not rows that overwrite
    each other on the next detector run."""
    engine = RatingEngine()
    events = [
        _event(f"{p}{i}", prefix_hash=f"h:{p}-prefix", raw_usage={"input_tokens": 5000, "output_tokens": 100})
        for p in ("hr", "eng")
        for i in range(3)
    ] + [_event("lone", prefix_hash="h:lone", raw_usage={"input_tokens": 5000, "output_tokens": 100})]
    rated = {e.event_id: engine.rate_event(e, [_price_book()], []) for e in events}
    l01 = [o for o in LeverDetectorEngine().detect_all(events, rated, window_days=Decimal("30")) if o.lever_id == "L01"]
    assert len(l01) == 1
    assert l01[0].title == "Enable prompt caching for 2 repeated prefixes (6 calls)"
    per_event = rated["hr0"].effective_cost_reporting
    assert l01[0].baseline_monthly_usd == (6 * per_event).quantize(Decimal("0.0001"))


def test_cache_writes_are_not_flagged_as_missing_prompt_caching() -> None:
    engine = RatingEngine()
    raw = {"input_tokens": 5000, "cache_creation_input_tokens": 40000, "output_tokens": 100}
    events = [_event(f"w{i}", prefix_hash="h:cached", raw_usage=raw) for i in range(3)]
    rated = {e.event_id: engine.rate_event(e, [_price_book()], []) for e in events}
    assert events[0].usage.input_cache_write_5m == 40000
    opps = LeverDetectorEngine().detect_all(events, rated, window_days=Decimal("30"))
    assert "L01" not in {o.lever_id for o in opps}
