"""Daily & Monthly Cost Reconciliation Engine (Blueprint §3.8 & §7.7).

- Daily: gateway-rated usage vs provider usage APIs at (provider_account, model, day) grain
  to detect bypass traffic, unpriced SKUs, or ingestion lag.
- Monthly: rated effective cost vs invoice lines / CUR 2.0 / BigQuery exports at the
  finest grain the bill supports (never fabricating per-request invoice matches).
- Chargeback Gate: moves from showback to chargeback only after two consecutive
  month-end closes reconcile within 2% variance.
- Lines for provider accounts that carry no gateway-routed traffic at all (for
  example third-party SaaS invoices) are reported as ``not_routed``, never as
  bypass traffic.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from app.metering.normalizer import NormalizedUsageEvent
from app.rating.engine import RatedUsage


@dataclass(frozen=True)
class ProviderAggregateCost:
    provider_account_id: str
    period_start: date
    period_end: date
    model_or_meter: str
    provider_reported_cost: Decimal
    credits_applied: Decimal = Decimal("0")
    tax_amount: Decimal = Decimal("0")
    # ISO 4217 code of the amounts; None means the provider account's billing currency.
    currency: str | None = None


@dataclass(frozen=True)
class ReconciliationResult:
    provider_account_id: str
    grain: str  # daily_api | monthly_invoice
    period_start: date
    period_end: date
    model_or_meter: str
    rated_cost: Decimal
    provider_reported_cost: Decimal
    variance_amount: Decimal
    variance_pct: Decimal
    variance_cause: str  # matched | bypass_traffic | not_routed | unpriced_sku | timing_lag | credits_or_tax | rounding
    status: str  # within_tolerance | open


class ReconciliationEngine:
    """Reconciles platform-rated usage against provider usage APIs and invoices."""

    def __init__(self, tolerance_pct: Decimal = Decimal("2.0")) -> None:
        self.tolerance_pct = tolerance_pct

    def reconcile(
        self,
        grain: str,
        rated_by_key: dict[tuple[str, str], Decimal],
        provider_lines: list[ProviderAggregateCost],
        unpriced_keys: set[tuple[str, str]] | None = None,
        routed_accounts: set[str] | None = None,
    ) -> list[ReconciliationResult]:
        """Compare provider lines with rated cost keyed by (provider_account_id, model_or_meter).

        ``routed_accounts`` lists accounts that carry gateway traffic. When omitted it is
        inferred from ``rated_by_key``. A line on an account outside it is ``not_routed``.
        """
        unpriced_keys = unpriced_keys or set()
        if routed_accounts is None:
            routed_accounts = {account for account, _ in rated_by_key}
        results: list[ReconciliationResult] = []
        seen_keys: set[tuple[str, str]] = set()

        for line in provider_lines:
            key = (line.provider_account_id, line.model_or_meter)
            seen_keys.add(key)
            rated = rated_by_key.get(key, Decimal("0"))
            billed = line.provider_reported_cost
            variance = billed - rated
            denom = billed if billed != 0 else (rated if rated != 0 else Decimal("1"))
            variance_pct = (abs(variance) / abs(denom)) * Decimal("100")

            if variance_pct <= self.tolerance_pct:
                cause = "matched"
                status = "within_tolerance"
            elif line.provider_account_id not in routed_accounts:
                cause = "not_routed"
                status = "open"
            elif key in unpriced_keys:
                cause = "unpriced_sku"
                status = "open"
            elif billed > rated:
                cause = "bypass_traffic"
                status = "open"
            elif line.credits_applied != 0 or line.tax_amount != 0:
                cause = "credits_or_tax"
                status = "open"
            else:
                cause = "timing_lag"
                status = "open"

            results.append(
                ReconciliationResult(
                    provider_account_id=line.provider_account_id,
                    grain=grain,
                    period_start=line.period_start,
                    period_end=line.period_end,
                    model_or_meter=line.model_or_meter,
                    rated_cost=rated,
                    provider_reported_cost=billed,
                    variance_amount=variance,
                    variance_pct=variance_pct.quantize(Decimal("0.01")),
                    variance_cause=cause,
                    status=status,
                )
            )

        # Rated spend the provider has not (yet) billed, on accounts these lines cover:
        # without a row it would silently drop out of the variance.
        periods: dict[str, tuple[date, date]] = {}
        for line in provider_lines:
            lo, hi = periods.get(line.provider_account_id, (line.period_start, line.period_end))
            periods[line.provider_account_id] = (min(lo, line.period_start), max(hi, line.period_end))
        for key, rated in sorted(rated_by_key.items()):
            account, model = key
            if key in seen_keys or account not in periods or rated == 0:
                continue
            start, end = periods[account]
            results.append(
                ReconciliationResult(
                    provider_account_id=account,
                    grain=grain,
                    period_start=start,
                    period_end=end,
                    model_or_meter=model,
                    rated_cost=rated,
                    provider_reported_cost=Decimal("0"),
                    variance_amount=-rated,
                    variance_pct=Decimal("100.00"),
                    variance_cause="timing_lag",
                    status="open",
                )
            )

        return results

    @staticmethod
    def chargeback_gate_passed(monthly_variances_pct: list[Decimal], max_pct: Decimal = Decimal("2.0")) -> bool:
        """Chargeback starts only after two consecutive month-end closes within 2%."""
        if len(monthly_variances_pct) < 2:
            return False
        return all(abs(v) <= max_pct for v in monthly_variances_pct[-2:])


def aggregate_rated_by_account_model(
    events: Iterable[NormalizedUsageEvent],
    rated_by_event: dict[str, RatedUsage],
    period_start: date,
    period_end: date,
    account_by_provider: dict[str, str] | None = None,
) -> tuple[dict[tuple[str, str], Decimal], set[tuple[str, str]]]:
    """Sum current effective cost by (provider_account_id, model_served) for events whose
    start date falls in [period_start, period_end].

    An event without ``provider_account_id`` is mapped through ``account_by_provider``
    (provider name -> account id); events that still have no account are skipped.
    Returns the totals and the set of keys that contain unpriced usage.
    """
    account_by_provider = account_by_provider or {}
    totals: dict[tuple[str, str], Decimal] = {}
    unpriced: set[tuple[str, str]] = set()
    for ev in events:
        if not (period_start <= ev.ts_start.date() <= period_end):
            continue
        account = ev.provider_account_id or account_by_provider.get(ev.provider)
        rated = rated_by_event.get(ev.event_id)
        if account is None or rated is None:
            continue
        key = (account, ev.model_served)
        totals[key] = totals.get(key, Decimal("0")) + rated.effective_cost_reporting
        if rated.is_unpriced:
            unpriced.add(key)
    return totals, unpriced
