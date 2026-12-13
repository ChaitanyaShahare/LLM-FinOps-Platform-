"""UAT-17 to UAT-26: workflows the original suite (UAT-01 to UAT-16) did not cover.

Added by the 2026-12-11 QA review (see uat/test_cases/UAT_Extended_Test_Cases.md).
Each test states a business requirement taken from the product documentation and
checks it end to end through the control-plane HTTP API and, where the requirement
is about the data plane, the gateway edge guard wired to that control plane.

Tests that fail here document real defects (see docs/reports/review-2026-12-11.md); they are not
marked xfail, so the UAT evidence report shows them as FAIL until they are fixed.

Synthetic data: uat/test_data/ext_*.json(l). No real people, keys or companies.
"""

from __future__ import annotations

import asyncio
import io
import json
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import fakeredis
import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

UAT_TEST_DATA = Path(__file__).resolve().parent / "test_data"
NOW = datetime(2026, 12, 10, 12, tzinfo=UTC)
PLATFORM_KEY = "uat-ext-platform-key-0123456789abcdef"
PLATFORM = {"X-API-Key": PLATFORM_KEY}

_PRIVATE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_PUBLIC_JWK = jwt.PyJWK.from_dict(
    {**jwt.algorithms.RSAAlgorithm.to_jwk(_PRIVATE_KEY.public_key(), as_dict=True), "kid": "uat-k1", "alg": "RS256"}
)


def _load(name: str) -> dict[str, Any]:
    return json.loads((UAT_TEST_DATA / name).read_text(encoding="utf-8"))


IAM = _load("ext_identity_and_access.json")
GW = _load("ext_gateway_and_budgets.json")


class _LocalJwks:
    def get_signing_key_from_jwt(self, token: str) -> Any:
        return _PUBLIC_JWK


@dataclass
class CapturedCounters:
    """Stands in for Valkey on the control-plane side: records what ingestion adds."""

    adds: list[tuple[str, list[str], Decimal, str]] = field(default_factory=list)

    def add(self, tenant_id: str, scopes: list[str], amount: Decimal, month: str) -> None:
        self.adds.append((tenant_id, scopes, amount, month))

    def totals(self, tenant_id: str) -> dict[str, float]:
        out: dict[str, float] = {}
        for t, scopes, amount, _ in self.adds:
            if t == tenant_id:
                for s in scopes:
                    out[s] = out.get(s, 0.0) + float(amount)
        return out


@dataclass
class Clock:
    now: datetime = NOW

    def __call__(self) -> datetime:
        return self.now


@dataclass
class Platform:
    client: TestClient
    app: Any
    store: Any
    counters: CapturedCounters
    clock: Clock

    def onboard(self, tenant: dict[str, Any], require_approval: bool = False) -> dict[str, str]:
        body = {
            "tenant_id": tenant["tenant_id"],
            "name": tenant["name"],
            "reporting_currency": tenant.get("reporting_currency", "USD"),
            "allowed_regions": tenant.get("allowed_regions", ["ap-south-1"]),
            "require_approval": require_approval,
        }
        resp = self.client.post("/v1/platform/tenants", json=body, headers=PLATFORM)
        assert resp.status_code == 201, resp.text
        return {"X-API-Key": resp.json()["admin_api_key"]}

    def person_key(self, tenant_id: str, role: str, owner: str) -> dict[str, str]:
        """A key the platform operator issues to a named person."""
        body = {"name": owner.split("@", 1)[0], "role": role, "owner": owner}
        resp = self.client.post(f"/v1/platform/tenants/{tenant_id}/api-keys", json=body, headers=PLATFORM)
        assert resp.status_code == 201, resp.text
        return {"X-API-Key": resp.json()["api_key"]}

    def key(self, admin: dict[str, str], role: str, name: str | None = None) -> dict[str, str]:
        resp = self.client.post("/v1/admin/api-keys", json={"name": name or role, "role": role}, headers=admin)
        assert resp.status_code == 201, resp.text
        return {"X-API-Key": resp.json()["api_key"]}


def _resolver(host: str) -> list[str]:
    """Synthetic DNS: the one internal hostname in the test data is private; all else public."""
    for item in IAM["ssrf_issuers"]:
        if "resolves_to" in item and host in item["url"]:
            return [item["resolves_to"]]
    return ["93.184.216.34"]


@pytest.fixture()
def cp() -> Iterator[Platform]:
    from app.api.auth import IdpRegistry
    from app.api.main import create_app
    from app.config import Settings
    from app.keyring import LocalKeyService
    from app.security.urls import UrlPolicy
    from app.store.memory import MemoryStore

    store, counters, clock = MemoryStore(), CapturedCounters(), Clock()
    app = create_app(
        Settings(default_tenant_id="org-operator", bootstrap_platform_key=PLATFORM_KEY, use_price_catalogue=False),
        store=store,
        counters=counters,
        key_service=LocalKeyService(b"e" * 32),
        jwks_factory=lambda iss, url: _LocalJwks(),
        clock=clock,
        url_policy=UrlPolicy(resolver=_resolver),
    )
    saved = IdpRegistry.CACHE_SECONDS
    IdpRegistry.CACHE_SECONDS = 0.0  # observe SCIM deactivation at once
    try:
        yield Platform(TestClient(app), app, store, counters, clock)
    finally:
        IdpRegistry.CACHE_SECONDS = saved


def _token(sub: str, email: str, issuer: str, audience: str) -> dict[str, str]:
    now = int(time.time())
    body = {"iss": issuer, "aud": audience, "sub": sub, "email": email, "iat": now, "exp": now + 300}
    return {"Authorization": f"Bearer {jwt.encode(body, _PRIVATE_KEY, algorithm='RS256', headers={'kid': 'uat-k1'})}"}


def _setup_apps(cp: Platform, admin: dict[str, str]) -> None:
    for a in GW["applications"]:
        body = {"owner_node_id": GW["org"]["owner_node_id"], "name": a["name"]}
        assert cp.client.put(f"/v1/config/applications/{a['app_id']}", json=body, headers=admin).status_code == 200
    for u in GW["use_cases"]:
        body = {k: u[k] for k in ("app_id", "name", "unit_of_work")}
        assert cp.client.put(f"/v1/config/use-cases/{u['use_case_id']}", json=body, headers=admin).status_code == 200


def _credential(cp: Platform, admin: dict[str, str], cred_id: str, **overrides: Any) -> str:
    template = next(c for c in GW["credentials"] if c["credential_id"] == cred_id)
    body = {**template, **overrides}
    resp = cp.client.post("/v1/admin/credentials", json=body, headers=admin)
    assert resp.status_code == 201, resp.text
    return str(resp.json()["virtual_key"])


# ------------------------------------------------------------------ edge guard wiring


@dataclass
class Edge:
    module: Any
    client: TestClient
    upstream_calls: list[dict[str, Any]]

    def refresh(self) -> bool:
        return bool(asyncio.run(self.module.refresh_credentials_once()))

    def call(self, vk: str, model: str, use_case: str | None = "uc-dispute-triage", **headers: str) -> httpx.Response:
        h = {"Authorization": f"Bearer {vk}", **headers}
        if use_case:
            h["x-llm-use-case"] = use_case
        return self.client.post(
            "/v1/chat/completions", json={"model": model, "messages": [{"role": "user", "content": "hi"}]}, headers=h
        )


def _edge(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cp_app: Any | None, ingest_keys: list[str], spend: Any = None
) -> Iterator[Edge]:
    from edge_plugin import main as edge

    upstream_calls: list[dict[str, Any]] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        upstream_calls.append(body)
        return httpx.Response(
            200,
            json={
                "model": body["model"].split("/")[-1],
                "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 3},
                **({"extra_fields": body["_force_served_by"]} if "_force_served_by" in body else {}),
            },
        )

    for name, value in (
        ("VIRTUAL_KEY_CACHE", {}),
        ("TENANT_SALTS", {}),
        ("TENANT_USE_CASE_BUDGETS", {}),
        ("TENANT_INGEST_KEYS", {}),
        ("CREDENTIALS_STATE", {"etag": None, "last_sync": None, "last_error": None}),
        ("CONTROL_PLANE_API_KEYS", ingest_keys),
        ("BUFFER_DIR", tmp_path),
        ("SPOOL_FILE", tmp_path / "spool.jsonl"),
        ("CREDENTIALS_SNAPSHOT", tmp_path / "snapshot.json"),
        ("PROVIDER_REGIONS", {}),
    ):
        monkeypatch.setattr(edge, name, value)
    cp_client = (
        httpx.AsyncClient(transport=httpx.ASGITransport(app=cp_app))
        if cp_app is not None
        else httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    )
    edge.set_clients(httpx.AsyncClient(transport=httpx.MockTransport(upstream)), cp_client, spend)
    with TestClient(edge.app) as client:
        yield Edge(edge, client, upstream_calls)
    edge.set_clients(None, None)


@pytest.fixture()
def edge_factory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Any]:
    gens: list[Iterator[Edge]] = []

    def make(cp_app: Any | None, ingest_keys: list[str], spend: Any = None) -> Edge:
        gen = _edge(monkeypatch, tmp_path, cp_app, ingest_keys, spend)
        gens.append(gen)
        return next(gen)

    yield make
    for gen in gens:
        with pytest.raises(StopIteration):
            next(gen)


def _swap_spend(edge: Edge, spend: Any) -> None:
    """Point the edge guard at other spend counters, keeping its feeds and clients."""
    edge.module._spend_client = spend
    edge.module._spend_cache.clear()
    edge.module._local_rpm.clear()


def _fake_valkey(tenant_id: str, spend: dict[str, float]) -> Any:
    client = fakeredis.FakeAsyncRedis()
    month = datetime.now(UTC).strftime("%Y-%m")

    async def load() -> None:
        for scope, amount in spend.items():
            await client.set(f"spend:{tenant_id}:{month}:{scope}", str(amount))

    asyncio.run(load())
    return client


# =============================================================== UAT-17 SSO and SCIM


@pytest.mark.uat("UAT-17")
def test_uat17_sso_and_scim_joiner_mover_leaver(cp: Platform) -> None:
    """Requirement (PRODUCT_MANUAL 6.6, SECURITY.md): people sign in with the bank's
    identity provider; once SCIM provisions users, only provisioned, active users get in,
    with roles from their SCIM groups; a leaver is locked out."""
    admin = cp.onboard(IAM["tenant"])
    idp = IAM["identity_provider"]
    assert cp.client.put("/v1/admin/identity-provider", json=idp, headers=admin).status_code == 200
    scim = {**cp.key(admin, "scim"), "Content-Type": "application/scim+json"}

    ids: dict[str, str] = {}
    groups: dict[str, list[str]] = {}
    for u in IAM["scim_users"]:
        body = {k: v for k, v in u.items() if k != "groups"}
        body["schemas"] = ["urn:ietf:params:scim:schemas:core:2.0:User"]
        resp = cp.client.post("/scim/v2/Users", content=json.dumps(body), headers=scim)
        assert resp.status_code == 201, resp.text
        ids[u["userName"]] = resp.json()["id"]
        for g in u["groups"]:
            groups.setdefault(g, []).append(ids[u["userName"]])
    for name, members in groups.items():
        body = {"displayName": name, "members": [{"value": m} for m in members]}
        assert cp.client.post("/scim/v2/Groups", content=json.dumps(body), headers=scim).status_code == 201

    def tok(user: dict[str, Any]) -> dict[str, str]:
        return _token(user["externalId"], user["userName"], idp["issuer"], idp["client_id"])

    finance_user, auditor_user, leaver = IAM["scim_users"]
    me = cp.client.get("/v1/me", headers=tok(finance_user)).json()
    assert (me["tenant_id"], me["role"], me["via"]) == ("bank-delta", "finance", "oidc")
    assert me["actor"] == f"user:{finance_user['userName']}"
    # The auditor reads and verifies, but cannot change prices.
    assert cp.client.get("/v1/audit/verify", headers=tok(auditor_user)).json()["ok"] is True
    assert cp.client.get("/v1/price-books", headers=tok(auditor_user)).status_code == 200
    book = GW["price_books"][1]
    assert cp.client.post("/v1/price-books", json=book, headers=tok(auditor_user)).status_code == 403
    # A valid token for someone SCIM never provisioned is refused.
    stranger = IAM["unprovisioned_user"]
    assert (
        cp.client.get(
            "/v1/me", headers=_token(stranger["sub"], stranger["email"], idp["issuer"], idp["client_id"])
        ).status_code
        == 403
    )
    # Leaver: deactivated through SCIM, locked out at once.
    assert cp.client.get("/v1/me", headers=tok(leaver)).status_code == 200
    patch = {"Operations": [{"op": "Replace", "path": "active", "value": "False"}]}
    resp = cp.client.patch(f"/scim/v2/Users/{ids[leaver['userName']]}", content=json.dumps(patch), headers=scim)
    assert resp.status_code == 200 and resp.json()["active"] is False
    assert cp.client.get("/v1/me", headers=tok(leaver)).status_code == 403
    # Every provisioning step is in the audit trail.
    actions = {e["action"] for e in cp.client.get("/v1/admin/audit-log", headers=admin).json()}
    assert {"identity_provider.save", "scim.user.create", "scim.group.create", "scim.user.patch"} <= actions


# =============================================================== UAT-18 API keys and custom roles


@pytest.mark.uat("UAT-18")
def test_uat18_custom_roles_are_validated_and_keys_revocable(cp: Platform) -> None:
    """Requirement (PRODUCT_MANUAL 6.7): tenants define least-privilege roles from the
    documented permissions; machine and unknown permissions are refused; a revoked key
    stops working; a role in use cannot be deleted."""
    admin = cp.onboard(IAM["tenant"])
    roles = IAM["custom_roles"]
    for name in ("key-officer", "cost-analyst"):
        body = {"permissions": roles[name]["permissions"], "description": roles[name]["description"]}
        assert cp.client.put(f"/v1/admin/roles/{name}", json=body, headers=admin).status_code == 200
    for name in ("bad-machine-role", "bad-unknown-perm"):
        body = {"permissions": roles[name]["permissions"]}
        assert cp.client.put(f"/v1/admin/roles/{name}", json=body, headers=admin).status_code == 422
    assert cp.client.put("/v1/admin/roles/admin", json={"permissions": ["read"]}, headers=admin).status_code == 422

    analyst = cp.key(admin, "cost-analyst")
    assert cp.client.get("/v1/dashboards/cfo", headers=analyst).status_code == 200
    assert cp.client.post("/v1/price-books", json=GW["price_books"][1], headers=analyst).status_code == 403
    assert cp.client.delete("/v1/admin/roles/cost-analyst", headers=admin).status_code == 409  # in use

    key_id = next(
        k["key_id"] for k in cp.client.get("/v1/admin/api-keys", headers=admin).json() if k["name"] == "cost-analyst"
    )
    assert cp.client.delete(f"/v1/admin/api-keys/{key_id}", headers=admin).status_code == 200
    assert cp.client.get("/v1/me", headers=analyst).status_code == 401


@pytest.mark.uat("UAT-18")
def test_uat18_key_manager_cannot_mint_more_privileged_keys(cp: Platform) -> None:
    """Requirement (least privilege, SECURITY.md 'Authentication and authorisation'): a
    custom role that only manages API keys must not be able to issue a key with more
    permissions than it holds (for example an admin key)."""
    admin = cp.onboard(IAM["tenant"])
    role = IAM["custom_roles"]["key-officer"]
    assert (
        cp.client.put(
            "/v1/admin/roles/key-officer", json={"permissions": role["permissions"]}, headers=admin
        ).status_code
        == 200
    )
    officer = cp.key(admin, "key-officer")
    resp = cp.client.post("/v1/admin/api-keys", json={"name": "escalated", "role": "admin"}, headers=officer)
    assert resp.status_code == 403, (
        f"key-officer (keys:manage only) minted an admin key: HTTP {resp.status_code}; "
        "privilege escalation to every tenant permission"
    )


# =============================================================== UAT-19 gateway credential lifecycle


@pytest.mark.uat("UAT-19")
def test_uat19_virtual_key_issue_use_and_revoke(cp: Platform, edge_factory: Any) -> None:
    """Requirement (PRODUCT_MANUAL 5.2/5.3, SECURITY.md 'Gateway controls'): an admin
    issues a virtual key; the gateway picks it up from the control plane, enforces its
    model allow-list, meters the call to the right tenant/app, and stops accepting the
    key after revocation."""
    admin = cp.onboard(GW["tenant_usd"])
    _setup_apps(cp, admin)
    vk = _credential(cp, admin, "cred-dispute-prod")
    ingest = cp.key(admin, "ingest")
    edge = edge_factory(cp.app, [ingest["X-API-Key"]])
    assert edge.refresh() is True

    ok = edge.call(vk, "claude-sonnet-5-5")
    assert ok.status_code == 200 and ok.headers["X-Budget-Status"] == "allow"
    assert edge.call(vk, "gpt-4o").status_code == 403  # not on the allow-list
    assert edge.call("vk_not_a_key", "claude-sonnet-5-5").status_code == 403

    assert cp.client.delete("/v1/admin/credentials/cred-dispute-prod", headers=admin).status_code == 200
    edge.refresh()
    assert edge.call(vk, "claude-sonnet-5-5").status_code == 403


@pytest.mark.uat("UAT-19")
def test_uat19_usage_reaches_the_tenant_ledger(cp: Platform, edge_factory: Any) -> None:
    """The metered event for a gateway call lands in the caller's tenant with the
    credential's app and use case (shipping runs in the background)."""
    admin = cp.onboard(GW["tenant_usd"])
    _setup_apps(cp, admin)
    vk = _credential(cp, admin, "cred-dispute-prod")
    ingest = cp.key(admin, "ingest")
    edge = edge_factory(cp.app, [ingest["X-API-Key"]])
    edge.refresh()
    assert edge.call(vk, "claude-sonnet-5-5").status_code == 200
    window = (NOW - timedelta(days=400), NOW + timedelta(days=400))
    deadline = time.monotonic() + 5  # shipping runs in the background on the edge's event loop
    while not cp.store.rated_events("bank-echo", *window) and time.monotonic() < deadline:
        time.sleep(0.05)
    pairs = cp.store.rated_events("bank-echo", *window)
    assert len(pairs) == 1
    ev = pairs[0][0]
    assert (ev.tenant_id, ev.app_id, ev.use_case_id, ev.credential_id) == (
        "bank-echo",
        "dispute-assistant",
        "uc-dispute-triage",
        "cred-dispute-prod",
    )


@pytest.mark.uat("UAT-19")
def test_uat19_suspended_tenant_loses_gateway_access(cp: Platform, edge_factory: Any) -> None:
    """Requirement (platform API docstring and PRODUCT_MANUAL 6.9): suspending a tenant
    'stops all access (keys, sign-in, gateway credential feed)'. A suspended tenant's
    applications must not keep calling LLMs through the shared gateway."""
    admin = cp.onboard(GW["tenant_usd"])
    _setup_apps(cp, admin)
    vk = _credential(cp, admin, "cred-dispute-prod")
    ingest = cp.key(admin, "ingest")
    edge = edge_factory(cp.app, [ingest["X-API-Key"]])
    edge.refresh()
    assert edge.call(vk, "claude-sonnet-5-5").status_code == 200

    assert cp.client.post("/v1/platform/tenants/bank-echo/suspend", headers=PLATFORM).status_code == 200
    edge.refresh()  # the feed now answers 403 for this tenant
    resp = edge.call(vk, "claude-sonnet-5-5")
    assert resp.status_code == 403, (
        f"suspended tenant's virtual key still proxied (HTTP {resp.status_code}); the edge keeps the last good "
        f"feed when the control plane answers 401/403 (last_error={edge.module.CREDENTIALS_STATE['last_error']})"
    )


# =============================================================== UAT-20 budgets and limits at the edge


@pytest.mark.uat("UAT-20")
def test_uat20_block_warn_throttle_and_rate_limit(cp: Platform, edge_factory: Any) -> None:
    """Requirement (PRODUCT_MANUAL 5.3, gateway guide): block budgets stop calls once
    spent; 80% of a budget flags warn; an exhausted throttle budget lets production
    through flagged throttle; a credential's requests-per-minute limit answers 429."""
    admin = cp.onboard(GW["tenant_usd"])
    _setup_apps(cp, admin)
    vk = _credential(cp, admin, "cred-dispute-prod")
    for b in GW["budgets"]:
        body = {k: b[k] for k in ("scope_type", "scope_id", "owner", "amount", "enforcement_mode")}
        assert cp.client.put(f"/v1/config/budgets/{b['budget_id']}", json=body, headers=admin).status_code == 200
    ingest = cp.key(admin, "ingest")

    # 82% of the tenant budget spent, application budget well within limit: warn.
    edge = edge_factory(
        cp.app,
        [ingest["X-API-Key"]],
        _fake_valkey("bank-echo", {"tenant": 820.0, "application:dispute-assistant": 5.0}),
    )
    edge.refresh()
    assert edge.call(vk, "claude-sonnet-5-5").headers["X-Budget-Status"] == "warn"

    # Tenant throttle budget exhausted, production credential: allowed but flagged.
    _swap_spend(edge, _fake_valkey("bank-echo", {"tenant": 1200.0, "application:dispute-assistant": 5.0}))
    edge.refresh()
    throttled = edge.call(vk, "claude-sonnet-5-5")
    assert throttled.status_code == 200 and throttled.headers["X-Budget-Status"] == "throttle"

    # Application block budget exhausted: refused.
    _swap_spend(edge, _fake_valkey("bank-echo", {"tenant": 100.0, "application:dispute-assistant": 50.0}))
    edge.refresh()
    blocked = edge.call(vk, "claude-sonnet-5-5")
    assert blocked.status_code == 429 and "application:dispute-assistant" in blocked.text

    # Rate limit: 3 requests per minute on the dev credential.
    vk_dev = _credential(cp, admin, "cred-kyc-dev", spend_limit_usd=None)
    _swap_spend(edge, None)
    edge.refresh()
    codes = [edge.call(vk_dev, "gpt-4o-mini", use_case="uc-kyc").status_code for _ in range(4)]
    assert codes[:3] == [200, 200, 200] and codes[3] == 429


@pytest.mark.uat("UAT-20")
def test_uat20_credential_spend_limit_is_in_usd_for_a_non_usd_tenant(cp: Platform, edge_factory: Any) -> None:
    """Requirement (API field spend_limit_usd, PRODUCT_MANUAL 5.2): a credential's spend
    limit is in US dollars. For a tenant that reports in INR, $0.30 of spend must not
    exhaust a $1.00 limit."""
    tenant = GW["tenant_inr"]
    admin = cp.onboard(tenant)
    _setup_apps(cp, admin)
    fx = GW["fx_usd_inr"]
    assert cp.client.post("/v1/fx-rates", json=fx, headers=admin).status_code == 201
    book = {**GW["price_books"][1]}
    assert cp.client.post("/v1/price-books", json=book, headers=admin).status_code == 201
    vk_dev = _credential(cp, admin, "cred-kyc-dev")  # spend_limit_usd = 1.00
    ingest = cp.key(admin, "ingest")

    event = {k: v for k, v in GW["rated_event_template"].items() if not k.startswith("_")}
    result = cp.client.post("/v1/events/ingest", json=event, headers=ingest).json()
    inr_cost = Decimal(result["effective_cost_reporting"])
    usd_cost = inr_cost / Decimal(fx["rate"])
    assert usd_cost.quantize(Decimal("0.01")) == Decimal(GW["rated_event_template"]["_expected_contracted_usd"])

    edge = edge_factory(
        cp.app, [ingest["X-API-Key"]], _fake_valkey(tenant["tenant_id"], cp.counters.totals(tenant["tenant_id"]))
    )
    edge.refresh()
    resp = edge.call(vk_dev, "gpt-4o-mini", use_case="uc-kyc-summary")
    assert resp.status_code == 200, (
        f"$ {usd_cost:.2f} of spend exhausted a $1.00 credential limit (HTTP {resp.status_code}): the Valkey "
        f"counter holds INR {inr_cost:.2f} and the edge compares it with spend_limit_usd unconverted"
    )


# =============================================================== UAT-21 ingestion validation


@pytest.mark.uat("UAT-21")
def test_uat21_malformed_and_hostile_events_are_rejected(cp: Platform) -> None:
    """Requirement (TECHNICAL_DOCUMENTATION 6.3, ledger integrity): ingestion accepts
    well-formed events, rejects malformed ones per event, is idempotent, and never lets
    an event reduce recorded spend with negative token counts."""
    admin = cp.onboard(GW["tenant_usd"])
    ingest = cp.key(admin, "ingest")
    rows = [json.loads(line) for line in (UAT_TEST_DATA / "ext_invalid_events.jsonl").read_text().splitlines() if line]
    payloads = [{k: v for k, v in r.items() if not k.startswith("_")} for r in rows]
    results = cp.client.post("/v1/events/ingest-batch", json=payloads, headers=ingest).json()["results"]
    observed = {r["_case"]: res["status"] for r, res in zip(rows, results, strict=True)}
    expected = {r["_case"]: r["_expect"] for r in rows}
    wrong = {c: (expected[c], observed[c]) for c in expected if expected[c] != observed[c]}
    assert not wrong, f"cases with the wrong outcome (expected, observed): {wrong}"


@pytest.mark.uat("UAT-21")
def test_uat21_batch_limits_duplicates_and_tenant_spoofing(cp: Platform) -> None:
    admin = cp.onboard(GW["tenant_usd"])
    ingest = cp.key(admin, "ingest")
    good = json.loads((UAT_TEST_DATA / "ext_invalid_events.jsonl").read_text().splitlines()[-1])
    good = {k: v for k, v in good.items() if not k.startswith("_")}
    assert cp.client.post("/v1/events/ingest", json=good, headers=ingest).json()["duplicate"] is False
    assert cp.client.post("/v1/events/ingest", json=good, headers=ingest).json()["duplicate"] is True
    assert cp.client.post("/v1/events/ingest", json={**good, "event_id": "x2", "tenant_id": "org-operator"},
                          headers=ingest).status_code == 403  # fmt: skip
    too_many = [{**good, "event_id": f"bulk-{i}"} for i in range(1001)]
    assert cp.client.post("/v1/events/ingest-batch", json=too_many, headers=ingest).status_code == 413
    assert cp.client.post("/v1/events/ingest", json=good, headers=admin).status_code == 403  # people cannot ingest


# =============================================================== UAT-22 maker-checker segregation


@pytest.mark.uat("UAT-22")
def test_uat22_request_lifecycle_reject_withdraw_expire(cp: Platform) -> None:
    """Requirement (PRODUCT_MANUAL 6.5): a rejection needs a reason; only the requester
    withdraws; requests expire after 14 days; the requester cannot decide their own."""
    cp.onboard(IAM["tenant"], require_approval=True)
    tenant_id = IAM["tenant"]["tenant_id"]
    maker = cp.person_key(tenant_id, "finance", "maker@bank-delta.example.test")
    checker = cp.person_key(tenant_id, "finance", "checker@bank-delta.example.test")
    book = GW["price_books"][1]

    def propose(version: int) -> str:
        resp = cp.client.post("/v1/price-books", json={**book, "version": version}, headers=maker)
        assert resp.status_code == 202, resp.text
        return str(resp.json()["request_id"])

    r1 = propose(1)
    assert cp.client.post(f"/v1/change-requests/{r1}/approve", headers=maker).status_code == 403
    assert cp.client.post(f"/v1/change-requests/{r1}/reject", json={}, headers=checker).status_code == 403
    rej = cp.client.post(f"/v1/change-requests/{r1}/reject", json={"reason": "rates not in contract"}, headers=checker)
    assert rej.status_code == 200 and rej.json()["status"] == "rejected"

    r2 = propose(2)
    assert cp.client.post(f"/v1/change-requests/{r2}/withdraw", headers=checker).status_code == 403
    assert cp.client.post(f"/v1/change-requests/{r2}/withdraw", headers=maker).json()["status"] == "withdrawn"

    r3 = propose(3)
    cp.clock.now = NOW + timedelta(days=15)
    assert cp.client.get(f"/v1/change-requests/{r3}", headers=checker).json()["status"] == "expired"
    assert cp.client.post(f"/v1/change-requests/{r3}/approve", headers=checker).status_code == 403


@pytest.mark.uat("UAT-22")
def test_uat22_one_person_cannot_turn_off_maker_checker_alone(cp: Platform) -> None:
    """Requirement (SECURITY.md 'Governance and audit'): settings changes 'need a second
    person'. One administrator holding two API keys is still one person: minting a
    second key and approving one's own request must not switch maker-checker off."""
    admin = cp.onboard(IAM["tenant"], require_approval=True)
    second_admin_key = cp.key(admin, "admin", "my-other-key")
    proposed = cp.client.put("/v1/admin/settings", json=IAM["settings_change"], headers=admin)
    assert proposed.status_code == 202
    rid = proposed.json()["request_id"]
    resp = cp.client.post(f"/v1/change-requests/{rid}/approve", json={"reason": "ok"}, headers=second_admin_key)
    settings = cp.client.get("/v1/admin/settings", headers=admin).json()
    assert resp.status_code == 403 and settings["require_approval"] is True, (
        f"the requester approved their own change with a key they minted (HTTP {resp.status_code}); "
        f"require_approval is now {settings['require_approval']}"
    )


# =============================================================== UAT-23 residency at the edge


@pytest.mark.uat("UAT-23")
def test_uat23_route_region_overrides_client_claim(edge_factory: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Requirement (SECURITY.md 'Gateway controls'): residency uses the region configured
    for each provider route; a client cannot claim an allowed region to reach a provider
    processing elsewhere; a fallback to another provider is recorded with that provider's
    region."""
    import hashlib

    edge = edge_factory(None, ["uat-ingest-placeholder-0123456789"])
    monkeypatch.setattr(edge.module, "PROVIDER_REGIONS", GW["provider_regions"])
    vk = "vk_uat_residency_0001"
    edge.module.VIRTUAL_KEY_CACHE[hashlib.sha256(vk.encode()).hexdigest()] = {
        "credential_id": "cred-residency",
        "tenant_id": "bank-echo",
        "app_id": "dispute-assistant",
        "environment": "prod",
        "allowed_models": [],
        "allowed_regions": ["ap-south-1"],
        "home_region": "ap-south-1",
        "budgets": [],
    }
    spoof = edge.call(vk, "claude-sonnet-5-5", **{"x-llm-region": "ap-south-1"})
    assert spoof.status_code == 403 and "us-east-1" in spoof.text
    assert edge.call(vk, "gpt-4o-mini").status_code == 200


# =============================================================== UAT-24 outbound URL and secret safety


@pytest.mark.uat("UAT-24")
def test_uat24_identity_provider_urls_are_vetted(cp: Platform) -> None:
    """Requirement (SECURITY.md 'Identity providers'): a tenant cannot point the platform
    at plain-http, loopback, private, metadata or credential-bearing URLs."""
    admin = cp.onboard(IAM["tenant"])
    accepted = []
    for item in IAM["ssrf_issuers"]:
        body = {"issuer": item["url"], "client_id": "delta-finops-ui"}
        if cp.client.put("/v1/admin/identity-provider", json=body, headers=admin).status_code != 422:
            accepted.append(item)
    assert not accepted, f"unsafe issuer URLs accepted: {accepted}"


@pytest.mark.uat("UAT-24")
def test_uat24_connector_secrets_are_write_only(cp: Platform) -> None:
    admin = cp.onboard(IAM["tenant"])
    secret = "sk-admin-UAT-SYNTHETIC-not-a-real-key-000000"
    body = {"admin_key": secret, "provider_account_id": "pa-openai-main", "ingest_usage": True,
            "usage_mappings": {"proj_uat_001": {"app_id": "dispute-assistant"}}}  # fmt: skip
    assert cp.client.put("/v1/admin/connectors/openai", json=body, headers=admin).status_code == 200
    assert cp.client.put("/v1/admin/connectors/acme", json=body, headers=admin).status_code == 404
    listing = cp.client.get("/v1/admin/connectors", headers=admin)
    assert listing.status_code == 200 and secret not in listing.text
    log = cp.client.get("/v1/admin/audit-log", headers=admin).text
    assert secret not in log
    stored = cp.store.get_tenant_secret("bank-delta", "connector:openai")
    assert stored is not None and secret.encode() not in stored.ciphertext


# =============================================================== UAT-25 reports and exports


@pytest.mark.uat("UAT-25")
def test_uat25_focus_csv_parquet_and_report_validation(cp: Platform) -> None:
    """Requirement (PRODUCT_MANUAL 5.6/5.7): FOCUS 1.5 export in JSON, CSV and Parquet
    with identical rows; spend reports group by any documented attribute; date ranges
    are validated."""
    import pyarrow.parquet as pq
    from app.governance.alerts_and_focus import FOCUS_COLUMNS

    admin = cp.onboard(GW["tenant_usd"])
    ingest = cp.key(admin, "ingest")
    assert cp.client.post("/v1/price-books", json=GW["price_books"][0], headers=admin).status_code == 201
    base = json.loads((UAT_TEST_DATA / "ext_invalid_events.jsonl").read_text().splitlines()[-1])
    base = {k: v for k, v in base.items() if not k.startswith("_")}
    events = [{**base, "event_id": f"exp-{i}", "ts_start": f"2026-12-0{i}T09:00:00Z",
               "ts_end": f"2026-12-0{i}T09:00:01Z"} for i in range(1, 6)]  # fmt: skip
    assert all(
        r["status"] == "accepted"
        for r in cp.client.post("/v1/events/ingest-batch", json=events, headers=ingest).json()["results"]
    )

    q = {"start": "2026-12-01", "end": "2026-12-10"}
    rows = cp.client.get("/v1/exports/focus-1.5", params=q, headers=admin).json()
    assert len(rows) >= 5
    csv_resp = cp.client.get("/v1/exports/focus-1.5", params={**q, "format": "csv"}, headers=admin)
    assert csv_resp.status_code == 200 and "attachment" in csv_resp.headers["content-disposition"]
    header = csv_resp.text.splitlines()[0].split(",")
    assert header == list(FOCUS_COLUMNS) and len(csv_resp.text.strip().splitlines()) == len(rows) + 1
    pq_resp = cp.client.get("/v1/exports/focus-1.5", params={**q, "format": "parquet"}, headers=admin)
    table = pq.read_table(io.BytesIO(pq_resp.content))
    assert table.num_rows == len(rows) and table.column_names == list(FOCUS_COLUMNS)

    by_model = cp.client.get("/v1/reports/spend", params={**q, "group_by": "model_served"}, headers=admin).json()
    assert [r["key"] for r in by_model["rows"]] == ["gpt-4o"] and by_model["rows"][0]["events"] == 5
    assert cp.client.get("/v1/exports/focus-1.5", params={"start": "2026-10-01", "end": "2026-12-01"},
                         headers=admin).status_code == 422  # fmt: skip
    assert cp.client.get("/v1/reports/spend", params={"start": "2025-01-01", "end": "2026-12-01"},
                         headers=admin).status_code == 422  # fmt: skip
    assert cp.client.get("/v1/reports/spend", params={**q, "group_by": "end_user"}, headers=admin).status_code == 422


# =============================================================== UAT-26 price book selection


@pytest.mark.uat("UAT-26")
def test_uat26_fx_and_price_book_versions_are_immutable(cp: Platform) -> None:
    admin = cp.onboard(GW["tenant_usd"])
    fx = GW["fx_usd_inr"]
    assert cp.client.post("/v1/fx-rates", json=fx, headers=admin).status_code == 201
    assert cp.client.post("/v1/fx-rates", json={**fx, "rate": "90"}, headers=admin).status_code == 409
    book = GW["price_books"][0]
    assert cp.client.post("/v1/price-books", json=book, headers=admin).status_code == 201
    assert cp.client.post("/v1/price-books", json=book, headers=admin).status_code == 409
    assert cp.client.post("/v1/price-books", json={**book, "rates": []}, headers=admin).status_code == 422


@pytest.mark.uat("UAT-26")
def test_uat26_each_negotiated_book_prices_its_own_models(cp: Platform) -> None:
    """Requirement (PRODUCT_MANUAL 6.1: publish your contracted prices): a tenant with two
    negotiated price books for one provider (an enterprise agreement for gpt-4o and a
    separate commitment for gpt-4o-mini) gets each model rated at its contracted price."""
    admin = cp.onboard(GW["tenant_usd"])
    ingest = cp.key(admin, "ingest")
    for book in GW["price_books"]:
        assert cp.client.post("/v1/price-books", json=book, headers=admin).status_code == 201
    event = {k: v for k, v in GW["rated_event_template"].items() if not k.startswith("_")}
    result = cp.client.post("/v1/events/ingest", json=event, headers=ingest).json()
    expected = Decimal(GW["rated_event_template"]["_expected_contracted_usd"])
    assert result["is_unpriced"] is False and Decimal(result["effective_cost_reporting"]) == expected, (
        f"gpt-4o-mini rated by {result['price_book_id']} at {result['effective_cost_reporting']} "
        f"(unpriced={result['is_unpriced']}); expected {expected} from pb-openai-mini-commit"
    )
    assert result["price_book_id"] == "pb-openai-mini-commit"
