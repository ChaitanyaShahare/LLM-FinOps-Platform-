"""Mapping between the domain dataclasses and database rows."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from app.metering.normalizer import CanonicalTokenUsage, NormalizedUsageEvent
from app.rating.engine import ClassCost, RatedUsage

# NormalizedUsageEvent attributes stored in a column of the same name.
EVENT_FIELDS = (
    "tenant_id", "event_id", "schema_version", "credential_id", "provider_account_id", "app_id",
    "use_case_id", "project_id", "environment", "workflow_id", "agent_run_id", "step_id", "trace_id",
    "span_id", "session_id_hash", "end_user_id_hash", "request_id", "provider_request_id", "provider",
    "platform", "region", "model_requested", "model_served", "service_tier", "api_mode", "stream",
    "usage_source", "mapper_version", "raw_usage", "status_code", "error_category", "finish_reason",
    "attempt_number", "retry_of", "fallback_from_model", "billed_on_failure", "client_disconnected",
    "tokens_after_disconnect", "latency_total_ms", "latency_ttft_ms", "gateway_overhead_ms", "prompt_id",
    "prompt_version", "prefix_hash", "request_hash", "context_window", "context_utilization",
    "budget_decision", "content_captured", "redaction_status", "data_quality_flags", "ts_start", "ts_end",
)  # fmt: skip
USAGE_COLUMNS = {
    "input_uncached": "input_uncached",
    "input_cache_read": "input_cache_read",
    "input_cache_write_5m": "input_cache_write_5m",
    "input_cache_write_1h": "input_cache_write_1h",
    "output": "output_tokens",
    "reasoning": "reasoning_tokens",
    "non_token_units": "non_token_units",
}
EVENT_COLUMNS = EVENT_FIELDS + tuple(USAGE_COLUMNS.values())
JSON_EVENT_COLUMNS = {"raw_usage", "non_token_units"}

RATED_FIELDS = (
    "event_id", "rating_run_id", "tenant_id", "price_book_id", "price_book_version", "pricing_currency",
    "reporting_currency", "fx_rate_id", "list_cost", "contracted_cost", "effective_cost",
    "realised_cache_saving", "list_cost_reporting", "contracted_cost_reporting", "effective_cost_reporting",
    "is_unpriced", "is_current", "realised_cache_saving_reporting", "fx_missing",
)  # fmt: skip


def event_to_row(event: NormalizedUsageEvent) -> dict[str, Any]:
    row = {name: getattr(event, name) for name in EVENT_FIELDS}
    row["data_quality_flags"] = list(event.data_quality_flags)
    for attr, column in USAGE_COLUMNS.items():
        row[column] = getattr(event.usage, attr)
    return row


def event_from_row(row: dict[str, Any]) -> NormalizedUsageEvent:
    usage = CanonicalTokenUsage(**{attr: row[column] for attr, column in USAGE_COLUMNS.items()})
    values = {name: row[name] for name in EVENT_FIELDS}
    values["data_quality_flags"] = list(row["data_quality_flags"] or [])
    return NormalizedUsageEvent(usage=usage, **values)


def class_costs_to_json(costs: tuple[ClassCost, ...]) -> list[dict[str, Any]]:
    return [
        {
            "token_class": c.token_class,
            "quantity": c.quantity,
            "list": str(c.list_cost_reporting),
            "contracted": str(c.contracted_cost_reporting),
            "effective": str(c.effective_cost_reporting),
        }
        for c in costs
    ]


def class_costs_from_json(items: list[dict[str, Any]]) -> tuple[ClassCost, ...]:
    return tuple(
        ClassCost(
            token_class=i["token_class"],
            quantity=int(i["quantity"]),
            list_cost_reporting=Decimal(i["list"]),
            contracted_cost_reporting=Decimal(i["contracted"]),
            effective_cost_reporting=Decimal(i["effective"]),
        )
        for i in items
    )


def rated_to_row(
    rated: RatedUsage, event: NormalizedUsageEvent, waste: bool, provider_account_id: str | None
) -> dict[str, Any]:
    row = {name: getattr(rated, name) for name in RATED_FIELDS}
    row.update(
        ts_start=event.ts_start,
        app_id=event.app_id,
        use_case_id=event.use_case_id,
        environment=event.environment,
        provider=event.provider,
        platform=event.platform,
        model_served=event.model_served,
        provider_account_id=provider_account_id,
        is_waste=waste,
        class_costs=class_costs_to_json(rated.class_costs),
    )
    return row


def rated_from_row(row: dict[str, Any]) -> RatedUsage:
    values = {name: row[name] for name in RATED_FIELDS}
    return RatedUsage(class_costs=class_costs_from_json(row["class_costs"]), **values)
