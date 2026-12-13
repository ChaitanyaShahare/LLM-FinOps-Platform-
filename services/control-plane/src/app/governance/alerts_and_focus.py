"""Governance Alerts & FinOps FOCUS 1.5 Export Engine (Blueprint §3.1 & §7.3).

Implements:
- Budget threshold alerts (50%, 80%, 100%, plus forecast-to-breach)
- Velocity/runaway & daily anomaly alerts with minimum dollar noise threshold
- FOCUS 1.5 native AI Model Billing export (SkuPriceDetails JSON with
  ModelDeveloper, ModelId, TokenDirection, TokenCacheAction)
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from app.metering.normalizer import NormalizedUsageEvent
from app.rating.engine import RatedUsage


@dataclass(frozen=True)
class SpendAlert:
    alert_type: str
    severity: str  # info | warning | critical
    scope: str
    message: str
    dollar_impact: Decimal
    owner: str


def evaluate_budget_alerts(
    scope: str,
    owner: str,
    budget_amount: Decimal,
    mtd_spend: Decimal,
    days_elapsed: int,
    days_in_month: int = 30,
    min_dollar_threshold: Decimal = Decimal("25"),
) -> list[SpendAlert]:
    if budget_amount <= 0 or mtd_spend < min_dollar_threshold:
        return []
    alerts: list[SpendAlert] = []
    pct = (mtd_spend / budget_amount) * Decimal("100")
    if pct >= 100:
        alerts.append(
            SpendAlert(
                alert_type="budget_threshold_100",
                severity="critical",
                scope=scope,
                message=f"{scope} reached {pct:.1f}% of monthly budget (${mtd_spend:.2f} / ${budget_amount:.2f})",
                dollar_impact=mtd_spend - budget_amount,
                owner=owner,
            )
        )
    elif pct >= 80:
        alerts.append(
            SpendAlert(
                alert_type="budget_threshold_80",
                severity="warning",
                scope=scope,
                message=f"{scope} crossed 80% budget threshold ({pct:.1f}%)",
                dollar_impact=mtd_spend,
                owner=owner,
            )
        )
    elif pct >= 50:
        alerts.append(
            SpendAlert(
                alert_type="budget_threshold_50",
                severity="info",
                scope=scope,
                message=f"{scope} crossed 50% budget threshold ({pct:.1f}%)",
                dollar_impact=mtd_spend,
                owner=owner,
            )
        )

    if days_elapsed > 0:
        projected = (mtd_spend / Decimal(days_elapsed)) * Decimal(days_in_month)
        if projected > budget_amount and pct < 100:
            alerts.append(
                SpendAlert(
                    alert_type="forecast_to_breach",
                    severity="warning",
                    scope=scope,
                    message=f"{scope} projected to hit ${projected:.2f} vs ${budget_amount:.2f} budget",
                    dollar_impact=projected - budget_amount,
                    owner=owner,
                )
            )
    return alerts


def evaluate_daily_anomalies(
    scope: str,
    owner: str,
    daily_spend: list[tuple[date, Decimal]],
    baseline_days: int = 14,
    threshold_pct: Decimal = Decimal("30"),
    min_dollar_impact: Decimal = Decimal("25"),
) -> list[SpendAlert]:
    """Daily anomaly (Blueprint Table 38): a day's spend more than ``threshold_pct``
    above the mean of the ``baseline_days`` days before it, by at least
    ``min_dollar_impact``. ``daily_spend`` must have one entry per calendar day (zero
    for a day without spend); days without a full baseline are not judged."""
    series = sorted(daily_spend)
    alerts: list[SpendAlert] = []
    for i in range(baseline_days, len(series)):
        day, spend = series[i]
        baseline = sum((s for _, s in series[i - baseline_days : i]), Decimal("0")) / baseline_days
        excess = spend - baseline
        if baseline <= 0 or excess < min_dollar_impact or spend <= baseline * (1 + threshold_pct / 100):
            continue
        alerts.append(
            SpendAlert(
                alert_type="daily_anomaly",
                severity="warning",
                scope=scope,
                message=(
                    f"{scope} spent ${spend:.2f} on {day.isoformat()}, "
                    f"{excess / baseline * 100:.0f}% above its {baseline_days}-day baseline of ${baseline:.2f}"
                ),
                dollar_impact=excess,
                owner=owner,
            )
        )
    return alerts


# Columns every exported row carries. Names follow the FinOps FOCUS 1.x column set;
# check them against the FOCUS version your consumer expects before relying on them
# (the spec renames columns between versions). ``x_``-prefixed columns are custom.
FOCUS_COLUMNS: tuple[str, ...] = (
    "BilledCost",
    "BillingAccountId",
    "BillingCurrency",
    "BillingPeriodStart",
    "BillingPeriodEnd",
    "ChargeCategory",
    "ChargeClass",
    "ChargeDescription",
    "ChargeFrequency",
    "ChargePeriodStart",
    "ChargePeriodEnd",
    "ConsumedQuantity",
    "ConsumedUnit",
    "ContractedCost",
    "EffectiveCost",
    "InvoiceIssuerName",
    "ListCost",
    "PricingCategory",
    "PricingQuantity",
    "PricingUnit",
    "ProviderName",
    "PublisherName",
    "RegionId",
    "ServiceCategory",
    "ServiceName",
    "ServiceProviderName",
    "ServiceSubcategory",
    "SkuId",
    "SkuPriceDetails",
    "SubAccountId",
    "Tags",
    "x_PricingStatus",
)

_TOKEN_CLASS_META = {
    "input_uncached": ("input", "none"),
    "input_cache_read": ("input", "read"),
    "input_cache_write_5m": ("input", "write_5m"),
    "input_cache_write_1h": ("input", "write_1h"),
    "output": ("output", "none"),
    "audio_input_tokens": ("input", "none"),
    "audio_output_tokens": ("output", "none"),
    "web_search_calls": ("none", "none"),
}
# FOCUS pricing unit and divisor by class: tokens are priced per million, searches per thousand.
_UNIT_META = {"web_search_calls": ("Requests", "1K Requests", Decimal("1000"))}
_TOKEN_UNIT = ("Tokens", "1M Tokens", Decimal("1000000"))


def _billing_period(ts: datetime) -> tuple[str, str]:
    start = datetime(ts.year, ts.month, 1, tzinfo=UTC)
    end = datetime(ts.year + (ts.month == 12), ts.month % 12 + 1, 1, tzinfo=UTC)
    return start.isoformat(), end.isoformat()


def build_focus_1_5_records(
    events: list[NormalizedUsageEvent],
    rated_by_event: dict[str, RatedUsage],
) -> list[dict[str, Any]]:
    """Export rated LLM usage as FOCUS rows, one per (event, token class).

    Costs come from the rating engine's per-class costs, so each row is priced at its
    own class's rate and the rows of an event sum exactly to the event totals.
    BilledCost equals EffectiveCost: commitment amortisation is not yet modelled.
    Classes with no price (unpriced SKU) or events with no FX rate are exported with
    zero cost and ``x_PricingStatus`` set, so consumed quantity is never dropped.
    """
    rows: list[dict[str, Any]] = []
    zero = Decimal("0")
    for ev in events:
        rated = rated_by_event.get(ev.event_id)
        if not rated:
            continue
        costs_by_class = {c.token_class: c for c in rated.class_costs}
        quantities = [
            ("input_uncached", ev.usage.input_uncached),
            ("input_cache_read", ev.usage.input_cache_read),
            ("input_cache_write_5m", ev.usage.input_cache_write_5m),
            ("input_cache_write_1h", ev.usage.input_cache_write_1h),
            ("output", ev.usage.output),
        ]
        quantities += [
            (name, int(q)) for name, q in sorted(ev.usage.non_token_units.items()) if name in _TOKEN_CLASS_META and q
        ]
        period_start, period_end = _billing_period(ev.ts_start)
        for token_class, qty in quantities:
            if not qty:
                continue
            direction, cache_action = _TOKEN_CLASS_META[token_class]
            consumed_unit, pricing_unit, per = _UNIT_META.get(token_class, _TOKEN_UNIT)
            cost = costs_by_class.get(token_class)
            if rated.fx_missing:
                status = "fx_missing"
            elif cost is None:
                status = "unpriced"
            else:
                status = "priced"
            list_cost = cost.list_cost_reporting if cost and not rated.fx_missing else zero
            contracted = cost.contracted_cost_reporting if cost and not rated.fx_missing else zero
            effective = cost.effective_cost_reporting if cost and not rated.fx_missing else zero
            rows.append(
                {
                    "BilledCost": str(effective),
                    "BillingAccountId": ev.tenant_id,
                    "BillingCurrency": rated.reporting_currency,
                    "BillingPeriodStart": period_start,
                    "BillingPeriodEnd": period_end,
                    "ChargeCategory": "Usage",
                    "ChargeClass": None,
                    "ChargeDescription": f"{ev.model_served} {token_class.replace('_', ' ')}"
                    + ("" if token_class.endswith(("tokens", "calls")) else " tokens"),
                    "ChargeFrequency": "Usage-Based",
                    "ChargePeriodStart": ev.ts_start.isoformat(),
                    "ChargePeriodEnd": ev.ts_end.isoformat(),
                    "ConsumedQuantity": qty,
                    "ConsumedUnit": consumed_unit,
                    "ContractedCost": str(contracted),
                    "EffectiveCost": str(effective),
                    "InvoiceIssuerName": ev.provider,
                    "ListCost": str(list_cost),
                    "PricingCategory": "Standard",
                    "PricingQuantity": str((Decimal(qty) / per).quantize(Decimal("0.000001"))),
                    "PricingUnit": pricing_unit,
                    "ProviderName": ev.provider,
                    "PublisherName": ev.provider,
                    "RegionId": ev.region,
                    "ServiceCategory": "AI and Machine Learning",
                    "ServiceName": ev.platform,
                    "ServiceProviderName": ev.provider,
                    "ServiceSubcategory": "Generative AI",
                    "SkuId": f"{ev.provider}:{ev.platform}:{ev.model_served}:{token_class}:{ev.service_tier}",
                    "SkuPriceDetails": json.dumps(
                        {
                            "ModelDeveloper": ev.provider,
                            "ModelId": ev.model_served,
                            "TokenDirection": direction,
                            "TokenCacheAction": cache_action,
                            "ServiceTier": ev.service_tier,
                        }
                    ),
                    "SubAccountId": ev.app_id or "unattributed",
                    "Tags": json.dumps(
                        {
                            "use_case_id": ev.use_case_id,
                            "project_id": ev.project_id,
                            "environment": ev.environment,
                            "prompt_id": ev.prompt_id,
                            "prompt_version": ev.prompt_version,
                        }
                    ),
                    "x_PricingStatus": status,
                }
            )
    return rows
