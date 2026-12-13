"""Provider-agnostic metering normalizer.

Maps heterogeneous LLM provider usage payloads (OpenAI, Azure OpenAI, Anthropic,
AWS Bedrock, Google Vertex AI, vLLM, and OTel gen_ai.* spans) into six disjoint
canonical token classes so cached and reasoning tokens are never double-counted.

Rules from Engineering Blueprint v1.0 (§2.1, §2.5, §2.6):
- Meter once, rate many: raw_usage is preserved verbatim.
- NULL is not zero: unavailable metrics stay None with a quality flag.
- Disjoint canonical classes: total_billable_tokens = sum of canonical classes only.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any


@dataclass(frozen=True)
class CanonicalTokenUsage:
    """Six disjoint canonical token classes + informational reasoning + non-token units."""

    input_uncached: int | None
    input_cache_read: int | None
    input_cache_write_5m: int | None
    input_cache_write_1h: int | None
    output: int | None
    reasoning: int | None  # Informational subset of output (never billed twice)
    non_token_units: dict[str, float] = field(default_factory=dict)

    @property
    def total_input_tokens(self) -> int:
        return (
            (self.input_uncached or 0)
            + (self.input_cache_read or 0)
            + (self.input_cache_write_5m or 0)
            + (self.input_cache_write_1h or 0)
        )

    @property
    def total_billable_tokens(self) -> int:
        """Sum of disjoint billable token classes (excludes informational reasoning)."""
        return self.total_input_tokens + (self.output or 0)

    @property
    def cache_hit_ratio(self) -> float | None:
        denom = self.total_input_tokens
        if denom <= 0 or self.input_cache_read is None:
            return None
        return self.input_cache_read / denom


@dataclass
class NormalizedUsageEvent:
    """Immutable metering record produced by the normalizer."""

    event_id: str
    schema_version: str
    tenant_id: str
    credential_id: str | None
    app_id: str | None
    use_case_id: str | None
    project_id: str | None
    environment: str | None
    request_id: str
    provider_request_id: str | None
    provider: str
    platform: str
    region: str
    model_requested: str
    model_served: str
    service_tier: str
    api_mode: str
    stream: bool
    usage: CanonicalTokenUsage
    usage_source: str
    mapper_version: str
    raw_usage: dict[str, Any]
    status_code: int
    ts_start: datetime
    ts_end: datetime
    provider_account_id: str | None = None
    workflow_id: str | None = None
    agent_run_id: str | None = None
    step_id: str | None = None
    session_id_hash: str | None = None
    end_user_id_hash: str | None = None
    trace_id: str | None = None
    span_id: str | None = None
    finish_reason: str | None = None
    error_category: str | None = None
    attempt_number: int = 1
    retry_of: str | None = None
    fallback_from_model: str | None = None
    billed_on_failure: bool = False
    client_disconnected: bool = False
    tokens_after_disconnect: int | None = None
    latency_total_ms: int | None = None
    latency_ttft_ms: int | None = None
    gateway_overhead_ms: int | None = None
    prompt_id: str | None = None
    prompt_version: str | None = None
    prefix_hash: str | None = None
    request_hash: str | None = None
    context_window: int | None = None
    context_utilization: float | None = None
    budget_decision: str = "allow"
    content_captured: bool = False
    redaction_status: str = "not_captured"
    data_quality_flags: list[str] = field(default_factory=list)


def _opt_int(val: Any) -> int | None:
    """A token count: None, or a whole number of zero or more. Anything else raises
    ValueError, so a malformed or hostile event cannot lower recorded spend."""
    if val is None:
        return None
    if isinstance(val, bool) or (isinstance(val, float) and not val.is_integer()):
        raise ValueError(f"token counts must be whole numbers, got {val!r}")
    n = int(val)
    if n < 0:
        raise ValueError(f"token counts cannot be negative, got {n}")
    return n


def _units(raw: Any) -> dict[str, float]:
    """Non-token usage (audio tokens, web searches): finite numbers of zero or more."""
    out: dict[str, float] = {}
    for name, value in dict(raw or {}).items():
        if isinstance(value, bool):
            raise ValueError(f"{name} must be a number, got {value!r}")
        number = float(value)
        if not math.isfinite(number) or number < 0:
            raise ValueError(f"{name} cannot be negative or non-finite, got {value!r}")
        out[str(name)] = number
    return out


def normalize_provider_usage(
    provider: str,
    platform: str,
    raw_usage: dict[str, Any],
    model_served: str = "",
) -> tuple[CanonicalTokenUsage, str]:
    """Normalize provider-specific usage block into disjoint canonical classes.

    Returns (CanonicalTokenUsage, mapper_version).
    """
    p = provider.lower().strip()
    plat = platform.lower().strip()

    # OpenAI & Azure OpenAI (cached_tokens is a SUBSET of prompt_tokens/input_tokens;
    # reasoning_tokens is a SUBSET of completion_tokens/output_tokens)
    if p in ("openai", "azure_openai") or plat in ("openai_direct", "azure_openai"):
        raw_in = raw_usage.get("prompt_tokens")
        if raw_in is None:
            raw_in = raw_usage.get("input_tokens")
        details_in = raw_usage.get("prompt_tokens_details") or raw_usage.get("input_tokens_details") or {}
        cached = _opt_int(details_in.get("cached_tokens"))
        if raw_in is not None:
            uncached = max(0, (_opt_int(raw_in) or 0) - (cached or 0))
        else:
            uncached = None

        raw_out = raw_usage.get("completion_tokens")
        if raw_out is None:
            raw_out = raw_usage.get("output_tokens")
        details_out = raw_usage.get("completion_tokens_details") or raw_usage.get("output_tokens_details") or {}
        reasoning = _opt_int(details_out.get("reasoning_tokens"))

        non_token: dict[str, float] = {}
        if details_in.get("audio_tokens") is not None:
            non_token["audio_input_tokens"] = float(_opt_int(details_in["audio_tokens"]) or 0)
        if details_out.get("audio_tokens") is not None:
            non_token["audio_output_tokens"] = float(_opt_int(details_out["audio_tokens"]) or 0)

        return (
            CanonicalTokenUsage(
                input_uncached=uncached,
                input_cache_read=cached,
                input_cache_write_5m=None,  # OpenAI automatic caching has no write fee
                input_cache_write_1h=None,
                output=_opt_int(raw_out),
                reasoning=reasoning,
                non_token_units=non_token,
            ),
            "openai-2026.12",
        )

    # Anthropic Direct / Claude on Vertex / Claude on Bedrock
    if p == "anthropic" or (plat == "aws_bedrock" and "claude" in model_served.lower()):
        # Handle both snake_case (Anthropic direct) and camelCase (Bedrock Converse)
        uncached = raw_usage.get("input_tokens")
        if uncached is None:
            uncached = raw_usage.get("inputTokens")

        cache_read = raw_usage.get("cache_read_input_tokens")
        if cache_read is None:
            cache_read = raw_usage.get("cacheReadInputTokens")

        # Anthropic cache_creation splits by TTL: ephemeral_5m_input_tokens, ephemeral_1h_input_tokens
        cache_creation_obj = raw_usage.get("cache_creation") or {}
        cw_5m = cache_creation_obj.get("ephemeral_5m_input_tokens")
        cw_1h = cache_creation_obj.get("ephemeral_1h_input_tokens")
        total_cw = raw_usage.get("cache_creation_input_tokens")
        if total_cw is None:
            total_cw = raw_usage.get("cacheWriteInputTokens")
        if cw_5m is None and cw_1h is None and total_cw is not None:
            cw_5m = _opt_int(total_cw)

        out = raw_usage.get("output_tokens")
        if out is None:
            out = raw_usage.get("outputTokens")

        # Anthropic includes thinking inside output_tokens and does not report separately
        reasoning = _opt_int(raw_usage.get("thinking_tokens"))

        non_token = {}
        server_tool = raw_usage.get("server_tool_use") or {}
        if server_tool.get("web_search_requests"):
            non_token["web_search_calls"] = float(_opt_int(server_tool["web_search_requests"]) or 0)

        return (
            CanonicalTokenUsage(
                input_uncached=_opt_int(uncached),
                input_cache_read=_opt_int(cache_read),
                input_cache_write_5m=_opt_int(cw_5m),
                input_cache_write_1h=_opt_int(cw_1h),
                output=_opt_int(out),
                reasoning=reasoning,
                non_token_units=non_token,
            ),
            "anthropic-2026.12",
        )

    # AWS Bedrock (non-Claude models: Titan, Llama, Nova, Mistral)
    if plat == "aws_bedrock":
        uncached = _opt_int(raw_usage.get("inputTokens"))
        cache_read = _opt_int(raw_usage.get("cacheReadInputTokens"))
        cw = _opt_int(raw_usage.get("cacheWriteInputTokens"))
        out = _opt_int(raw_usage.get("outputTokens"))
        return (
            CanonicalTokenUsage(
                input_uncached=uncached,
                input_cache_read=cache_read,
                input_cache_write_5m=cw,
                input_cache_write_1h=None,
                output=out,
                reasoning=None,
            ),
            "bedrock-2026.12",
        )

    # Google Vertex AI (Gemini): promptTokenCount includes cachedContentTokenCount;
    # thoughtsTokenCount is reported separately and billed as output!
    if p in ("google", "gemini") or plat == "vertex_ai":
        prompt_total = _opt_int(raw_usage.get("promptTokenCount"))
        cached = _opt_int(raw_usage.get("cachedContentTokenCount"))
        uncached = max(0, prompt_total - (cached or 0)) if prompt_total is not None else None
        candidates = _opt_int(raw_usage.get("candidatesTokenCount"))
        thoughts = _opt_int(raw_usage.get("thoughtsTokenCount"))
        if candidates is not None or thoughts is not None:
            billable_out = (candidates or 0) + (thoughts or 0)
        else:
            billable_out = None
        return (
            CanonicalTokenUsage(
                input_uncached=uncached,
                input_cache_read=cached,
                input_cache_write_5m=None,
                input_cache_write_1h=None,
                output=billable_out,
                reasoning=thoughts,
            ),
            "vertex-gemini-2026.12",
        )

    # Self-hosted vLLM (OpenAI-compatible). Like OpenAI, prompt_tokens INCLUDES any
    # prefix-cache hits, so cached tokens are a subset and must be subtracted.
    if p == "vllm" or plat == "vllm":
        prompt_total = _opt_int(raw_usage.get("prompt_tokens"))
        details_in = raw_usage.get("prompt_tokens_details") or {}
        cached = _opt_int(details_in.get("cached_tokens"))
        if cached is None:
            cached = _opt_int(raw_usage.get("prefix_cache_hits"))
        if prompt_total is not None:
            uncached = max(0, prompt_total - (cached or 0))
        else:
            uncached = None
        return (
            CanonicalTokenUsage(
                input_uncached=uncached,
                input_cache_read=cached,
                input_cache_write_5m=None,
                input_cache_write_1h=None,
                output=_opt_int(raw_usage.get("completion_tokens")),
                reasoning=None,
            ),
            "vllm-2026.12.1",
        )

    # OpenTelemetry gen_ai.* span attributes fallback
    if "gen_ai.usage.input_tokens" in raw_usage or "gen_ai.usage.output_tokens" in raw_usage:
        g_in = _opt_int(raw_usage.get("gen_ai.usage.input_tokens"))
        g_cr = _opt_int(raw_usage.get("gen_ai.usage.cache_read.input_tokens"))
        g_cw = _opt_int(raw_usage.get("gen_ai.usage.cache_write.input_tokens"))
        g_out = _opt_int(raw_usage.get("gen_ai.usage.output_tokens"))
        g_reas = _opt_int(raw_usage.get("gen_ai.usage.reasoning.output_tokens"))
        uncached = max(0, g_in - (g_cr or 0)) if g_in is not None else None
        return (
            CanonicalTokenUsage(
                input_uncached=uncached,
                input_cache_read=g_cr,
                input_cache_write_5m=g_cw,
                input_cache_write_1h=None,
                output=g_out,
                reasoning=g_reas,
            ),
            "otel-genai-2026.12",
        )

    raise ValueError(f"Unsupported provider/platform for usage normalization: {provider}/{platform}")


def normalize_gateway_payload(payload: dict[str, Any], seen_event_ids: set[str] | None = None) -> NormalizedUsageEvent:
    """Build a NormalizedUsageEvent with data-quality flags and context utilization."""
    event_id = payload["event_id"]
    flags: list[str] = list(payload.get("data_quality_flags") or [])

    if seen_event_ids is not None and event_id in seen_event_ids:
        if "duplicate_event" not in flags:
            flags.append("duplicate_event")

    if not payload.get("app_id") or not payload.get("use_case_id"):
        if "untagged" not in flags:
            flags.append("untagged")

    usage_source = payload.get("usage_source", "provider_reported")
    if usage_source == "gateway_estimated" and "estimated_usage" not in flags:
        flags.append("estimated_usage")

    ts_start_raw = payload["ts_start"]
    ts_end_raw = payload["ts_end"]
    ts_start = (
        datetime.fromisoformat(ts_start_raw.replace("Z", "+00:00")) if isinstance(ts_start_raw, str) else ts_start_raw
    )
    ts_end = datetime.fromisoformat(ts_end_raw.replace("Z", "+00:00")) if isinstance(ts_end_raw, str) else ts_end_raw
    if ts_end < ts_start or (ts_start - datetime.now(UTC)).total_seconds() > 300:
        if "clock_skew" not in flags:
            flags.append("clock_skew")

    # Either accept pre-normalized canonical usage or normalize raw_usage
    if "usage" in payload and isinstance(payload["usage"], dict) and "input_uncached" in payload["usage"]:
        u = payload["usage"]
        canonical = CanonicalTokenUsage(
            input_uncached=_opt_int(u.get("input_uncached")),
            input_cache_read=_opt_int(u.get("input_cache_read")),
            input_cache_write_5m=_opt_int(u.get("input_cache_write_5m")),
            input_cache_write_1h=_opt_int(u.get("input_cache_write_1h")),
            output=_opt_int(u.get("output")),
            reasoning=_opt_int(u.get("reasoning")),
            non_token_units=_units(u.get("non_token_units")),
        )
        mapper_version = payload.get("mapper_version", "canonical-v1.2")
    else:
        canonical, mapper_version = normalize_provider_usage(
            provider=payload["provider"],
            platform=payload["platform"],
            raw_usage=payload.get("raw_usage") or {},
            model_served=payload.get("model_served", ""),
        )

    context_window = payload.get("context_window")
    ctx_util = None
    if context_window and context_window > 0:
        ctx_util = canonical.total_input_tokens / float(context_window)

    status_code = int(payload.get("status", payload.get("status_code", 200)))
    billed_on_failure = bool(
        payload.get("billed_on_failure", status_code >= 400 and canonical.total_billable_tokens > 0)
    )

    lat = payload.get("latency_ms") or {}
    return NormalizedUsageEvent(
        event_id=event_id,
        schema_version=payload.get("schema_version", "1.2"),
        tenant_id=payload["tenant_id"],
        credential_id=payload.get("credential_id"),
        app_id=payload.get("app_id"),
        use_case_id=payload.get("use_case_id"),
        project_id=payload.get("project_id"),
        environment=payload.get("environment"),
        request_id=payload.get("request_id", event_id),
        provider_request_id=payload.get("provider_request_id"),
        provider=payload["provider"],
        platform=payload["platform"],
        region=payload.get("region", "global"),
        model_requested=payload.get("model_requested", payload["model_served"]),
        model_served=payload["model_served"],
        service_tier=payload.get("service_tier", "standard"),
        api_mode=payload.get("api_mode", "sync"),
        stream=bool(payload.get("stream", False)),
        usage=canonical,
        usage_source=usage_source,
        mapper_version=mapper_version,
        raw_usage=payload.get("raw_usage") or {},
        status_code=status_code,
        ts_start=ts_start,
        ts_end=ts_end,
        provider_account_id=payload.get("provider_account_id"),
        workflow_id=payload.get("workflow_id"),
        agent_run_id=payload.get("agent_run_id"),
        step_id=payload.get("step_id"),
        session_id_hash=payload.get("session_id_hash"),
        end_user_id_hash=payload.get("end_user_id_hash"),
        trace_id=payload.get("trace_id"),
        span_id=payload.get("span_id"),
        finish_reason=payload.get("finish_reason"),
        error_category=payload.get("error_category"),
        attempt_number=int(payload.get("attempt", payload.get("attempt_number", 1))),
        retry_of=payload.get("retry_of"),
        fallback_from_model=payload.get("fallback_from_model"),
        billed_on_failure=billed_on_failure,
        client_disconnected=bool(payload.get("client_disconnected", False)),
        tokens_after_disconnect=_opt_int(payload.get("tokens_after_disconnect")),
        latency_total_ms=lat.get("total") if isinstance(lat, dict) else payload.get("latency_total_ms"),
        latency_ttft_ms=lat.get("ttft") if isinstance(lat, dict) else payload.get("latency_ttft_ms"),
        gateway_overhead_ms=lat.get("gateway_overhead")
        if isinstance(lat, dict)
        else payload.get("gateway_overhead_ms"),
        prompt_id=payload.get("prompt_id"),
        prompt_version=payload.get("prompt_version"),
        prefix_hash=payload.get("prefix_hash"),
        request_hash=payload.get("request_hash"),
        context_window=context_window,
        context_utilization=ctx_util,
        budget_decision=payload.get("budget_decision", "allow"),
        content_captured=bool(payload.get("content_captured", False)),
        redaction_status=payload.get("redaction_status", "not_captured"),
        data_quality_flags=flags,
    )
