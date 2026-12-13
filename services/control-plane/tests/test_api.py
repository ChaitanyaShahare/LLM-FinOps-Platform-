"""HTTP-level tests for the control-plane API: authentication, roles, ingestion,
dashboards, the savings workflow, configuration and administration."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import jwt
import pytest
from app.api.main import create_app
from app.config import OidcSettings, Settings
from app.store.base import sha256_hex
from app.store.memory import MemoryStore
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

TEST_ADMIN_KEY = "test-admin-key-0123456789abcdef"
TEST_INGEST_KEY = "test-ingest-key-0123456789abcdef"

NOW = datetime(2026, 12, 10, 12, tzinfo=UTC)
ADMIN = {"X-API-Key": TEST_ADMIN_KEY}
INGEST = {"X-API-Key": TEST_INGEST_KEY}


class FakeCounters:
    def __init__(self) -> None:
        self.calls: list[tuple[str, list[str], Decimal, str]] = []

    def add(self, tenant_id: str, scopes: list[str], amount: Decimal, month: str) -> None:
        self.calls.append((tenant_id, scopes, amount, month))


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "bootstrap_admin_key": TEST_ADMIN_KEY,
        "bootstrap_ingest_key": TEST_INGEST_KEY,
        "demo_data": True,
    }
    values.update(overrides)
    return Settings(**values)


@pytest.fixture()
def counters() -> FakeCounters:
    return FakeCounters()


@pytest.fixture()
def client(counters: FakeCounters) -> TestClient:
    return TestClient(create_app(_settings(), store=MemoryStore(), counters=counters, clock=lambda: NOW))


def _key(client: TestClient, role: str) -> dict[str, str]:
    resp = client.post("/v1/admin/api-keys", json={"name": role, "role": role}, headers=ADMIN)
    assert resp.status_code == 201
    return {"Authorization": f"Bearer {resp.json()['api_key']}"}


def _event(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "event_id": "evt-new-001",
        "app_id": "support-assistant",
        "use_case_id": "uc-support-ticket",
        "credential_id": "cred-support",
        "provider": "anthropic",
        "platform": "anthropic_direct",
        "model_served": "claude-sonnet-5-5",
        "raw_usage": {"input_tokens": 1000, "output_tokens": 100},
        "ts_start": "2026-12-10T09:00:00Z",
        "ts_end": "2026-12-10T09:00:01Z",
    }
    payload.update(overrides)
    return payload


# ------------------------------------------------------------------ startup settings


@pytest.mark.parametrize(
    "overrides",
    [
        {"bootstrap_admin_key": "change_me"},
        {"bootstrap_admin_key": "too-short"},
        {"bootstrap_admin_key": None, "oidc": None},
        {"auth_disabled": True, "database_url": "postgresql://x"},
    ],
)
def test_unsafe_settings_refuse_to_start(overrides: dict[str, Any]) -> None:
    with pytest.raises(RuntimeError):
        create_app(_settings(**overrides), store=MemoryStore())


# ------------------------------------------------------------------ authentication & roles


def test_health_is_open(client: TestClient) -> None:
    assert client.get("/health").json()["storage"] == "MemoryStore"


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/v1/me"),
        ("get", "/v1/dashboards/cfo"),
        ("get", "/v1/optimisations"),
        ("get", "/v1/exports/focus-1.5"),
        ("post", "/v1/events/ingest"),
        ("post", "/v1/invoices/upload"),
        ("get", "/v1/admin/api-keys"),
        ("get", "/v1/gateway/credentials"),
    ],
)
def test_every_v1_route_requires_credentials(client: TestClient, method: str, path: str) -> None:
    assert getattr(client, method)(path).status_code == 401
    assert getattr(client, method)(path, headers={"X-API-Key": "wrong"}).status_code == 401


def test_roles_are_enforced(client: TestClient) -> None:
    viewer, finance = _key(client, "viewer"), _key(client, "finance")
    assert client.get("/v1/dashboards/cfo", headers=viewer).status_code == 200
    opp = client.get("/v1/optimisations", headers=viewer).json()[0]["opportunity_id"]
    body = {"new_status": "approved"}
    assert client.post(f"/v1/optimisations/{opp}/transition", json=body, headers=viewer).status_code == 403
    assert client.post(f"/v1/optimisations/{opp}/transition", json=body, headers=finance).status_code == 200
    assert client.get("/v1/admin/api-keys", headers=finance).status_code == 403
    # The gateway's key can ingest but not read reports, and people cannot ingest.
    assert client.get("/v1/dashboards/cfo", headers=INGEST).status_code == 403
    assert client.post("/v1/events/ingest", json=_event(), headers=ADMIN).status_code == 403


def test_api_key_lifecycle(client: TestClient) -> None:
    created = client.post("/v1/admin/api-keys", json={"name": "bi", "role": "viewer"}, headers=ADMIN).json()
    key = {"X-API-Key": created["api_key"]}
    assert client.get("/v1/me", headers=key).json()["role"] == "viewer"
    listed = client.get("/v1/admin/api-keys", headers=ADMIN).json()
    assert created["key_id"] in {k["key_id"] for k in listed}
    assert all("api_key" not in k for k in listed)  # the secret is shown once only
    assert client.delete(f"/v1/admin/api-keys/{created['key_id']}", headers=ADMIN).status_code == 200
    assert client.get("/v1/me", headers=key).status_code == 401


# ------------------------------------------------------------------ OIDC


@pytest.fixture()
def oidc_client() -> tuple[TestClient, Any]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    settings = OidcSettings(
        issuer="https://idp.example.test",
        audience="llm-finops",
        jwks_url="https://idp.example.test/jwks",
        role_map={"finops-admins": "admin", "finance": "finance", "everyone": "viewer"},
        tenant_claim="org",
    )
    public_jwk = jwt.PyJWK.from_dict(
        {**jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key(), as_dict=True), "kid": "k1", "alg": "RS256"}
    )

    class LocalJwks:
        def get_signing_key_from_jwt(self, token: str) -> Any:
            return public_jwk

    client = TestClient(
        create_app(
            _settings(oidc=settings), store=MemoryStore(), jwks_factory=lambda iss, url: LocalJwks(), clock=lambda: NOW
        )
    )
    return client, private_key


def _token(private_key: Any, **claims: Any) -> dict[str, str]:
    now = int(time.time())
    body = {
        "iss": "https://idp.example.test",
        "aud": "llm-finops",
        "sub": "u1",
        "email": "cfo@example.test",
        "iat": now,
        "exp": now + 300,
        "groups": ["finance"],
        **claims,
    }
    return {"Authorization": f"Bearer {jwt.encode(body, private_key, algorithm='RS256', headers={'kid': 'k1'})}"}


def test_oidc_user_gets_role_from_groups(oidc_client: tuple[TestClient, Any]) -> None:
    client, key = oidc_client
    me = client.get("/v1/me", headers=_token(key)).json()
    assert {k: me[k] for k in ("tenant_id", "role", "actor", "via")} == {
        "tenant_id": "org-default",
        "role": "finance",
        "actor": "user:cfo@example.test",
        "via": "oidc",
    }
    assert "pricebook:approve" in me["permissions"] and "keys:manage" not in me["permissions"]
    assert client.get("/v1/me", headers=_token(key, groups=["everyone", "finops-admins"])).json()["role"] == "admin"
    assert client.get("/v1/dashboards/cfo", headers=_token(key)).status_code == 200


@pytest.mark.parametrize(
    ("claims", "status"),
    [
        ({"exp": int(time.time()) - 120}, 401),
        ({"aud": "someone-else"}, 401),
        ({"iss": "https://evil.example.test"}, 401),
        ({"groups": ["unmapped"]}, 403),
    ],
)
def test_oidc_rejects_bad_tokens(oidc_client: tuple[TestClient, Any], claims: dict[str, Any], status: int) -> None:
    client, key = oidc_client
    assert client.get("/v1/me", headers=_token(key, **claims)).status_code == status


def test_oidc_token_signed_by_another_key_is_rejected(oidc_client: tuple[TestClient, Any]) -> None:
    client, _ = oidc_client
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    assert client.get("/v1/me", headers=_token(other)).status_code == 401


def test_oidc_tenant_claim(oidc_client: tuple[TestClient, Any]) -> None:
    client, key = oidc_client
    # The tenant comes from the claim; an unknown or inactive tenant is refused.
    assert client.get("/v1/me", headers=_token(key, org="org-b")).status_code == 403
    assert client.get("/v1/me", headers=_token(key, org="org-default")).json()["tenant_id"] == "org-default"


# ------------------------------------------------------------------ ingestion


def test_ingest_takes_tenant_from_key_and_updates_spend_counters(client: TestClient, counters: FakeCounters) -> None:
    resp = client.post("/v1/events/ingest", json=_event(), headers=INGEST).json()
    assert resp["duplicate"] is False and Decimal(resp["effective_cost_reporting"]) > 0
    tenant, scopes, amount, month = counters.calls[-1]
    assert tenant == "org-default" and month == "2026-12"
    assert scopes == [
        "tenant",
        "application:support-assistant",
        "use_case:uc-support-ticket",
        "credential:cred-support",
    ]
    assert amount == Decimal(resp["effective_cost_reporting"])


def test_ingest_rejects_other_tenants(client: TestClient) -> None:
    assert client.post("/v1/events/ingest", json=_event(tenant_id="evil"), headers=INGEST).status_code == 403


def test_ingest_is_idempotent(client: TestClient) -> None:
    first = client.post("/v1/events/ingest", json=_event(), headers=INGEST).json()
    again = client.post("/v1/events/ingest", json=_event(raw_usage={"input_tokens": 9_999_999}), headers=INGEST).json()
    assert again["duplicate"] is True
    assert again["effective_cost_reporting"] == first["effective_cost_reporting"]


def test_ingest_rejects_malformed_events(client: TestClient) -> None:
    payload = _event()
    del payload["provider"]
    assert client.post("/v1/events/ingest", json=payload, headers=INGEST).status_code == 422


def test_batch_ingest_acknowledges_each_event(client: TestClient) -> None:
    bad = _event(event_id="bad")
    del bad["provider"]
    results = client.post(
        "/v1/events/ingest-batch", json=[_event(event_id="a"), bad, _event(event_id="a")], headers=INGEST
    ).json()["results"]
    assert [(r["status"], r.get("duplicate")) for r in results] == [
        ("accepted", False),
        ("rejected", None),
        ("accepted", True),
    ]


def test_catalogue_prices_usage_without_a_tenant_price_book(client: TestClient) -> None:
    resp = client.post(
        "/v1/events/ingest",
        json=_event(
            event_id="oa-1",
            provider="openai",
            platform="openai_direct",
            model_served="gpt-4o",
            raw_usage={"prompt_tokens": 1_000_000, "completion_tokens": 100_000},
        ),
        headers=INGEST,
    ).json()
    assert resp["price_book_id"] == "catalogue:openai:openai_direct"
    assert Decimal(resp["effective_cost_reporting"]) == Decimal("3.5")  # 1M x $2.50 + 0.1M x $10


# ------------------------------------------------------------------ dashboards & savings


def test_cfo_dashboard_is_month_to_date_with_decimal_strings(client: TestClient) -> None:
    body = client.get("/v1/dashboards/cfo", headers=ADMIN).json()
    assert (body["period_start"], body["period_end"]) == ("2026-12-01", "2026-12-31")
    kpis = body["kpis"]
    assert (kpis["total_list_cost"], kpis["total_effective_cost"], kpis["realised_cache_saving"]) == (
        "0.1152",
        "0.1014",
        "0.1003",
    )
    assert kpis["event_count"] == 4
    assert kpis["chargeback_gate_passed"] is False  # no month-end closes yet
    assert kpis["latest_reconciliation_variance_pct"] is None


def test_spend_report(client: TestClient) -> None:
    rows = client.get(
        "/v1/reports/spend", params={"start": "2026-12-01", "end": "2026-12-31", "group_by": "app_id"}, headers=ADMIN
    ).json()["rows"]
    assert sum(Decimal(r["effective_cost"]) for r in rows) == Decimal("0.1014")
    assert sum(r["events"] for r in rows) == 4


def test_transitions_are_validated_and_audited(client: TestClient) -> None:
    opp_id = client.get("/v1/optimisations", headers=ADMIN).json()[0]["opportunity_id"]
    path = f"/v1/optimisations/{opp_id}/transition"
    assert client.post(path, json={"new_status": "rejected"}, headers=ADMIN).status_code == 400
    assert client.post(path, json={"new_status": "approved"}, headers=ADMIN).status_code == 200
    missing = client.post("/v1/optimisations/nope/transition", json={"new_status": "approved"}, headers=ADMIN)
    assert missing.status_code == 404
    entry = client.get("/v1/admin/audit-log", headers=ADMIN).json()[0]
    assert entry["action"] == "optimisation.transition"
    assert entry["details"] == {
        "from": "identified",
        "to": "approved",
        "rejection_reason": None,
        "realised_monthly_saving_usd": None,
    }
    assert entry["actor"].startswith("key:")


def test_realised_saving_is_recorded_and_counted(client: TestClient) -> None:
    opp_id = client.get("/v1/optimisations", headers=ADMIN).json()[0]["opportunity_id"]
    path = f"/v1/optimisations/{opp_id}/transition"
    for status in ("approved", "in_progress"):
        assert client.post(path, json={"new_status": status}, headers=ADMIN).status_code == 200
    early_body = {"new_status": "rejected", "rejection_reason": "x", "realised_monthly_saving_usd": "1"}
    early = client.post(path, json=early_body, headers=ADMIN)
    assert early.status_code == 400
    negative = client.post(path, json={"new_status": "realised", "realised_monthly_saving_usd": "-1"}, headers=ADMIN)
    assert negative.status_code == 422
    done = client.post(path, json={"new_status": "realised", "realised_monthly_saving_usd": "0.42"}, headers=ADMIN)
    assert done.json()["realised_monthly_saving_usd"] == "0.4200"
    assert client.get("/v1/dashboards/cfo", headers=ADMIN).json()["kpis"]["savings_validated_monthly"] == "0.4200"


def test_invoice_upload_reconciles_against_rated_usage(client: TestClient) -> None:
    focus = client.get("/v1/exports/focus-1.5", headers=ADMIN).json()
    opus = sum(Decimal(r["EffectiveCost"]) for r in focus if r["ChargeDescription"].startswith("claude-opus-5-5 "))
    assert opus > 0
    csv_text = f"period_start,period_end,model_or_meter,billed_cost\n2026-12-01,2026-12-31,claude-opus-5-5,{opus}\n"
    matched = client.post(
        "/v1/invoices/upload", json={"provider_account_id": "pa-anthropic-main", "csv_text": csv_text}, headers=ADMIN
    ).json()
    assert matched["reconciliation"][0]["cause"] == "matched"
    saas = client.post(
        "/v1/invoices/upload",
        json={
            "provider_account_id": "pa-saas",
            "csv_text": "period_start,period_end,model_or_meter,billed_cost\n2026-12-01,2026-12-31,copilot,450\n",
        },
        headers=ADMIN,
    ).json()
    assert saas["reconciliation"][0]["cause"] == "not_routed"


def test_invoice_upload_rejects_bad_csv(client: TestClient) -> None:
    body = {"provider_account_id": "pa", "csv_text": "period_start,period_end\nnot-a-date,x\n"}
    assert client.post("/v1/invoices/upload", json=body, headers=ADMIN).status_code == 422


# ------------------------------------------------------------------ prices & re-rating


def _price_book(version: int, contracted_input: str) -> dict[str, Any]:
    rates = [
        ("claude-opus-5-5", "input_uncached", "5.00", contracted_input),
        ("claude-opus-5-5", "input_cache_read", "0.50", "0.40"),
        ("claude-opus-5-5", "output", "25.00", "20.00"),
        ("claude-sonnet-5-5", "input_uncached", "3.00", "2.40"),
        ("claude-sonnet-5-5", "input_cache_read", "0.30", "0.24"),
        ("claude-sonnet-5-5", "output", "15.00", "12.00"),
        ("claude-haiku-5-5", "input_uncached", "1.00", "0.80"),
        ("claude-haiku-5-5", "input_cache_read", "0.10", "0.08"),
        ("claude-haiku-5-5", "output", "5.00", "4.00"),
    ]
    return {
        "price_book_id": "pb-anthropic-2026",
        "version": version,
        "provider": "anthropic",
        "platform": "anthropic_direct",
        "effective_from": "2026-01-01T00:00:00Z",
        "rates": [
            {"model_version": m, "token_class": tc, "list_price": lp, "contracted_price": cp} for m, tc, lp, cp in rates
        ],
    }


def test_new_price_book_version_and_rerate_restate_costs(client: TestClient) -> None:
    before = Decimal(client.get("/v1/dashboards/cfo", headers=ADMIN).json()["kpis"]["total_effective_cost"])
    assert client.post("/v1/price-books", json=_price_book(1, "1.00"), headers=ADMIN).status_code == 409
    assert client.post("/v1/price-books", json=_price_book(2, "1.00"), headers=ADMIN).status_code == 201
    run = client.post(
        "/v1/rating/runs", json={"period_start": "2026-12-01", "period_end": "2026-12-31"}, headers=ADMIN
    ).json()
    assert run["events_rated"] == 4
    after = Decimal(client.get("/v1/dashboards/cfo", headers=ADMIN).json()["kpis"]["total_effective_cost"])
    assert after != before
    assert abs(after - (before + Decimal(run["restated_delta"]))) <= Decimal("0.0002")
    books = client.get("/v1/price-books", headers=ADMIN).json()
    assert {(b["version"], b["status"]) for b in books if b["price_book_id"] == "pb-anthropic-2026"} == {
        (1, "superseded"),
        (2, "approved"),
    }


def test_fx_rate_can_be_added(client: TestClient) -> None:
    body = {"rate_date": "2026-12-01", "from_currency": "usd", "to_currency": "gbp", "rate": "0.79"}
    assert client.post("/v1/fx-rates", json=body, headers=ADMIN).json() == {"fx_rate_id": "fx-usd-gbp-daily-2026-12-01"}
    assert client.post("/v1/fx-rates", json={**body, "rate": "0.80"}, headers=ADMIN).status_code == 409


# ------------------------------------------------------------------ configuration & gateway sync


def test_configuration_and_gateway_sync(client: TestClient) -> None:
    budget = {
        "scope_type": "application",
        "scope_id": "support-assistant",
        "owner": "lead",
        "amount": "100",
        "enforcement_mode": "block",
    }
    assert client.put("/v1/config/budgets/b-app", json=budget, headers=ADMIN).status_code == 200
    unknown_app = {"credential_id": "c-x", "app_id": "nope", "environment": "prod"}
    assert client.post("/v1/admin/credentials", json=unknown_app, headers=ADMIN).status_code == 422
    cred_body = {
        "credential_id": "c-support",
        "app_id": "support-assistant",
        "environment": "prod",
        "allowed_models": ["claude-sonnet-5-5"],
    }
    created = client.post("/v1/admin/credentials", json=cred_body, headers=ADMIN).json()
    assert client.post("/v1/admin/credentials", json=cred_body, headers=ADMIN).status_code == 409
    sync = client.get("/v1/gateway/credentials", headers=INGEST).json()
    (cred,) = sync["credentials"]
    assert cred["key_sha256"] == sha256_hex(created["virtual_key"])
    assert "virtual_key" not in cred
    assert cred["budgets"] == [
        {"scope": "application:support-assistant", "amount": "100.0000", "currency": "USD", "mode": "block"}
    ]
    assert client.delete("/v1/admin/credentials/c-support", headers=ADMIN).status_code == 200
    assert client.get("/v1/gateway/credentials", headers=INGEST).json()["credentials"][0]["status"] == "revoked"


def test_split_weights_must_sum_to_one(client: TestClient) -> None:
    rules = [
        {"rule_type": "pct_split", "match_key": "openai:azure_openai", "org_node_id": "a", "weight": "0.6"},
        {"rule_type": "pct_split", "match_key": "openai:azure_openai", "org_node_id": "b", "weight": "0.3"},
    ]
    assert client.put("/v1/config/allocation-rules", json=rules, headers=ADMIN).status_code == 422
    rules[1]["weight"] = "0.4"
    assert client.put("/v1/config/allocation-rules", json=rules, headers=ADMIN).json() == {"rules": 2}


def test_gateway_feed_supports_etag(client: TestClient) -> None:
    first = client.get("/v1/gateway/credentials", headers=INGEST)
    etag = first.headers["etag"]
    assert client.get("/v1/gateway/credentials", headers={**INGEST, "If-None-Match": etag}).status_code == 304
    client.post(
        "/v1/admin/credentials",
        json={"credential_id": "c-new", "app_id": "support-assistant", "environment": "prod"},
        headers=ADMIN,
    )
    changed = client.get("/v1/gateway/credentials", headers={**INGEST, "If-None-Match": etag})
    assert changed.status_code == 200 and changed.headers["etag"] != etag


def test_gateway_feed_sends_use_case_budgets_once_per_tenant(client: TestClient) -> None:
    budget = {"scope_type": "use_case", "scope_id": "uc-x", "owner": "o", "amount": "5", "enforcement_mode": "block"}
    assert client.put("/v1/config/budgets/b-uc-x", json=budget, headers=ADMIN).status_code == 200
    feed = client.get("/v1/gateway/credentials", headers=INGEST).json()
    assert feed["use_case_budgets"]["uc-x"] == {
        "scope": "use_case:uc-x",
        "amount": "5.0000",
        "currency": "USD",
        "mode": "block",
    }
    for cred in feed["credentials"]:
        assert all(not b["scope"].startswith("use_case:") for b in cred["budgets"])


@pytest.mark.parametrize("fmt", ["csv", "parquet"])
def test_focus_export_downloads(client: TestClient, fmt: str) -> None:
    import io

    rows = client.get("/v1/exports/focus-1.5", headers=ADMIN).json()
    resp = client.get("/v1/exports/focus-1.5", params={"format": fmt}, headers=ADMIN)
    assert resp.status_code == 200
    assert "attachment" in resp.headers["content-disposition"]
    if fmt == "csv":
        import csv

        parsed = list(csv.DictReader(io.StringIO(resp.text)))
    else:
        import pyarrow.parquet as pq

        parsed = pq.read_table(io.BytesIO(resp.content)).to_pylist()
    assert len(parsed) == len(rows)
    assert sorted(r["EffectiveCost"] for r in parsed) == sorted(str(r["EffectiveCost"]) for r in rows)
