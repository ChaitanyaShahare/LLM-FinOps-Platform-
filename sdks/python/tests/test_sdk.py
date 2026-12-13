"""Unit tests for the thin Python FinOps SDK helper."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from llm_finops_sdk import FinOpsContext, generate_traceparent


class TestPythonSDK(unittest.TestCase):
    def test_headers_and_traceparent(self) -> None:
        tp = generate_traceparent()
        parts = tp.split("-")
        self.assertEqual(len(parts), 4)
        self.assertEqual(parts[0], "00")
        self.assertEqual(len(parts[1]), 32)
        self.assertEqual(len(parts[2]), 16)

        ctx = FinOpsContext(
            gateway_url="http://localhost:8081/v1",
            virtual_key="vk-demo-support-prod",
            use_case="uc-support-ticket",
            project="retail-support",
            prompt_id="support-reply",
            prompt_version="14",
        )
        hdrs = ctx.headers(workflow_id="wf-1", step="draft", session_id="s-1", end_user="u-1", attempt=2)
        self.assertEqual(hdrs["Authorization"], "Bearer vk-demo-support-prod")
        self.assertEqual(hdrs["x-llm-use-case"], "uc-support-ticket")
        self.assertEqual(hdrs["x-llm-prompt-version"], "14")
        self.assertEqual(hdrs["x-llm-attempt"], "2")
        self.assertTrue(hdrs["traceparent"].startswith("00-"))
        # No region unless one is set: a placeholder such as "global" would fail a
        # residency check wherever the gateway trusts the client's region.
        self.assertNotIn("x-llm-region", hdrs)
        regional = FinOpsContext("http://gw/v1", "vk", "uc", region="ap-south-1")
        self.assertEqual(regional.headers()["x-llm-region"], "ap-south-1")

    def test_record_outcome_requires_url_and_sends_api_key(self) -> None:
        ctx_no_cp = FinOpsContext(
            gateway_url="http://localhost:8081/v1",
            virtual_key="vk-demo-support-prod",
            use_case="uc-support-ticket",
        )
        with self.assertRaises(ValueError):
            ctx_no_cp.record_outcome(workflow_id="wf-1", outcome="ticket_resolved")

        ctx = FinOpsContext(
            gateway_url="http://localhost:8081/v1",
            virtual_key="vk-demo-support-prod",
            use_case="uc-support-ticket",
            control_plane_url="http://localhost:8090/",
            control_plane_api_key="ingest-key-secret",
        )
        fake_resp = MagicMock()
        fake_resp.json.return_value = {"use_case_id": "uc-support-ticket", "total_outcomes": 1}
        with patch("httpx.post", return_value=fake_resp) as mock_post:
            result = ctx.record_outcome(workflow_id="wf-1", outcome="ticket_resolved", units_completed=2)

        self.assertEqual(result, {"use_case_id": "uc-support-ticket", "total_outcomes": 1})
        mock_post.assert_called_once_with(
            "http://localhost:8090/v1/outcomes",
            headers={"X-API-Key": "ingest-key-secret"},
            json={
                "use_case_id": "uc-support-ticket",
                "workflow_id": "wf-1",
                "outcome": "ticket_resolved",
                "units_completed": 2,
            },
            timeout=5.0,
        )
        fake_resp.raise_for_status.assert_called_once()


if __name__ == "__main__":
    unittest.main()
