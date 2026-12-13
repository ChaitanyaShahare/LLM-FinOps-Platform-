"""UAT-01 to UAT-11 and UAT-15 (see uat/UAT_Test_Cases.md).

Expected figures marked "hand-checked" were computed independently from the price
books in uat/data/price_books_and_fx.json, not read back from the code under test.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest
from app.allocation.engine import UNALLOCATED_NODE_ID, AllocationEngine, AllocationRegistry
from app.connectors.providers import (
    compute_vllm_effective_rate_per_1m,
    parse_anthropic_cost_report,
    parse_openai_cost_bucket,
    parse_saas_invoice_csv,
)
from app.governance.alerts_and_focus import FOCUS_COLUMNS, build_focus_1_5_records, evaluate_budget_alerts
from app.metering.normalizer import NormalizedUsageEvent
from app.optimisation.detectors import LeverDetectorEngine, compute_realised_unit_saving, transition_opportunity
from app.rating.engine import FXRate, PriceBook, RatedUsage, RatingEngine
from app.reconciliation.engine import ReconciliationEngine, aggregate_rated_by_account_model
from app.security.redaction import PIIRedactor
from fastapi.testclient import TestClient
from llm_finops_sdk import FinOpsContext

from conftest import UAT_DATA

Q4 = Decimal("0.0001")


# =============================================================== UAT-01 gateway policy


@pytest.fixture()
def uat_edge(
    tenants_cfg: dict[str, Any], tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[TestClient, list[dict[str, Any]]]]:
    """Edge guard loaded with the UAT credential registry, a stub Bifrost and a stub control plane."""
    from edge_plugin import main as edge

    keys_file = tmp_path / "uat_keys.json"
    keys_file.write_text(json.dumps(tenants_cfg["virtual_keys"]), encoding="utf-8")
    monkeypatch.setattr(edge, "VIRTUAL_KEY_CACHE", edge.load_virtual_keys(str(keys_file)))
    shipped: list[dict[str, Any]] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "model": body["model"],
                "choices": [{"finish_reason": "stop"}],
                "usage": {"input_tokens": 10, "output_tokens": 2},
            },
        )

    def control_plane(request: httpx.Request) -> httpx.Response:
        shipped.append(json.loads(request.content))
        return httpx.Response(200, json={})

    edge.set_clients(
        httpx.AsyncClient(transport=httpx.MockTransport(upstream)),
        httpx.AsyncClient(transport=httpx.MockTransport(control_plane)),
    )
    with TestClient(edge.app) as client:
        yield client, shipped
    edge.set_clients(None, None)


def _chat(model: str) -> dict[str, Any]:
    return {"model": model, "messages": [{"role": "user", "content": "hello"}]}


@pytest.mark.uat("UAT-01")
def test_uat01_tenant_comes_from_key_not_spoofed_header(uat_edge: tuple[TestClient, list[dict[str, Any]]]) -> None:
    client, shipped = uat_edge
    resp = client.post(
        "/v1/chat/completions",
        json=_chat("claude-sonnet-5-5"),
        headers={
            "Authorization": "Bearer vk-uat-support-prod",
            "x-llm-use-case": "uc-support-ticket",
            "x-tenant-id": "org-smb-us",  # spoof attempt
        },
    )
    assert resp.status_code == 200
    deadline = time.monotonic() + 2
    while not shipped and time.monotonic() < deadline:
        time.sleep(0.02)
    assert shipped and shipped[0]["tenant_id"] == "org-bfsi-india"
    assert shipped[0]["app_id"] == "support-assistant"


@pytest.mark.uat("UAT-01")
def test_uat01_dev_frontier_model_blocked(uat_edge: tuple[TestClient, list[dict[str, Any]]]) -> None:
    client, _ = uat_edge
    resp = client.post(
        "/v1/chat/completions",
        json=_chat("claude-opus-5-5"),
        headers={"Authorization": "Bearer vk-uat-agent-dev", "x-llm-use-case": "uc-credit-memo"},
    )
    assert resp.status_code == 403


@pytest.mark.uat("UAT-01")
def test_uat01_disallowed_region_blocked(uat_edge: tuple[TestClient, list[dict[str, Any]]]) -> None:
    client, _ = uat_edge
    resp = client.post(
        "/v1/chat/completions",
        json=_chat("claude-sonnet-5-5"),
        headers={
            "Authorization": "Bearer vk-uat-support-prod",
            "x-llm-use-case": "uc-support-ticket",
            "x-llm-region": "eu-west-1",
        },
    )
    assert resp.status_code == 403


@pytest.mark.uat("UAT-01")
def test_uat01_missing_use_case_blocked_after_grace(uat_edge: tuple[TestClient, list[dict[str, Any]]]) -> None:
    client, _ = uat_edge
    resp = client.post(
        "/v1/chat/completions", json=_chat("claude-sonnet-5-5"), headers={"Authorization": "Bearer vk-uat-support-prod"}
    )
    assert resp.status_code == 400


# =============================================================== UAT-02 normalisation


@pytest.mark.uat("UAT-02")
def test_uat02_multi_provider_normalisation(
    events: list[NormalizedUsageEvent], by_id: dict[str, NormalizedUsageEvent], raw_events: list[dict[str, Any]]
) -> None:
    assert len(events) == len(raw_events) == 14
    oa = by_id["uat-evt-007"].usage  # OpenAI: cached is a subset of prompt
    assert (oa.input_uncached, oa.input_cache_read, oa.total_input_tokens, oa.reasoning) == (
        800_000,
        1_200_000,
        2_000_000,
        15_000,
    )
    vx = by_id["uat-evt-008"].usage  # Vertex: thoughts billed as output, tracked as reasoning
    assert (vx.input_uncached, vx.output, vx.reasoning) == (200_000, 30_000, 20_000)
    vl = by_id["uat-evt-012"].usage  # vLLM: prefix-cache hits are a subset of prompt_tokens
    assert (vl.input_uncached, vl.input_cache_read, vl.total_input_tokens) == (25_000, 15_000, 40_000)
    assert by_id["uat-evt-001"].usage.reasoning is None  # NULL is not zero
    for raw, ev in zip(raw_events, events, strict=True):
        assert ev.raw_usage == raw["raw_usage"]  # preserved verbatim
    assert "untagged" in by_id["uat-evt-010"].data_quality_flags
    assert "estimated_usage" in by_id["uat-evt-013"].data_quality_flags


# =============================================================== UAT-03 rating & FX


@pytest.mark.uat("UAT-03")
def test_uat03_golden_fixture_restatement_and_fx(
    by_id: dict[str, NormalizedUsageEvent],
    price_books_and_fx: tuple[list[PriceBook], list[FXRate]],
    rated_map: dict[str, RatedUsage],
) -> None:
    pbs, fx = price_books_and_fx
    engine = RatingEngine()
    feb = datetime(2026, 2, 20, tzinfo=UTC)
    ev = by_id["uat-evt-001"]
    rated_feb = engine.rate_event(ev, pbs, fx, reporting_currency="USD", as_of_tx_time=feb)
    assert rated_feb.list_cost == Decimal("0.0300000000")
    assert rated_feb.contracted_cost == Decimal("0.0264000000")
    assert rated_feb.realised_cache_saving == Decimal("0.1140000000")

    assert engine.rate_event(
        ev, pbs, fx, reporting_currency="INR", as_of_tx_time=feb
    ).effective_cost_reporting == Decimal("2.2308000000")
    assert engine.rate_event(
        ev, pbs, fx, reporting_currency="EUR", as_of_tx_time=feb
    ).effective_cost_reporting == Decimal("0.0242880000")

    _, deltas = engine.re_rate_period(
        [ev], {ev.event_id: rated_feb}, pbs, fx, as_of_tx_time=datetime(2026, 3, 5, tzinfo=UTC)
    )
    assert len(deltas) == 1 and deltas[0].delta_reporting == Decimal("-0.0024000000")
    assert ev.raw_usage["input_tokens"] == 2000  # the event itself is never mutated

    assert rated_map["uat-evt-011"].is_unpriced is True  # gpt-6-preview: flagged, not blocked
    # Hand-checked (v2 Anthropic book; OpenAI and Vertex books):
    assert rated_map["uat-evt-002"].effective_cost_reporting == Decimal("2.9120000000")  # 850k x 3.20 + 12k x 16.00
    assert rated_map["uat-evt-007"].effective_cost_reporting == Decimal(
        "3.5100000000"
    )  # 0.8M x 2.25 + 1.2M x 1.125 + 40k x 9.00
    assert rated_map["uat-evt-008"].effective_cost_reporting == Decimal(
        "0.5787000000"
    )  # 200k x 1.125 + 300k x 0.279 + 30k x 9.00
    assert rated_map["uat-evt-014"].effective_cost_reporting == Decimal("0.0336000000")  # 20k x 1.60 + 200 x 8.00


# =============================================================== UAT-04 allocation


@pytest.mark.uat("UAT-04")
def test_uat04_six_tier_allocation(
    events: list[NormalizedUsageEvent],
    by_id: dict[str, NormalizedUsageEvent],
    rated_map: dict[str, RatedUsage],
    registry: AllocationRegistry,
) -> None:
    engine = AllocationEngine()
    allocations = [a for e in events for a in engine.allocate_event(e, rated_map[e.event_id], registry)]
    unallocated = [a for a in allocations if a.org_node_id == UNALLOCATED_NODE_ID]
    assert [a.event_id for a in unallocated] == ["uat-evt-010"]
    cov = engine.compute_coverage_kpi(allocations)
    assert cov["total_spend"] == sum((r.effective_cost_reporting for r in rated_map.values()), Decimal("0"))
    assert cov["attribution_coverage_pct"] == (cov["direct_attributed_spend"] / cov["total_spend"]) * 100
    assert Decimal("80") < cov["attribution_coverage_pct"] < Decimal("100")

    # Tiers 2-5 on an event whose app is not registered (the shadow call uat-evt-010)
    shadow, rated = by_id["uat-evt-010"], rated_map["uat-evt-010"]
    assert (
        engine.allocate_event(shadow, rated, registry, provider_key_id="pk-legacy-etl")[0].allocation_method
        == "provider_key_workspace"
    )
    cloud = "arn:aws:bedrock:ap-south-1:111122223333:inference-profile/credit"
    assert (
        engine.allocate_event(shadow, rated, registry, cloud_resource_id=cloud)[0].allocation_method
        == "cloud_resource_account"
    )
    assert (
        engine.allocate_event(shadow, rated, registry, service_principal="sp-ml-batch-runner")[0].allocation_method
        == "service_principal"
    )
    azure = NormalizedUsageEvent(**{**shadow.__dict__, "provider": "openai", "platform": "azure_openai"})
    split = engine.allocate_event(azure, rated, registry)
    assert [(a.org_node_id, a.allocation_method) for a in split] == [
        ("team-ai-support", "approved_pct_split"),
        ("team-credit-ai", "approved_pct_split"),
    ]
    assert sum((a.allocated_cost_reporting for a in split), Decimal("0")) == rated.effective_cost_reporting


# =============================================================== UAT-05 reconciliation


@pytest.mark.uat("UAT-05")
def test_uat05_reconciliation_bypass_saas_and_gate(
    events: list[NormalizedUsageEvent], rated_map: dict[str, RatedUsage]
) -> None:
    oa_costs = parse_openai_cost_bucket(
        "pa-openai-main", json.loads((UAT_DATA / "provider_api_openai_costs.json").read_text(encoding="utf-8"))
    )
    anth_costs = parse_anthropic_cost_report(
        "pa-anthropic-main", json.loads((UAT_DATA / "provider_api_anthropic_costs.json").read_text(encoding="utf-8"))
    )
    saas = parse_saas_invoice_csv(
        "pa-saas-vendors", (UAT_DATA / "third_party_saas_invoices.csv").read_text(encoding="utf-8")
    )
    assert len(saas) == 3 and anth_costs

    period_start = min(line.period_start for line in oa_costs)
    period_end = max(line.period_end for line in oa_costs)
    rated_by_key, unpriced = aggregate_rated_by_account_model(
        events, rated_map, period_start, period_end, account_by_provider={"openai": "pa-openai-main"}
    )
    recon = ReconciliationEngine()
    oa_result = recon.reconcile("daily_api", rated_by_key, oa_costs, unpriced_keys=unpriced)
    gpt4o = next(r for r in oa_result if r.model_or_meter == "gpt-4o")
    assert gpt4o.variance_cause == "bypass_traffic" and gpt4o.variance_pct > 2

    saas_result = recon.reconcile("monthly_invoice", rated_by_key, saas)
    assert {r.variance_cause for r in saas_result} == {"not_routed"}  # never reported as bypass

    assert recon.chargeback_gate_passed([Decimal("1.5"), Decimal("1.2")]) is True
    assert recon.chargeback_gate_passed([Decimal("2.5"), Decimal("1.2")]) is False
    assert recon.chargeback_gate_passed([Decimal("1.2")]) is False
    assert compute_vllm_effective_rate_per_1m(
        Decimal("1200"), Decimal("200"), Decimal("300"), Decimal("300"), 100_000_000
    ) == Decimal("20.00")


# =============================================================== UAT-06 levers & workflow


@pytest.mark.uat("UAT-06")
def test_uat06_levers_detected_and_scored(events: list[NormalizedUsageEvent], rated_map: dict[str, RatedUsage]) -> None:
    opps = LeverDetectorEngine().detect_all(events, rated_map, window_days=Decimal("30"))
    levers = {o.lever_id for o in opps}
    assert {"L01", "L02", "L03", "L08", "L09", "L10", "L17"} <= levers, levers
    by_lever = {o.lever_id: o for o in opps}
    assert by_lever["L08"].app_id == "ticket-classifier"  # the pure retry uat-evt-014
    assert by_lever["L09"].use_case_id is None  # the truncated shadow call uat-evt-010
    assert by_lever["L10"].app_id == "agent-copilot"  # the abandoned stream uat-evt-009
    assert opps == sorted(opps, key=lambda o: o.priority_score, reverse=True)
    assert opps[0].priority_score == max(o.priority_score for o in opps)


@pytest.mark.uat("UAT-06")
def test_uat06_workflow_and_rejection_reason(
    events: list[NormalizedUsageEvent], rated_map: dict[str, RatedUsage]
) -> None:
    opps = LeverDetectorEngine().detect_all(events, rated_map, window_days=Decimal("30"))
    first, second = opps[0], opps[1]
    for status in ("approved", "in_progress", "realised", "validated"):
        transition_opportunity(first, status)
    assert first.status == "validated"
    with pytest.raises(ValueError, match="Invalid transition"):
        transition_opportunity(first, "approved")
    with pytest.raises(ValueError, match="Rejection reason is mandatory"):
        transition_opportunity(second, "rejected")
    transition_opportunity(second, "rejected", "Quality gate failed on eval set")
    assert second.status == "rejected"
    assert compute_realised_unit_saving(Decimal("0.19"), Decimal("0.11"), 14500) == Decimal("1160.00")


# =============================================================== UAT-07 budgets & FOCUS


@pytest.mark.uat("UAT-07")
def test_uat07_budget_alerts() -> None:
    def types(budget: str, spend: str, day: int = 10) -> set[str]:
        return {a.alert_type for a in evaluate_budget_alerts("s", "owner", Decimal(budget), Decimal(spend), day)}

    assert types("400", "392") == {"budget_threshold_80", "forecast_to_breach"}
    assert types("7500", "3800", day=15) == {"budget_threshold_50", "forecast_to_breach"}
    assert types("7500", "7600") == {"budget_threshold_100"}
    assert types("40", "24") == set()  # under the $25 noise floor


@pytest.mark.uat("UAT-07")
def test_uat07_focus_export(events: list[NormalizedUsageEvent], rated_map: dict[str, RatedUsage]) -> None:
    rows = build_focus_1_5_records(events, rated_map)
    assert rows and all(set(FOCUS_COLUMNS) <= r.keys() for r in rows)
    details = json.loads(rows[0]["SkuPriceDetails"])
    assert {"ModelDeveloper", "ModelId", "TokenDirection", "TokenCacheAction"} <= details.keys()
    total = sum((Decimal(r["EffectiveCost"]) for r in rows), Decimal("0"))
    assert total == sum((r.effective_cost_reporting for r in rated_map.values()), Decimal("0"))
    unpriced = [r for r in rows if r["x_PricingStatus"] == "unpriced"]
    assert {r["SkuId"].split(":")[2] for r in unpriced} >= {"gpt-6-preview"}


# =============================================================== UAT-08 PII


@pytest.mark.uat("UAT-08")
def test_uat08_pii_redaction_fail_closed() -> None:
    samples = json.loads((UAT_DATA / "pii_redaction_samples.json").read_text(encoding="utf-8"))
    redactor = PIIRedactor(use_presidio=False)
    r1 = redactor.redact(samples[0]["text"], "uat-tenant-salt", custom_terms=samples[0]["custom_terms"])
    assert r1.redaction_status == "redacted" and r1.redacted_text is not None
    for sensitive in (
        "ABCDE1234F",
        "2345 6789 0123",
        "HDFC0001234",
        "rajesh.uat@acme-uat.example",
        "9876543210",
        "BharatGoldLoan",
    ):
        assert sensitive not in r1.redacted_text
    assert r1.redacted_text.count("[PAN_1]") == 2
    assert r1.salted_hash is not None and "ABCDE1234F" not in r1.salted_hash

    r2 = redactor.redact(samples[1]["text"], "uat-tenant-salt")
    assert r2.redacted_text is not None
    assert "[CARD_1]" in r2.redacted_text
    assert "4111 1111 1111 1112" in r2.redacted_text  # fails Luhn: left untouched

    failed = redactor.redact(None, "uat-tenant-salt")  # type: ignore[arg-type]
    assert failed.redacted_text is None and failed.redaction_status == "dropped_fail_closed"


# =============================================================== UAT-09 SDK & unit economics


@pytest.mark.uat("UAT-09")
def test_uat09_sdk_headers_and_unit_costs(events: list[NormalizedUsageEvent], rated_map: dict[str, RatedUsage]) -> None:
    ctx = FinOpsContext(
        gateway_url="http://localhost:8081/v1",
        virtual_key="vk-uat-support-prod",
        use_case="uc-support-ticket",
        project="retail-support",
        prompt_id="support-reply",
        prompt_version="v14",
    )
    hdrs = ctx.headers(workflow_id="wf-uat-99", step="respond", session_id="sess-99", end_user="cust-99")
    assert hdrs["x-llm-use-case"] == "uc-support-ticket"
    version, trace_id, span_id, flags = hdrs["traceparent"].split("-")
    assert (version, len(trace_id), len(span_id), flags) == ("00", 32, 16, "01")

    outcomes = json.loads((UAT_DATA / "business_outcomes.json").read_text(encoding="utf-8"))

    def unit_cost(use_case: str) -> Decimal:
        spend = sum(
            (rated_map[e.event_id].effective_cost_reporting for e in events if e.use_case_id == use_case), Decimal("0")
        )
        return (spend / Decimal(outcomes[use_case]["units_completed"])).quantize(Decimal("0.000001"))

    # Hand-checked from the price books (as of 2026-12-31, v2 Anthropic book):
    # support = evt-001 0.0240 + 002 2.9120 + 003 2.9360 + 004 2.8640 + 007 3.5100 + 008 0.5787
    #           + 011/012 unpriced 0 + 013 (OTel, unpriced platform) 0 = 12.8247 over 14,500 tickets
    assert unit_cost("uc-support-ticket") == Decimal("0.000884")
    # KYC (Bedrock Sonnet) = 4.5M x 2.70 + 0.5M x 0.27 + 0.1M x 3.375 + 0.25M x 13.50 = 15.9975 over 3,200 files
    assert unit_cost("uc-nightly-kyc-extract") == Decimal("0.004999")


# =============================================================== UAT-10 end-to-end API


@pytest.mark.uat("UAT-10")
def test_uat10_end_to_end_api(
    raw_events: list[dict[str, Any]],
    events: list[NormalizedUsageEvent],
    price_books_and_fx: tuple[list[PriceBook], list[FXRate]],
    rated_map: dict[str, RatedUsage],
    registry: AllocationRegistry,
) -> None:
    """The whole control plane through its HTTP API: an administrator configures the
    tenant, the gateway's key ingests the UAT events, finance reads the dashboard,
    exports FOCUS, uploads invoices and runs the detectors."""
    from app.api.main import create_app
    from app.config import Settings
    from app.store.memory import MemoryStore

    admin_key, ingest_key = "uat-admin-key-0123456789abcdef", "uat-ingest-key-0123456789abcdef"
    store = MemoryStore()
    settings = Settings(
        default_tenant_id="org-bfsi-india",
        default_tenant_name="BharatFin (UAT)",
        reporting_currency="USD",
        bootstrap_admin_key=admin_key,
        bootstrap_ingest_key=ingest_key,
        use_price_catalogue=False,
    )
    client = TestClient(create_app(settings, store=store, clock=lambda: datetime(2026, 12, 31, 12, tzinfo=UTC)))
    admin, gateway = {"X-API-Key": admin_key}, {"X-API-Key": ingest_key}

    # Historical (bitemporal) price books are loaded as data; the API publishes new versions "now".
    pbs, fx = price_books_and_fx
    for pb in pbs:
        store.save_price_book(pb)
    for rate in fx:
        store.save_fx_rate(rate)

    # Administrator: accounts, applications, budget, and a finance user's key.
    for account, provider, platform in [
        ("pa-openai-main", "openai", "openai_direct"),
        ("pa-anthropic-main", "anthropic", "anthropic_direct"),
    ]:
        body = {"provider": provider, "platform": platform, "is_default_for_provider": True}
        assert client.put(f"/v1/config/provider-accounts/{account}", json=body, headers=admin).status_code == 200
    for app_id, node in registry.app_to_node.items():
        body = {"owner_node_id": node, "name": app_id}
        assert client.put(f"/v1/config/applications/{app_id}", json=body, headers=admin).status_code == 200
    budget = {"scope_type": "tenant", "scope_id": "org-bfsi-india", "owner": "cfo", "amount": "7500"}
    assert client.put("/v1/config/budgets/b-tenant", json=budget, headers=admin).status_code == 200
    finance_key = client.post("/v1/admin/api-keys", json={"name": "uat-cfo", "role": "finance"}, headers=admin)
    finance = {"X-API-Key": finance_key.json()["api_key"]}

    # Gateway: batch ingest, then a replay is acknowledged as a duplicate.
    results = client.post("/v1/events/ingest-batch", json=raw_events, headers=gateway).json()["results"]
    assert [r["status"] for r in results] == ["accepted"] * len(raw_events)
    replay = client.post("/v1/events/ingest", json=raw_events[0], headers=gateway).json()
    assert replay["duplicate"] is True
    assert client.get("/v1/dashboards/cfo", headers=gateway).status_code == 403

    # Finance: month-to-date dashboard equals the library-level rating of December's events.
    december = [rated_map[e.event_id] for e in events if e.ts_start.month == 12]
    kpis = client.get("/v1/dashboards/cfo", headers=finance).json()["kpis"]
    eff_dec = sum((r.effective_cost_reporting for r in december), Decimal("0"))
    assert Decimal(kpis["total_list_cost"]) == sum((r.list_cost_reporting for r in december), Decimal("0")).quantize(Q4)
    assert Decimal(kpis["total_effective_cost"]) == eff_dec.quantize(Q4)
    assert Decimal(kpis["total_effective_cost"]) < Decimal(kpis["total_list_cost"])
    assert kpis["event_count"] == len(december)

    # The year's spend report covers every event, February's included.
    year = client.get("/v1/reports/spend", params={"start": "2026-01-01", "end": "2026-12-31"}, headers=finance).json()[
        "rows"
    ]
    eff_total = sum((r.effective_cost_reporting for r in rated_map.values()), Decimal("0"))
    assert sum((Decimal(r["effective_cost"]) for r in year), Decimal("0")) == pytest.approx(
        eff_total, abs=Decimal("0.001")
    )
    assert sum(r["events"] for r in year) == len(rated_map)

    focus = client.get("/v1/exports/focus-1.5", params={"start": "2026-12-01"}, headers=finance).json()
    assert sum((Decimal(r["EffectiveCost"]) for r in focus), Decimal("0")) == eff_dec

    saas_csv = (UAT_DATA / "third_party_saas_invoices.csv").read_text(encoding="utf-8")
    upload = client.post(
        "/v1/invoices/upload", json={"provider_account_id": "pa-saas-vendors", "csv_text": saas_csv}, headers=finance
    ).json()
    assert upload["lines_imported"] == 3
    assert {r["cause"] for r in upload["reconciliation"]} == {"not_routed"}

    # Detectors over the month produce a positive savings pipeline, visible on the dashboard.
    assert client.post("/v1/optimisations/detect", params={"window_days": 31}, headers=finance).json()["changed"] > 0
    kpis = client.get("/v1/dashboards/cfo", headers=finance).json()["kpis"]
    assert Decimal(kpis["savings_pipeline_identified_monthly"]) > 0
    actions = [e["action"] for e in client.get("/v1/admin/audit-log", headers=admin).json()]
    assert {"optimisation.detect", "reconciliation.run", "api_key.create", "config.budget"} <= set(actions)


# =============================================================== UAT-11 tenant isolation


def _saas_client(clock: datetime) -> tuple[TestClient, Any]:
    from app.api.main import create_app
    from app.config import Settings
    from app.keyring import LocalKeyService
    from app.store.memory import MemoryStore

    store = MemoryStore()
    settings = Settings(
        default_tenant_id="org-operator",
        bootstrap_platform_key="uat-platform-key-0123456789abcdef",
        use_price_catalogue=False,
    )
    app = create_app(settings, store=store, key_service=LocalKeyService(b"u" * 32), clock=lambda: clock)
    return TestClient(app), store


@pytest.mark.uat("UAT-11")
def test_uat11_tenant_isolation_and_lifecycle(
    raw_events: list[dict[str, Any]], price_books_and_fx: tuple[list[PriceBook], list[FXRate]]
) -> None:
    """Two banks on one deployment: each sees only its own spend, keys, audit trail and
    hashing salt; one bank's key cannot reach the other's records by ID; offboarding
    and erasing one bank leaves the other untouched."""
    client, store = _saas_client(datetime(2026, 12, 31, 12, tzinfo=UTC))
    platform = {"X-API-Key": "uat-platform-key-0123456789abcdef"}
    admins: dict[str, dict[str, str]] = {}
    for bank in ("bank-alpha", "bank-beta"):
        body = {"tenant_id": bank, "name": bank.title(), "require_approval": False}
        created = client.post("/v1/platform/tenants", json=body, headers=platform)
        assert created.status_code == 201
        admins[bank] = {"X-API-Key": created.json()["admin_api_key"]}
    pbs, fx = price_books_and_fx
    for rate in fx:
        store.save_fx_rate(rate)

    def key(bank: str, role: str) -> dict[str, str]:
        made = client.post("/v1/admin/api-keys", json={"name": role, "role": role}, headers=admins[bank]).json()
        return {"X-API-Key": made["api_key"]}

    # Only bank-alpha's gateway sends traffic.
    gateway_a, gateway_b = key("bank-alpha", "ingest"), key("bank-beta", "ingest")
    # An event claiming the other bank is refused; the credential decides the tenant.
    spoofed = client.post(
        "/v1/events/ingest-batch", json=[{**raw_events[0], "tenant_id": "bank-beta"}], headers=gateway_a
    )
    assert spoofed.json()["results"][0]["status"] == "rejected"
    alpha_events = [{**e, "tenant_id": "bank-alpha"} for e in raw_events]
    results = client.post("/v1/events/ingest-batch", json=alpha_events, headers=gateway_a).json()["results"]
    assert all(r["status"] == "accepted" for r in results)
    period = {"start": "2026-01-01", "end": "2026-12-31"}
    spend_a = client.get("/v1/reports/spend", params=period, headers=admins["bank-alpha"]).json()["rows"]
    spend_b = client.get("/v1/reports/spend", params=period, headers=admins["bank-beta"]).json()["rows"]
    assert sum(r["events"] for r in spend_a) == len(raw_events) and spend_b == []

    # Each bank's gateway gets its own salt, so the same text hashes differently per bank.
    salt_a = client.get("/v1/gateway/credentials", headers=gateway_a).json()["tenant_hash_salt"]
    salt_b = client.get("/v1/gateway/credentials", headers=gateway_b).json()["tenant_hash_salt"]
    assert salt_a and salt_b and salt_a != salt_b

    # IDs from one bank are not found from the other.
    alpha_key_id = client.get("/v1/admin/api-keys", headers=admins["bank-alpha"]).json()[0]["key_id"]
    assert client.delete(f"/v1/admin/api-keys/{alpha_key_id}", headers=admins["bank-beta"]).status_code == 404
    log_b = client.get("/v1/admin/audit-log", headers=admins["bank-beta"]).json()
    assert all(e["tenant_id"] == "bank-beta" for e in log_b)
    assert client.get("/v1/dashboards/cfo", headers=platform).status_code == 403  # the operator sees no data

    # Offboard and erase bank-beta; bank-alpha is untouched and its chain still verifies.
    assert client.post("/v1/platform/tenants/bank-beta/offboard", headers=platform).status_code == 200
    assert client.get("/v1/me", headers=admins["bank-beta"]).status_code == 401
    erased = client.post(
        "/v1/platform/tenants/bank-beta/erase", json={"confirm_tenant_id": "bank-beta"}, headers=platform
    )
    assert erased.json()["status"] == "erased"
    assert store.active_tenant_key("bank-beta") is None  # crypto-shredded: its secrets can never be read again
    spend_a_after = client.get("/v1/reports/spend", params=period, headers=admins["bank-alpha"]).json()["rows"]
    assert spend_a_after == spend_a
    assert client.get("/v1/audit/verify", headers=admins["bank-alpha"]).json()["ok"] is True


# =============================================================== UAT-15 authorisation and maker-checker


@pytest.mark.uat("UAT-15")
def test_uat15_roles_maker_checker_and_audit_evidence() -> None:
    """Least privilege by role; price book changes need a second person; every change
    lands in a hash-chained audit log that an auditor can verify and export."""
    client, _ = _saas_client(datetime(2026, 12, 31, 12, tzinfo=UTC))
    platform = {"X-API-Key": "uat-platform-key-0123456789abcdef"}
    body = {"tenant_id": "bank-gamma", "name": "Bank Gamma", "require_approval": True}
    admin = {"X-API-Key": client.post("/v1/platform/tenants", json=body, headers=platform).json()["admin_api_key"]}

    def key(role: str) -> dict[str, str]:
        made = client.post("/v1/admin/api-keys", json={"name": role, "role": role}, headers=admin)
        return {"X-API-Key": made.json()["api_key"]}

    def person_key(role: str, owner: str) -> dict[str, str]:
        """Maker and checker are different people: the operator issues each a key."""
        made = client.post(
            "/v1/platform/tenants/bank-gamma/api-keys",
            json={"name": owner.split("@", 1)[0], "role": role, "owner": owner},
            headers=platform,
        )
        return {"X-API-Key": made.json()["api_key"]}

    viewer, auditor = key("viewer"), key("auditor")
    maker = person_key("finance", "maker@bank-gamma.example.test")
    checker = person_key("finance", "checker@bank-gamma.example.test")
    book = {
        "price_book_id": "pb-anthropic-negotiated",
        "version": 1,
        "provider": "anthropic",
        "platform": "anthropic_direct",
        "effective_from": "2026-12-01T00:00:00Z",
        "rates": [{"model_version": "claude-opus-5-5", "token_class": "input_uncached",
                   "list_price": "15", "contracted_price": "12"}],
    }  # fmt: skip

    # Least privilege.
    assert client.post("/v1/price-books", json=book, headers=viewer).status_code == 403
    assert client.post("/v1/admin/api-keys", json={"name": "x", "role": "admin"}, headers=maker).status_code == 403
    assert client.get("/v1/admin/audit-log", headers=maker).status_code == 403

    # Maker-checker: nothing is published until a different person approves.
    pending = client.post("/v1/price-books", json=book, headers=maker)
    assert pending.status_code == 202
    rid = pending.json()["request_id"]
    tenant_books = lambda: [b for b in client.get("/v1/price-books", headers=viewer).json() if b["source"] == "tenant"]  # noqa: E731
    assert tenant_books() == []
    assert client.post(f"/v1/change-requests/{rid}/approve", headers=maker).status_code == 403
    assert client.post(f"/v1/change-requests/{rid}/approve", headers=viewer).status_code == 403
    assert (
        client.post(f"/v1/change-requests/{rid}/approve", json={"reason": "per contract"}, headers=checker).status_code
        == 200
    )
    assert [b["price_book_id"] for b in tenant_books()] == ["pb-anthropic-negotiated"]

    # The auditor verifies the chain and exports evidence, but cannot change anything.
    check = client.get("/v1/audit/verify", headers=auditor).json()
    assert check["ok"] is True
    pack = client.get("/v1/audit/evidence", params={"start": "2026-12-01", "end": "2026-12-31"}, headers=auditor).json()
    actions = [e["action"] for e in pack["audit_entries"]]
    assert {"change_request.create", "change_request.approve", "price_book.publish"} <= set(actions)
    approved = next(r for r in pack["change_requests"] if r["request_id"] == rid)
    assert approved["requested_by"] != approved["decided_by"]
    assert len(pack["manifest"]["sha256"]) == 64
    assert client.post("/v1/price-books", json={**book, "version": 2}, headers=auditor).status_code == 403
