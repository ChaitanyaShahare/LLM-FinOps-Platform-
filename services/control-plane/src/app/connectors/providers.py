"""Provider Usage/Cost Connectors & Third-Party SaaS CSV Invoice Importer.

Covers:
- OpenAI Organization Usage & Costs API
- Anthropic Usage & Cost Analytics API
- AWS CUR 2.0 / Bedrock Invocation metadata
- Self-hosted vLLM Prometheus metrics -> effective $/1M tokens
- Non-routable Third-Party SaaS CSV invoice ingestion (Cursor, Copilot, etc.)
"""

from __future__ import annotations

import csv
import io
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from app.reconciliation.engine import ProviderAggregateCost


def _utc_date(unix_seconds: int | float) -> date:
    return datetime.fromtimestamp(unix_seconds, UTC).date()


# ISO 4217 minor units for currencies that do not have two decimal places.
_MINOR_UNITS = {
    **dict.fromkeys(
        (
            "BIF",
            "CLP",
            "DJF",
            "GNF",
            "ISK",
            "JPY",
            "KMF",
            "KRW",
            "PYG",
            "RWF",
            "UGX",
            "VND",
            "VUV",
            "XAF",
            "XOF",
            "XPF",
        ),
        0,
    ),  # fmt: skip
    **dict.fromkeys(("BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"), 3),
}


def from_minor_units(amount: Decimal, currency: str) -> Decimal:
    """Convert an amount in the currency's lowest unit (cents, fils; yen are already whole)."""
    return amount / (Decimal(10) ** _MINOR_UNITS.get(currency.upper(), 2))


def _merge(lines: list[ProviderAggregateCost]) -> list[ProviderAggregateCost]:
    """One line per (account, period, model): providers split a model's cost by token
    type or line item, while reconciliation compares per model."""
    merged: dict[tuple[str, date, date, str, str | None], ProviderAggregateCost] = {}
    for line in lines:
        key = (line.provider_account_id, line.period_start, line.period_end, line.model_or_meter, line.currency)
        if key in merged:
            prev = merged[key]
            merged[key] = replace(
                prev,
                provider_reported_cost=prev.provider_reported_cost + line.provider_reported_cost,
                credits_applied=prev.credits_applied + line.credits_applied,
                tax_amount=prev.tax_amount + line.tax_amount,
            )
        else:
            merged[key] = line
    return list(merged.values())


def openai_model_from_line_item(line_item: str | None) -> str:
    """``"gpt-4o-2024-08-06, input"`` -> ``"gpt-4o-2024-08-06"``."""
    return (line_item or "openai-usage").split(",")[0].strip() or "openai-usage"


def parse_openai_cost_bucket(provider_account_id: str, payload: dict[str, Any]) -> list[ProviderAggregateCost]:
    """Parse an OpenAI ``GET /v1/organization/costs`` page (grouped by line_item).

    Bucket times are Unix seconds in UTC and ``end_time`` is exclusive, so a daily
    bucket covers the single day ``start_time``. ``amount.value`` is taken to be in
    the currency's main unit (dollars); verify against your first real response.
    """
    results: list[ProviderAggregateCost] = []
    for bucket in payload.get("data", []):
        p_start = _utc_date(bucket["start_time"])
        p_end = max(p_start, _utc_date(bucket["end_time"] - 1))
        for item in bucket.get("results", []):
            amount_block = item.get("amount") or {}
            amount = Decimal(str(amount_block.get("value", "0")))
            results.append(
                ProviderAggregateCost(
                    provider_account_id=provider_account_id,
                    period_start=p_start,
                    period_end=p_end,
                    model_or_meter=openai_model_from_line_item(item.get("line_item")),
                    provider_reported_cost=amount,
                    currency=str(amount_block.get("currency") or "usd").upper(),
                )
            )
    return _merge(results)


def parse_anthropic_cost_report(provider_account_id: str, payload: dict[str, Any]) -> list[ProviderAggregateCost]:
    """Parse an Anthropic ``GET /v1/organizations/cost_report`` page.

    Amounts are decimal strings in the lowest unit of the item's currency: "123.45" USD
    is $1.23 (cents), while JPY has no minor unit. ``ending_at`` is exclusive, so a
    daily bucket covers the day ``starting_at``.
    """
    results: list[ProviderAggregateCost] = []
    for row in payload.get("data", []):
        p_start = date.fromisoformat(row["starting_at"][:10])
        end_exclusive = datetime.fromisoformat(row["ending_at"].replace("Z", "+00:00")).astimezone(UTC)
        p_end = max(p_start, (end_exclusive - timedelta(microseconds=1)).date())
        for item in row.get("results", []):
            currency = str(item.get("currency") or "USD").upper()
            results.append(
                ProviderAggregateCost(
                    provider_account_id=provider_account_id,
                    period_start=p_start,
                    period_end=p_end,
                    model_or_meter=item.get("model") or item.get("description") or "anthropic-usage",
                    provider_reported_cost=from_minor_units(Decimal(str(item.get("amount", "0"))), currency),
                    currency=currency,
                )
            )
    return _merge(results)


def parse_saas_invoice_csv(provider_account_id: str, csv_text: str) -> list[ProviderAggregateCost]:
    """Import billing lines for non-routable third-party SaaS apps from CSV."""
    reader = csv.DictReader(io.StringIO(csv_text))
    results: list[ProviderAggregateCost] = []
    for row in reader:
        results.append(
            ProviderAggregateCost(
                provider_account_id=provider_account_id,
                period_start=date.fromisoformat(row["period_start"]),
                period_end=date.fromisoformat(row["period_end"]),
                model_or_meter=row["model_or_meter"],
                provider_reported_cost=Decimal(row["billed_cost"]),
                credits_applied=Decimal(row.get("credits_applied") or "0"),
                tax_amount=Decimal(row.get("tax_amount") or "0"),
                currency=(row.get("currency") or "").strip().upper() or None,
            )
        )
    return results


def compute_vllm_effective_rate_per_1m(
    gpu_cost_usd: Decimal,
    cpu_storage_net_usd: Decimal,
    monitoring_ops_usd: Decimal,
    amortized_setup_usd: Decimal,
    total_monthly_tokens: int,
) -> Decimal:
    """Blueprint §2.7: fully loaded monthly infra cost / total monthly tokens * 1,000,000."""
    if total_monthly_tokens <= 0:
        return Decimal("0")
    fully_loaded = gpu_cost_usd + cpu_storage_net_usd + monitoring_ops_usd + amortized_setup_usd
    return (fully_loaded / Decimal(total_monthly_tokens)) * Decimal("1000000")
