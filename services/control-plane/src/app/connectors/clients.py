"""Clients for provider cost and usage APIs.

Cost clients return daily cost lines per model (reconciliation). Usage clients return
daily usage buckets as usage events (connectors-first mode, see ``connectors.usage``).

- Anthropic: ``GET /v1/organizations/cost_report`` with an Admin API key
  (``sk-ant-admin...``). Daily buckets, at most 31 per page, ``page``/``next_page``
  pagination, amounts in cents.
- OpenAI: ``GET /v1/organization/costs`` with an admin key. Daily buckets in Unix
  seconds, ``page``/``next_page`` pagination, grouped by line item.

Both providers say the most recent day can be incomplete, so pulls stop at the start
of the current UTC day and re-read the last few days on every run.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from typing import Any, Protocol

import httpx
from app.connectors.providers import parse_anthropic_cost_report, parse_openai_cost_bucket
from app.connectors.usage import UsageMapping, parse_anthropic_usage_report, parse_openai_usage_completions
from app.reconciliation.engine import ProviderAggregateCost

MAX_PAGES = 100


class CostApiClient(Protocol):
    source: str
    provider: str
    provider_account_id: str

    def fetch(self, start: date, end_exclusive: date) -> list[ProviderAggregateCost]: ...


class UsageApiClient(Protocol):
    source: str
    provider: str
    provider_account_id: str

    def fetch_usage(self, tenant_id: str, start: date, end_exclusive: date) -> list[dict[str, Any]]: ...


def _midnight(d: date) -> datetime:
    return datetime.combine(d, time(0), tzinfo=UTC)


def _paginate(client: httpx.Client, url: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    pages: list[dict[str, Any]] = []
    page_token: str | None = None
    for _ in range(MAX_PAGES):
        query = {**params, **({"page": page_token} if page_token else {})}
        resp = client.get(url, params=query)
        resp.raise_for_status()
        body = resp.json()
        pages.append(body)
        page_token = body.get("next_page")
        if not body.get("has_more") or not page_token:
            return pages
    raise RuntimeError(f"more than {MAX_PAGES} pages from {url}")


class AnthropicCostClient:
    source = "anthropic_cost_report"
    provider = "anthropic"

    def __init__(
        self,
        admin_key: str,
        provider_account_id: str,
        base_url: str = "https://api.anthropic.com",
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.provider_account_id = provider_account_id
        self.client = httpx.Client(
            base_url=base_url,
            headers={"x-api-key": admin_key, "anthropic-version": "2023-06-01"},
            timeout=30,
            transport=transport,
        )

    def fetch(self, start: date, end_exclusive: date) -> list[ProviderAggregateCost]:
        pages = _paginate(
            self.client,
            "/v1/organizations/cost_report",
            {
                "starting_at": _midnight(start).isoformat().replace("+00:00", "Z"),
                "ending_at": _midnight(end_exclusive).isoformat().replace("+00:00", "Z"),
                "bucket_width": "1d",
                "group_by[]": "description",
                "limit": 31,
            },
        )
        return [line for page in pages for line in parse_anthropic_cost_report(self.provider_account_id, page)]


class OpenAICostClient:
    source = "openai_costs"
    provider = "openai"

    def __init__(
        self,
        admin_key: str,
        provider_account_id: str,
        base_url: str = "https://api.openai.com",
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.provider_account_id = provider_account_id
        self.client = httpx.Client(
            base_url=base_url,
            headers={"Authorization": f"Bearer {admin_key}"},
            timeout=30,
            transport=transport,
        )

    def fetch(self, start: date, end_exclusive: date) -> list[ProviderAggregateCost]:
        pages = _paginate(
            self.client,
            "/v1/organization/costs",
            {
                "start_time": int(_midnight(start).timestamp()),
                "end_time": int(_midnight(end_exclusive).timestamp()),
                "bucket_width": "1d",
                "group_by": "line_item",
                "limit": 31,
            },
        )
        return [line for page in pages for line in parse_openai_cost_bucket(self.provider_account_id, page)]


class AnthropicUsageClient(AnthropicCostClient):
    """``GET /v1/organizations/usage_report/messages``: daily token usage per API key,
    workspace, model and service tier."""

    source = "anthropic_usage_report"

    def __init__(self, *args: Any, mappings: dict[str, UsageMapping] | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.mappings = mappings or {}

    def fetch_usage(self, tenant_id: str, start: date, end_exclusive: date) -> list[dict[str, Any]]:
        pages = _paginate(
            self.client,
            "/v1/organizations/usage_report/messages",
            {
                "starting_at": _midnight(start).isoformat().replace("+00:00", "Z"),
                "ending_at": _midnight(end_exclusive).isoformat().replace("+00:00", "Z"),
                "bucket_width": "1d",
                "group_by[]": ["api_key_id", "workspace_id", "model", "service_tier"],
                "limit": 31,
            },
        )
        return [
            p
            for page in pages
            for p in parse_anthropic_usage_report(tenant_id, self.provider_account_id, page, self.mappings)
        ]


class OpenAIUsageClient(OpenAICostClient):
    """``GET /v1/organization/usage/completions``: daily token usage per API key,
    project, model and batch flag."""

    source = "openai_usage"

    def __init__(self, *args: Any, mappings: dict[str, UsageMapping] | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.mappings = mappings or {}

    def fetch_usage(self, tenant_id: str, start: date, end_exclusive: date) -> list[dict[str, Any]]:
        pages = _paginate(
            self.client,
            "/v1/organization/usage/completions",
            {
                "start_time": int(_midnight(start).timestamp()),
                "end_time": int(_midnight(end_exclusive).timestamp()),
                "bucket_width": "1d",
                "group_by": ["api_key_id", "project_id", "model", "batch"],
                "limit": 31,
            },
        )
        return [
            p
            for page in pages
            for p in parse_openai_usage_completions(tenant_id, self.provider_account_id, page, self.mappings)
        ]
