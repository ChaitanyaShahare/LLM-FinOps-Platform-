"""Edge guard tests against a stub upstream (Bifrost) and a stub control plane."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import fakeredis
import httpx
import pytest
from edge_plugin import main as edge
from fastapi.testclient import TestClient

SUPPORT_KEY = {"Authorization": "Bearer vk-demo-support-prod"}
DEV_KEY = {"Authorization": "Bearer vk-demo-agent-dev"}


class Stubs:
    def __init__(self) -> None:
        self.shipped: list[dict[str, Any]] = []
        self.control_plane_up = True
        self.upstream_status = 200
        self.stream_chunks: list[str] = []
        self.extra_response: dict[str, Any] = {}
        self.feed: dict[str, Any] = {}
        self.feed_requests: list[dict[str, str]] = []
        self.feed_status: int | None = None  # answer the feed with this error status
        self.ingest_status: int | None = None  # answer event ingestion with this error status
        self.reject_ids: set[str] = set()
        self.batch_calls = 0

    def upstream(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body.get("stream"):
            text = "".join(f"data: {c}\n\n" for c in self.stream_chunks) + "data: [DONE]\n\n"
            return httpx.Response(self.upstream_status, text=text, headers={"content-type": "text/event-stream"})
        return httpx.Response(
            self.upstream_status,
            json={
                "model": body["model"],
                "choices": [{"finish_reason": "stop", "message": {"content": "ok"}}],
                "usage": {"input_tokens": 12, "output_tokens": 3},
                **self.extra_response,
            },
        )

    def control_plane(self, request: httpx.Request) -> httpx.Response:
        if not self.control_plane_up:
            raise httpx.ConnectError("control plane down")
        if request.url.path == "/v1/gateway/credentials":
            self.feed_requests.append(dict(request.headers))
            if self.feed_status is not None:
                return httpx.Response(self.feed_status, json={"detail": "refused"})
            if request.headers.get("if-none-match") == '"v1"':
                return httpx.Response(304)
            return httpx.Response(200, json=self.feed, headers={"ETag": '"v1"'})
        if self.ingest_status is not None:
            return httpx.Response(self.ingest_status, json={"detail": "refused"})
        if request.url.path.endswith("/ingest-batch"):
            batch = json.loads(request.content)
            results = []
            for event in batch:
                if event.get("event_id") in self.reject_ids:
                    results.append({"status": "rejected", "event_id": event["event_id"], "error": "bad"})
                else:
                    self.shipped.append(event)
                    results.append({"status": "accepted", "event_id": event["event_id"]})
            self.batch_calls += 1
            return httpx.Response(200, json={"results": results})
        self.shipped.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True})


@pytest.fixture()
def stubs() -> Iterator[Stubs]:
    s = Stubs()
    edge.set_clients(
        httpx.AsyncClient(transport=httpx.MockTransport(s.upstream)),
        httpx.AsyncClient(transport=httpx.MockTransport(s.control_plane)),
    )
    leftovers = [edge.SPOOL_FILE, edge.SPOOL_FILE.with_suffix(".replaying"), edge.SPOOL_QUARANTINE]
    leftovers += list(edge.BUFFER_DIR.glob("refused-events.*.jsonl")) if edge.BUFFER_DIR.exists() else []
    for leftover in leftovers:
        if leftover.exists():
            leftover.unlink()
    yield s
    edge.set_clients(None, None)


def _wait_for(predicate: Any, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("condition not met in time")


def _chat(model: str = "claude-sonnet-5-5", **extra: Any) -> dict[str, Any]:
    return {"model": model, "messages": [{"role": "user", "content": "hi"}], **extra}


def test_missing_key_is_401(stubs: Stubs) -> None:
    with TestClient(edge.app) as client:
        assert client.post("/v1/chat/completions", json=_chat()).status_code == 401


def test_unknown_key_is_403(stubs: Stubs) -> None:
    with TestClient(edge.app) as client:
        resp = client.post("/v1/chat/completions", json=_chat(), headers={"Authorization": "Bearer nope"})
        assert resp.status_code == 403


def test_frontier_model_blocked_in_dev(stubs: Stubs) -> None:
    with TestClient(edge.app) as client:
        resp = client.post(
            "/v1/chat/completions",
            json=_chat("claude-opus-5-5"),
            headers={**DEV_KEY, "x-llm-use-case": "uc-credit-memo"},
        )
        assert resp.status_code == 403


def test_use_case_mandatory_after_grace_period(stubs: Stubs) -> None:
    with TestClient(edge.app) as client:
        resp = client.post("/v1/chat/completions", json=_chat("claude-haiku-5-5"), headers=DEV_KEY)
        assert resp.status_code == 400


def test_region_outside_residency_is_blocked(stubs: Stubs) -> None:
    with TestClient(edge.app) as client:
        resp = client.post("/v1/chat/completions", json=_chat(), headers={**SUPPORT_KEY, "x-llm-region": "eu-west-1"})
        assert resp.status_code == 403


def test_success_ships_event_with_provider_from_model(stubs: Stubs) -> None:
    with TestClient(edge.app) as client:
        resp = client.post("/v1/chat/completions", json=_chat("claude-sonnet-5-5"), headers=SUPPORT_KEY)
        assert resp.status_code == 200
        assert "X-Gateway-Overhead-Ms" in resp.headers
        _wait_for(lambda: len(stubs.shipped) == 1)
    event = stubs.shipped[0]
    assert (event["provider"], event["platform"]) == ("anthropic", "anthropic_direct")  # D8: was "openai"
    assert event["region"] == "ap-south-1"  # credential home region, not an unconstrained "global"
    assert event["tenant_id"] == "org-default"
    assert event["raw_usage"] == {"input_tokens": 12, "output_tokens": 3}


@pytest.mark.parametrize(
    ("model", "provider", "platform", "bare"),
    [
        ("gpt-4o-mini", "openai", "openai_direct", "gpt-4o-mini"),
        ("anthropic/claude-haiku-5-5", "anthropic", "anthropic_direct", "claude-haiku-5-5"),
        ("gemini-2.5-pro", "google", "vertex_ai", "gemini-2.5-pro"),
        ("bedrock/anthropic.claude-sonnet-5-5-v1:0", "bedrock", "aws_bedrock", "anthropic.claude-sonnet-5-5-v1:0"),
    ],
)
def test_resolve_provider(model: str, provider: str, platform: str, bare: str) -> None:
    assert edge.resolve_provider(model, {}) == (provider, platform, bare)


def test_stream_records_upstream_status_and_usage(stubs: Stubs) -> None:
    stubs.stream_chunks = [
        json.dumps({"model": "claude-sonnet-5-5", "choices": [{"delta": {"content": "x"}}]}),
        json.dumps(
            {
                "model": "claude-sonnet-5-5",
                "choices": [{"finish_reason": "length"}],
                "usage": {"input_tokens": 5, "output_tokens": 7},
            }
        ),
    ]
    stubs.upstream_status = 200
    with TestClient(edge.app) as client:
        resp = client.post("/v1/chat/completions", json=_chat(stream=True), headers=SUPPORT_KEY)
        assert resp.status_code == 200
        _wait_for(lambda: len(stubs.shipped) == 1)
    event = stubs.shipped[0]
    assert event["status"] == 200
    assert event["finish_reason"] == "length"
    assert event["raw_usage"] == {"input_tokens": 5, "output_tokens": 7}


def test_stream_upstream_error_is_recorded(stubs: Stubs) -> None:
    stubs.upstream_status = 503
    with TestClient(edge.app) as client:
        resp = client.post("/v1/chat/completions", json=_chat(stream=True), headers=SUPPORT_KEY)
        _wait_for(lambda: len(stubs.shipped) == 1)
    assert resp.status_code == 503  # the client sees the upstream status, not 200
    assert stubs.shipped[0]["status"] == 503


def test_undelivered_events_are_spooled_then_replayed(stubs: Stubs) -> None:
    stubs.control_plane_up = False
    with TestClient(edge.app) as client:
        client.post("/v1/chat/completions", json=_chat(), headers=SUPPORT_KEY)
        _wait_for(edge.SPOOL_FILE.exists)
    assert stubs.shipped == []
    stubs.control_plane_up = True
    delivered = asyncio.run(edge.replay_spool_once())
    assert delivered == 1
    assert len(stubs.shipped) == 1
    assert not edge.SPOOL_FILE.exists()


def test_successful_delivery_is_not_spooled(stubs: Stubs) -> None:
    with TestClient(edge.app) as client:
        client.post("/v1/chat/completions", json=_chat(), headers=SUPPORT_KEY)
        _wait_for(lambda: len(stubs.shipped) == 1)
    assert not edge.SPOOL_FILE.exists()


def test_spool_is_bounded(stubs: Stubs, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(edge, "SPOOL_MAX_BYTES", 10)
    before = edge.DROPPED_EVENTS
    asyncio.run(edge._spool_event({"event_id": "too-big", "padding": "x" * 100}))
    assert edge.DROPPED_EVENTS == before + 1
    assert not edge.SPOOL_FILE.exists()


def test_refused_events_leave_the_spool_and_401_is_retried_for_a_while(stubs: Stubs) -> None:
    """403 (tenant suspended, wrong tenant) will never be accepted: those events move to a
    per-tenant refused file instead of filling the spool. 401 (key rotation) is retried
    until the event is older than UNAUTHORIZED_RETRY_SECONDS."""
    old = (datetime.now(UTC) - timedelta(days=2)).isoformat()
    fresh = datetime.now(UTC).isoformat()
    for event_id, ts in (("e-old", old), ("e-new", fresh)):
        asyncio.run(edge._spool_event({"event_id": event_id, "tenant_id": "bank-z", "ts_end": ts}))
    before = edge.REFUSED_EVENTS
    stubs.ingest_status = 401
    asyncio.run(edge.replay_spool_once())
    refused = edge.BUFFER_DIR / "refused-events.bank-z.jsonl"
    assert [json.loads(line)["event_id"] for line in refused.read_text().splitlines()] == ["e-old"]
    assert [json.loads(line)["event_id"] for line in edge.SPOOL_FILE.read_text().splitlines()] == ["e-new"]
    stubs.ingest_status = 403
    asyncio.run(edge.replay_spool_once())
    assert not edge.SPOOL_FILE.exists() and edge.REFUSED_EVENTS == before + 2
    assert json.loads(refused.read_text().splitlines()[-1])["_refused_status"] == 403
    # A live event refused with 403 does not enter the spool either.
    asyncio.run(edge._ship_event({"event_id": "e-live", "tenant_id": "bank-z", "ts_end": fresh}))
    assert not edge.SPOOL_FILE.exists() and edge.REFUSED_EVENTS == before + 3


def test_oversized_request_bodies_are_refused(stubs: Stubs, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(edge, "MAX_REQUEST_BYTES", 1000)
    with TestClient(edge.app) as client:
        big = _chat(padding="x" * 2000)
        assert client.post("/v1/chat/completions", json=big, headers=SUPPORT_KEY).status_code == 413
        # Without a Content-Length (chunked), the cap applies while reading.
        chunks = iter([json.dumps(big).encode()[i : i + 500] for i in range(0, 2100, 500)])
        resp = client.post(
            "/v1/chat/completions", content=chunks, headers={**SUPPORT_KEY, "content-type": "application/json"}
        )
        assert resp.status_code == 413
        assert client.post("/v1/chat/completions", json=_chat(), headers=SUPPORT_KEY).status_code == 200


class _DownValkey:
    async def mget(self, keys: list[str]) -> list[Any]:
        raise ConnectionError("valkey down")


@pytest.mark.parametrize(("mode", "status"), [("open", 200), ("closed", 503)])
def test_budget_fail_mode_when_counters_are_unreachable(
    feed_cache: Stubs, monkeypatch: pytest.MonkeyPatch, mode: str, status: int
) -> None:
    monkeypatch.setattr(edge, "BUDGET_FAIL_MODE", mode)
    asyncio.run(edge.refresh_credentials_once())
    upstream = httpx.AsyncClient(transport=httpx.MockTransport(feed_cache.upstream))
    control = httpx.AsyncClient(transport=httpx.MockTransport(feed_cache.control_plane))
    edge.set_clients(upstream, control, _DownValkey())
    edge._spend_cache.clear()
    with TestClient(edge.app) as client:
        resp = client.post("/v1/chat/completions", json=_chat(), headers=FEED_KEY)  # block budget applies
        assert resp.status_code == status
        health = client.get("/health").json()["budgets"]
    assert health["fail_mode"] == mode and health["unenforced_calls"] >= 1


def test_load_virtual_keys_accepts_raw_mapping(tmp_path: Any) -> None:
    path = tmp_path / "keys.json"
    path.write_text(json.dumps({"vk-raw": {"credential_id": "c", "tenant_id": "t"}}), encoding="utf-8")
    keys = edge.load_virtual_keys(str(path))
    assert list(keys.values()) == [{"credential_id": "c", "tenant_id": "t"}]
    assert "vk-raw" not in keys  # stored by digest only


def test_replay_sends_batches_and_drops_only_acknowledged_events(stubs: Stubs) -> None:
    for i in range(5):
        asyncio.run(edge._spool_event({"event_id": f"e{i}"}))
    stubs.reject_ids = {"e3"}  # malformed: acknowledged as rejected, not retried
    stubs.control_plane_up = False
    assert asyncio.run(edge.replay_spool_once()) == 0
    assert edge.SPOOL_FILE.exists()  # nothing acknowledged, nothing lost
    stubs.control_plane_up = True
    assert asyncio.run(edge.replay_spool_once()) == 5
    assert stubs.batch_calls == 1
    assert [e["event_id"] for e in stubs.shipped] == ["e0", "e1", "e2", "e4"]
    assert not edge.SPOOL_FILE.exists()


@pytest.mark.parametrize(("status", "kept"), [(503, True), (401, True), (429, True), (422, False)])
def test_single_delivery_retries_unless_malformed(stubs: Stubs, status: int, kept: bool) -> None:
    edge.set_clients(None, httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(status))))
    asyncio.run(edge._ship_event({"event_id": "x"}))
    assert edge.SPOOL_FILE.exists() is kept


# ------------------------------------------------------------------ credentials from the control plane


FEED = {
    "tenant_id": "org-x",
    "tenant_allowed_regions": ["ap-south-1"],
    "credentials": [
        {
            "credential_id": "c-feed",
            "tenant_id": "org-x",
            "app_id": "app-feed",
            "key_sha256": hashlib.sha256(b"vk_feed_key").hexdigest(),
            "environment": "prod",
            "status": "active",
            "default_use_case_id": None,
            "allowed_models": [],
            "allowed_regions": [],
            "home_region": "ap-south-1",
            "spend_limit_usd": None,
            "budgets": [{"scope": "application:app-feed", "amount": "100.0000", "mode": "block"}],
        }
    ],
}
FEED_KEY = {"Authorization": "Bearer vk_feed_key", "x-llm-use-case": "uc-1"}


@pytest.fixture()
def feed_cache(stubs: Stubs, monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Stubs:
    monkeypatch.setattr(edge, "VIRTUAL_KEY_CACHE", {})
    monkeypatch.setattr(edge, "CREDENTIALS_SNAPSHOT", tmp_path / "snapshot.json")
    monkeypatch.setattr(edge, "CREDENTIALS_STATE", {"etag": None, "last_sync": None, "last_error": None})
    stubs.feed = FEED
    return stubs


def test_credentials_refresh_with_etag_and_survive_outage(feed_cache: Stubs) -> None:
    assert asyncio.run(edge.refresh_credentials_once()) is True
    cred = next(iter(edge.VIRTUAL_KEY_CACHE.values()))
    assert cred["allowed_regions"] == ["ap-south-1"]  # tenant policy applies when the credential has none
    assert asyncio.run(edge.refresh_credentials_once()) is False  # 304 Not Modified
    assert feed_cache.feed_requests[-1]["if-none-match"] == '"v1"'
    feed_cache.control_plane_up = False
    assert asyncio.run(edge.refresh_credentials_once()) is False
    assert len(edge.VIRTUAL_KEY_CACHE) == 1  # last good credentials stay in force
    assert edge.CREDENTIALS_STATE["last_error"] == "ConnectError"
    # A restart while the control plane is down starts from the snapshot.
    assert edge.credentials_from_feed(json.loads(edge.CREDENTIALS_SNAPSHOT.read_text())) == edge.VIRTUAL_KEY_CACHE


def test_refused_ingest_key_drops_its_credentials_but_an_outage_keeps_them(feed_cache: Stubs) -> None:
    """A 5xx is an outage: keep the last good credentials. A 401/403 means the tenant's key
    was revoked or the tenant suspended or offboarded: its virtual keys must stop working."""
    assert asyncio.run(edge.refresh_credentials_once()) is True
    feed_cache.feed_status = 503
    assert asyncio.run(edge.refresh_credentials_once()) is False
    assert len(edge.VIRTUAL_KEY_CACHE) == 1
    feed_cache.feed_status = 403
    assert asyncio.run(edge.refresh_credentials_once()) is True
    assert edge.VIRTUAL_KEY_CACHE == {}
    assert edge.CREDENTIALS_STATE["last_error"] == "HTTP 403"
    # The snapshot no longer holds them either, so a restart does not bring them back.
    assert edge.credentials_from_feed(json.loads(edge.CREDENTIALS_SNAPSHOT.read_text())) == {}
    feed_cache.feed_status = None
    assert asyncio.run(edge.refresh_credentials_once()) is True  # reinstated: credentials return
    assert len(edge.VIRTUAL_KEY_CACHE) == 1


def _valkey(spend: dict[str, float]) -> Any:
    client = fakeredis.FakeAsyncRedis()
    month = datetime.now(UTC).strftime("%Y-%m")

    async def load() -> None:
        for scope, amount in spend.items():
            await client.set(f"spend:org-x:{month}:{scope}", str(amount))

    asyncio.run(load())
    return client


@pytest.mark.parametrize(
    ("spent", "status", "budget_status"),
    [(10.0, 200, "allow"), (85.0, 200, "warn"), (100.0, 429, None)],
)
def test_budgets_enforced_from_valkey_counters(
    feed_cache: Stubs, spent: float, status: int, budget_status: str | None
) -> None:
    asyncio.run(edge.refresh_credentials_once())
    upstream = httpx.AsyncClient(transport=httpx.MockTransport(feed_cache.upstream))
    control = httpx.AsyncClient(transport=httpx.MockTransport(feed_cache.control_plane))
    edge.set_clients(upstream, control, _valkey({"application:app-feed": spent}))
    with TestClient(edge.app) as client:
        resp = client.post("/v1/chat/completions", json=_chat(), headers=FEED_KEY)
    assert resp.status_code == status
    assert resp.headers.get("x-budget-status") == budget_status


def test_throttle_budget_flags_production_and_blocks_dev(feed_cache: Stubs) -> None:
    feed = json.loads(json.dumps(FEED))
    feed["credentials"][0]["budgets"][0]["mode"] = "throttle"
    feed_cache.feed = feed
    asyncio.run(edge.refresh_credentials_once())
    upstream = httpx.AsyncClient(transport=httpx.MockTransport(feed_cache.upstream))
    control = httpx.AsyncClient(transport=httpx.MockTransport(feed_cache.control_plane))
    edge.set_clients(upstream, control, _valkey({"application:app-feed": 150.0}))
    with TestClient(edge.app) as client:
        assert (
            client.post("/v1/chat/completions", json=_chat(), headers=FEED_KEY).headers["x-budget-status"] == "throttle"
        )
        next(iter(edge.VIRTUAL_KEY_CACHE.values()))["environment"] = "dev"
        assert client.post("/v1/chat/completions", json=_chat(), headers=FEED_KEY).status_code == 429


def test_valkey_outage_fails_open(feed_cache: Stubs) -> None:
    class Down:
        async def mget(self, keys: list[str]) -> list[Any]:
            raise ConnectionError("valkey down")

    asyncio.run(edge.refresh_credentials_once())
    upstream = httpx.AsyncClient(transport=httpx.MockTransport(feed_cache.upstream))
    control = httpx.AsyncClient(transport=httpx.MockTransport(feed_cache.control_plane))
    edge.set_clients(upstream, control, Down())
    with TestClient(edge.app) as client:
        assert client.post("/v1/chat/completions", json=_chat(), headers=FEED_KEY).status_code == 200


# ------------------------------------------------------------------ residency and routing


def test_residency_uses_the_providers_configured_region(stubs: Stubs, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(edge, "PROVIDER_REGIONS", {"anthropic": "eu-west-1"})
    with TestClient(edge.app) as client:
        # The client claims an allowed region, but Anthropic is configured to run in eu-west-1.
        headers = {**SUPPORT_KEY, "x-llm-region": "ap-south-1"}
        assert client.post("/v1/chat/completions", json=_chat(), headers=headers).status_code == 403
    monkeypatch.setattr(edge, "PROVIDER_REGIONS", {"anthropic": "us-east-1"})
    with TestClient(edge.app) as client:
        assert client.post("/v1/chat/completions", json=_chat(), headers=SUPPORT_KEY).status_code == 200
        _wait_for(lambda: len(stubs.shipped) == 1)
    assert stubs.shipped[0]["region"] == "us-east-1"


def test_fallback_provider_reported_by_bifrost_is_recorded(stubs: Stubs, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(edge, "PROVIDER_REGIONS", {"bedrock": "ap-south-1"})
    stubs.extra_response = {"extra_fields": {"provider": "bedrock"}}
    with TestClient(edge.app) as client:
        client.post("/v1/chat/completions", json=_chat(), headers=SUPPORT_KEY)
        _wait_for(lambda: len(stubs.shipped) == 1)
    event = stubs.shipped[0]
    assert (event["provider"], event["platform"], event["region"]) == ("bedrock", "aws_bedrock", "ap-south-1")
    assert event["routed_by_fallback"] is True


def test_residency_fails_closed_when_the_region_is_unknown(stubs: Stubs, monkeypatch: pytest.MonkeyPatch) -> None:
    """Outside dev mode a client's x-llm-region header does not decide residency: with no
    PROVIDER_REGIONS entry, a credential that restricts regions is refused."""
    monkeypatch.setattr(edge, "PROVIDER_REGIONS", {})
    monkeypatch.setattr(edge, "TRUST_CLIENT_REGION", False)
    with TestClient(edge.app) as client:
        headers = {**SUPPORT_KEY, "x-llm-region": "ap-south-1"}  # an allowed region, claimed by the client
        resp = client.post("/v1/chat/completions", json=_chat(), headers=headers)
        assert resp.status_code == 403 and "PROVIDER_REGIONS" in resp.text
        assert client.get("/health").json()["residency"]["trust_client_region"] is False


def test_fallback_outside_policy_is_flagged(stubs: Stubs, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(edge, "PROVIDER_REGIONS", {"anthropic": "ap-south-1", "bedrock": "eu-west-1"})
    monkeypatch.setattr(edge, "RESIDENCY_VIOLATIONS", 0)
    stubs.extra_response = {"extra_fields": {"provider": "bedrock"}}
    with TestClient(edge.app) as client:
        assert client.post("/v1/chat/completions", json=_chat(), headers=SUPPORT_KEY).status_code == 200
        _wait_for(lambda: len(stubs.shipped) == 1)
        assert client.get("/health").json()["residency"]["fallback_violations"] == 1
    event = stubs.shipped[0]
    assert (event["region"], event["routed_by_fallback"], event["residency_violation"]) == ("eu-west-1", True, True)


def test_overhead_header_is_fractional_milliseconds(stubs: Stubs) -> None:
    with TestClient(edge.app) as client:
        # The first call pays one-off import and connection costs (seconds under coverage).
        client.post("/v1/chat/completions", json=_chat(), headers=SUPPORT_KEY)
        resp = client.post("/v1/chat/completions", json=_chat(), headers=SUPPORT_KEY)
    value = resp.headers["x-gateway-overhead-ms"]
    assert len(value.split(".")[1]) == 3
    assert 0 <= float(value) < 50


def test_tenant_salt_from_the_feed_is_used_for_hashing() -> None:
    feed = {"tenant_id": "bank-b", "tenant_hash_salt": "b" * 64, "credentials": []}
    try:
        edge.credentials_from_feed(feed)
        with_salt = edge._salted_hash("user-1", "bank-b")
        default = edge._salted_hash("user-1", "bank-c")
        assert with_salt != default
        expected = hashlib.sha256(f"{'b' * 64}:bank-b:user-1".encode()).hexdigest()[:32]
        assert with_salt == f"h:{expected}"
    finally:
        edge.TENANT_SALTS.clear()


# ------------------------------------------------------------------ hardening


@pytest.mark.parametrize(
    ("spend_limit", "status"),
    [
        ({"usd": "1.0000", "amount": "84.5000", "currency": "INR", "fx_rate_id": "fx-1"}, 200),  # 25.35 < 84.50
        ({"usd": "0.2000", "amount": "16.9000", "currency": "INR", "fx_rate_id": "fx-1"}, 429),
        ({"usd": "1.0000", "amount": None, "currency": "INR", "error": "No FX rate USD->INR"}, 429),  # fails closed
    ],
)
def test_spend_limit_is_compared_in_the_counters_currency(
    feed_cache: Stubs, spend_limit: dict[str, Any], status: int
) -> None:
    feed = json.loads(json.dumps(FEED))
    feed["credentials"][0].update(environment="dev", spend_limit_usd=spend_limit["usd"], spend_limit=spend_limit)
    feed_cache.feed = feed
    asyncio.run(edge.refresh_credentials_once())
    upstream = httpx.AsyncClient(transport=httpx.MockTransport(feed_cache.upstream))
    control = httpx.AsyncClient(transport=httpx.MockTransport(feed_cache.control_plane))
    edge.set_clients(upstream, control, _valkey({"credential:c-feed": 25.35}))
    with TestClient(edge.app) as client:
        assert client.post("/v1/chat/completions", json=_chat(), headers=FEED_KEY).status_code == status


def test_use_case_budget_applies_to_the_use_case_a_call_names(feed_cache: Stubs) -> None:
    feed = json.loads(json.dumps(FEED))
    feed["credentials"][0]["budgets"] = []
    feed["use_case_budgets"] = {"uc-restricted": {"scope": "use_case:uc-restricted", "amount": "1", "mode": "block"}}
    feed_cache.feed = feed
    asyncio.run(edge.refresh_credentials_once())
    upstream = httpx.AsyncClient(transport=httpx.MockTransport(feed_cache.upstream))
    control = httpx.AsyncClient(transport=httpx.MockTransport(feed_cache.control_plane))
    edge.set_clients(upstream, control, _valkey({"use_case:uc-restricted": 2.0}))
    with TestClient(edge.app) as client:
        other = {**FEED_KEY, "x-llm-use-case": "uc-1"}
        restricted = {**FEED_KEY, "x-llm-use-case": "uc-restricted"}
        assert client.post("/v1/chat/completions", json=_chat(), headers=other).status_code == 200
        assert client.post("/v1/chat/completions", json=_chat(), headers=restricted).status_code == 429


def test_spend_cache_is_bounded(feed_cache: Stubs, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(edge, "SPEND_CACHE_MAX_ENTRIES", 3)
    edge.set_clients(None, None, _valkey({}))
    cred = {"tenant_id": "org-x", "credential_id": "c"}
    for i in range(10):
        asyncio.run(edge.current_spend(cred, [f"use_case:uc-{i}"]))
    assert len(edge._spend_cache) <= 3


@pytest.mark.parametrize("stream", [False, True])
def test_upstream_outage_is_a_metered_502(stubs: Stubs, stream: bool) -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("bifrost down")

    edge.set_clients(
        httpx.AsyncClient(transport=httpx.MockTransport(down)),
        httpx.AsyncClient(transport=httpx.MockTransport(stubs.control_plane)),
    )
    with TestClient(edge.app) as client:
        resp = client.post("/v1/chat/completions", json=_chat(stream=stream), headers=SUPPORT_KEY)
        _wait_for(lambda: len(stubs.shipped) == 1)
    assert resp.status_code == 502
    assert resp.json()["error"]["type"] == "upstream_unavailable"
    assert stubs.shipped[0]["status"] == 502
    assert stubs.shipped[0]["error_category"] == "upstream_unavailable"


def test_attempt_header_is_at_least_one(stubs: Stubs) -> None:
    with TestClient(edge.app) as client:
        client.post("/v1/chat/completions", json=_chat(), headers={**SUPPORT_KEY, "x-llm-attempt": "-3"})
        _wait_for(lambda: len(stubs.shipped) == 1)
    assert stubs.shipped[0]["attempt"] == 1


def test_corrupt_spool_line_is_quarantined_and_the_rest_replayed(stubs: Stubs) -> None:
    edge.BUFFER_DIR.mkdir(parents=True, exist_ok=True)
    edge.SPOOL_FILE.write_text('{"event_id": "a"}\n{not json\n{"event_id": "b"}\n', encoding="utf-8")
    assert asyncio.run(edge.replay_spool_once()) == 2
    assert [e["event_id"] for e in stubs.shipped] == ["a", "b"]
    assert edge.SPOOL_QUARANTINE.read_text(encoding="utf-8") == "{not json\n"
    assert not edge.SPOOL_FILE.exists()


def test_interrupted_replay_is_resumed(stubs: Stubs) -> None:
    edge.BUFFER_DIR.mkdir(parents=True, exist_ok=True)
    edge.SPOOL_FILE.with_suffix(".replaying").write_text('{"event_id": "left"}\n', encoding="utf-8")
    asyncio.run(edge._spool_event({"event_id": "new"}))
    assert asyncio.run(edge.replay_spool_once()) == 1
    assert asyncio.run(edge.replay_spool_once()) == 1
    assert [e["event_id"] for e in stubs.shipped] == ["left", "new"]


# ------------------------------------------------------------------ several tenants, rate limits, disconnects


def _tenant_feed(tenant: str, raw_key: str) -> dict[str, Any]:
    feed = json.loads(json.dumps(FEED))
    feed["tenant_id"] = tenant
    feed["credentials"][0].update(
        credential_id=f"c-{tenant}", tenant_id=tenant, key_sha256=hashlib.sha256(raw_key.encode()).hexdigest()
    )
    return feed


def test_one_edge_guard_serves_several_tenants(feed_cache: Stubs, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(edge, "CONTROL_PLANE_API_KEYS", ["ingest-a", "ingest-b"])
    monkeypatch.setattr(edge, "TENANT_INGEST_KEYS", {})
    feeds = {"ingest-a": _tenant_feed("org-a", "vk_a"), "ingest-b": _tenant_feed("org-b", "vk_b")}
    keys_used: list[tuple[str, str]] = []

    def control_plane(request: httpx.Request) -> httpx.Response:
        key = request.headers.get("x-api-key", "")
        if request.url.path == "/v1/gateway/credentials":
            return httpx.Response(200, json=feeds[key], headers={"ETag": f'"{key}"'})
        for event in (
            json.loads(request.content) if request.url.path.endswith("-batch") else [json.loads(request.content)]
        ):
            keys_used.append((event["tenant_id"], key))
        return httpx.Response(200, json={"results": [{"status": "accepted"}] * len(keys_used)})

    upstream = httpx.AsyncClient(transport=httpx.MockTransport(feed_cache.upstream))
    edge.set_clients(upstream, httpx.AsyncClient(transport=httpx.MockTransport(control_plane)))
    assert asyncio.run(edge.refresh_credentials_once()) is True
    assert {c["tenant_id"] for c in edge.VIRTUAL_KEY_CACHE.values()} == {"org-a", "org-b"}
    with TestClient(edge.app) as client:
        for raw in ("vk_a", "vk_b"):
            headers = {"Authorization": f"Bearer {raw}", "x-llm-use-case": "uc-1"}
            assert client.post("/v1/chat/completions", json=_chat(), headers=headers).status_code == 200
        _wait_for(lambda: len(keys_used) == 2)
    assert sorted(keys_used) == [("org-a", "ingest-a"), ("org-b", "ingest-b")]
    # A restart while the control plane is down starts from the snapshot of both feeds.
    snapshot = json.loads(edge.CREDENTIALS_SNAPSHOT.read_text(encoding="utf-8"))
    assert edge.credentials_from_feed(snapshot) == edge.VIRTUAL_KEY_CACHE


def test_spool_replay_sends_each_tenant_with_its_own_key(stubs: Stubs, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(edge, "TENANT_INGEST_KEYS", {"org-a": "ingest-a", "org-b": "ingest-b"})
    seen: list[tuple[str, list[str]]] = []

    def control_plane(request: httpx.Request) -> httpx.Response:
        batch = json.loads(request.content)
        seen.append((request.headers["x-api-key"], [e["event_id"] for e in batch]))
        return httpx.Response(200, json={"results": [{"status": "accepted"}] * len(batch)})

    edge.set_clients(None, httpx.AsyncClient(transport=httpx.MockTransport(control_plane)))
    for event_id, tenant in (("a1", "org-a"), ("b1", "org-b"), ("a2", "org-a")):
        asyncio.run(edge._spool_event({"event_id": event_id, "tenant_id": tenant}))
    assert asyncio.run(edge.replay_spool_once()) == 3
    assert sorted(seen) == [("ingest-a", ["a1", "a2"]), ("ingest-b", ["b1"])]


@pytest.mark.parametrize("use_valkey", [False, True])
def test_requests_per_minute_limit(feed_cache: Stubs, use_valkey: bool) -> None:
    feed = json.loads(json.dumps(FEED))
    feed["credentials"][0].update(rate_limit_rpm=2, budgets=[])
    feed_cache.feed = feed
    asyncio.run(edge.refresh_credentials_once())
    upstream = httpx.AsyncClient(transport=httpx.MockTransport(feed_cache.upstream))
    control = httpx.AsyncClient(transport=httpx.MockTransport(feed_cache.control_plane))
    edge.set_clients(upstream, control, fakeredis.FakeAsyncRedis() if use_valkey else None)
    with TestClient(edge.app) as client:
        codes = [client.post("/v1/chat/completions", json=_chat(), headers=FEED_KEY) for _ in range(3)]
    assert [r.status_code for r in codes] == [200, 200, 429]
    assert 1 <= int(codes[2].headers["retry-after"]) <= 60


def test_tokens_after_disconnect_estimate() -> None:
    assert edge.tokens_after_disconnect({"completion_tokens": 100}, delivered_chars=200) == 50
    assert edge.tokens_after_disconnect({"output_tokens": 10}, delivered_chars=400) == 0
    assert edge.tokens_after_disconnect({}, delivered_chars=40) is None


def test_disconnect_is_seen_while_the_model_is_still_generating(stubs: Stubs, monkeypatch: pytest.MonkeyPatch) -> None:
    """The client leaves while the upstream is silent: the call ends within the poll
    interval, upstream generation is cancelled and the event says so."""
    monkeypatch.setattr(edge, "DISCONNECT_POLL_SECONDS", 0.05)
    closed = asyncio.Event()

    class SlowStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> Any:
            yield b'data: {"model": "claude-sonnet-5-5", "choices": [{"delta": {"content": "Hel"}}]}\n\n'
            await asyncio.sleep(30)  # the model is "thinking"; nothing arrives
            yield b"data: [DONE]\n\n"

        async def aclose(self) -> None:
            closed.set()

    async def upstream(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=SlowStream(), headers={"content-type": "text/event-stream"})

    async def run() -> list[dict[str, Any]]:
        edge.set_clients(
            httpx.AsyncClient(transport=httpx.MockTransport(upstream)),
            httpx.AsyncClient(transport=httpx.MockTransport(stubs.control_plane)),
        )
        body = json.dumps(_chat(stream=True)).encode()
        messages = [{"type": "http.request", "body": body, "more_body": False}]
        sent: list[dict[str, Any]] = []

        gone = asyncio.Event()
        asyncio.get_running_loop().call_later(0.2, gone.set)  # the client leaves after the first chunk

        async def receive() -> dict[str, Any]:  # like uvicorn: returns at once when something is queued
            if messages:
                return messages.pop(0)
            await gone.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        scope = {
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"}, "http_version": "1.1",
            "method": "POST", "scheme": "http", "path": "/v1/chat/completions", "raw_path": b"/v1/chat/completions",
            "query_string": b"", "root_path": "", "client": ("test", 1), "server": ("test", 80),
            "headers": [(b"authorization", SUPPORT_KEY["Authorization"].encode()),
                        (b"content-type", b"application/json")],
        }  # fmt: skip
        await asyncio.wait_for(edge.app(scope, receive, send), timeout=5)
        await asyncio.gather(*edge._background_tasks)
        return sent

    started = time.monotonic()
    asyncio.run(run())
    assert time.monotonic() - started < 5
    assert closed.is_set()
    (event,) = stubs.shipped
    assert (event["client_disconnected"], event["status"]) == (True, 499)
    assert event["tokens_after_disconnect"] is None  # no usage reported: the whole output is the bound
