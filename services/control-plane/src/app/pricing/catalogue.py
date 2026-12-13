"""Public list-price catalogue: the fallback price book for small organisations.

The catalogue (``catalogue.yaml`` next to this module, or ``PRICE_CATALOGUE_FILE``)
becomes one approved price book per provider and platform, at version 0. The rating
engine prefers the highest version for a provider and platform, and falls back to the
catalogue rate by rate for whatever a tenant price book does not list.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from app.rating.engine import NON_TOKEN_UNITS, PRICED_CLASSES, PriceBook, PriceRate

DEFAULT_PATH = Path(__file__).resolve().parent / "catalogue.yaml"
TOKEN_CLASSES = PRICED_CLASSES  # text token classes, plus audio tokens and web searches (per 1k)
TIERS = ("standard", "batch")
CATALOGUE_APPROVER = "public-catalogue"
_EPOCH = datetime(2000, 1, 1, tzinfo=UTC)
_END = datetime(9999, 12, 31, tzinfo=UTC)


class CatalogueError(ValueError):
    pass


@dataclass(frozen=True)
class CatalogueBlock:
    provider: str
    platform: str
    source_url: str
    verified_on: date
    rates: tuple[tuple[str, str, str, Decimal], ...]  # (model, tier, token_class, price)


@dataclass(frozen=True)
class Catalogue:
    version: str
    currency: str
    blocks: tuple[CatalogueBlock, ...]

    def price_books(self, tenant_id: str) -> list[PriceBook]:
        books = []
        for block in self.blocks:
            book = PriceBook(
                price_book_id=f"catalogue:{block.provider}:{block.platform}",
                version=0,
                tenant_id=tenant_id,
                provider=block.provider,
                platform=block.platform,
                pricing_currency=self.currency,
                effective_from=_EPOCH,
                effective_to=_END,
                recorded_at=_EPOCH,
                superseded_at=None,
                status="approved",
                approved_by=CATALOGUE_APPROVER,
            )
            for model, tier, token_class, price in block.rates:
                book.add_rate(
                    PriceRate(
                        sku_id=f"catalogue:{self.version}:{model}:{tier}:{token_class}",
                        provider=block.provider,
                        platform=block.platform,
                        model_version=model,
                        token_class=token_class,
                        service_tier=tier,
                        region="global",
                        list_price=price,
                        contracted_price=price,
                        unit=NON_TOKEN_UNITS.get(token_class, "per_1m_tokens"),
                    )
                )
            books.append(book)
        return books


def _price(value: Any, where: str) -> Decimal:
    if not isinstance(value, str):
        raise CatalogueError(f"{where}: prices must be quoted strings, got {value!r}")
    try:
        price = Decimal(value)
    except InvalidOperation as exc:
        raise CatalogueError(f"{where}: {value!r} is not a number") from exc
    if price < 0:
        raise CatalogueError(f"{where}: negative price")
    return price


def parse_catalogue(data: dict[str, Any]) -> Catalogue:
    """Validate and parse catalogue data. Raises CatalogueError with the offending path."""
    for key in ("catalogue_version", "currency", "blocks"):
        if key not in data:
            raise CatalogueError(f"missing top-level key {key!r}")
    blocks = []
    seen: set[tuple[str, str]] = set()
    for i, raw in enumerate(data["blocks"]):
        where = f"blocks[{i}]"
        for key in ("provider", "platform", "source_url", "verified_on", "models"):
            if key not in raw:
                raise CatalogueError(f"{where}: missing {key!r}")
        if not str(raw["source_url"]).startswith("https://"):
            raise CatalogueError(f"{where}: source_url must be an https link")
        ident = (raw["provider"], raw["platform"])
        if ident in seen:
            raise CatalogueError(f"{where}: duplicate block for {ident}")
        seen.add(ident)
        rates = []
        for model, tiers in raw["models"].items():
            if "standard" not in tiers:
                raise CatalogueError(f"{where}.{model}: a standard tier is required")
            for tier, prices in tiers.items():
                if tier not in TIERS:
                    raise CatalogueError(f"{where}.{model}: unknown tier {tier!r}")
                for token_class, value in prices.items():
                    if token_class not in TOKEN_CLASSES:
                        raise CatalogueError(f"{where}.{model}.{tier}: unknown token class {token_class!r}")
                    rates.append((model, tier, token_class, _price(value, f"{where}.{model}.{tier}.{token_class}")))
            std = {tc: p for m, t, tc, p in rates if m == model and t == "standard"}
            for required in ("input_uncached", "output"):
                if required not in std:
                    raise CatalogueError(f"{where}.{model}: standard tier needs {required!r}")
            if "input_cache_read" in std and std["input_cache_read"] > std["input_uncached"]:
                raise CatalogueError(f"{where}.{model}: cache read costs more than uncached input")
        blocks.append(
            CatalogueBlock(
                provider=raw["provider"],
                platform=raw["platform"],
                source_url=raw["source_url"],
                verified_on=date.fromisoformat(str(raw["verified_on"])),
                rates=tuple(rates),
            )
        )
    return Catalogue(version=str(data["catalogue_version"]), currency=str(data["currency"]), blocks=tuple(blocks))


def load_catalogue(path: str | Path | None = None) -> Catalogue:
    target = Path(path or os.getenv("PRICE_CATALOGUE_FILE") or DEFAULT_PATH)
    return parse_catalogue(yaml.safe_load(target.read_text(encoding="utf-8")))


@lru_cache(maxsize=1)
def default_catalogue() -> Catalogue:
    return load_catalogue()
