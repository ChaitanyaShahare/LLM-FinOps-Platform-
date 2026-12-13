"""Connectors-first mode: provider usage reports as the usage record.

A small organisation can start without changing any application: the worker pulls
the provider's usage report (daily buckets grouped by API key, project or workspace
and model), and each bucket becomes one usage event that is rated, allocated and
reported like a gateway event. The gateway can be added later for request-level
detail and real-time enforcement.

What an aggregated bucket can and cannot say (Blueprint, "Architectural boundary"):

- It carries tokens by class, model, service tier and the provider-side identity
  (API key, project, workspace). Those are mapped to a registered application, use
  case and environment with ``UsageMapping``; an unmapped key stays unattributed and
  lands in the unallocated pool.
- It carries no prompt hash, session, retry chain, finish reason or latency. Those
  fields stay empty (NULL is not zero) and the request-level detectors skip these
  events. ``usage_source`` is ``connector_aggregated`` so every report can say where
  a number came from.

Never ingest provider usage for an account the gateway routes: the gateway's events
already record that traffic, and the bucket would count it twice. The worker refuses
usage ingestion on an account marked as the gateway's default for its provider.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

USAGE_SOURCE = "connector_aggregated"


@dataclass(frozen=True)
class UsageMapping:
    """Who owns the usage billed to one provider-side identifier (an API key id,
    project id or workspace id)."""

    app_id: str
    use_case_id: str | None = None
    environment: str | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> UsageMapping:
        return cls(
            app_id=str(data["app_id"]),
            use_case_id=data.get("use_case_id"),
            environment=data.get("environment"),
        )


def mappings_from_config(raw: dict[str, Any] | None) -> dict[str, UsageMapping]:
    """``{"<key, project or workspace id>": {"app_id": ..., ...}}`` -> mappings."""
    return {str(k): UsageMapping.from_dict(v) for k, v in (raw or {}).items()}


def _event_id(provider: str, account: str, bucket_start: str, parts: tuple[Any, ...]) -> str:
    """Stable per bucket and group, so a re-pulled day is recognised as a duplicate."""
    digest = hashlib.sha256(repr((provider, account, bucket_start, parts)).encode()).hexdigest()
    return f"cx-{provider}-{digest[:24]}"


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _resolve(mappings: dict[str, UsageMapping], *ids: str | None) -> tuple[UsageMapping | None, str | None]:
    """The first identifier with a mapping, and the identifier used as the provider key."""
    for i in ids:
        if i and i in mappings:
            return mappings[i], i
    return None, next((i for i in ids if i), None)


def _payload(
    *,
    event_id: str,
    tenant_id: str,
    provider: str,
    platform: str,
    provider_account_id: str,
    model: str,
    mapping: UsageMapping | None,
    provider_key_id: str | None,
    service_tier: str,
    batch: bool,
    usage: dict[str, Any],
    raw: dict[str, Any],
    mapper_version: str,
    start: datetime,
    end: datetime,
) -> dict[str, Any]:
    return {
        "event_id": event_id,
        "tenant_id": tenant_id,
        "credential_id": f"provider-key:{provider_key_id}" if provider_key_id else None,
        "app_id": mapping.app_id if mapping else None,
        "use_case_id": mapping.use_case_id if mapping else None,
        "environment": mapping.environment if mapping else None,
        "provider": provider,
        "platform": platform,
        "provider_account_id": provider_account_id,
        "region": "global",
        "model_requested": model,
        "model_served": model,
        "service_tier": "batch" if batch else service_tier,
        "api_mode": "batch" if batch else "sync",
        "stream": False,
        "usage": usage,
        "usage_source": USAGE_SOURCE,
        "mapper_version": mapper_version,
        "raw_usage": raw,
        "status": 200,
        "ts_start": _iso(start),
        "ts_end": _iso(end),
    }


def parse_openai_usage_completions(
    tenant_id: str,
    provider_account_id: str,
    page: dict[str, Any],
    mappings: dict[str, UsageMapping],
) -> list[dict[str, Any]]:
    """One page of ``GET /v1/organization/usage/completions`` (grouped by api_key_id,
    project_id, model and batch) -> usage event payloads.

    ``input_tokens`` includes ``input_cached_tokens``, so the uncached class is the
    difference. Ownership is looked up by API key id, then project id."""
    out: list[dict[str, Any]] = []
    for bucket in page.get("data", []):
        start = datetime.fromtimestamp(bucket["start_time"], UTC)
        end = datetime.fromtimestamp(bucket["end_time"], UTC)
        for r in bucket.get("results", []):
            total_in = int(r.get("input_tokens") or 0)
            cached = int(r.get("input_cached_tokens") or 0)
            output = int(r.get("output_tokens") or 0)
            if total_in == 0 and output == 0:
                continue
            model = r.get("model") or "openai-unknown-model"
            batch = bool(r.get("batch"))
            mapping, key_id = _resolve(mappings, r.get("api_key_id"), r.get("project_id"))
            non_token: dict[str, float] = {}
            if r.get("input_audio_tokens"):
                non_token["audio_input_tokens"] = float(r["input_audio_tokens"])
            if r.get("output_audio_tokens"):
                non_token["audio_output_tokens"] = float(r["output_audio_tokens"])
            usage = {
                "input_uncached": max(0, total_in - cached),
                "input_cache_read": cached or None,
                "input_cache_write_5m": None,
                "input_cache_write_1h": None,
                "output": output,
                "reasoning": None,
                "non_token_units": non_token,
            }
            parts = (r.get("api_key_id"), r.get("project_id"), r.get("user_id"), model, batch)
            out.append(
                _payload(
                    event_id=_event_id("openai", provider_account_id, _iso(start), parts),
                    tenant_id=tenant_id,
                    provider="openai",
                    platform="openai_direct",
                    provider_account_id=provider_account_id,
                    model=model,
                    mapping=mapping,
                    provider_key_id=key_id,
                    service_tier="standard",
                    batch=batch,
                    usage=usage,
                    raw=dict(r),
                    mapper_version="openai-usage-api-2026.12",
                    start=start,
                    end=end,
                )
            )
    return out


def parse_anthropic_usage_report(
    tenant_id: str,
    provider_account_id: str,
    page: dict[str, Any],
    mappings: dict[str, UsageMapping],
) -> list[dict[str, Any]]:
    """One page of ``GET /v1/organizations/usage_report/messages`` (grouped by
    api_key_id, workspace_id, model and service_tier) -> usage event payloads.

    Anthropic reports uncached input, cache reads and cache writes (split by TTL) as
    separate, additive classes. Ownership is looked up by API key id, then workspace."""
    out: list[dict[str, Any]] = []
    for bucket in page.get("data", []):
        start = datetime.fromisoformat(bucket["starting_at"].replace("Z", "+00:00"))
        end = datetime.fromisoformat(bucket["ending_at"].replace("Z", "+00:00"))
        for r in bucket.get("results", []):
            creation = r.get("cache_creation") or {}
            usage = {
                "input_uncached": int(r.get("uncached_input_tokens") or 0),
                "input_cache_read": r.get("cache_read_input_tokens"),
                "input_cache_write_5m": creation.get("ephemeral_5m_input_tokens"),
                "input_cache_write_1h": creation.get("ephemeral_1h_input_tokens"),
                "output": int(r.get("output_tokens") or 0),
                "reasoning": None,
                "non_token_units": {},
            }
            searches = (r.get("server_tool_use") or {}).get("web_search_requests")
            if searches:
                usage["non_token_units"] = {"web_search_calls": float(searches)}
            if not any(usage[k] for k in ("input_uncached", "input_cache_read", "output")):
                continue
            model = r.get("model") or "anthropic-unknown-model"
            tier = r.get("service_tier") or "standard"
            mapping, key_id = _resolve(mappings, r.get("api_key_id"), r.get("workspace_id"))
            parts = (r.get("api_key_id"), r.get("workspace_id"), model, tier, r.get("context_window"))
            out.append(
                _payload(
                    event_id=_event_id("anthropic", provider_account_id, _iso(start), parts),
                    tenant_id=tenant_id,
                    provider="anthropic",
                    platform="anthropic_direct",
                    provider_account_id=provider_account_id,
                    model=model,
                    mapping=mapping,
                    provider_key_id=key_id,
                    service_tier="standard" if tier == "batch" else tier,
                    batch=tier == "batch",
                    usage=usage,
                    raw=dict(r),
                    mapper_version="anthropic-usage-api-2026.12",
                    start=start,
                    end=end,
                )
            )
    return out


def request_count(raw_usage: dict[str, Any]) -> int | None:
    """Requests behind an aggregated bucket, where the provider reports it."""
    n = raw_usage.get("num_model_requests")
    return int(n) if n else None
