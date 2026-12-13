"""Phase 2 at the HTTP level: tenant lifecycle, isolation across every route, custom
roles, maker-checker, the audit chain and evidence pack, per-tenant single sign-on
and SCIM provisioning."""

from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import UTC, datetime
from typing import Any

import jwt
import pytest
from app.api.auth import IdpRegistry
from app.api.main import create_app
from app.config import Settings
from app.keyring import LocalKeyService
from app.security.urls import UrlPolicy
from app.store.memory import MemoryStore
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

ADMIN_KEY = "test-admin-key-0123456789abcdef"
INGEST_KEY = "test-ingest-key-0123456789abcdef"
PLATFORM_KEY = "test-platform-key-0123456789abcdef"
ADMIN = {"X-API-Key": ADMIN_KEY}
PLATFORM = {"X-API-Key": PLATFORM_KEY}
NOW = datetime(2026, 12, 10, 12, tzinfo=UTC)
ISSUER = "https://login.bank-b.example.test"
PRIVATE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PUBLIC_JWK = jwt.PyJWK.from_dict(
    {**jwt.algorithms.RSAAlgorithm.to_jwk(PRIVATE_KEY.public_key(), as_dict=True), "kid": "k1", "alg": "RS256"}
)


class LocalJwks:
    def get_signing_key_from_jwt(self, token: str) -> Any:
        return PUBLIC_JWK


def _app(**settings: Any) -> TestClient:
    values: dict[str, Any] = {
        "bootstrap_admin_key": ADMIN_KEY,
        "bootstrap_ingest_key": INGEST_KEY,
        "bootstrap_platform_key": PLATFORM_KEY,
        "demo_data": True,
    }
    values.update(settings)
    app = create_app(
        Settings(**values),
        store=MemoryStore(),
        key_service=LocalKeyService(b"m" * 32),
        jwks_factory=lambda iss, url: LocalJwks(),
        clock=lambda: NOW,
        url_policy=UrlPolicy(resolver=lambda host: ["93.184.216.34"]),  # every test host is "public"
    )
    return TestClient(app)


@pytest.fixture()
def client() -> TestClient:
    return _app()


def _onboard(client: TestClient, tenant_id: str, require_approval: bool = True) -> dict[str, str]:
    resp = client.post(
        "/v1/platform/tenants",
        json={"tenant_id": tenant_id, "name": f"Bank {tenant_id}", "require_approval": require_approval},
        headers=PLATFORM,
    )
    assert resp.status_code == 201, resp.text
    return {"X-API-Key": resp.json()["admin_api_key"]}


def _key(client: TestClient, admin: dict[str, str], role: str) -> dict[str, str]:
    resp = client.post("/v1/admin/api-keys", json={"name": role, "role": role}, headers=admin)
    assert resp.status_code == 201, resp.text
    return {"X-API-Key": resp.json()["api_key"]}


def _token(sub: str = "u1", email: str = "cfo@bank-b.example.test", **claims: Any) -> dict[str, str]:
    now = int(time.time())
    body = {"iss": ISSUER, "aud": "finops-ui", "sub": sub, "email": email, "iat": now, "exp": now + 300, **claims}
    return {"Authorization": f"Bearer {jwt.encode(body, PRIVATE_KEY, algorithm='RS256', headers={'kid': 'k1'})}"}


def _book(version: int = 2) -> dict[str, Any]:
    return {
        "price_book_id": "pb-anthropic",
        "version": version,
        "provider": "anthropic",
        "platform": "anthropic_direct",
        "effective_from": "2026-12-01T00:00:00Z",
        "rates": [
            {
                "model_version": "claude-sonnet-5-5",
                "token_class": "input_uncached",
                "list_price": "3",
                "contracted_price": "2.5",
            }
        ],
    }


# ------------------------------------------------------------------ every route is authenticated

PUBLIC = {"/health", "/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"}


def _routes(client: TestClient) -> list[tuple[str, str]]:
    out = []
    for route in client.app.routes:  # type: ignore[attr-defined]
        if isinstance(route, APIRoute):
            out += [(m, route.path) for m in sorted(route.methods)]
    return out


def test_every_route_requires_a_credential(client: TestClient) -> None:
    checked = 0
    for method, path in _routes(client):
        if path in PUBLIC or path.startswith("/v1/public/"):
            continue
        url = re.sub(r"\{[^}]+\}", "x", path)
        resp = client.request(method, url)
        assert resp.status_code == 401, f"{method} {path} answered {resp.status_code} without credentials"
        checked += 1
    assert checked > 60


def test_platform_keys_cannot_read_tenant_data_and_tenant_keys_cannot_run_the_platform(client: TestClient) -> None:
    for path in ("/v1/dashboards/cfo", "/v1/optimisations", "/v1/admin/api-keys", "/v1/admin/audit-log"):
        assert client.get(path, headers=PLATFORM).status_code == 403, path
    assert client.get("/v1/platform/tenants", headers=ADMIN).status_code == 403


# ------------------------------------------------------------------ tenant lifecycle


def test_onboarding_creates_keys_salt_and_an_admin(client: TestClient) -> None:
    admin_b = _onboard(client, "bank-b")
    me = client.get("/v1/me", headers=admin_b).json()
    assert me["tenant_id"] == "bank-b" and me["role"] == "admin" and me["require_approval"] is True
    assert (
        client.post("/v1/platform/tenants", json={"tenant_id": "bank-b", "name": "x"}, headers=PLATFORM).status_code
        == 409
    )
    listed = {t["tenant_id"]: t for t in client.get("/v1/platform/tenants", headers=PLATFORM).json()}
    assert listed["bank-b"]["status"] == "active" and "org-default" in listed
    # The gateway of bank-b gets bank-b's own hashing salt; the default tenant has none.
    ingest_b = _key(client, admin_b, "ingest")
    feed_b = client.get("/v1/gateway/credentials", headers=ingest_b).json()
    assert feed_b["tenant_id"] == "bank-b" and len(feed_b["tenant_hash_salt"]) == 64
    assert client.get("/v1/gateway/credentials", headers={"X-API-Key": INGEST_KEY}).json()["tenant_hash_salt"] is None
    # The operator's actions are in the tenant's own audit chain.
    actions = [e["action"] for e in client.get("/v1/admin/audit-log", headers=admin_b).json()]
    assert "tenant.onboard" in actions


def test_onboarding_needs_a_key_service() -> None:
    app = create_app(
        Settings(bootstrap_platform_key=PLATFORM_KEY), store=MemoryStore(), key_service=None, clock=lambda: NOW
    )
    app.state.ctx.keyring.service = None
    resp = TestClient(app).post("/v1/platform/tenants", json={"tenant_id": "bank-z", "name": "Z"}, headers=PLATFORM)
    assert resp.status_code == 503


def test_suspend_resume_offboard_and_erase(client: TestClient) -> None:
    admin_b = _onboard(client, "bank-b", require_approval=False)
    client.put("/v1/config/applications/app-b", json={"owner_node_id": "n", "name": "B app"}, headers=admin_b)
    assert client.post("/v1/platform/tenants/bank-b/suspend", headers=PLATFORM).json()["status"] == "suspended"
    assert client.get("/v1/me", headers=admin_b).status_code == 401
    assert client.post("/v1/platform/tenants/bank-b/resume", headers=PLATFORM).json()["status"] == "active"
    assert client.get("/v1/me", headers=admin_b).status_code == 200

    erase = {"confirm_tenant_id": "bank-b"}
    assert client.post("/v1/platform/tenants/bank-b/erase", json=erase, headers=PLATFORM).status_code == 409
    off = client.post("/v1/platform/tenants/bank-b/offboard", headers=PLATFORM).json()
    assert off["status"] == "offboarded" and off["api_keys_revoked"] == 1
    assert client.get("/v1/me", headers=admin_b).status_code == 401
    bad = client.post("/v1/platform/tenants/bank-b/erase", json={"confirm_tenant_id": "x"}, headers=PLATFORM)
    assert bad.status_code == 422
    done = client.post("/v1/platform/tenants/bank-b/erase", json=erase, headers=PLATFORM).json()
    assert done["status"] == "erased" and done["keys_destroyed"] == 1
    store = client.app.state.store  # type: ignore[attr-defined]
    assert store.list_applications("bank-b") == []
    assert [e.action for e in store.audit_entries("bank-b")][-2:] == ["tenant.erase.start", "tenant.erase"]
    assert client.post("/v1/platform/tenants/org-default/offboard", headers=PLATFORM).status_code == 409


# ------------------------------------------------------------------ isolation across every read route


def test_no_tenant_can_see_another_tenants_data(client: TestClient) -> None:
    """The default tenant has demo data; bank-b must not see any of it on any route."""
    admin_b = _onboard(client, "bank-b", require_approval=False)
    secret_markers = {"support-assistant", "uc-support-ticket", "org-default"}
    # Things in the default tenant that bank-b might try to reach by ID.
    opp = client.get("/v1/optimisations", headers=ADMIN).json()[0]["opportunity_id"]
    a_key = client.get("/v1/admin/api-keys", headers=ADMIN).json()[0]["key_id"]
    params = {"start": "2026-01-01", "end": "2026-12-31"}
    for method, path in _routes(client):
        if method != "GET" or path in PUBLIC or path.startswith(("/v1/platform", "/scim", "/v1/public")):
            continue
        url = path.replace("{opportunity_id}", opp).replace("{key_id}", a_key)
        url = re.sub(r"\{[^}]+\}", "x", url)
        resp = client.get(
            url, params=params if path in ("/v1/reports/spend", "/v1/audit/evidence") else None, headers=admin_b
        )
        assert resp.status_code in (200, 403, 404, 422), f"{path}: {resp.status_code} {resp.text[:200]}"
        leaked = [m for m in secret_markers if m in resp.text]
        assert not leaked, f"GET {path} shows another tenant's data: {leaked}"
    # Writes by ID cannot reach the other tenant either.
    move = {"new_status": "approved"}
    assert client.post(f"/v1/optimisations/{opp}/transition", json=move, headers=admin_b).status_code == 404
    assert client.delete(f"/v1/admin/api-keys/{a_key}", headers=admin_b).status_code == 404


# ------------------------------------------------------------------ roles


def test_custom_roles(client: TestClient) -> None:
    put = client.put(
        "/v1/admin/roles/price-approver",
        json={"permissions": ["read", "pricebook:approve"], "description": "Approves prices only"},
        headers=ADMIN,
    )
    assert put.status_code == 200
    approver = _key(client, ADMIN, "price-approver")
    me = client.get("/v1/me", headers=approver).json()
    assert me["role"] == "price-approver" and set(me["permissions"]) == {"read", "pricebook:approve"}
    assert client.get("/v1/dashboards/cfo", headers=approver).status_code == 200
    assert client.put("/v1/config/budgets/b1", json={}, headers=approver).status_code == 403
    for name, perms in (("admin", ["read"]), ("x", ["read"]), ("ok-name", ["nope"]), ("bad-scim", ["scim"])):
        assert client.put(f"/v1/admin/roles/{name}", json={"permissions": perms}, headers=ADMIN).status_code == 422
    assert client.delete("/v1/admin/roles/price-approver", headers=ADMIN).status_code == 409  # a key uses it
    assert (
        client.post("/v1/admin/api-keys", json={"name": "p", "role": "platform_admin"}, headers=ADMIN).status_code
        == 422
    )
    assert client.post("/v1/admin/api-keys", json={"name": "p", "role": "ghost"}, headers=ADMIN).status_code == 422


def test_auditor_reads_the_audit_trail_but_changes_nothing(client: TestClient) -> None:
    auditor = _key(client, ADMIN, "auditor")
    assert client.get("/v1/admin/audit-log", headers=auditor).status_code == 200
    assert client.get("/v1/audit/verify", headers=auditor).json()["ok"] is True
    assert client.put("/v1/config/budgets/b1", json={}, headers=auditor).status_code == 403
    assert client.get("/v1/admin/audit-log", headers=_key(client, ADMIN, "finance")).status_code == 403


# ------------------------------------------------------------------ maker-checker


@pytest.fixture()
def bank(client: TestClient) -> tuple[TestClient, dict[str, str], dict[str, str], dict[str, str]]:
    admin = _onboard(client, "bank-b", require_approval=True)
    return (
        client,
        admin,
        _person_key(client, "bank-b", "maker@bank-b.example.test"),
        _person_key(client, "bank-b", "checker@bank-b.example.test"),
    )


def _person_key(client: TestClient, tenant_id: str, owner: str, role: str = "finance") -> dict[str, str]:
    """A key for a named person, issued by the platform operator (how a tenant without SSO
    gets keys for two different people)."""
    resp = client.post(
        f"/v1/platform/tenants/{tenant_id}/api-keys",
        json={"name": owner.split("@", 1)[0], "role": role, "owner": owner},
        headers=PLATFORM,
    )
    assert resp.status_code == 201, resp.text
    return {"X-API-Key": resp.json()["api_key"]}


def test_price_book_needs_a_second_person(bank: Any) -> None:
    client, admin, maker, checker = bank
    resp = client.post("/v1/price-books", json=_book(), headers=maker)
    assert resp.status_code == 202 and resp.json()["status"] == "pending_approval"
    rid = resp.json()["request_id"]
    assert not [b for b in client.get("/v1/price-books", headers=maker).json() if b["source"] == "tenant"]
    viewer = _key(client, admin, "viewer")
    assert client.post(f"/v1/change-requests/{rid}/approve", headers=viewer).status_code == 403
    assert client.post(f"/v1/change-requests/{rid}/approve", headers=maker).status_code == 403  # own request
    done = client.post(f"/v1/change-requests/{rid}/approve", json={"reason": "matches contract"}, headers=checker)
    assert done.status_code == 200 and done.json()["status"] == "approved"
    books = [b for b in client.get("/v1/price-books", headers=maker).json() if b["source"] == "tenant"]
    assert [(b["price_book_id"], b["version"]) for b in books] == [("pb-anthropic", 2)]
    assert client.post(f"/v1/change-requests/{rid}/approve", headers=checker).status_code == 403  # already decided
    log = client.get("/v1/admin/audit-log", headers=admin).json()
    publish = next(e for e in log if e["action"] == "price_book.publish")
    assert publish["details"]["requested_by"] != publish["actor"]


def test_conflicting_requests_fail_instead_of_overwriting(bank: Any) -> None:
    client, _, maker, checker = bank
    rule = {"rule_type": "provider_key", "match_key": "k1", "org_node_id": "n1"}
    first = client.put("/v1/config/allocation-rules", json=[rule], headers=maker).json()["request_id"]
    second = client.put("/v1/config/allocation-rules", json=[{**rule, "org_node_id": "n2"}], headers=maker).json()[
        "request_id"
    ]
    assert client.post(f"/v1/change-requests/{first}/approve", headers=checker).status_code == 200
    stale = client.post(f"/v1/change-requests/{second}/approve", headers=checker)
    assert stale.status_code == 409
    assert client.get(f"/v1/change-requests/{second}", headers=maker).json()["status"] == "failed"


def test_reject_withdraw_and_settings(bank: Any) -> None:
    client, admin, maker, checker = bank
    rid = client.post("/v1/price-books", json=_book(3), headers=maker).json()["request_id"]
    assert client.post(f"/v1/change-requests/{rid}/reject", json={}, headers=checker).status_code == 403  # no reason
    assert client.post(f"/v1/change-requests/{rid}/withdraw", headers=checker).status_code == 403  # not theirs
    assert client.post(f"/v1/change-requests/{rid}/withdraw", headers=maker).json()["status"] == "withdrawn"
    # Turning maker-checker off is itself a controlled change.
    # A second key made by the same admin is the same person: it cannot approve.
    same_person = _key(client, admin, "admin")
    other_admin = _person_key(client, "bank-b", "second-admin@bank-b.example.test", "admin")
    pending = client.put("/v1/admin/settings", json={"require_approval": False}, headers=admin)
    assert pending.status_code == 202
    assert client.get("/v1/admin/settings", headers=admin).json()["require_approval"] is True
    refused = client.post(f"/v1/change-requests/{pending.json()['request_id']}/approve", headers=same_person)
    assert refused.status_code == 403 and "different person" in refused.json()["detail"]
    client.post(f"/v1/change-requests/{pending.json()['request_id']}/approve", headers=other_admin)
    assert client.get("/v1/admin/settings", headers=admin).json()["require_approval"] is False
    # Now changes apply directly, for someone holding the approving permission.
    assert client.post("/v1/price-books", json=_book(4), headers=maker).status_code == 201


# ------------------------------------------------------------------ audit chain and evidence


def test_audit_chain_and_evidence_pack(bank: Any) -> None:
    client, admin, maker, checker = bank
    rid = client.post("/v1/price-books", json=_book(), headers=maker).json()["request_id"]
    client.post(f"/v1/change-requests/{rid}/approve", headers=checker)
    check = client.get("/v1/audit/verify", headers=admin).json()
    assert check["ok"] is True and check["entries_checked"] >= 4
    resp = client.get("/v1/audit/evidence", params={"start": "2026-01-01", "end": "2026-12-31"}, headers=admin)
    assert resp.status_code == 200 and "attachment" in resp.headers["content-disposition"]
    pack = resp.json()
    manifest = pack.pop("manifest")
    canonical = json.dumps(pack, sort_keys=True, separators=(",", ":"), default=str)
    assert manifest["sha256"] == hashlib.sha256(canonical.encode()).hexdigest()
    assert pack["chain_verification"]["ok"] and pack["chain_head"]["seq"] == check["head"]["seq"]
    assert {r["status"] for r in pack["change_requests"]} == {"approved"}
    assert {k["role"] for k in pack["access_review"]["api_keys"]} >= {"admin", "finance"}
    # Tampering with the stored log is detected.
    store = client.app.state.store  # type: ignore[attr-defined]
    from dataclasses import replace

    chain = store.audit_log["bank-b"]
    chain[1] = replace(chain[1], actor="someone-else")
    assert client.get("/v1/audit/verify", headers=admin).json()["ok"] is False


# ------------------------------------------------------------------ per-tenant SSO and SCIM


@pytest.fixture()
def sso(client: TestClient) -> tuple[TestClient, dict[str, str], dict[str, str]]:
    IdpRegistry.CACHE_SECONDS = 0.0  # see deactivations at once in tests
    admin = _onboard(client, "bank-b", require_approval=False)
    idp = {
        "issuer": ISSUER,
        "client_id": "finops-ui",
        "role_map": {"FinOps Admins": "admin", "Finance": "finance", "Everyone": "viewer"},
    }
    assert client.put("/v1/admin/identity-provider", json=idp, headers=admin).status_code == 200
    return client, admin, _key(client, admin, "scim")


@pytest.fixture(autouse=True)
def _restore_cache() -> Any:
    yield
    IdpRegistry.CACHE_SECONDS = 30.0


def test_tenant_sso_routes_tokens_to_the_right_tenant(sso: Any) -> None:
    client, admin, _ = sso
    me = client.get("/v1/me", headers=_token(groups=["Finance", "Everyone"])).json()
    assert (me["tenant_id"], me["role"], me["via"]) == ("bank-b", "finance", "oidc")
    assert client.get("/v1/me", headers=_token(aud="another-client")).status_code == 401
    assert client.get("/v1/me", headers=_token(iss="https://unknown.example.test")).status_code == 401
    assert client.get("/v1/me", headers=_token(groups=["Unmapped"])).status_code == 403
    public = client.get("/v1/public/tenants/bank-b/sign-in").json()
    assert public == {"tenant_id": "bank-b", "issuer": ISSUER, "client_id": "finops-ui"}
    # The same issuer and client cannot be claimed by a second tenant.
    admin_c = _onboard(client, "bank-c")
    dup = {"issuer": ISSUER, "client_id": "finops-ui"}
    assert client.put("/v1/admin/identity-provider", json=dup, headers=admin_c).status_code == 409
    bad_role = {"issuer": ISSUER, "client_id": "other", "role_map": {"G": "ghost"}}
    assert client.put("/v1/admin/identity-provider", json=bad_role, headers=admin_c).status_code == 422


def test_scim_provisioning_controls_who_can_sign_in(sso: Any) -> None:
    client, admin, scim = sso
    h = {**scim, "Content-Type": "application/scim+json"}
    user = {
        "schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"],
        "userName": "cfo@bank-b.example.test",
        "externalId": "entra-oid-1",
        "name": {"givenName": "Asha", "familyName": "Rao"},
        "emails": [{"value": "cfo@bank-b.example.test", "primary": True}],
        "active": True,
    }
    created = client.post("/scim/v2/Users", content=json.dumps(user), headers=h)
    assert created.status_code == 201 and created.headers["location"].endswith(created.json()["id"])
    uid = created.json()["id"]
    dup = client.post("/scim/v2/Users", content=json.dumps(user), headers=h)
    assert dup.status_code == 409 and dup.json()["scimType"] == "uniqueness"
    found = client.get(
        "/scim/v2/Users", params={"filter": 'userName eq "CFO@bank-b.example.test"'}, headers=scim
    ).json()
    assert found["totalResults"] == 1 and found["Resources"][0]["id"] == uid

    group = {"displayName": "Finance", "members": [{"value": uid}]}
    gid = client.post("/scim/v2/Groups", content=json.dumps(group), headers=h).json()["id"]
    # SCIM is now authoritative: roles come from SCIM groups, not the token's claims.
    me = client.get("/v1/me", headers=_token(groups=["FinOps Admins"])).json()
    assert me["role"] == "finance" and me["actor"] == "user:cfo@bank-b.example.test"
    assert client.get("/v1/me", headers=_token(sub="u2", email="stranger@bank-b.example.test")).status_code == 403

    # Okta-style group PATCH, then Entra-style user deactivation.
    patch = {"schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
             "Operations": [{"op": "remove", "path": f'members[value eq "{uid}"]'}]}  # fmt: skip
    assert client.patch(f"/scim/v2/Groups/{gid}", content=json.dumps(patch), headers=h).status_code == 204
    assert client.get("/v1/me", headers=_token()).status_code == 403  # no group, no role
    patch = {"Operations": [{"op": "Add", "path": "members", "value": [{"value": uid}]}]}
    client.patch(f"/scim/v2/Groups/{gid}", content=json.dumps(patch), headers=h)
    assert client.get("/v1/me", headers=_token()).status_code == 200
    patch = {"Operations": [{"op": "Replace", "path": "active", "value": "False"}]}
    resp = client.patch(f"/scim/v2/Users/{uid}", content=json.dumps(patch), headers=h)
    assert resp.status_code == 200 and resp.json()["active"] is False
    assert client.get("/v1/me", headers=_token()).status_code == 403

    groups = client.get("/scim/v2/Groups", params={"excludedAttributes": "members"}, headers=scim).json()
    assert "members" not in groups["Resources"][0]
    assert client.delete(f"/scim/v2/Users/{uid}", headers=scim).status_code == 204
    missing = client.get(f"/scim/v2/Users/{uid}", headers=scim)
    assert missing.status_code == 404 and missing.json()["schemas"] == ["urn:ietf:params:scim:api:messages:2.0:Error"]
    assert client.get("/scim/v2/Users", headers=admin).status_code == 403  # people cannot call SCIM
    bad = client.get("/scim/v2/Users", params={"filter": 'userName co "x"'}, headers=scim)
    assert bad.status_code == 400 and bad.json()["scimType"] == "invalidFilter"
    actions = {e["action"] for e in client.get("/v1/admin/audit-log", headers=admin).json()}
    assert {"scim.user.create", "scim.group.patch", "scim.user.patch", "scim.user.delete"} <= actions


def test_connector_secrets_are_write_only(client: TestClient) -> None:
    body = {"admin_key": "sk-ant-admin-secret-value", "provider_account_id": "acct-1"}
    assert client.put("/v1/admin/connectors/anthropic", json=body, headers=ADMIN).status_code == 200
    listed = client.get("/v1/admin/connectors", headers=ADMIN)
    assert listed.json()[0]["source"] == "anthropic" and "sk-ant" not in listed.text
    assert client.put("/v1/admin/connectors/other", json=body, headers=ADMIN).status_code == 404
    ctx = client.app.state.ctx  # type: ignore[attr-defined]
    assert json.loads(ctx.keyring.get_secret("org-default", "connector:anthropic"))["admin_key"] == body["admin_key"]


def test_settings_changes_are_refused_when_stale(bank: Any) -> None:
    client, admin, _, _ = bank
    other_admin = _person_key(client, "bank-b", "second-admin@bank-b.example.test", "admin")
    version = client.get("/v1/admin/settings", headers=admin).json()["version"]
    first = client.put("/v1/admin/settings", json={"name": "Bank A", "base_version": version}, headers=admin)
    second = client.put("/v1/admin/settings", json={"allowed_regions": ["eu-west-1"]}, headers=admin)
    assert (
        client.post(f"/v1/change-requests/{first.json()['request_id']}/approve", headers=other_admin).status_code == 200
    )
    stale = client.post(f"/v1/change-requests/{second.json()['request_id']}/approve", headers=other_admin)
    assert stale.status_code == 409
    assert "Settings changed" in stale.json()["detail"]
    # A direct write that names an old version is refused too.
    refused = client.put("/v1/admin/settings", json={"name": "Bank B", "base_version": version}, headers=admin)
    assert refused.status_code == 409


# ------------------------------------------------------------------ grants and price books (review 2026-12-11)


def test_nobody_grants_permissions_they_do_not_hold(client: TestClient) -> None:
    roles = {
        "key-officer": ["keys:manage"],
        "role-manager": ["read", "roles:manage"],
        "sso-manager": ["read", "identity:manage"],
    }
    for name, perms in roles.items():
        assert client.put(f"/v1/admin/roles/{name}", json={"permissions": perms}, headers=ADMIN).status_code == 200
    officer = _key(client, ADMIN, "key-officer")
    refused = client.post("/v1/admin/api-keys", json={"name": "x", "role": "admin"}, headers=officer)
    assert refused.status_code == 403 and "keys:manage" not in refused.json()["detail"].split(": ")[1]
    assert client.post("/v1/admin/api-keys", json={"name": "x", "role": "finance"}, headers=officer).status_code == 403
    # Machine keys carry no human permission: issuing them is what key management is for.
    for role in ("ingest", "key-officer"):
        made = client.post("/v1/admin/api-keys", json={"name": role, "role": role}, headers=officer)
        assert made.status_code == 201

    manager = _key(client, ADMIN, "role-manager")
    wider = {"permissions": ["read", "keys:manage"]}
    assert client.put("/v1/admin/roles/sneaky", json=wider, headers=manager).status_code == 403
    assert client.put("/v1/admin/roles/reader", json={"permissions": ["read"]}, headers=manager).status_code == 200

    sso = _key(client, ADMIN, "sso-manager")
    idp = {"issuer": ISSUER, "client_id": "finops-ui", "role_map": {"Admins": "admin"}}
    assert client.put("/v1/admin/identity-provider", json=idp, headers=sso).status_code == 403
    idp = {**idp, "role_map": {"Everyone": "viewer"}, "default_role": "admin"}
    assert client.put("/v1/admin/identity-provider", json=idp, headers=sso).status_code == 403
    idp = {**idp, "default_role": "viewer"}
    assert client.put("/v1/admin/identity-provider", json=idp, headers=sso).status_code == 200


def test_several_price_books_for_one_provider(client: TestClient) -> None:
    """A tenant may hold several negotiated books for one provider and platform; each
    prices the models it lists (the demo tenant already has pb-anthropic-2026)."""
    second = {**_book(1), "price_book_id": "pb-anthropic-sonnet-commit"}
    assert client.post("/v1/price-books", json=second, headers=ADMIN).status_code == 201
    assert client.post("/v1/price-books", json=second, headers=ADMIN).status_code == 409  # same version again


def test_gateway_feed_converts_spend_limits_and_budgets_name_their_currency(client: TestClient) -> None:
    body = {"tenant_id": "bank-sgd", "name": "Bank SGD", "reporting_currency": "SGD", "require_approval": False}
    admin = {"X-API-Key": client.post("/v1/platform/tenants", json=body, headers=PLATFORM).json()["admin_api_key"]}
    ingest = _key(client, admin, "ingest")
    app = {"owner_node_id": "team-a", "name": "App 1"}
    assert client.put("/v1/config/applications/a1", json=app, headers=admin).status_code == 200
    cred = {"credential_id": "c1", "app_id": "a1", "environment": "dev", "spend_limit_usd": "2"}
    assert client.post("/v1/admin/credentials", json=cred, headers=admin).status_code == 201
    feed = client.get("/v1/gateway/credentials", headers=ingest).json()
    limit = feed["credentials"][0]["spend_limit"]
    assert limit["usd"] == "2.0000" and limit["amount"] is None and "No FX rate" in limit["error"]
    rate = {
        "rate_date": "2026-12-01",
        "from_currency": "USD",
        "to_currency": "SGD",
        "rate_type": "daily",
        "rate": "1.35",
    }
    assert client.post("/v1/fx-rates", json=rate, headers=admin).status_code == 201
    limit = client.get("/v1/gateway/credentials", headers=ingest).json()["credentials"][0]["spend_limit"]
    assert (limit["amount"], limit["currency"]) == ("2.7000", "SGD")
    budget = {"scope_type": "tenant", "scope_id": "bank-sgd", "owner": "cfo", "amount": "1000", "currency": "USD"}
    assert client.put("/v1/config/budgets/b1", json=budget, headers=admin).status_code == 422
    assert client.put("/v1/config/budgets/b1", json={**budget, "currency": "SGD"}, headers=admin).status_code == 200
