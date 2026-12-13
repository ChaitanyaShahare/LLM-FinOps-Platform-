"""The public list-price catalogue: the shipped file is valid, malformed files are
rejected, and a tenant's own price book always wins over the catalogue."""

from __future__ import annotations

import copy
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
import yaml
from app.metering.normalizer import normalize_gateway_payload
from app.pricing.catalogue import DEFAULT_PATH, CatalogueError, default_catalogue, parse_catalogue
from app.rating.engine import PriceBook, PriceRate
from app.service import PricingCache, rate
from app.store.base import Tenant
from app.store.memory import MemoryStore


def _raw() -> dict[str, Any]:
    return yaml.safe_load(DEFAULT_PATH.read_text(encoding="utf-8"))


def test_shipped_catalogue_is_valid() -> None:
    cat = default_catalogue()
    assert cat.currency == "USD" and cat.version
    providers = {(b.provider, b.platform) for b in cat.blocks}
    assert {("anthropic", "anthropic_direct"), ("openai", "openai_direct")} <= providers
    for block in cat.blocks:
        assert block.source_url.startswith("https://")
        assert block.verified_on <= datetime.now(UTC).date()


def test_every_model_has_standard_input_and_output() -> None:
    for book in default_catalogue().price_books("t1"):
        models = {r.model_version for r in book.rates.values()}
        for model in models:
            assert book.lookup(model, "input_uncached", "standard", "global") is not None, model
            assert book.lookup(model, "output", "standard", "global") is not None, model


def _mutate(path: list[Any], value: Any) -> dict[str, Any]:
    data = copy.deepcopy(_raw())
    target = data
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    return data


@pytest.mark.parametrize(
    ("path", "value", "message"),
    [
        (["blocks", 0, "source_url"], "http://example.com", "https"),
        (["blocks", 0, "models", "claude-opus-5-5", "standard", "output"], 20, "quoted strings"),
        (["blocks", 0, "models", "claude-opus-5-5", "standard", "output"], "-1", "negative"),
        (["blocks", 0, "models", "claude-opus-5-5", "standard", "input_cache_read"], "99", "cache read"),
        (["blocks", 0, "models", "claude-opus-5-5", "turbo"], {"output": "1"}, "unknown tier"),
        (["blocks", 0, "models", "claude-opus-5-5", "standard", "thinking"], "1", "unknown token class"),
        (["blocks", 0, "models", "claude-opus-5-5"], {"batch": {"output": "1"}}, "standard tier"),
    ],
)
def test_malformed_catalogue_is_rejected(path: list[Any], value: Any, message: str) -> None:
    with pytest.raises(CatalogueError, match=message):
        parse_catalogue(_mutate(path, value))


def test_duplicate_blocks_are_rejected() -> None:
    data = _raw()
    data["blocks"].append(copy.deepcopy(data["blocks"][0]))
    with pytest.raises(CatalogueError, match="duplicate"):
        parse_catalogue(data)


def _event(model: str) -> Any:
    return normalize_gateway_payload(
        {
            "event_id": "e1",
            "tenant_id": "t1",
            "provider": "anthropic",
            "platform": "anthropic_direct",
            "model_served": model,
            "raw_usage": {"input_tokens": 1_000_000, "output_tokens": 0},
            "ts_start": "2026-12-01T00:00:00Z",
            "ts_end": "2026-12-01T00:00:01Z",
        }
    )


def test_tenant_price_book_overrides_catalogue() -> None:
    store, tenant = MemoryStore(), Tenant("t1", "T")
    pricing = PricingCache(store, default_catalogue())
    catalogue_price = (
        default_catalogue().price_books("t1")[0].lookup("claude-opus-5-5", "input_uncached", "standard", "global")
    )
    assert catalogue_price is not None
    by_catalogue = rate(pricing, tenant, _event("claude-opus-5-5"))
    assert by_catalogue.price_book_id == "catalogue:anthropic:anthropic_direct"
    assert by_catalogue.effective_cost_reporting == catalogue_price.list_price

    contract = PriceBook(
        "pb-contract", 1, "t1", "anthropic", "anthropic_direct", "USD",
        datetime(2026, 1, 1, tzinfo=UTC), datetime(9999, 12, 31, tzinfo=UTC), datetime(2026, 1, 1, tzinfo=UTC),
        None, "approved", "finance",
    )  # fmt: skip
    contract.add_rate(
        PriceRate(
            "s1",
            "anthropic",
            "anthropic_direct",
            "claude-opus-5-5",
            "input_uncached",
            "standard",
            "global",
            catalogue_price.list_price,
            Decimal("1.23"),
        )
    )
    store.save_price_book(contract)
    pricing.invalidate()
    by_contract = rate(pricing, tenant, _event("claude-opus-5-5"))
    assert by_contract.price_book_id == "pb-contract"
    assert by_contract.effective_cost_reporting == Decimal("1.23")
    # A model the tenant book does not list falls back to the catalogue, rate by rate.
    haiku = rate(pricing, tenant, _event("claude-haiku-5-5"))
    assert not haiku.is_unpriced
    assert haiku.price_book_id == "catalogue:anthropic:anthropic_direct"


def test_catalogue_fills_token_classes_missing_from_a_tenant_book() -> None:
    store, tenant = MemoryStore(), Tenant("t1", "T")
    pricing = PricingCache(store, default_catalogue())
    catalogue = default_catalogue().price_books("t1")[0]
    out_rate = catalogue.lookup("claude-opus-5-5", "output", "standard", "global")
    assert out_rate is not None
    contract = PriceBook(
        "pb-contract", 1, "t1", "anthropic", "anthropic_direct", "USD",
        datetime(2026, 1, 1, tzinfo=UTC), datetime(9999, 12, 31, tzinfo=UTC), datetime(2026, 1, 1, tzinfo=UTC),
        None, "approved", "finance",
    )  # fmt: skip
    contract.add_rate(
        PriceRate("s1", "anthropic", "anthropic_direct", "claude-opus-5-5", "input_uncached", "standard", "global",
                  Decimal("5"), Decimal("4"))
    )  # fmt: skip
    store.save_price_book(contract)
    event = normalize_gateway_payload(
        {
            "event_id": "e2",
            "tenant_id": "t1",
            "provider": "anthropic",
            "platform": "anthropic_direct",
            "model_served": "claude-opus-5-5",
            "raw_usage": {"input_tokens": 1_000_000, "output_tokens": 1_000_000},
            "ts_start": "2026-12-01T00:00:00Z",
            "ts_end": "2026-12-01T00:00:01Z",
        }
    )
    rated = rate(pricing, tenant, event)
    assert not rated.is_unpriced
    assert rated.price_book_id == "pb-contract"  # the tenant book priced part of the event
    # Input at the contracted rate, output from the catalogue (its contracted = list price).
    assert rated.effective_cost_reporting == Decimal("4") + out_rate.contracted_price


def test_no_catalogue_fallback_across_pricing_currencies() -> None:
    store, tenant = MemoryStore(), Tenant("t1", "T", reporting_currency="EUR")
    pricing = PricingCache(store, default_catalogue())
    contract = PriceBook(
        "pb-eur", 1, "t1", "anthropic", "anthropic_direct", "EUR",
        datetime(2026, 1, 1, tzinfo=UTC), datetime(9999, 12, 31, tzinfo=UTC), datetime(2026, 1, 1, tzinfo=UTC),
        None, "approved", "finance",
    )  # fmt: skip
    contract.add_rate(
        PriceRate("s1", "anthropic", "anthropic_direct", "claude-opus-5-5", "input_uncached", "standard", "global",
                  Decimal("5"), Decimal("4"))
    )  # fmt: skip
    store.save_price_book(contract)
    assert rate(pricing, tenant, _event("claude-haiku-5-5")).is_unpriced
