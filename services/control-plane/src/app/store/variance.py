"""Month-end variance used by the chargeback gate."""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal

from app.reconciliation.engine import ReconciliationResult

# Lines on accounts the gateway never routes say nothing about metering accuracy.
EXCLUDED_CAUSES = {"not_routed"}


def monthly_variance_pcts(results: list[ReconciliationResult], months: int) -> list[Decimal]:
    """Absolute variance between rated and invoiced cost per invoice month, as a
    percentage of invoiced cost, for the most recent ``months`` months, oldest first.
    The latest reconciliation of each (account, month, meter) wins."""
    latest: dict[tuple[str, tuple[int, int], str], ReconciliationResult] = {}
    for r in results:
        if r.grain != "monthly_invoice" or r.variance_cause in EXCLUDED_CAUSES:
            continue
        latest[(r.provider_account_id, (r.period_end.year, r.period_end.month), r.model_or_meter)] = r
    rated: dict[tuple[int, int], Decimal] = defaultdict(Decimal)
    billed: dict[tuple[int, int], Decimal] = defaultdict(Decimal)
    for (_, month, _), r in latest.items():
        rated[month] += r.rated_cost
        billed[month] += r.provider_reported_cost
    out = []
    for month in sorted(billed)[-months:]:
        if billed[month] > 0:
            out.append((abs(billed[month] - rated[month]) / billed[month] * 100).quantize(Decimal("0.01")))
    return out
