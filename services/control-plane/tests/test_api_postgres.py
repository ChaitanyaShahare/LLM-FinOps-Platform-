"""The API on PostgreSQL: same answers as the in-memory store, and data survives a
restart (a new process with a new connection pool)."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime

from app.api.main import create_app
from app.config import Settings
from app.store.memory import MemoryStore
from app.store.postgres import PostgresStore
from fastapi.testclient import TestClient

TEST_ADMIN_KEY = "test-admin-key-0123456789abcdef"
TEST_INGEST_KEY = "test-ingest-key-0123456789abcdef"

NOW = datetime(2026, 12, 10, 12, tzinfo=UTC)


def _client(settings: Settings, store: object) -> TestClient:
    return TestClient(create_app(settings, store=store, clock=lambda: NOW))  # type: ignore[arg-type]


def test_postgres_matches_memory_and_survives_restart(postgres_app_dsn: str) -> None:
    tenant = f"org-{secrets.token_hex(4)}"
    settings = Settings(
        default_tenant_id=tenant,
        bootstrap_admin_key=TEST_ADMIN_KEY + tenant,
        bootstrap_ingest_key=TEST_INGEST_KEY + tenant,
        demo_data=True,
    )
    admin = {"X-API-Key": TEST_ADMIN_KEY + tenant}
    expected = _client(settings, MemoryStore()).get("/v1/dashboards/cfo", headers=admin).json()

    first = PostgresStore(postgres_app_dsn, max_size=2)
    client = _client(settings, first)
    assert client.get("/v1/dashboards/cfo", headers=admin).json() == expected
    opp = client.get("/v1/optimisations", headers=admin).json()[0]["opportunity_id"]
    assert (
        client.post(f"/v1/optimisations/{opp}/transition", json={"new_status": "approved"}, headers=admin).status_code
        == 200
    )
    before_restart = client.get("/v1/dashboards/cfo", headers=admin).json()
    viewer_key = client.post("/v1/admin/api-keys", json={"name": "bi", "role": "viewer"}, headers=admin).json()[
        "api_key"
    ]
    first.close()

    second = PostgresStore(postgres_app_dsn, max_size=2)
    restarted = _client(settings, second)  # demo seeding is skipped: the tenant has data
    assert restarted.get("/v1/dashboards/cfo", headers={"X-API-Key": viewer_key}).json() == before_restart
    statuses = {o["opportunity_id"]: o["status"] for o in restarted.get("/v1/optimisations", headers=admin).json()}
    assert statuses[opp] == "approved"
    assert restarted.get("/v1/admin/audit-log", headers=admin).json()[0]["action"] == "api_key.create"
    second.close()


def test_postgres_keeps_units_invoice_detail_and_scim_lookups(postgres_app_dsn: str) -> None:
    from datetime import date
    from decimal import Decimal

    from app.reconciliation.engine import ProviderAggregateCost
    from app.store.base import ScimGroup, ScimUser, Tenant

    tenant = f"org-{secrets.token_hex(4)}"
    settings = Settings(default_tenant_id=tenant, bootstrap_admin_key=TEST_ADMIN_KEY + tenant)
    store = PostgresStore(postgres_app_dsn, max_size=2)
    client = _client(settings, store)
    admin = {"X-API-Key": TEST_ADMIN_KEY + tenant}
    book = {
        "price_book_id": "pb-search", "version": 1, "provider": "anthropic", "platform": "anthropic_direct",
        "pricing_currency": "USD", "effective_from": "2026-12-01T00:00:00Z",
        "rates": [{"model_version": "m1", "token_class": "web_search_calls", "list_price": 10, "contracted_price": 9}],
    }  # fmt: skip
    assert client.post("/v1/price-books", json=book, headers=admin).status_code == 201
    (rate,) = next(b for b in store.price_books(tenant) if b.price_book_id == "pb-search").rates.values()
    assert rate.unit == "per_1k_units"

    line = ProviderAggregateCost("pa", date(2026, 12, 1), date(2026, 12, 1), "m1", Decimal("5"), Decimal("1"),
                                 Decimal("0.5"), "EUR")  # fmt: skip
    store.save_invoice_lines(tenant, "test", [line])
    with store._tx(tenant) as conn:  # noqa: SLF001 - check the stored columns directly
        row = conn.execute("SELECT billing_currency, credits_applied, tax_amount FROM invoice_line").fetchone()
    assert (row["billing_currency"], row["credits_applied"], row["tax_amount"]) == ("EUR", Decimal("1"), Decimal("0.5"))

    store.ensure_tenant(Tenant(tenant, "T"))
    assert not store.has_scim_users(tenant)
    store.save_scim_user(ScimUser(tenant, "u1", "Ana@Bank.example", external_id="oid-1", emails=("ana@alt.example",)))
    store.save_scim_group(ScimGroup(tenant, "g1", "Finance", members=("u1",)))
    assert store.has_scim_users(tenant)
    for names, ids in (({"ana@bank.example"}, set()), (set(), {"oid-1"}), ({"ana@alt.example"}, set())):
        found = store.find_scim_user(tenant, names, ids)
        assert found is not None and found.user_id == "u1"
    assert store.find_scim_user(tenant, {"bob@bank.example"}, {"oid-2"}) is None
    assert store.scim_group_names(tenant, "u1") == ["Finance"]
