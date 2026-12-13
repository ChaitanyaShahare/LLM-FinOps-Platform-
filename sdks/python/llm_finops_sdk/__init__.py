"""Thin Python SDK Helper for Enterprise LLM FinOps Attribution & Outcome Tracking.

Usage with OpenAI / Anthropic / httpx:
    from llm_finops_sdk import FinOpsContext
    ctx = FinOpsContext(
        gateway_url="http://localhost:8081/v1",
        virtual_key="vk-demo-support-prod",
        use_case="uc-support-ticket",
        project="retail-support",
        prompt_id="support-reply",
        prompt_version="v14",
    )
    headers = ctx.headers(workflow_id="wf-123", step="draft", end_user="user-42")
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from typing import Any, cast


def generate_traceparent() -> str:
    """Create a W3C traceparent header when no OpenTelemetry span is active."""
    trace_id = secrets.token_hex(16)
    span_id = secrets.token_hex(8)
    return f"00-{trace_id}-{span_id}-01"


@dataclass
class FinOpsContext:
    gateway_url: str
    virtual_key: str
    use_case: str
    project: str | None = None
    prompt_id: str | None = None
    prompt_version: str | None = None
    # Sent as x-llm-region only when set. The gateway uses it for residency only when
    # TRUST_CLIENT_REGION is on and PROVIDER_REGIONS has no entry for the provider.
    region: str | None = None
    control_plane_url: str | None = None
    control_plane_api_key: str | None = None

    def headers(
        self,
        workflow_id: str | None = None,
        step: str | None = None,
        session_id: str | None = None,
        end_user: str | None = None,
        attempt: int = 1,
        traceparent: str | None = None,
    ) -> dict[str, str]:
        hdrs: dict[str, str] = {
            "Authorization": f"Bearer {self.virtual_key}",
            "x-llm-use-case": self.use_case,
            "x-llm-attempt": str(attempt),
            "traceparent": traceparent or generate_traceparent(),
        }
        if self.region:
            hdrs["x-llm-region"] = self.region
        if self.project:
            hdrs["x-llm-project"] = self.project
        if self.prompt_id:
            hdrs["x-llm-prompt-id"] = self.prompt_id
        if self.prompt_version:
            hdrs["x-llm-prompt-version"] = self.prompt_version
        if workflow_id:
            hdrs["x-llm-workflow-id"] = workflow_id
        if step:
            hdrs["x-llm-step"] = step
        if session_id:
            hdrs["x-llm-session-id"] = session_id
        if end_user:
            hdrs["x-llm-end-user"] = end_user
        return hdrs

    def record_outcome(
        self,
        workflow_id: str,
        outcome: str,
        units_completed: int = 1,
    ) -> dict[str, Any]:
        """Report a business outcome (e.g. ``ticket_resolved``) for a workflow. Needs
        ``control_plane_url`` and an API key with the ``ingest`` permission. Returns
        ``{"use_case_id": ..., "total_outcomes": n}``: the units recorded so far for this
        use case and outcome."""
        if not self.control_plane_url:
            raise ValueError("control_plane_url must be set to record outcome events")
        import httpx  # noqa: PLC0415 - imported only when outcomes are recorded

        headers = {"X-API-Key": self.control_plane_api_key} if self.control_plane_api_key else {}
        resp = httpx.post(
            f"{self.control_plane_url.rstrip('/')}/v1/outcomes",
            headers=headers,
            json={
                "use_case_id": self.use_case,
                "workflow_id": workflow_id,
                "outcome": outcome,
                "units_completed": units_completed,
            },
            timeout=5.0,
        )
        resp.raise_for_status()
        return cast(dict[str, Any], resp.json())
