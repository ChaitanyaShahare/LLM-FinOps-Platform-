"""Demo data: the worked examples from the Engineering Blueprint (Tables 13 and 23).

Loaded into the in-memory store when CONTROL_PLANE_DEMO_DATA=true, or into a database
with ``python -m app.cli seed-demo``. Not for production tenants.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from app.rating.engine import FXRate, PriceBook, PriceRate
from app.service import PricingCache, ingest, run_detectors
from app.store.base import Application, Budget, ProviderAccount, Store, Tenant, UseCase


def seed_demo(store: Store, tenant: Tenant, pricing: PricingCache, today: date | None = None) -> None:
    """Configuration, a negotiated Anthropic price book and four sample calls dated today."""
    tenant_id = tenant.tenant_id
    store.ensure_tenant(tenant)
    for app_id, node, name in [
        ("support-assistant", "team-ai-support", "Customer Support Assistant"),
        ("ticket-classifier", "team-ai-support", "Ticket Triage Classifier"),
        ("kyc-extractor", "team-credit-ai", "Nightly KYC Extractor"),
        ("agent-copilot", "team-credit-ai", "Underwriting Agent Copilot"),
    ]:
        store.save_application(Application(tenant_id, app_id, node, name))
    for uc, app_id, unit, batch in [
        ("uc-support-ticket", "support-assistant", "ticket_resolved", False),
        ("uc-ticket-triage", "ticket-classifier", "ticket_classified", False),
        ("uc-kyc-file", "kyc-extractor", "kyc_file_reviewed", True),
        ("uc-credit-memo", "agent-copilot", "memo_drafted", False),
    ]:
        store.save_use_case(UseCase(tenant_id, uc, app_id, uc, unit, batch))
    store.save_provider_account(ProviderAccount(tenant_id, "pa-anthropic-main", "anthropic", "anthropic_direct", True))
    store.save_budget(Budget("b-tenant", tenant_id, "tenant", tenant_id, "cfo@acme.example", Decimal("7500")))

    pb = PriceBook(
        price_book_id="pb-anthropic-2026",
        version=1,
        tenant_id=tenant_id,
        provider="anthropic",
        platform="anthropic_direct",
        pricing_currency="USD",
        effective_from=datetime(2026, 1, 1, tzinfo=UTC),
        effective_to=datetime(2099, 12, 31, tzinfo=UTC),
        recorded_at=datetime(2026, 1, 1, tzinfo=UTC),
        superseded_at=None,
        status="approved",
        approved_by="cfo@acme.example",
    )
    for sku, model, tclass, tier, lp, cp in [
        ("sku-f-in", "claude-opus-5-5", "input_uncached", "standard", "4.00", "3.52"),
        ("sku-f-cr", "claude-opus-5-5", "input_cache_read", "standard", "0.20", "0.176"),
        ("sku-f-cw", "claude-opus-5-5", "input_cache_write_5m", "standard", "5.00", "4.40"),
        ("sku-f-out", "claude-opus-5-5", "output", "standard", "20.00", "17.60"),
        ("sku-m-in", "claude-sonnet-5-5", "input_uncached", "standard", "2.00", "1.76"),
        ("sku-m-out", "claude-sonnet-5-5", "output", "standard", "10.00", "8.80"),
        ("sku-m-bin", "claude-sonnet-5-5", "input_uncached", "batch", "1.00", "0.88"),
        ("sku-m-bout", "claude-sonnet-5-5", "output", "batch", "5.00", "4.40"),
        ("sku-s-in", "claude-haiku-5-5", "input_uncached", "standard", "0.10", "0.088"),
        ("sku-s-out", "claude-haiku-5-5", "output", "standard", "0.50", "0.44"),
    ]:
        pb.add_rate(
            PriceRate(
                sku_id=sku,
                provider="anthropic",
                platform="anthropic_direct",
                model_version=model,
                token_class=tclass,
                service_tier=tier,
                region="global",
                list_price=Decimal(lp),
                contracted_price=Decimal(cp),
            )
        )

    for fx in [
        FXRate("fx-usd-inr", date(2026, 12, 1), "USD", "INR", "daily", Decimal("84.50")),
        FXRate("fx-usd-eur", date(2026, 12, 1), "USD", "EUR", "daily", Decimal("0.92")),
    ]:
        store.save_fx_rate(fx)
    store.save_price_book(pb)
    pricing.invalidate()

    day = today or datetime.now(UTC).date()
    payloads = [
        {
            "event_id": "evt-support-001",
            "tenant_id": tenant_id,
            "credential_id": "cred-support-prod",
            "app_id": "support-assistant",
            "environment": "prod",
            "use_case_id": "uc-support-ticket",
            "project_id": "retail-support",
            "provider": "anthropic",
            "platform": "anthropic_direct",
            "region": "ap-south-1",
            "model_requested": "claude-opus-5-5",
            "model_served": "claude-opus-5-5",
            "service_tier": "standard",
            "api_mode": "sync",
            "stream": True,
            "raw_usage": {
                "input_tokens": 2000,
                "cache_read_input_tokens": 30000,
                "cache_creation_input_tokens": 0,
                "output_tokens": 800,
            },
            "status": 200,
            "finish_reason": "end_turn",
            "latency_ms": {"total": 3100, "ttft": 520, "gateway_overhead": 3},
            "prefix_hash": "h:support-v14",
            "prompt_id": "support-reply",
            "prompt_version": "14",
            "context_window": 200000,
            "ts_start": _at(day, 9, 0, 0),
            "ts_end": _at(day, 9, 0, 3),
        },
        {
            "event_id": "evt-triage-001",
            "tenant_id": tenant_id,
            "credential_id": "cred-triage-prod",
            "app_id": "ticket-classifier",
            "environment": "prod",
            "use_case_id": "uc-ticket-triage",
            "project_id": "retail-support",
            "provider": "anthropic",
            "platform": "anthropic_direct",
            "region": "ap-south-1",
            "model_requested": "claude-opus-5-5",
            "model_served": "claude-opus-5-5",
            "service_tier": "standard",
            "api_mode": "sync",
            "stream": False,
            "raw_usage": {"input_tokens": 2500, "output_tokens": 60},
            "status": 200,
            "finish_reason": "end_turn",
            "latency_ms": {"total": 1100, "ttft": None, "gateway_overhead": 2},
            "prefix_hash": "h:triage-v4",
            "prompt_id": "triage-classify",
            "prompt_version": "4",
            "context_window": 200000,
            "ts_start": _at(day, 9, 5, 0),
            "ts_end": _at(day, 9, 5, 1),
        },
        {
            "event_id": "evt-kyc-001",
            "tenant_id": tenant_id,
            "credential_id": "cred-kyc-prod",
            "app_id": "kyc-extractor",
            "environment": "prod",
            "use_case_id": "uc-kyc-file",
            "project_id": "credit-ops",
            "provider": "anthropic",
            "platform": "anthropic_direct",
            "region": "ap-south-1",
            "model_requested": "claude-sonnet-5-5",
            "model_served": "claude-sonnet-5-5",
            "service_tier": "standard",
            "api_mode": "sync",
            "stream": False,
            "raw_usage": {"input_tokens": 18000, "output_tokens": 1200},
            "status": 200,
            "finish_reason": "end_turn",
            "latency_ms": {"total": 4500, "ttft": None, "gateway_overhead": 3},
            "context_window": 200000,
            "ts_start": _at(day, 2, 0, 0),
            "ts_end": _at(day, 2, 0, 4),
        },
        {
            "event_id": "evt-dev-waste-001",
            "tenant_id": tenant_id,
            "credential_id": "cred-agent-dev",
            "app_id": "agent-copilot",
            "environment": "dev",
            "use_case_id": "uc-credit-memo",
            "project_id": "credit-ops",
            "provider": "anthropic",
            "platform": "anthropic_direct",
            "region": "ap-south-1",
            "model_requested": "claude-opus-5-5",
            "model_served": "claude-opus-5-5",
            "service_tier": "standard",
            "api_mode": "sync",
            "stream": True,
            "raw_usage": {"input_tokens": 4000, "output_tokens": 500},
            "status": 499,
            "client_disconnected": True,
            "attempt": 2,
            "billed_on_failure": True,
            "latency_ms": {"total": 2400, "ttft": 410, "gateway_overhead": 2},
            "context_window": 200000,
            "ts_start": _at(day, 10, 15, 0),
            "ts_end": _at(day, 10, 15, 2),
        },
    ]
    for payload in payloads:
        ingest(store, pricing, tenant, payload)
    run_detectors(store, tenant, datetime.combine(day, datetime.min.time(), UTC) + timedelta(days=1), window_days=1)


def _at(day: date, hour: int, minute: int, second: int) -> str:
    return datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=UTC).isoformat()
