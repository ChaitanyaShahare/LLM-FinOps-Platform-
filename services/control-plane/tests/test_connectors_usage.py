"""Connectors-first mode: provider usage reports recorded as usage events."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest
from app.allocation.engine import AllocationEngine, AllocationRegistry
from app.connectors.clients import AnthropicUsageClient, OpenAIUsageClient
from app.connectors.usage import (
    USAGE_SOURCE,
    UsageMapping,
    parse_anthropic_usage_report,
    parse_openai_usage_completions,
)
from app.optimisation.detectors import LeverDetectorEngine
from app.pricing.catalogue import default_catalogue
from app.service import PricingCache, ingest, reconcile_lines
from app.store.base import Application, ProviderAccount, Tenant
from app.store.memory import MemoryStore
from app.worker import GatewayRoutedAccountError, pull_all, pull_usage

DEC5 = int(datetime(2026, 12, 5, tzinfo=UTC).timestamp())
DAY = 86400
MAPPINGS = {
    "key_support": UsageMapping("support-assistant", "uc-support", "prod"),
    "proj_sandbox": UsageMapping("sandbox", None, "dev"),
    "wrkspc_ops": UsageMapping("ops-agent", "uc-ops", "prod"),
}


def openai_page(results: list[dict[str, Any]], start: int = DEC5) -> dict[str, Any]:
    return {"object": "page", "data": [{"start_time": start, "end_time": start + DAY, "results": results}]}


def anthropic_page(results: list[dict[str, Any]], day: str = "2026-12-05") -> dict[str, Any]:
    end = f"2026-12-{int(day[-2:]) + 1:02d}"
    return {"data": [{"starting_at": f"{day}T00:00:00Z", "ending_at": f"{end}T00:00:00Z", "results": results}]}


def test_openai_cached_tokens_are_a_subset_of_input() -> None:
    (p,) = parse_openai_usage_completions("t1", "pa-openai", openai_page([
        {"input_tokens": 1000, "input_cached_tokens": 600, "output_tokens": 50, "num_model_requests": 4,
         "api_key_id": "key_support", "project_id": "proj_x", "model": "gpt-4o", "batch": False},
    ]), MAPPINGS)  # fmt: skip
    assert p["usage"]["input_uncached"] == 400 and p["usage"]["input_cache_read"] == 600
    assert p["usage"]["output"] == 50 and p["usage"]["reasoning"] is None
    assert (p["app_id"], p["use_case_id"], p["environment"]) == ("support-assistant", "uc-support", "prod")
    assert p["usage_source"] == USAGE_SOURCE and p["credential_id"] == "provider-key:key_support"
    assert p["raw_usage"]["num_model_requests"] == 4  # verbatim evidence
    assert p["ts_start"] == "2026-12-05T00:00:00Z"


def test_openai_project_mapping_batch_tier_and_unmapped_keys() -> None:
    rows = parse_openai_usage_completions("t1", "pa-openai", openai_page([
        {"input_tokens": 10, "output_tokens": 5, "api_key_id": "key_unknown", "project_id": "proj_sandbox",
         "model": "gpt-4o", "batch": True},
        {"input_tokens": 10, "output_tokens": 5, "api_key_id": "key_shadow", "project_id": None, "model": "gpt-4o"},
        {"input_tokens": 0, "output_tokens": 0, "api_key_id": "key_idle", "model": "gpt-4o"},
    ]), MAPPINGS)  # fmt: skip
    batch, shadow = rows  # an empty bucket is skipped
    assert batch["app_id"] == "sandbox" and batch["environment"] == "dev"
    assert (batch["api_mode"], batch["service_tier"]) == ("batch", "batch")
    assert shadow["app_id"] is None and shadow["credential_id"] == "provider-key:key_shadow"


def test_anthropic_classes_are_additive_and_split_by_ttl() -> None:
    (p,) = parse_anthropic_usage_report("t1", "pa-anthropic", anthropic_page([
        {"uncached_input_tokens": 2000, "cache_read_input_tokens": 30000,
         "cache_creation": {"ephemeral_5m_input_tokens": 700, "ephemeral_1h_input_tokens": 300},
         "output_tokens": 800, "server_tool_use": {"web_search_requests": 3},
         "api_key_id": None, "workspace_id": "wrkspc_ops", "model": "claude-sonnet-5-5", "service_tier": "standard"},
    ]), MAPPINGS)  # fmt: skip
    u = p["usage"]
    assert (u["input_uncached"], u["input_cache_read"], u["input_cache_write_5m"], u["input_cache_write_1h"]) == (
        2000,
        30000,
        700,
        300,
    )
    assert u["non_token_units"] == {"web_search_calls": 3.0}
    assert p["app_id"] == "ops-agent" and p["credential_id"] == "provider-key:wrkspc_ops"


def test_event_ids_are_stable_so_a_re_pull_is_a_duplicate() -> None:
    row = {"input_tokens": 10, "output_tokens": 5, "api_key_id": "key_support", "model": "gpt-4o"}
    first = parse_openai_usage_completions("t1", "pa-openai", openai_page([row]), MAPPINGS)
    again = parse_openai_usage_completions("t1", "pa-openai", openai_page([dict(row)]), MAPPINGS)
    next_day = parse_openai_usage_completions("t1", "pa-openai", openai_page([row], DEC5 + DAY), MAPPINGS)
    assert first[0]["event_id"] == again[0]["event_id"] != next_day[0]["event_id"]


class FakeUsageClient:
    source = "openai_usage"
    provider = "openai"

    def __init__(self, account: str, payloads: list[dict[str, Any]]) -> None:
        self.provider_account_id = account
        self.payloads = payloads
        self.calls: list[tuple[date, date]] = []

    def fetch_usage(self, tenant_id: str, start: date, end_exclusive: date) -> list[dict[str, Any]]:
        self.calls.append((start, end_exclusive))
        return self.payloads


@pytest.fixture
def store_tenant() -> tuple[MemoryStore, Tenant]:
    store, tenant = MemoryStore(), Tenant("t1", "T")
    store.ensure_tenant(tenant)
    store.save_application(Application("t1", "support-assistant", "team-support", "Support"))
    store.save_provider_account(ProviderAccount("t1", "pa-openai", "openai", "openai_direct", False))
    return store, tenant


def test_worker_ingests_usage_rates_it_and_reconciles_against_cost(store_tenant: tuple[MemoryStore, Tenant]) -> None:
    store, tenant = store_tenant
    payloads = parse_openai_usage_completions("t1", "pa-openai", openai_page([
        {"input_tokens": 1_000_000, "input_cached_tokens": 0, "output_tokens": 100_000, "num_model_requests": 900,
         "api_key_id": "key_support", "model": "gpt-4o"},
    ]), MAPPINGS)  # fmt: skip
    client = FakeUsageClient("pa-openai", payloads)
    pricing = PricingCache(store, default_catalogue())
    assert pull_usage(store, pricing, tenant, client, date(2026, 12, 10)) == 1
    assert pull_usage(store, pricing, tenant, client, date(2026, 12, 11)) == 0  # re-read days are duplicates
    ((event, rated),) = store.rated_events("t1", datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 9, tzinfo=UTC))
    assert event.usage_source == USAGE_SOURCE and event.latency_total_ms is None and event.prefix_hash is None
    assert rated.effective_cost_reporting == Decimal("3.5")  # 1M x $2.50 + 100k x $10 (catalogue gpt-4o)
    # The provider's cost report for the same day now reconciles against the usage report.
    from app.reconciliation.engine import ProviderAggregateCost

    (result,) = reconcile_lines(
        store,
        "t1",
        [ProviderAggregateCost("pa-openai", date(2026, 12, 5), date(2026, 12, 5), "gpt-4o", Decimal("3.50"))],
        "openai_costs",
        "daily_api",
        "test",
    )
    assert result.variance_cause == "matched"


def test_usage_ingest_is_refused_on_the_gateway_account(store_tenant: tuple[MemoryStore, Tenant]) -> None:
    store, tenant = store_tenant
    store.save_provider_account(ProviderAccount("t1", "pa-gw", "openai", "openai_direct", True))
    client = FakeUsageClient("pa-gw", [])
    with pytest.raises(GatewayRoutedAccountError):
        pull_usage(store, PricingCache(store, default_catalogue()), tenant, client, date(2026, 12, 10))
    summary = pull_all(store, tenant, [], date(2026, 12, 10), [client])
    assert summary == {"openai_usage": -1} and client.calls == []


def test_allocation_labels_provider_key_attribution(store_tenant: tuple[MemoryStore, Tenant]) -> None:
    store, tenant = store_tenant
    pricing = PricingCache(store, default_catalogue())
    (mapped, shadow) = parse_openai_usage_completions("t1", "pa-openai", openai_page([
        {"input_tokens": 1000, "output_tokens": 100, "api_key_id": "key_support", "model": "gpt-4o"},
        {"input_tokens": 1000, "output_tokens": 100, "api_key_id": "key_shadow", "model": "gpt-4o"},
    ]), MAPPINGS)  # fmt: skip
    registry = AllocationRegistry({"support-assistant": "team-support"}, {}, {}, {}, {})
    engine = AllocationEngine()
    methods = []
    for payload in (mapped, shadow):
        r = ingest(store, pricing, tenant, payload)
        (alloc,) = engine.allocate_event(r.event, r.rated, registry)
        methods.append((alloc.org_node_id, alloc.allocation_method, alloc.is_direct_attributed))
    assert methods == [
        ("team-support", "provider_key_workspace", True),
        ("unallocated-pool", "unallocated_pool", False),
    ]
    assert "untagged" in r.event.data_quality_flags  # the unmapped key


def test_right_sizing_judges_aggregated_buckets_per_call(store_tenant: tuple[MemoryStore, Tenant]) -> None:
    store, tenant = store_tenant
    pricing = PricingCache(store, default_catalogue())
    payloads = parse_openai_usage_completions("t1", "pa-openai", openai_page([
        # 2,000 classification calls, 40 output tokens each: a right-sizing candidate.
        {"input_tokens": 3_000_000, "output_tokens": 80_000, "num_model_requests": 2000,
         "api_key_id": "key_support", "model": "gpt-4o"},
        # No request count (Anthropic-style bucket): never judged on per-call output.
        {"input_tokens": 3_000_000, "output_tokens": 80_000, "api_key_id": "key_shadow", "model": "gpt-4o"},
    ]), MAPPINGS)  # fmt: skip
    for payload in payloads:
        ingest(store, pricing, tenant, payload)
    pairs = store.rated_events("t1", datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 9, tzinfo=UTC))
    opps = LeverDetectorEngine().detect_all(
        [e for e, _ in pairs], {e.event_id: r for e, r in pairs}, window_days=Decimal(1)
    )
    (l03,) = [o for o in opps if o.lever_id == "L03"]
    assert l03.app_id == "support-assistant" and "2000 short-output" in l03.title


def test_usage_clients_call_the_usage_endpoints() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if "usage_report" in request.url.path:
            return httpx.Response(200, json={**anthropic_page([
                {"uncached_input_tokens": 5, "output_tokens": 1, "api_key_id": "k", "model": "claude-haiku-5-5"}]),
                "has_more": False})  # fmt: skip
        return httpx.Response(200, json={**openai_page([
            {"input_tokens": 5, "output_tokens": 1, "api_key_id": "key_support", "model": "gpt-4o"}]),
            "has_more": False})  # fmt: skip

    transport = httpx.MockTransport(handler)
    a = AnthropicUsageClient("sk-ant-admin-test", "pa-a", transport=transport)
    o = OpenAIUsageClient("sk-admin-test", "pa-o", transport=transport, mappings=MAPPINGS)
    (ap,) = a.fetch_usage("t1", date(2026, 12, 5), date(2026, 12, 6))
    (op,) = o.fetch_usage("t1", date(2026, 12, 5), date(2026, 12, 6))
    assert ap["provider"] == "anthropic" and op["app_id"] == "support-assistant"
    assert seen[0].url.path == "/v1/organizations/usage_report/messages"
    assert seen[0].url.params.get_list("group_by[]") == ["api_key_id", "workspace_id", "model", "service_tier"]
    assert seen[1].url.path == "/v1/organization/usage/completions"
    assert json.dumps(op)  # payloads are JSON (the worker could spool them)


def test_connector_secret_turns_on_usage_ingestion() -> None:
    from app.keyring import Keyring, LocalKeyService
    from app.worker import usage_connectors_for_tenant

    store = MemoryStore()
    store.ensure_tenant(Tenant("t-a", "A"))
    keyring = Keyring(store, LocalKeyService(b"k" * 32))
    keyring.provision("t-a")
    config = {
        "admin_key": "sk-a",
        "provider_account_id": "pa-a",
        "ingest_usage": True,
        "usage_mappings": {"key_1": {"app_id": "app-1", "environment": "prod"}},
    }
    keyring.put_secret("t-a", "connector:openai", json.dumps(config), "x")
    keyring.put_secret("t-a", "connector:anthropic", json.dumps({**config, "ingest_usage": False}), "x")
    (client,) = usage_connectors_for_tenant(keyring, "t-a")
    assert isinstance(client, OpenAIUsageClient) and client.mappings["key_1"] == UsageMapping("app-1", None, "prod")
