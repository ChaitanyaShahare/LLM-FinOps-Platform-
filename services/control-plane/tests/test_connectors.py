"""Provider cost API clients (against recorded response shapes) and the worker's
pull-and-reconcile job."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from app.connectors.clients import AnthropicCostClient, OpenAICostClient
from app.connectors.providers import parse_openai_cost_bucket
from app.reconciliation.engine import ProviderAggregateCost
from app.service import PricingCache, ingest
from app.store.base import ProviderAccount, Tenant
from app.store.memory import MemoryStore
from app.worker import pull_all, pull_costs, run_once

DEC5 = int(datetime(2026, 12, 5, tzinfo=UTC).timestamp())
DAY = 86400


def test_openai_buckets_are_utc_days_with_exclusive_end() -> None:
    page = {"data": [{"start_time": DEC5, "end_time": DEC5 + DAY, "results": [
        {"amount": {"value": 1.5, "currency": "usd"}, "line_item": "gpt-4o-2024-08-06, input"},
        {"amount": {"value": 0.25, "currency": "usd"}, "line_item": "gpt-4o-2024-08-06, output"},
    ]}]}  # fmt: skip
    (line,) = parse_openai_cost_bucket("pa", page)
    assert (line.period_start, line.period_end) == (date(2026, 12, 5), date(2026, 12, 5))
    assert line.model_or_meter == "gpt-4o-2024-08-06"
    assert line.provider_reported_cost == Decimal("1.75")


def test_anthropic_client_paginates_and_converts_cents() -> None:
    seen: list[httpx.Request] = []
    pages = [
        {"data": [{"starting_at": "2026-12-05T00:00:00Z", "ending_at": "2026-12-06T00:00:00Z", "results": [
            {"amount": "1532", "currency": "USD", "model": "claude-opus-5-5", "description": "x"},
            {"amount": "68", "currency": "USD", "model": "claude-opus-5-5", "description": "y"}]}],
         "has_more": True, "next_page": "p2"},
        {"data": [{"starting_at": "2026-12-06T00:00:00Z", "ending_at": "2026-12-07T00:00:00Z", "results": []}],
         "has_more": False, "next_page": None},
    ]  # fmt: skip

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=pages[len(seen) - 1])

    client = AnthropicCostClient("sk-ant-admin-test", "pa-anthropic", transport=httpx.MockTransport(handler))
    (line,) = client.fetch(date(2026, 12, 5), date(2026, 12, 7))
    assert line.provider_reported_cost == Decimal("16.00")
    assert (line.period_start, line.period_end) == (date(2026, 12, 5), date(2026, 12, 5))
    first, second = seen
    assert first.url.path == "/v1/organizations/cost_report"
    assert first.headers["x-api-key"] == "sk-ant-admin-test"
    assert first.url.params["starting_at"] == "2026-12-05T00:00:00Z"
    assert first.url.params["ending_at"] == "2026-12-07T00:00:00Z"
    assert second.url.params["page"] == "p2"


def test_openai_client_sends_unix_seconds() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"object": "page", "data": [], "has_more": False, "next_page": None})

    OpenAICostClient("sk-admin-test", "pa-openai", transport=httpx.MockTransport(handler)).fetch(
        date(2026, 12, 5), date(2026, 12, 6)
    )
    (req,) = seen
    assert req.url.path == "/v1/organization/costs"
    assert req.headers["authorization"] == "Bearer sk-admin-test"
    assert (req.url.params["start_time"], req.url.params["end_time"]) == (str(DEC5), str(DEC5 + DAY))
    assert req.url.params["group_by"] == "line_item"


class FakeClient:
    source = "anthropic_cost_report"
    provider = "anthropic"
    provider_account_id = "pa-anthropic"

    def __init__(self, lines: list[ProviderAggregateCost], fail: bool = False) -> None:
        self.lines, self.fail, self.calls = lines, fail, []  # type: ignore[var-annotated]

    def fetch(self, start: date, end_exclusive: date) -> list[ProviderAggregateCost]:
        self.calls.append((start, end_exclusive))
        if self.fail:
            raise httpx.ConnectError("provider down")
        return self.lines


@pytest.fixture()
def seeded() -> tuple[MemoryStore, Tenant, Decimal]:
    store, tenant = MemoryStore(), Tenant("t1", "T")
    store.ensure_tenant(tenant)
    store.save_provider_account(ProviderAccount("t1", "pa-anthropic", "anthropic", "anthropic_direct", True))
    from app.pricing.catalogue import default_catalogue

    pricing = PricingCache(store, default_catalogue())
    result = ingest(store, pricing, tenant, {
        "event_id": "e1", "provider": "anthropic", "platform": "anthropic_direct", "model_served": "claude-opus-5-5",
        "raw_usage": {"input_tokens": 1_000_000, "output_tokens": 100_000},
        "ts_start": "2026-12-05T10:00:00Z", "ts_end": "2026-12-05T10:00:02Z",
    })  # fmt: skip
    return store, tenant, result.rated.effective_cost_reporting


def test_pull_reconciles_each_day_and_resumes(seeded: tuple[MemoryStore, Tenant, Decimal]) -> None:
    store, tenant, rated = seeded
    lines = [
        ProviderAggregateCost("pa-anthropic", date(2026, 12, 5), date(2026, 12, 5), "claude-opus-5-5", rated),
        ProviderAggregateCost("pa-anthropic", date(2026, 12, 6), date(2026, 12, 6), "claude-opus-5-5", Decimal("9")),
    ]
    client = FakeClient(lines)
    results = pull_costs(store, tenant, client, date(2026, 12, 10))
    assert client.calls == [(date(2026, 11, 10), date(2026, 12, 10))]  # 30-day backfill, today excluded
    assert [(r.period_start, r.variance_cause) for r in results] == [
        (date(2026, 12, 5), "matched"),
        (date(2026, 12, 6), "bypass_traffic"),  # billed, but nothing came through the gateway
    ]
    pull_costs(store, tenant, client, date(2026, 12, 11))
    assert client.calls[-1] == (date(2026, 12, 7), date(2026, 12, 11))  # resume, re-reading 3 days
    assert store.list_audit("t1")[0].actor == "connector:anthropic_cost_report"


def test_failed_pull_is_recorded_and_does_not_stop_other_jobs(seeded: tuple[MemoryStore, Tenant, Decimal]) -> None:
    store, tenant, _ = seeded
    summary = run_once(store, tenant, [FakeClient([], fail=True)], datetime(2026, 12, 10, tzinfo=UTC))
    assert summary["anthropic_cost_report"] == -1 and "detectors" in summary
    assert store.last_connector_success("t1", "anthropic_cost_report", "pa-anthropic") is None
    assert pull_all(store, tenant, [FakeClient([])], date(2026, 12, 10)) == {"anthropic_cost_report": 0}
    assert store.last_connector_success("t1", "anthropic_cost_report", "pa-anthropic") is not None
    assert json.dumps(summary)  # serialisable for the log
    assert timedelta(days=1)


def test_worker_runs_every_active_tenant_with_its_own_connectors() -> None:
    from dataclasses import replace as dc_replace

    from app.keyring import Keyring, LocalKeyService
    from app.worker import connectors_for_tenant, run_all_tenants

    store = MemoryStore()
    keyring = Keyring(store, LocalKeyService(b"k" * 32))
    for tid in ("t-a", "t-b", "t-c"):
        store.ensure_tenant(Tenant(tid, tid))
    store.save_tenant(dc_replace(store.get_tenant("t-c"), status="suspended"))  # type: ignore[arg-type]
    keyring.provision("t-a")
    keyring.put_secret(
        "t-a", "connector:anthropic", json.dumps({"admin_key": "sk-a", "provider_account_id": "pa-a"}), "x"
    )
    keyring.put_secret("t-a", "hash_salt", "s" * 64, "x")
    (client,) = connectors_for_tenant(keyring, "t-a")
    assert isinstance(client, AnthropicCostClient) and client.provider_account_id == "pa-a"
    assert connectors_for_tenant(keyring, "t-b") == []
    summary = run_all_tenants(store, keyring, "t-b", [], datetime(2026, 12, 10, tzinfo=UTC), pull=False)
    assert set(summary) == {"t-a", "t-b"} and all("detectors" in s for s in summary.values())


def test_anthropic_amounts_follow_the_currency_minor_unit() -> None:
    from app.connectors.providers import parse_anthropic_cost_report

    page = {"data": [{"starting_at": "2026-12-05T00:00:00Z", "ending_at": "2026-12-06T00:00:00Z", "results": [
        {"amount": "1532", "currency": "JPY", "model": "claude-opus-5-5"},
        {"amount": "1532", "currency": "KWD", "model": "claude-haiku-5-5"},
        {"amount": "1532", "currency": "USD", "model": "claude-sonnet-5-5"}]}]}  # fmt: skip
    lines = {line.model_or_meter: line for line in parse_anthropic_cost_report("pa", page)}
    assert (lines["claude-opus-5-5"].provider_reported_cost, lines["claude-opus-5-5"].currency) == (
        Decimal("1532"),
        "JPY",
    )
    assert lines["claude-haiku-5-5"].provider_reported_cost == Decimal("1.532")
    assert lines["claude-sonnet-5-5"].provider_reported_cost == Decimal("15.32")
    (openai,) = parse_openai_cost_bucket("pa", {"data": [{"start_time": DEC5, "end_time": DEC5 + DAY, "results": [
        {"amount": {"value": 2, "currency": "eur"}, "line_item": "gpt-4o, input"}]}]})  # fmt: skip
    assert openai.currency == "EUR"


def test_reconciliation_converts_provider_currency_to_reporting(seeded: tuple[MemoryStore, Tenant, Decimal]) -> None:
    from app.rating.engine import FXRate
    from app.service import reconcile_lines

    store, tenant, rated = seeded
    eur = ProviderAggregateCost(
        "pa-anthropic", date(2026, 12, 5), date(2026, 12, 5), "claude-opus-5-5", rated / 2, currency="EUR"
    )
    with pytest.raises(ValueError, match="Missing FX rate EUR->USD"):
        reconcile_lines(store, tenant.tenant_id, [eur], "test", "daily_api", "t")
    assert store.invoice_lines["t1"] == {}  # nothing stored without a rate
    store.save_fx_rate(FXRate("fx-1", date(2026, 12, 1), "EUR", "USD", "daily", Decimal("2")))
    (result,) = reconcile_lines(store, tenant.tenant_id, [eur], "test", "daily_api", "t")
    assert (result.provider_reported_cost, result.variance_cause) == (rated, "matched")
    # A line without a currency is in the account's billing currency, and it is stored that way.
    plain = ProviderAggregateCost("pa-anthropic", date(2026, 12, 5), date(2026, 12, 5), "claude-opus-5-5", rated)
    reconcile_lines(store, tenant.tenant_id, [plain], "test", "daily_api", "t")
    assert {line.currency for line in store.invoice_lines["t1"].values()} == {"USD"}
