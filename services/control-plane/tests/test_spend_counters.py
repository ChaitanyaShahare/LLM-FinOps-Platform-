from __future__ import annotations

from decimal import Decimal

import fakeredis
from app.pricing.catalogue import default_catalogue
from app.service import PricingCache, ingest
from app.spend import ValkeySpendCounters, month_to_date_by_scope, spend_key
from app.store.base import Tenant
from app.store.memory import MemoryStore


def _event(i: int) -> dict:  # type: ignore[type-arg]
    return {
        "event_id": f"e{i}", "app_id": "app-1", "use_case_id": "uc-1", "credential_id": "cred-1",
        "provider": "anthropic", "platform": "anthropic_direct", "model_served": "claude-sonnet-5-5",
        "raw_usage": {"input_tokens": 1_000_000, "output_tokens": 0},
        "ts_start": "2026-12-05T10:00:00Z", "ts_end": "2026-12-05T10:00:01Z",
    }  # fmt: skip


def test_ingest_updates_counters_and_rebuild_reproduces_them() -> None:
    redis = fakeredis.FakeRedis()
    counters = ValkeySpendCounters(redis)
    store, tenant = MemoryStore(), Tenant("t1", "T")
    store.ensure_tenant(tenant)
    pricing = PricingCache(store, default_catalogue())
    for i in range(3):
        ingest(store, pricing, tenant, _event(i), counters)
    ingest(store, pricing, tenant, _event(0), counters)  # duplicate: not counted twice
    live = counters.get("t1", "2026-12", ["tenant", "application:app-1", "credential:cred-1"])
    assert live["tenant"] == live["application:app-1"] == Decimal("6")  # 3 x 1M input at $2

    redis.flushall()
    redis.set(spend_key("t1", "2026-12", "application:stale"), "99")
    from datetime import UTC, datetime

    pairs = store.rated_events("t1", datetime(2026, 12, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC))
    counters.replace_month("t1", "2026-12", month_to_date_by_scope(pairs))
    assert counters.get("t1", "2026-12", ["tenant", "use_case:uc-1", "application:stale"]) == {
        "tenant": Decimal("6"),
        "use_case:uc-1": Decimal("6"),
        "application:stale": Decimal("0"),
    }


def test_counter_outage_does_not_block_ingestion() -> None:
    class Down:
        def pipeline(self, transaction: bool = False) -> None:
            raise ConnectionError("valkey down")

    store, tenant = MemoryStore(), Tenant("t1", "T")
    store.ensure_tenant(tenant)
    result = ingest(store, PricingCache(store, default_catalogue()), tenant, _event(1), ValkeySpendCounters(Down()))
    assert result.duplicate is False
