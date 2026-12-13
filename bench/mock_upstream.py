"""A stand-in for Bifrost that answers OpenAI-style chat completions after a fixed
delay (MOCK_LATENCY_MS, default 0), streaming or not. Used only for benchmarks."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

LATENCY = float(os.getenv("MOCK_LATENCY_MS", "0")) / 1000
app = FastAPI()


@app.post("/v1/{path:path}")
async def complete(path: str, request: Request) -> Any:
    body = await request.json()
    await asyncio.sleep(LATENCY)
    usage = {"prompt_tokens": 1200, "completion_tokens": 80}
    if not body.get("stream"):
        return JSONResponse(
            {
                "model": body.get("model"),
                "choices": [{"finish_reason": "stop", "message": {"content": "ok"}}],
                "usage": usage,
            }
        )

    async def events() -> AsyncIterator[bytes]:
        for word in ("hello", " world"):
            chunk = {"model": body.get("model"), "choices": [{"delta": {"content": word}}]}
            yield f"data: {json.dumps(chunk)}\n\n".encode()
        final = {"choices": [{"finish_reason": "stop"}], "usage": usage}
        yield f"data: {json.dumps(final)}\n\ndata: [DONE]\n\n".encode()

    return StreamingResponse(events(), media_type="text/event-stream")
