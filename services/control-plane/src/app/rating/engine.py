"""Bitemporal Rating & 4-Layer Cost Attribution Engine (FOCUS 1.5 aligned).

Implements Engineering Blueprint v1.0 (§3.1–§3.6):
- Separate metering from rating: usage events are immutable; re-rating creates
  a new versioned RatedUsage row per rating_run_id.
- Four cost layers: ListCost, ContractedCost, EffectiveCost, BilledCost.
- Bitemporal price books: valid time (effective_from/to) + transaction time
  (recorded_at/superseded_at) with Finance approval gate.
- High-precision Decimal arithmetic (10+ decimal places internally).
- Multi-currency conversion preserving original pricing currency & fx_rate_id.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal

from app.metering.normalizer import NormalizedUsageEvent

ONE_MILLION = Decimal("1000000")

TOKEN_CLASSES = ("input_uncached", "input_cache_read", "input_cache_write_5m", "input_cache_write_1h", "output")
# Billable usage that is not text tokens, with the unit its price is usually quoted in.
NON_TOKEN_UNITS = {
    "audio_input_tokens": "per_1m_tokens",
    "audio_output_tokens": "per_1m_tokens",
    "web_search_calls": "per_1k_units",
}
PRICED_CLASSES = TOKEN_CLASSES + tuple(NON_TOKEN_UNITS)
UNIT_DIVISORS = {"per_1m_tokens": ONE_MILLION, "per_1k_units": Decimal("1000"), "per_unit": Decimal("1")}
TEN_DECIMALS = Decimal("0.0000000001")


def _q10(val: Decimal) -> Decimal:
    return val.quantize(TEN_DECIMALS, rounding=ROUND_HALF_UP)


def _allocate_class_costs(
    priced_classes: list[tuple[str, int, Decimal, Decimal]],
    contract_factor: Decimal,
    fx_value: Decimal,
    list_total_reporting: Decimal,
    contracted_total_reporting: Decimal,
    effective_total_reporting: Decimal,
) -> tuple[ClassCost, ...]:
    """Per-class reporting costs, quantised, with the rounding residue put on the last
    class so that the classes always sum exactly to the event totals."""
    if not priced_classes:
        return ()
    out: list[ClassCost] = []
    sums = [Decimal("0"), Decimal("0"), Decimal("0")]
    for idx, (token_class, qty, class_list, class_contracted) in enumerate(priced_classes):
        if idx < len(priced_classes) - 1:
            values = [
                _q10(class_list * fx_value),
                _q10(class_contracted * fx_value),
                _q10(class_contracted * contract_factor * fx_value),
            ]
            sums = [s + v for s, v in zip(sums, values, strict=True)]
        else:
            values = [
                list_total_reporting - sums[0],
                contracted_total_reporting - sums[1],
                effective_total_reporting - sums[2],
            ]
        out.append(ClassCost(token_class, qty, values[0], values[1], values[2]))
    return tuple(out)


@dataclass(frozen=True)
class PriceRate:
    sku_id: str
    provider: str
    platform: str
    model_version: str
    token_class: str
    service_tier: str
    region: str
    list_price: Decimal  # per ``unit``: 1M tokens, 1k units (web searches) or one unit
    contracted_price: Decimal
    unit: str = "per_1m_tokens"

    @property
    def divisor(self) -> Decimal:
        return UNIT_DIVISORS[self.unit]


@dataclass
class PriceBook:
    price_book_id: str
    version: int
    tenant_id: str
    provider: str
    platform: str
    pricing_currency: str
    effective_from: datetime
    effective_to: datetime
    recorded_at: datetime
    superseded_at: datetime | None
    status: str  # draft | validated | approved | superseded
    approved_by: str | None
    rates: dict[tuple[str, str, str, str], PriceRate] = field(default_factory=dict)
    # Keyed by (model_version, token_class, service_tier, region) with fallback to region='global'

    def add_rate(self, rate: PriceRate) -> None:
        self.rates[(rate.model_version, rate.token_class, rate.service_tier, rate.region)] = rate

    def prices_model(self, model_version: str) -> bool:
        return any(key[0] == model_version for key in self.rates)

    def lookup(self, model_version: str, token_class: str, service_tier: str, region: str) -> PriceRate | None:
        return self.rates.get((model_version, token_class, service_tier, region)) or self.rates.get(
            (model_version, token_class, service_tier, "global")
        )


@dataclass(frozen=True)
class FXRate:
    fx_rate_id: str
    rate_date: date
    from_currency: str
    to_currency: str
    rate_type: str  # daily | month_end | budget
    rate: Decimal


@dataclass(frozen=True)
class ContractTerms:
    contract_id: str
    provider: str
    commitment_amount: Decimal = Decimal("0")
    commitment_uplift_ratio: Decimal = Decimal("0")  # e.g. shortfall amortization factor
    credit_offset_ratio: Decimal = Decimal("0")  # e.g. prepaid credit burn-down share


@dataclass(frozen=True)
class ClassCost:
    """Cost of one canonical token class within one event (FOCUS export grain)."""

    token_class: str
    quantity: int
    list_cost_reporting: Decimal
    contracted_cost_reporting: Decimal
    effective_cost_reporting: Decimal


@dataclass(frozen=True)
class RatedUsage:
    event_id: str
    rating_run_id: str
    tenant_id: str
    price_book_id: str
    price_book_version: int
    pricing_currency: str
    reporting_currency: str
    fx_rate_id: str | None
    list_cost: Decimal
    contracted_cost: Decimal
    effective_cost: Decimal
    # Blueprint Table 13 definition: cache_read x (list uncached rate - list cache-read rate),
    # in the PRICING currency. Kept for the golden fixture; dashboards use the field below.
    realised_cache_saving: Decimal
    list_cost_reporting: Decimal
    contracted_cost_reporting: Decimal
    effective_cost_reporting: Decimal
    is_unpriced: bool
    is_current: bool = True
    # Saving actually banked: contracted rates, contract factor applied, converted to the
    # REPORTING currency. Safe to sum across events and price books.
    realised_cache_saving_reporting: Decimal = Decimal("0")
    # Per-class costs in the reporting currency; they sum exactly to the event totals.
    class_costs: tuple[ClassCost, ...] = ()
    # True when no FX rate was available: pricing-currency costs are set, reporting
    # amounts are zero until the event is re-rated after the rate arrives.
    fx_missing: bool = False


@dataclass(frozen=True)
class RestatementDelta:
    event_id: str
    old_rating_run_id: str
    new_rating_run_id: str
    old_effective_cost_reporting: Decimal
    new_effective_cost_reporting: Decimal
    delta_reporting: Decimal


class RatingEngine:
    """Applies bitemporal price books, contracts, and FX rates to immutable usage events."""

    @staticmethod
    def _candidates(
        price_books: list[PriceBook],
        tenant_id: str,
        provider: str,
        platform: str,
        usage_ts: datetime,
        as_of_tx_time: datetime | None,
    ) -> list[PriceBook]:
        tx = as_of_tx_time or datetime.now(UTC)
        return [
            pb
            for pb in price_books
            if pb.tenant_id == tenant_id
            and pb.provider == provider
            and pb.platform == platform
            and pb.status in ("approved", "superseded")
            and pb.approved_by is not None
            and pb.effective_from <= usage_ts < pb.effective_to
            and pb.recorded_at <= tx
            and (pb.superseded_at is None or tx < pb.superseded_at)
        ]

    @staticmethod
    def book_chain(
        price_books: list[PriceBook],
        tenant_id: str,
        provider: str,
        platform: str,
        usage_ts: datetime,
        as_of_tx_time: datetime | None = None,
    ) -> list[PriceBook]:
        """Every book that may price an event, in lookup order: the current version of each
        tenant price book (newest first), then the public catalogue (version 0). A tenant
        may hold several negotiated books for one provider, each covering different models."""
        current: dict[str, PriceBook] = {}
        for pb in RatingEngine._candidates(price_books, tenant_id, provider, platform, usage_ts, as_of_tx_time):
            best = current.get(pb.price_book_id)
            if best is None or (pb.version, pb.recorded_at) > (best.version, best.recorded_at):
                current[pb.price_book_id] = pb
        tenant = sorted(
            (b for b in current.values() if b.version > 0), key=lambda b: (b.recorded_at, b.version), reverse=True
        )
        catalogue = sorted((b for b in current.values() if b.version == 0), key=lambda b: b.recorded_at, reverse=True)
        return tenant + catalogue

    @staticmethod
    def resolve_fx(
        fx_rates: list[FXRate],
        from_currency: str,
        to_currency: str,
        usage_date: date,
        rate_type: str = "daily",
    ) -> FXRate:
        if from_currency == to_currency:
            return FXRate(
                fx_rate_id=f"fx-identity-{from_currency}",
                rate_date=usage_date,
                from_currency=from_currency,
                to_currency=to_currency,
                rate_type=rate_type,
                rate=Decimal("1"),
            )
        matching = [
            r
            for r in fx_rates
            if r.from_currency == from_currency
            and r.to_currency == to_currency
            and r.rate_type == rate_type
            and r.rate_date <= usage_date
        ]
        if not matching:
            raise ValueError(f"Missing FX rate {from_currency}->{to_currency} ({rate_type}) on {usage_date}")
        matching.sort(key=lambda r: r.rate_date, reverse=True)
        return matching[0]

    def rate_event(
        self,
        event: NormalizedUsageEvent,
        price_books: list[PriceBook],
        fx_rates: list[FXRate],
        reporting_currency: str = "USD",
        fx_policy: str = "daily",
        contract: ContractTerms | None = None,
        rating_run_id: str = "run-001",
        as_of_tx_time: datetime | None = None,
    ) -> RatedUsage:
        chain = self.book_chain(
            price_books=price_books,
            tenant_id=event.tenant_id,
            provider=event.provider,
            platform=event.platform,
            usage_ts=event.ts_start,
            as_of_tx_time=as_of_tx_time,
        )
        # The primary book is the newest tenant book that lists the served model (else the
        # newest tenant book, else the catalogue). It fixes the pricing currency.
        pb = next((b for b in chain if b.version > 0 and b.prices_model(event.model_served)), None)
        if pb is None:
            pb = chain[0] if chain else None

        if pb is None:
            # Unknown / unpriced SKU never blocks ingestion: rate provisionally at 0 and flag
            return RatedUsage(
                event_id=event.event_id,
                rating_run_id=rating_run_id,
                tenant_id=event.tenant_id,
                price_book_id="unpriced",
                price_book_version=0,
                pricing_currency=reporting_currency,
                reporting_currency=reporting_currency,
                fx_rate_id=None,
                list_cost=Decimal("0"),
                contracted_cost=Decimal("0"),
                effective_cost=Decimal("0"),
                realised_cache_saving=Decimal("0"),
                list_cost_reporting=Decimal("0"),
                contracted_cost_reporting=Decimal("0"),
                effective_cost_reporting=Decimal("0"),
                is_unpriced=True,
            )

        tier = "batch" if event.api_mode == "batch" else event.service_tier
        # A book need not list every model or token class: anything the primary book does
        # not price falls back, rate by rate, to the other books of the chain (other tenant
        # books, then the public catalogue) in the same pricing currency.
        fallbacks = [b for b in chain if b is not pb and b.pricing_currency == pb.pricing_currency]
        used_primary = False
        first_fallback: PriceBook | None = None

        def lookup(token_class: str) -> PriceRate | None:
            nonlocal used_primary, first_fallback
            found = pb.lookup(event.model_served, token_class, tier, event.region)
            if found is not None:
                used_primary = True
                return found
            for book in fallbacks:
                found = book.lookup(event.model_served, token_class, tier, event.region)
                if found is not None:
                    first_fallback = first_fallback or book
                    return found
            return None

        class_quantities: list[tuple[str, Decimal | None]] = [
            (tc, Decimal(q) if q else None)
            for tc, q in (
                ("input_uncached", event.usage.input_uncached),
                ("input_cache_read", event.usage.input_cache_read),
                ("input_cache_write_5m", event.usage.input_cache_write_5m),
                ("input_cache_write_1h", event.usage.input_cache_write_1h),
                ("output", event.usage.output),
            )
        ]
        # Audio tokens and server tool calls (web search) are billed too; a unit with no
        # rate flags the event unpriced rather than silently costing nothing.
        class_quantities += [
            (unit_name, Decimal(str(q)))
            for unit_name, q in sorted(event.usage.non_token_units.items())
            if unit_name in NON_TOKEN_UNITS and q
        ]

        # Effective cost = contracted cost + amortized commitment uplift - credit consumption
        contract_factor = Decimal("1")
        if contract is not None:
            contract_factor = Decimal("1") + contract.commitment_uplift_ratio - contract.credit_offset_ratio

        list_total = Decimal("0")
        contracted_total = Decimal("0")
        unpriced = False
        priced_classes: list[tuple[str, int, Decimal, Decimal]] = []  # (class, qty, list, contracted)

        for token_class, qty in class_quantities:
            if not qty:
                continue
            rate = lookup(token_class)
            if rate is None:
                unpriced = True
                continue
            class_list = (qty * rate.list_price) / rate.divisor
            class_contracted = (qty * rate.contracted_price) / rate.divisor
            list_total += class_list
            contracted_total += class_contracted
            priced_classes.append((token_class, int(qty), class_list, class_contracted))

        effective_total = contracted_total * contract_factor

        # Realised cache saving (Blueprint Table 13): cache_read * (uncached - cache_read list rate) / 1M
        realised_cache_saving = Decimal("0")
        banked_cache_saving = Decimal("0")
        if event.usage.input_cache_read:
            in_rate = lookup("input_uncached")
            cr_rate = lookup("input_cache_read")
            if in_rate and cr_rate:
                cache_read = Decimal(event.usage.input_cache_read)
                realised_cache_saving = (cache_read * (in_rate.list_price - cr_rate.list_price)) / ONE_MILLION
                banked_cache_saving = (
                    cache_read * (in_rate.contracted_price - cr_rate.contracted_price) / ONE_MILLION
                ) * contract_factor

        fx_missing = False
        try:
            fx = self.resolve_fx(
                fx_rates=fx_rates,
                from_currency=pb.pricing_currency,
                to_currency=reporting_currency,
                usage_date=event.ts_start.date(),
                rate_type=fx_policy,
            )
            fx_rate_id: str | None = fx.fx_rate_id
            fx_value = fx.rate
        except ValueError:
            # A missing FX rate must never block ingestion: keep pricing-currency costs,
            # zero the reporting amounts, and flag the row for re-rating.
            fx_missing = True
            fx_rate_id = None
            fx_value = Decimal("0")

        class_costs = _allocate_class_costs(
            priced_classes,
            contract_factor=contract_factor,
            fx_value=fx_value,
            list_total_reporting=_q10(list_total * fx_value),
            contracted_total_reporting=_q10(contracted_total * fx_value),
            effective_total_reporting=_q10(effective_total * fx_value),
        )

        # Record the book that priced the event: the primary, unless only fallbacks did.
        source = first_fallback if (first_fallback is not None and not used_primary) else pb
        return RatedUsage(
            event_id=event.event_id,
            rating_run_id=rating_run_id,
            tenant_id=event.tenant_id,
            price_book_id=source.price_book_id,
            price_book_version=source.version,
            pricing_currency=pb.pricing_currency,
            reporting_currency=reporting_currency,
            fx_rate_id=fx_rate_id,
            list_cost=_q10(list_total),
            contracted_cost=_q10(contracted_total),
            effective_cost=_q10(effective_total),
            realised_cache_saving=_q10(realised_cache_saving),
            list_cost_reporting=_q10(list_total * fx_value),
            contracted_cost_reporting=_q10(contracted_total * fx_value),
            effective_cost_reporting=_q10(effective_total * fx_value),
            is_unpriced=unpriced,
            realised_cache_saving_reporting=_q10(banked_cache_saving * fx_value),
            class_costs=class_costs,
            fx_missing=fx_missing,
        )

    def re_rate_period(
        self,
        events: list[NormalizedUsageEvent],
        prior_rated: dict[str, RatedUsage],
        price_books: list[PriceBook],
        fx_rates: list[FXRate],
        reporting_currency: str = "USD",
        fx_policy: str = "daily",
        contract: ContractTerms | None = None,
        new_rating_run_id: str = "run-restatement",
        as_of_tx_time: datetime | None = None,
    ) -> tuple[list[RatedUsage], list[RestatementDelta]]:
        """Re-rate historical usage without mutating usage events; emits restatement deltas."""
        new_results: list[RatedUsage] = []
        deltas: list[RestatementDelta] = []
        for ev in events:
            updated = self.rate_event(
                event=ev,
                price_books=price_books,
                fx_rates=fx_rates,
                reporting_currency=reporting_currency,
                fx_policy=fx_policy,
                contract=contract,
                rating_run_id=new_rating_run_id,
                as_of_tx_time=as_of_tx_time,
            )
            new_results.append(updated)
            old = prior_rated.get(ev.event_id)
            if old and old.effective_cost_reporting != updated.effective_cost_reporting:
                deltas.append(
                    RestatementDelta(
                        event_id=ev.event_id,
                        old_rating_run_id=old.rating_run_id,
                        new_rating_run_id=new_rating_run_id,
                        old_effective_cost_reporting=old.effective_cost_reporting,
                        new_effective_cost_reporting=updated.effective_cost_reporting,
                        delta_reporting=_q10(updated.effective_cost_reporting - old.effective_cost_reporting),
                    )
                )
        return new_results, deltas
