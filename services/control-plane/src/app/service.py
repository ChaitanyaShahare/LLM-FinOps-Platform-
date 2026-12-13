"""Control-plane use cases, shared by the HTTP API and the background worker.

Functions here take a ``Store`` and a tenant and hold no state of their own, apart
from a short-lived cache of price books (see ``PricingCache``).
"""

from __future__ import annotations

import secrets
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol

from app.allocation.engine import allocate_amount
from app.governance.alerts_and_focus import SpendAlert, build_focus_1_5_records, evaluate_budget_alerts
from app.metering.normalizer import NormalizedUsageEvent, normalize_gateway_payload
from app.optimisation.detectors import LeverDetectorEngine, SavingsOpportunity, transition_opportunity
from app.pricing.catalogue import Catalogue
from app.rating.engine import FXRate, PriceBook, RatedUsage, RatingEngine
from app.reconciliation.engine import ProviderAggregateCost, ReconciliationEngine, ReconciliationResult
from app.store.base import AuditEntry, CostSummaryRow, RatingRun, Store, Tenant

RATING_ENGINE = RatingEngine()
RECON_ENGINE = ReconciliationEngine()
DETECTOR = LeverDetectorEngine()
ZERO = Decimal("0")


class SpendCounters(Protocol):
    """Running spend per scope and month, read by the gateway for budget enforcement."""

    def add(self, tenant_id: str, scopes: list[str], amount: Decimal, month: str) -> None: ...


def month_bounds(day: date) -> tuple[datetime, datetime]:
    start = datetime(day.year, day.month, 1, tzinfo=UTC)
    end = datetime(day.year + (day.month == 12), day.month % 12 + 1, 1, tzinfo=UTC)
    return start, end


# ------------------------------------------------------------------------- pricing


class PricingCache:
    """Price books and FX rates, cached briefly so ingestion does not query them per
    event. ``invalidate`` is called whenever an administrator changes prices."""

    def __init__(self, store: Store, catalogue: Catalogue | None, ttl_seconds: float = 30.0) -> None:
        self.store = store
        self.catalogue = catalogue
        self.ttl = ttl_seconds
        self._lock = threading.Lock()
        self._books: dict[str, tuple[float, list[PriceBook]]] = {}
        self._fx: tuple[float, list[FXRate]] | None = None

    def invalidate(self) -> None:
        with self._lock:
            self._books.clear()
            self._fx = None

    def price_books(self, tenant_id: str) -> list[PriceBook]:
        now = time.monotonic()
        with self._lock:
            hit = self._books.get(tenant_id)
            if hit and now - hit[0] < self.ttl:
                return hit[1]
        books = self.store.price_books(tenant_id)
        if self.catalogue is not None:
            books = books + self.catalogue.price_books(tenant_id)
        with self._lock:
            self._books[tenant_id] = (now, books)
        return books

    def fx_rates(self) -> list[FXRate]:
        now = time.monotonic()
        with self._lock:
            if self._fx and now - self._fx[0] < self.ttl:
                return self._fx[1]
        rates = self.store.fx_rates()
        with self._lock:
            self._fx = (now, rates)
        return rates


def rate(pricing: PricingCache, tenant: Tenant, event: NormalizedUsageEvent, **kwargs: Any) -> RatedUsage:
    return RATING_ENGINE.rate_event(
        event=event,
        price_books=pricing.price_books(tenant.tenant_id),
        fx_rates=pricing.fx_rates(),
        reporting_currency=tenant.reporting_currency,
        fx_policy=tenant.fx_policy,
        **kwargs,
    )


# ------------------------------------------------------------------------- ingestion


@dataclass(frozen=True)
class IngestResult:
    event: NormalizedUsageEvent
    rated: RatedUsage
    duplicate: bool


class TenantMismatchError(ValueError):
    pass


def ingest(
    store: Store,
    pricing: PricingCache,
    tenant: Tenant,
    payload: dict[str, Any],
    counters: SpendCounters | None = None,
) -> IngestResult:
    """Normalise, rate and store one gateway event. Idempotent on event_id.
    Raises TenantMismatchError if the payload names another tenant, and KeyError,
    ValueError or TypeError if it is malformed."""
    if payload.get("tenant_id", tenant.tenant_id) != tenant.tenant_id:
        raise TenantMismatchError("event tenant does not match the credential's tenant")
    payload = {**payload, "tenant_id": tenant.tenant_id}
    existing = store.get_ingested(tenant.tenant_id, str(payload.get("event_id")))
    if existing is not None:
        return IngestResult(existing[0], existing[1], duplicate=True)
    event = normalize_gateway_payload(payload)
    rated = rate(pricing, tenant, event)
    account = event.provider_account_id or store.account_by_provider(tenant.tenant_id).get(event.provider)
    if not store.ingest(event, rated, account):
        # Lost a race with a concurrent delivery of the same event.
        found = store.get_ingested(tenant.tenant_id, event.event_id)
        assert found is not None
        return IngestResult(found[0], found[1], duplicate=True)
    if counters is not None and rated.effective_cost_reporting > 0:
        scopes = ["tenant"]
        if event.app_id:
            scopes.append(f"application:{event.app_id}")
        if event.use_case_id:
            scopes.append(f"use_case:{event.use_case_id}")
        if event.credential_id:
            scopes.append(f"credential:{event.credential_id}")
        counters.add(tenant.tenant_id, scopes, rated.effective_cost_reporting, event.ts_start.strftime("%Y-%m"))
    return IngestResult(event, rated, duplicate=False)


# ------------------------------------------------------------------------- dashboard


@dataclass
class Totals:
    list_cost: Decimal = ZERO
    effective_cost: Decimal = ZERO
    cache_saving: Decimal = ZERO
    waste: Decimal = ZERO
    unpriced: int = 0
    fx_missing: int = 0
    events: int = 0
    direct: Decimal = ZERO
    unallocated: Decimal = ZERO
    by_scope: dict[str, Decimal] = field(default_factory=lambda: defaultdict(Decimal))


def summarise(rows: list[CostSummaryRow], store: Store, tenant_id: str) -> Totals:
    registry = store.allocation_registry(tenant_id)
    t = Totals()
    for r in rows:
        t.list_cost += r.list_cost
        t.effective_cost += r.effective_cost
        t.cache_saving += r.realised_cache_saving
        t.waste += r.waste_cost
        t.unpriced += r.unpriced_count
        t.fx_missing += r.fx_missing_count
        t.events += r.event_count
        for a in allocate_amount(r.app_id, r.provider, r.platform, r.effective_cost, registry):
            if a.is_direct_attributed:
                t.direct += a.amount
            if a.allocation_method == "unallocated_pool":
                t.unallocated += a.amount
        t.by_scope["tenant:"] += r.effective_cost
        if r.app_id:
            t.by_scope[f"application:{r.app_id}"] += r.effective_cost
        if r.use_case_id:
            t.by_scope[f"use_case:{r.use_case_id}"] += r.effective_cost
    return t


def budget_alerts(store: Store, tenant_id: str, totals: Totals, today: date) -> list[SpendAlert]:
    alerts: list[SpendAlert] = []
    for b in store.budgets(tenant_id):
        key = "tenant:" if b.scope_type == "tenant" else f"{b.scope_type}:{b.scope_id}"
        if b.scope_type == "credential":
            continue  # enforced by the gateway from its spend counters
        alerts.extend(
            evaluate_budget_alerts(
                scope=f"{b.scope_type}:{b.scope_id}",
                owner=b.owner,
                budget_amount=b.amount,
                mtd_spend=totals.by_scope.get(key, ZERO),
                days_elapsed=today.day,
            )
        )
    return alerts


def cfo_dashboard(store: Store, tenant: Tenant, today: date) -> dict[str, Any]:
    """Month-to-date KPIs from the daily cost aggregate."""
    start, end = month_bounds(today)
    totals = summarise(store.cost_summary(tenant.tenant_id, start, end), store, tenant.tenant_id)
    opps = store.list_opportunities(tenant.tenant_id)
    variances = store.monthly_variances(tenant.tenant_id, months=2)
    return {
        "reporting_currency": tenant.reporting_currency,
        "period_start": start.date().isoformat(),
        "period_end": (end - timedelta(days=1)).date().isoformat(),
        "totals": totals,
        "variances": variances,
        "chargeback_gate_passed": RECON_ENGINE.chargeback_gate_passed(variances),
        "pipeline_identified": sum(
            (o.est_monthly_saving_usd for o in opps if o.status in ("identified", "estimated")), ZERO
        ),
        "pipeline_validated": sum(
            (
                o.realised_monthly_saving_usd or o.est_monthly_saving_usd
                for o in opps
                if o.status in ("realised", "validated")
            ),
            ZERO,
        ),
        "alerts": budget_alerts(store, tenant.tenant_id, totals, today),
    }


# ------------------------------------------------------------------------- optimisation


def run_detectors(store: Store, tenant: Tenant, now: datetime, window_days: int = 7, max_events: int = 200_000) -> int:
    """Detect levers over the last ``window_days`` and refresh the savings register.
    Savings are 30-day run rates, so a short window is enough for steady traffic."""
    pairs = store.rated_events(tenant.tenant_id, now - timedelta(days=window_days), now, limit=max_events)
    if not pairs:
        return 0
    events = [e for e, _ in pairs]
    rated = {e.event_id: r for e, r in pairs}
    found = DETECTOR.detect_all(
        events,
        rated,
        window_days=Decimal(window_days),
        batch_eligible_use_cases=store.batch_eligible_use_cases(tenant.tenant_id),
    )
    return store.upsert_opportunities(tenant.tenant_id, found)


def transition(
    store: Store,
    tenant_id: str,
    opportunity_id: str,
    new_status: str,
    reason: str | None,
    actor: str,
    realised_monthly_saving: Decimal | None = None,
) -> SavingsOpportunity | None:
    """Apply a savings-register transition. Returns None if not found; raises
    ValueError for an invalid transition or a missing rejection reason."""
    opp = store.get_opportunity(tenant_id, opportunity_id)
    if opp is None:
        return None
    old = opp.status
    transition_opportunity(opp, new_status, reason, realised_monthly_saving)
    store.update_opportunity(opp)
    store.audit(
        AuditEntry(
            tenant_id,
            actor,
            "optimisation.transition",
            "optimisation_opportunity",
            opportunity_id,
            {
                "from": old,
                "to": opp.status,
                "rejection_reason": reason,
                "realised_monthly_saving_usd": realised_monthly_saving,
            },
        )
    )
    return opp


# ------------------------------------------------------------------------- re-rating


def rerate(
    store: Store,
    pricing: PricingCache,
    tenant: Tenant,
    start: datetime,
    end: datetime,
    actor: str,
    as_of: datetime | None = None,
) -> RatingRun:
    """Re-rate a period with the price books as known at ``as_of`` (default: now).
    Usage events are never changed; each event gets a new current rating and the run
    records the total restatement."""
    pricing.invalidate()
    run_id = f"rr-{datetime.now(UTC):%Y%m%d%H%M%S}-{secrets.token_hex(3)}"
    pairs = store.rated_events(tenant.tenant_id, start, end)
    new: list[RatedUsage] = []
    delta = ZERO
    for event, old in pairs:
        updated = rate(pricing, tenant, event, rating_run_id=run_id, as_of_tx_time=as_of)
        new.append(updated)
        delta += updated.effective_cost_reporting - old.effective_cost_reporting
    run = RatingRun(
        rating_run_id=run_id,
        tenant_id=tenant.tenant_id,
        reason="rerate",
        requested_by=actor,
        period_start=start,
        period_end=end,
        as_of_tx_time=as_of,
        events_rated=len(new),
        restated_delta=delta,
    )
    store.record_rerate(run, new)
    store.audit(
        AuditEntry(
            tenant.tenant_id,
            actor,
            "rating.rerate",
            "rating_run",
            run_id,
            {"events": len(new), "delta": str(delta), "start": start.isoformat(), "end": end.isoformat()},
        )  # fmt: skip
    )
    return run


# ------------------------------------------------------------------------- reconciliation


def rated_by_account_model(
    store: Store, tenant_id: str, period_start: date, period_end: date
) -> tuple[dict[tuple[str, str], Decimal], set[tuple[str, str]]]:
    """Rated cost by (billing account, model) for days in [period_start, period_end]."""
    rows = store.cost_summary(
        tenant_id,
        datetime(period_start.year, period_start.month, period_start.day, tzinfo=UTC),
        datetime(period_end.year, period_end.month, period_end.day, tzinfo=UTC) + timedelta(days=1),
    )
    totals: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    unpriced: set[tuple[str, str]] = set()
    for r in rows:
        if r.provider_account_id is None:
            continue
        key = (r.provider_account_id, r.model_served)
        totals[key] += r.effective_cost
        if r.unpriced_count:
            unpriced.add(key)
    return dict(totals), unpriced


def _in_currency(
    line: ProviderAggregateCost, currency: str, fx_rates: list[FXRate], policy: str
) -> ProviderAggregateCost:
    """The line with its amounts converted to ``currency`` at the rate for its last day."""
    if line.currency == currency:
        return line
    try:
        fx = RATING_ENGINE.resolve_fx(fx_rates, str(line.currency), currency, line.period_end, policy)
    except ValueError as exc:
        raise ValueError(f"{exc}: record the rate before reconciling {line.provider_account_id}") from exc
    return replace(
        line,
        provider_reported_cost=line.provider_reported_cost * fx.rate,
        credits_applied=line.credits_applied * fx.rate,
        tax_amount=line.tax_amount * fx.rate,
        currency=currency,
    )


def reconcile_lines(
    store: Store,
    tenant_id: str,
    lines: list[ProviderAggregateCost],
    source: str,
    grain: str,
    actor: str,
    connector_run_id: str | None = None,
) -> list[ReconciliationResult]:
    """Store provider cost lines and reconcile them against rated usage. Rated cost is in
    the tenant's reporting currency, so provider amounts in another currency are
    converted with the tenant's FX policy first. Raises ValueError if an FX rate is
    missing (nothing is stored then)."""
    if not lines:
        return []
    tenant = store.get_tenant(tenant_id)
    reporting = tenant.reporting_currency if tenant else "USD"
    fx_policy = tenant.fx_policy if tenant else "daily"
    billing = {a.provider_account_id: a.billing_currency for a in store.list_provider_accounts(tenant_id)}
    lines = [
        line if line.currency else replace(line, currency=billing.get(line.provider_account_id, "USD"))
        for line in lines
    ]
    fx_rates = store.fx_rates() if any(line.currency != reporting for line in lines) else []
    comparable = [_in_currency(line, reporting, fx_rates, fx_policy) for line in lines]
    store.save_invoice_lines(tenant_id, source, lines, connector_run_id)
    lines = comparable
    rated, unpriced = rated_by_account_model(
        store, tenant_id, min(line.period_start for line in lines), max(line.period_end for line in lines)
    )
    # Accounts that carry gateway traffic: those usage is billed to by default, plus any
    # with rated usage in the period. A day with no traffic on a routed account is
    # bypass traffic, not an unrouted (SaaS) account.
    routed = {a.provider_account_id for a in store.list_provider_accounts(tenant_id) if a.is_default_for_provider}
    routed |= {account for account, _ in rated}
    results = RECON_ENGINE.reconcile(
        grain=grain, rated_by_key=rated, provider_lines=lines, unpriced_keys=unpriced, routed_accounts=routed
    )
    store.save_reconciliation(tenant_id, results)
    store.audit(
        AuditEntry(
            tenant_id,
            actor,
            "reconciliation.run",
            "provider_account",
            lines[0].provider_account_id,
            {"source": source, "grain": grain, "lines": len(lines)},
        )  # fmt: skip
    )
    return results


# ------------------------------------------------------------------------- exports


def focus_rows(store: Store, tenant_id: str, start: datetime, end: datetime) -> list[dict[str, Any]]:
    pairs = store.rated_events(tenant_id, start, end)
    return build_focus_1_5_records([e for e, _ in pairs], {e.event_id: r for e, r in pairs})
