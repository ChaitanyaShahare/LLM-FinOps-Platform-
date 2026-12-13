"""Unit tests & Golden Rating Fixtures for Enterprise LLM Token Optimisation Platform."""

from __future__ import annotations

import json
import unittest
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from app.allocation.engine import UNALLOCATED_NODE_ID, AllocationEngine, AllocationRegistry
from app.connectors.providers import (
    compute_vllm_effective_rate_per_1m,
    parse_anthropic_cost_report,
    parse_openai_cost_bucket,
    parse_saas_invoice_csv,
)
from app.governance.alerts_and_focus import build_focus_1_5_records, evaluate_budget_alerts
from app.metering.normalizer import normalize_gateway_payload, normalize_provider_usage
from app.optimisation.detectors import LeverDetectorEngine, transition_opportunity
from app.rating.engine import FXRate, PriceBook, PriceRate, RatingEngine
from app.reconciliation.engine import ProviderAggregateCost, ReconciliationEngine
from app.security.redaction import PIIRedactor


class TestMeteringNormalizer(unittest.TestCase):
    def test_openai_subset_never_double_counts(self) -> None:
        usage, mapper = normalize_provider_usage(
            "openai",
            "openai_direct",
            {
                "prompt_tokens": 10000,
                "prompt_tokens_details": {"cached_tokens": 8000},
                "completion_tokens": 1500,
                "completion_tokens_details": {"reasoning_tokens": 900},
            },
        )
        self.assertEqual(mapper, "openai-2026.12")
        self.assertEqual(usage.input_uncached, 2000)
        self.assertEqual(usage.input_cache_read, 8000)
        self.assertEqual(usage.total_input_tokens, 10000)
        self.assertEqual(usage.output, 1500)
        self.assertEqual(usage.reasoning, 900)
        self.assertEqual(usage.total_billable_tokens, 11500)

    def test_anthropic_additive_and_null_preserved(self) -> None:
        usage, _ = normalize_provider_usage(
            "anthropic",
            "anthropic_direct",
            {
                "input_tokens": 2000,
                "cache_read_input_tokens": 30000,
                "cache_creation": {"ephemeral_5m_input_tokens": 500, "ephemeral_1h_input_tokens": 0},
                "output_tokens": 800,
            },
        )
        self.assertEqual(usage.input_uncached, 2000)
        self.assertEqual(usage.input_cache_read, 30000)
        self.assertEqual(usage.input_cache_write_5m, 500)
        self.assertEqual(usage.total_input_tokens, 32500)
        self.assertEqual(usage.output, 800)
        self.assertIsNone(usage.reasoning)  # NULL is never coerced to 0

    def test_vertex_gemini_thoughts_billed_as_output(self) -> None:
        usage, _ = normalize_provider_usage(
            "google",
            "vertex_ai",
            {
                "promptTokenCount": 5000,
                "cachedContentTokenCount": 3000,
                "candidatesTokenCount": 400,
                "thoughtsTokenCount": 1200,
            },
        )
        self.assertEqual(usage.input_uncached, 2000)
        self.assertEqual(usage.input_cache_read, 3000)
        self.assertEqual(usage.output, 1600)
        self.assertEqual(usage.reasoning, 1200)


class TestBitemporalRatingAndGoldenFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.pb_v1 = PriceBook(
            price_book_id="pb-anth",
            version=1,
            tenant_id="org-default",
            provider="anthropic",
            platform="anthropic_direct",
            pricing_currency="USD",
            effective_from=datetime(2026, 1, 1, tzinfo=UTC),
            effective_to=datetime(2099, 12, 31, tzinfo=UTC),
            recorded_at=datetime(2026, 1, 1, tzinfo=UTC),
            superseded_at=datetime(2026, 3, 1, tzinfo=UTC),
            status="superseded",
            approved_by="cfo@acme.example",
        )
        for sku, tclass, lp, cp in [
            ("s1", "input_uncached", "4.00", "3.52"),
            ("s2", "input_cache_read", "0.20", "0.176"),
            ("s3", "input_cache_write_5m", "5.00", "4.40"),
            ("s4", "output", "20.00", "17.60"),
        ]:
            self.pb_v1.add_rate(
                PriceRate(
                    sku,
                    "anthropic",
                    "anthropic_direct",
                    "claude-opus-5-5",
                    tclass,
                    "standard",
                    "global",
                    Decimal(lp),
                    Decimal(cp),
                )
            )

        # Retroactive deeper 20% discount recorded in March, effective from Jan 1
        self.pb_v2 = PriceBook(
            price_book_id="pb-anth",
            version=2,
            tenant_id="org-default",
            provider="anthropic",
            platform="anthropic_direct",
            pricing_currency="USD",
            effective_from=datetime(2026, 1, 1, tzinfo=UTC),
            effective_to=datetime(2099, 12, 31, tzinfo=UTC),
            recorded_at=datetime(2026, 3, 1, tzinfo=UTC),
            superseded_at=None,
            status="approved",
            approved_by="cfo@acme.example",
        )
        for sku, tclass, lp, cp in [
            ("s1", "input_uncached", "4.00", "3.20"),
            ("s2", "input_cache_read", "0.20", "0.16"),
            ("s3", "input_cache_write_5m", "5.00", "4.00"),
            ("s4", "output", "20.00", "16.00"),
        ]:
            self.pb_v2.add_rate(
                PriceRate(
                    sku,
                    "anthropic",
                    "anthropic_direct",
                    "claude-opus-5-5",
                    tclass,
                    "standard",
                    "global",
                    Decimal(lp),
                    Decimal(cp),
                )
            )

        self.fx = [FXRate("fx-inr", date(2026, 1, 1), "USD", "INR", "daily", Decimal("84.50"))]
        self.engine = RatingEngine()

    def test_table_13_golden_fixture(self) -> None:
        ev = normalize_gateway_payload(
            {
                "event_id": "evt-golden-1",
                "tenant_id": "org-default",
                "app_id": "support-assistant",
                "use_case_id": "uc-support",
                "provider": "anthropic",
                "platform": "anthropic_direct",
                "model_served": "claude-opus-5-5",
                "raw_usage": {
                    "input_tokens": 2000,
                    "cache_read_input_tokens": 30000,
                    "cache_creation_input_tokens": 0,
                    "output_tokens": 800,
                },
                "ts_start": "2026-02-15T10:00:00Z",
                "ts_end": "2026-02-15T10:00:03Z",
            }
        )
        rated_feb = self.engine.rate_event(
            ev,
            [self.pb_v1, self.pb_v2],
            self.fx,
            reporting_currency="USD",
            rating_run_id="run-feb",
            as_of_tx_time=datetime(2026, 2, 20, tzinfo=UTC),
        )
        self.assertEqual(rated_feb.list_cost, Decimal("0.0300000000"))
        self.assertEqual(rated_feb.contracted_cost, Decimal("0.0264000000"))
        self.assertEqual(rated_feb.realised_cache_saving, Decimal("0.1140000000"))
        self.assertFalse(rated_feb.is_unpriced)

        # Retroactive re-rating in March produces restatement delta without mutating event
        re_rated, deltas = self.engine.re_rate_period(
            events=[ev],
            prior_rated={ev.event_id: rated_feb},
            price_books=[self.pb_v1, self.pb_v2],
            fx_rates=self.fx,
            reporting_currency="USD",
            new_rating_run_id="run-mar-restatement",
            as_of_tx_time=datetime(2026, 3, 5, tzinfo=UTC),
        )
        self.assertEqual(re_rated[0].contracted_cost, Decimal("0.0240000000"))
        self.assertEqual(len(deltas), 1)
        self.assertEqual(deltas[0].delta_reporting, Decimal("-0.0024000000"))

        # Multi-currency conversion to INR
        rated_inr = self.engine.rate_event(
            ev,
            [self.pb_v1, self.pb_v2],
            self.fx,
            reporting_currency="INR",
            as_of_tx_time=datetime(2026, 2, 20, tzinfo=UTC),
        )
        self.assertEqual(rated_inr.effective_cost_reporting, Decimal("2.2308000000"))

    def test_unpriced_sku_flags_without_blocking(self) -> None:
        ev = normalize_gateway_payload(
            {
                "event_id": "evt-unknown-model",
                "tenant_id": "org-default",
                "app_id": "support-assistant",
                "use_case_id": "uc-support",
                "provider": "openai",
                "platform": "openai_direct",
                "model_served": "gpt-6-preview",
                "raw_usage": {"prompt_tokens": 100, "completion_tokens": 50},
                "ts_start": "2026-02-15T10:00:00Z",
                "ts_end": "2026-02-15T10:00:01Z",
            }
        )
        rated = self.engine.rate_event(ev, [self.pb_v1], self.fx)
        self.assertTrue(rated.is_unpriced)
        self.assertEqual(rated.effective_cost_reporting, Decimal("0"))


class TestAllocationReconciliationAndLevers(unittest.TestCase):
    def test_allocation_hierarchy_and_unallocated_pool(self) -> None:
        alloc_engine = AllocationEngine()
        reg = AllocationRegistry(
            app_to_node={"app-a": "team-1"},
            provider_key_to_node={},
            cloud_resource_to_node={},
            service_principal_to_node={},
            approved_pct_splits={},
        )
        pb = PriceBook(
            "pb",
            1,
            "org-default",
            "anthropic",
            "anthropic_direct",
            "USD",
            datetime(2026, 1, 1, tzinfo=UTC),
            datetime(2099, 1, 1, tzinfo=UTC),
            datetime(2026, 1, 1, tzinfo=UTC),
            None,
            "approved",
            "cfo",
        )
        pb.add_rate(
            PriceRate(
                "r1",
                "anthropic",
                "anthropic_direct",
                "m1",
                "input_uncached",
                "standard",
                "global",
                Decimal("10"),
                Decimal("10"),
            )
        )
        ev_known = normalize_gateway_payload(
            {
                "event_id": "e1",
                "tenant_id": "org-default",
                "app_id": "app-a",
                "use_case_id": "u1",
                "provider": "anthropic",
                "platform": "anthropic_direct",
                "model_served": "m1",
                "raw_usage": {"input_tokens": 900000, "output_tokens": 0},
                "ts_start": "2026-12-01T00:00:00Z",
                "ts_end": "2026-12-01T00:00:01Z",
            }
        )
        ev_unknown = normalize_gateway_payload(
            {
                "event_id": "e2",
                "tenant_id": "org-default",
                "app_id": None,
                "use_case_id": None,
                "provider": "anthropic",
                "platform": "anthropic_direct",
                "model_served": "m1",
                "raw_usage": {"input_tokens": 100000, "output_tokens": 0},
                "ts_start": "2026-12-01T00:00:00Z",
                "ts_end": "2026-12-01T00:00:01Z",
            }
        )
        re = RatingEngine()
        r1 = re.rate_event(ev_known, [pb], [])
        r2 = re.rate_event(ev_unknown, [pb], [])
        allocs = alloc_engine.allocate_event(ev_known, r1, reg) + alloc_engine.allocate_event(ev_unknown, r2, reg)
        self.assertEqual(allocs[1].org_node_id, UNALLOCATED_NODE_ID)
        kpi = alloc_engine.compute_coverage_kpi(allocs)
        self.assertEqual(kpi["attribution_coverage_pct"], Decimal("90"))

    def test_reconciliation_bypass_and_chargeback_gate(self) -> None:
        recon = ReconciliationEngine()
        res = recon.reconcile(
            grain="daily_api",
            rated_by_key={("pa-1", "claude-opus-5-5"): Decimal("800")},
            provider_lines=[
                ProviderAggregateCost("pa-1", date(2026, 12, 1), date(2026, 12, 1), "claude-opus-5-5", Decimal("1000"))
            ],
        )
        self.assertEqual(res[0].variance_cause, "bypass_traffic")
        self.assertEqual(res[0].variance_pct, Decimal("20.00"))
        self.assertTrue(recon.chargeback_gate_passed([Decimal("1.9"), Decimal("1.1")]))
        self.assertFalse(recon.chargeback_gate_passed([Decimal("2.4"), Decimal("1.1")]))

    def test_connectors_and_vllm_tco(self) -> None:
        csv_lines = parse_saas_invoice_csv(
            "pa-saas",
            "period_start,period_end,model_or_meter,billed_cost,credits_applied,tax_amount\n2026-12-01,2026-12-31,copilot-seats,450.00,0,0\n",
        )
        self.assertEqual(csv_lines[0].provider_reported_cost, Decimal("450.00"))
        oa = parse_openai_cost_bucket(
            "pa-oa",
            {
                "data": [
                    {
                        "start_time": 1700000000,
                        "end_time": 1700086400,
                        "results": [{"amount": {"value": "12.50"}, "line_item": "gpt-4o"}],
                    }
                ]
            },
        )
        self.assertEqual(oa[0].provider_reported_cost, Decimal("12.50"))
        anth = parse_anthropic_cost_report(
            "pa-anth",
            {
                "data": [
                    {
                        "starting_at": "2026-12-01T00:00:00Z",
                        "ending_at": "2026-12-02T00:00:00Z",
                        "results": [{"amount": "2540", "model": "claude-opus-5-5"}],
                    }
                ]
            },
        )
        self.assertEqual(anth[0].provider_reported_cost, Decimal("25.40"))
        vllm_rate = compute_vllm_effective_rate_per_1m(
            Decimal("1200"), Decimal("200"), Decimal("300"), Decimal("300"), 100_000_000
        )
        self.assertEqual(vllm_rate, Decimal("20.00"))

    def test_levers_pii_redaction_and_focus_export(self) -> None:
        redactor = PIIRedactor(use_presidio=False)
        res = redactor.redact("Customer PAN ABCDE1234F, IFSC HDFC0001234, email a@b.com, PAN ABCDE1234F", "salt-1")
        self.assertEqual(res.redaction_status, "redacted")
        assert res.redacted_text is not None
        self.assertIn("[PAN_1]", res.redacted_text)
        self.assertNotIn("ABCDE1234F", res.redacted_text)
        self.assertEqual(res.redacted_text.count("[PAN_1]"), 2)  # Consistent placeholder within request

        # Alerts & Focus 1.5
        alerts = evaluate_budget_alerts(
            "app:agent", "owner@acme.example", Decimal("400"), Decimal("392"), days_elapsed=10
        )
        self.assertTrue(any(a.alert_type == "budget_threshold_80" for a in alerts))
        self.assertTrue(any(a.alert_type == "forecast_to_breach" for a in alerts))

        pb = PriceBook(
            "pb",
            1,
            "org-default",
            "anthropic",
            "anthropic_direct",
            "USD",
            datetime(2026, 1, 1, tzinfo=UTC),
            datetime(2099, 1, 1, tzinfo=UTC),
            datetime(2026, 1, 1, tzinfo=UTC),
            None,
            "approved",
            "cfo",
        )
        pb.add_rate(
            PriceRate(
                "r1",
                "anthropic",
                "anthropic_direct",
                "claude-opus-5-5",
                "input_uncached",
                "standard",
                "global",
                Decimal("4"),
                Decimal("3.52"),
            )
        )
        pb.add_rate(
            PriceRate(
                "r2",
                "anthropic",
                "anthropic_direct",
                "claude-opus-5-5",
                "output",
                "standard",
                "global",
                Decimal("20"),
                Decimal("17.60"),
            )
        )
        evs = [
            normalize_gateway_payload(
                {
                    "event_id": f"e-cache-{i}",
                    "tenant_id": "org-default",
                    "app_id": "support",
                    "use_case_id": "uc-nightly-kyc",
                    "environment": "dev",
                    "provider": "anthropic",
                    "platform": "anthropic_direct",
                    "model_served": "claude-opus-5-5",
                    "prefix_hash": "h:sameprefix",
                    "raw_usage": {"input_tokens": 5000, "output_tokens": 100},
                    "ts_start": "2026-12-10T01:00:00Z",
                    "ts_end": "2026-12-10T01:00:01Z",
                }
            )
            for i in range(3)
        ]
        re = RatingEngine()
        rated_map = {e.event_id: re.rate_event(e, [pb], []) for e in evs}
        opps = LeverDetectorEngine().detect_all(evs, rated_map, window_days=Decimal("30"))
        lever_ids = {o.lever_id for o in opps}
        self.assertIn("L01", lever_ids)
        self.assertIn("L17", lever_ids)
        transition_opportunity(opps[0], "approved")
        self.assertEqual(opps[0].status, "approved")

        focus_rows = build_focus_1_5_records(evs[:1], rated_map)
        self.assertEqual(len(focus_rows), 2)
        sku_details = json.loads(focus_rows[0]["SkuPriceDetails"])
        self.assertEqual(sku_details["ModelId"], "claude-opus-5-5")
        self.assertIn("TokenDirection", sku_details)
        self.assertIn("TokenCacheAction", sku_details)


if __name__ == "__main__":
    unittest.main()


# ------------------------------------------------------------------ usage validation (review 2026-12-11)


@pytest.mark.parametrize(
    ("usage", "raw_usage"),
    [
        ({"input_uncached": -5_000_000, "output": 0}, None),
        ({"input_uncached": 10, "output": 1.5}, None),
        ({"input_uncached": True, "output": 1}, None),
        ({"input_uncached": 10, "output": 1, "non_token_units": {"web_search_calls": -3}}, None),
        ({"input_uncached": 10, "output": 1, "non_token_units": {"web_search_calls": float("nan")}}, None),
        (None, {"prompt_tokens": 100, "completion_tokens": -900_000}),
        (None, {"prompt_tokens": -100, "completion_tokens": 9}),
    ],
)
def test_negative_or_fractional_usage_is_rejected(
    usage: dict[str, Any] | None, raw_usage: dict[str, Any] | None
) -> None:
    payload: dict[str, Any] = {
        "event_id": "neg-1", "tenant_id": "t", "provider": "openai", "platform": "openai_direct",
        "model_served": "gpt-4o", "ts_start": "2026-12-05T10:00:00Z", "ts_end": "2026-12-05T10:00:01Z",
    }  # fmt: skip
    if usage is not None:
        payload["usage"] = usage
    else:
        payload["raw_usage"] = raw_usage
    with pytest.raises(ValueError):
        normalize_gateway_payload(payload)


def test_whole_number_floats_and_numeric_strings_still_count() -> None:
    ev = normalize_gateway_payload(
        {
            "event_id": "ok-1",
            "tenant_id": "t",
            "provider": "openai",
            "platform": "openai_direct",
            "model_served": "gpt-4o",
            "ts_start": "2026-12-05T10:00:00Z",
            "ts_end": "2026-12-05T10:00:01Z",
            "raw_usage": {"prompt_tokens": 100.0, "completion_tokens": "7"},
        }  # fmt: skip
    )
    assert (ev.usage.input_uncached, ev.usage.output) == (100, 7)


# ------------------------------------------------------------------ several price books (review 2026-12-11, C4)


def _pb(book_id: str, version: int, recorded_day: int, rates: dict[str, str], currency: str = "USD") -> PriceBook:
    book = PriceBook(
        price_book_id=book_id, version=version, tenant_id="t", provider="openai", platform="openai_direct",
        pricing_currency=currency, effective_from=datetime(2026, 1, 1, tzinfo=UTC),
        effective_to=datetime(2099, 1, 1, tzinfo=UTC), recorded_at=datetime(2026, 12, recorded_day, tzinfo=UTC),
        superseded_at=None, status="approved", approved_by="checker",
    )  # fmt: skip
    for model, price in rates.items():
        for token_class in ("input_uncached", "output"):
            book.add_rate(
                PriceRate(
                    f"{book_id}:{model}:{token_class}",
                    "openai",
                    "openai_direct",
                    model,
                    token_class,
                    "standard",
                    "global",
                    Decimal(price),
                    Decimal(price),
                )  # fmt: skip
            )
    return book


def _rate(model: str, books: list[PriceBook]) -> Any:
    ev = normalize_gateway_payload(
        {
            "event_id": f"e-{model}",
            "tenant_id": "t",
            "provider": "openai",
            "platform": "openai_direct",
            "model_served": model,
            "ts_start": "2026-12-05T10:00:00Z",
            "ts_end": "2026-12-05T10:00:01Z",
            "usage": {"input_uncached": 1_000_000, "output": 0},
        }  # fmt: skip
    )
    return RatingEngine().rate_event(ev, books, [], as_of_tx_time=datetime(2026, 12, 10, tzinfo=UTC))


def test_each_tenant_book_prices_the_models_it_lists() -> None:
    enterprise = _pb("pb-enterprise", 3, 1, {"gpt-4o": "2.50"})
    mini = _pb("pb-mini", 1, 2, {"gpt-4o-mini": "0.10"})
    catalogue = _pb("catalogue", 0, 1, {"gpt-4o": "9", "gpt-4o-mini": "9", "gpt-4.1": "2.00"})
    books = [enterprise, mini, catalogue]
    for model, book_id, cost in (
        ("gpt-4o", "pb-enterprise", "2.50"),
        ("gpt-4o-mini", "pb-mini", "0.10"),
        ("gpt-4.1", "catalogue", "2.00"),
    ):
        rated = _rate(model, books)
        assert (rated.price_book_id, rated.effective_cost, rated.is_unpriced) == (book_id, Decimal(cost), False)
    # The newest book that lists a model wins over an older one that also lists it.
    newer = _pb("pb-renegotiated", 1, 3, {"gpt-4o": "2.00"})
    assert _rate("gpt-4o", [*books, newer]).effective_cost == Decimal("2.00")
    # A superseded version of a book is not in the chain.
    old_mini = _pb("pb-mini", 1, 1, {"gpt-4o-mini": "0.50"})
    old_mini.superseded_at = datetime(2026, 12, 2, tzinfo=UTC)
    assert _rate("gpt-4o-mini", [*books, old_mini]).effective_cost == Decimal("0.10")
