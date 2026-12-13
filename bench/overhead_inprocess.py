"""In-process measurement of the edge guard's own overhead.

Drives the edge guard through ASGI (no network) against a stub upstream that
answers immediately, with the budget check reading counters from an in-memory
Valkey stand-in. Reports the X-Gateway-Overhead-Ms the guard measures for itself
(authentication, policy, budget check, event preparation) and the full request
time through the ASGI stack.

This isolates the guard's code cost. It excludes the network hop and Bifrost;
measure those with bench/k6-gateway-overhead.js against the Compose stack.

    python bench/overhead_inprocess.py [requests]
"""

from __future__ import annotations

import asyncio
import json
import os
import platform
import statistics
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services" / "gateway"))
os.environ.setdefault("EDGE_GUARD_DEV_MODE", "true")
os.environ.setdefault("BUFFER_DIR", tempfile.mkdtemp(prefix="edge-bench-"))
os.environ.setdefault("SPOOL_REPLAY_INTERVAL_SECONDS", "3600")

import fakeredis  # noqa: E402
import httpx  # noqa: E402
from edge_plugin import main as edge  # noqa: E402

UPSTREAM_BODY = {
    "model": "claude-sonnet-5-5",
    "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
    "usage": {"input_tokens": 1200, "output_tokens": 80},
}
REQUEST = {
    "model": "claude-sonnet-5-5",
    "messages": [
        {"role": "system", "content": "You are a support assistant. " * 40},
        {"role": "user", "content": "hi"},
    ],
}


def pct(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(q / 100 * (len(ordered) - 1))))]


async def run(n: int) -> dict[str, object]:
    valkey = fakeredis.FakeAsyncRedis()
    month = datetime.now(UTC).strftime("%Y-%m")
    await valkey.set(f"spend:org-default:{month}:credential:cred-support-prod", "100")
    edge.set_clients(
        httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=UPSTREAM_BODY))),
        httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={}))),
        valkey,
    )
    edge.SPEND_CACHE_SECONDS = 0  # read the counters on every call: the worst case
    headers = {"Authorization": "Bearer vk-demo-support-prod", "x-llm-use-case": "uc-support-ticket"}
    transport = httpx.ASGITransport(app=edge.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://edge") as client:
        for _ in range(200):  # warm-up
            await client.post("/v1/chat/completions", json=REQUEST, headers=headers)
        overhead, total = [], []
        for _ in range(n):
            t0 = time.perf_counter()
            resp = await client.post("/v1/chat/completions", json=REQUEST, headers=headers)
            total.append((time.perf_counter() - t0) * 1000)
            assert resp.status_code == 200, resp.text
            overhead.append(float(resp.headers["x-gateway-overhead-ms"]))
    await asyncio.gather(*edge._background_tasks, return_exceptions=True)
    return {
        "requests": n,
        "python": platform.python_version(),
        "machine": f"{platform.system()} {platform.machine()}",
        "guard_overhead_ms": {
            k: round(v, 3)
            for k, v in (
                ("p50", pct(overhead, 50)),
                ("p95", pct(overhead, 95)),
                ("p99", pct(overhead, 99)),
                ("mean", statistics.fmean(overhead)),
            )
        },
        "asgi_round_trip_ms": {
            k: round(v, 3) for k, v in (("p50", pct(total, 50)), ("p95", pct(total, 95)), ("p99", pct(total, 99)))
        },
        "slo": {"p50_ms": 5, "p99_ms": 25},
    }


if __name__ == "__main__":
    print(json.dumps(asyncio.run(run(int(sys.argv[1]) if len(sys.argv) > 1 else 5000)), indent=2))
