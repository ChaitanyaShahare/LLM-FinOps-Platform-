"""One contract, two stores: every test runs against MemoryStore and PostgresStore.

PostgreSQL comes from TEST_DATABASE_ADMIN_URL (CI uses a TimescaleDB service
container) or, locally, an embedded server from the ``pgserver`` package. Without
either, the PostgreSQL cases are skipped.
"""

from __future__ import annotations

import secrets
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from app.metering.normalizer import normalize_gateway_payload
from app.optimisation.detectors import SavingsOpportunity
from app.rating.engine import FXRate, PriceBook, PriceRate, RatingEngine
from app.reconciliation.engine import ProviderAggregateCost, ReconciliationResult
from app.store.base import (
    AllocationRule,
    Application,
    AuditEntry,
    Budget,
    ConnectorRun,
    Credential,
    ProviderAccount,
    RatingRun,
    Store,
    Tenant,
    UseCase,
    sha256_hex,
)
from app.store.memory import MemoryStore

UTC_DAY = datetime(2026, 12, 3, tzinfo=UTC)


@pytest.fixture(params=["memory", "postgres"])
def store(request: pytest.FixtureRequest) -> Iterator[Store]:
    if request.param == "memory":
        yield MemoryStore()
    else:
        dsn = request.getfixturevalue("postgres_app_dsn")
        from app.store.postgres import PostgresStore

        pg = PostgresStore(dsn, max_size=2)
        yield pg
        pg.close()


@pytest.fixture()
def tenant(store: Store) -> Tenant:
    t = Tenant(tenant_id=f"t-{secrets.token_hex(4)}", name="Test tenant")
    store.ensure_tenant(t)
    return t


def _book(tenant_id: str, version: int = 1, contracted_in: str = "3.52") -> PriceBook:
    pb = PriceBook(
        "pb-a", version, tenant_id, "anthropic", "anthropic_direct", "USD",
        datetime(2026, 1, 1, tzinfo=UTC), datetime(9999, 12, 31, tzinfo=UTC),
        datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=version), None, "approved", "finance",
    )  # fmt: skip
    for tc, lp, cp in [
        ("input_uncached", "4", contracted_in),
        ("input_cache_read", "0.20", "0.176"),
        ("output", "20", "17.60"),
    ]:
        pb.add_rate(
            PriceRate(
                f"s-{tc}", "anthropic", "anthropic_direct", "m1", tc, "standard", "global", Decimal(lp), Decimal(cp)
            )
        )
    return pb


def _event(tenant_id: str, event_id: str, ts: datetime = UTC_DAY, **extra: Any):  # type: ignore[no-untyped-def]
    payload = {
        "event_id": event_id,
        "tenant_id": tenant_id,
        "app_id": "app-1",
        "use_case_id": "uc-1",
        "credential_id": "cred-1",
        "environment": "prod",
        "provider": "anthropic",
        "platform": "anthropic_direct",
        "model_served": "m1",
        "raw_usage": {"input_tokens": 1000, "cache_read_input_tokens": 500, "output_tokens": 100},
        "ts_start": ts.isoformat(),
        "ts_end": (ts + timedelta(seconds=2)).isoformat(),
        "latency_ms": {"total": 900, "ttft": 100, "gateway_overhead": 2},
        "context_window": 200000,
    }
    payload.update(extra)
    return normalize_gateway_payload(payload)


def _ingest(store: Store, tenant: Tenant, event_id: str, account: str | None = "pa-1", **extra: Any):  # type: ignore[no-untyped-def]
    ev = _event(tenant.tenant_id, event_id, **extra)
    rated = RatingEngine().rate_event(ev, [_book(tenant.tenant_id)], [], rating_run_id="ingest")
    return ev, rated, store.ingest(ev, rated, account)


# ------------------------------------------------------------------ metering & rating


def test_ingest_is_idempotent_and_round_trips(store: Store, tenant: Tenant) -> None:
    ev, rated, first = _ingest(store, tenant, "e1")
    _, _, again = _ingest(store, tenant, "e1")
    assert (first, again) == (True, False)
    got = store.get_ingested(tenant.tenant_id, "e1")
    assert got is not None
    got_ev, got_rated = got
    assert got_ev == ev
    assert got_rated.class_costs == rated.class_costs
    assert got_rated.effective_cost_reporting == rated.effective_cost_reporting
    assert got_rated.realised_cache_saving_reporting == rated.realised_cache_saving_reporting
    assert store.get_ingested(tenant.tenant_id, "missing") is None


def test_rated_events_window_order_and_limit(store: Store, tenant: Tenant) -> None:
    for i, day in enumerate([3, 1, 2, 9]):
        _ingest(store, tenant, f"e{i}", ts=datetime(2026, 12, day, tzinfo=UTC))
    pairs = store.rated_events(tenant.tenant_id, datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 4, tzinfo=UTC))
    assert [e.event_id for e, _ in pairs] == ["e1", "e2", "e0"]
    assert (
        len(
            store.rated_events(
                tenant.tenant_id, datetime(2026, 12, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC), limit=2
            )
        )
        == 2
    )


def test_cost_summary_matches_event_sums(store: Store, tenant: Tenant) -> None:
    totals = Decimal(0)
    for i in range(3):
        _, rated, _ = _ingest(store, tenant, f"e{i}", account="pa-1" if i else None, attempt=2 if i == 2 else 1)
        totals += rated.effective_cost_reporting
    rows = store.cost_summary(tenant.tenant_id, datetime(2026, 12, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC))
    assert sum((r.effective_cost for r in rows), Decimal(0)) == totals
    assert sum(r.event_count for r in rows) == 3
    by_account = {r.provider_account_id: r for r in rows}
    assert by_account["pa-1"].event_count == 2 and by_account[None].event_count == 1
    assert by_account["pa-1"].waste_cost == by_account["pa-1"].effective_cost / 2


def test_rerate_replaces_current_rating(store: Store, tenant: Tenant) -> None:
    ev, old, _ = _ingest(store, tenant, "e1")
    new = RatingEngine().rate_event(
        ev, [_book(tenant.tenant_id, version=2, contracted_in="1.00")], [], rating_run_id="rr-1"
    )
    store.record_rerate(RatingRun("rr-1", tenant.tenant_id, "rerate", "tester", events_rated=1), [new])
    got = store.get_ingested(tenant.tenant_id, "e1")
    assert got is not None and got[1].rating_run_id == "rr-1"
    assert got[1].effective_cost_reporting < old.effective_cost_reporting
    rows = store.cost_summary(tenant.tenant_id, datetime(2026, 12, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC))
    assert [r.effective_cost for r in rows] == [new.effective_cost_reporting]  # only the current rating counts
    assert rows[0].provider_account_id == "pa-1"  # attribution survives re-rating


# ------------------------------------------------------------------ register, config, auth


def _opp(lever: str, saving: str = "10") -> SavingsOpportunity:
    return SavingsOpportunity(
        "tmp", "x", "uc-1", "app-1", lever, lever, f"title {lever}", Decimal("20"), Decimal(saving),
        Decimal(saving) * 12, "high", "low", "low", 90.0, "owner", "none",
    )  # fmt: skip


def test_opportunity_upsert_refreshes_open_and_keeps_decided(store: Store, tenant: Tenant) -> None:
    assert store.upsert_opportunities(tenant.tenant_id, [_opp("L01"), _opp("L02")]) == 2
    opps = {o.lever_id: o for o in store.list_opportunities(tenant.tenant_id)}
    decided = opps["L02"]
    decided.status, decided.rejection_reason = "rejected", "quality risk"
    store.update_opportunity(decided)
    store.upsert_opportunities(tenant.tenant_id, [_opp("L01", "15"), _opp("L02", "99")])
    after = {o.lever_id: o for o in store.list_opportunities(tenant.tenant_id)}
    assert after["L01"].opportunity_id == opps["L01"].opportunity_id
    assert after["L01"].est_monthly_saving_usd == Decimal("15")
    assert after["L02"].est_monthly_saving_usd == Decimal("10")  # a decided opportunity is not overwritten
    assert after["L02"].status == "rejected"
    assert len(after) == 2


def test_configuration_round_trip(store: Store, tenant: Tenant) -> None:
    t = tenant.tenant_id
    store.save_application(Application(t, "app-1", "team-a", "App one"))
    store.save_use_case(UseCase(t, "uc-1", "app-1", "Use case", "ticket", batch_eligible=True))
    store.save_use_case(UseCase(t, "uc-2", "app-1", "Use case 2", "ticket", batch_eligible=False))
    store.save_provider_account(ProviderAccount(t, "pa-1", "anthropic", "anthropic_direct", True))
    store.save_provider_account(ProviderAccount(t, "pa-2", "anthropic", "anthropic_direct", True))
    store.replace_allocation_rules(
        t,
        [
            AllocationRule(t, "pct_split", "openai:azure_openai", "team-a", Decimal("0.6")),
            AllocationRule(t, "pct_split", "openai:azure_openai", "team-b", Decimal("0.4")),
            AllocationRule(t, "provider_key", "pk-1", "team-c"),
        ],
    )
    store.save_budget(Budget("b1", t, "tenant", t, "cfo", Decimal("100")))
    store.save_budget(Budget("b1", t, "tenant", t, "cfo", Decimal("250"), "block"))
    reg = store.allocation_registry(t)
    assert reg.app_to_node == {"app-1": "team-a"}
    assert reg.approved_pct_splits["openai:azure_openai"] == [("team-a", Decimal("0.6")), ("team-b", Decimal("0.4"))]
    assert reg.provider_key_to_node == {"pk-1": "team-c"}
    assert store.account_by_provider(t) == {"anthropic": "pa-2"}  # only one default per provider
    assert store.batch_eligible_use_cases(t) == {"uc-1"}
    assert [(b.amount, b.enforcement_mode) for b in store.budgets(t)] == [(Decimal("250"), "block")]


def test_api_keys(store: Store, tenant: Tenant) -> None:
    record, raw = store.create_api_key(tenant.tenant_id, "ci", "viewer", "tester")
    assert raw.startswith("lfo_ak_") and record.key_prefix == raw[:12]
    resolved = store.resolve_api_key(sha256_hex(raw))
    assert resolved is not None and (resolved.tenant_id, resolved.role) == (tenant.tenant_id, "viewer")
    assert store.resolve_api_key(sha256_hex("nope")) is None
    assert store.revoke_api_key(tenant.tenant_id, record.key_id)
    assert store.resolve_api_key(sha256_hex(raw)) is None
    assert not store.revoke_api_key("other-tenant", record.key_id)


def test_credentials(store: Store, tenant: Tenant) -> None:
    t = tenant.tenant_id
    store.save_application(Application(t, "app-1", "team-a", "App one"))
    cred = Credential(
        "c1", t, "app-1", sha256_hex("vk"), "vk", "prod", allowed_models=("m1",), spend_limit_usd=Decimal("5")
    )
    store.save_credential(cred)
    assert store.list_credentials(t) == [cred]
    assert store.revoke_credential(t, "c1")
    assert store.list_credentials(t)[0].status == "revoked"


def test_price_books_and_fx(store: Store, tenant: Tenant) -> None:
    store.save_price_book(_book(tenant.tenant_id))
    (book,) = store.price_books(tenant.tenant_id)
    assert book.lookup("m1", "output", "standard", "ap-south-1").contracted_price == Decimal("17.60")  # type: ignore[union-attr]
    day = date(2000, 1, 1) + timedelta(days=secrets.randbelow(9000))  # FX rates are global: avoid collisions
    rate = FXRate(f"fx-{tenant.tenant_id}", day, "USD", "INR", "daily", Decimal("84.5"))
    assert store.save_fx_rate(rate) is True
    assert rate in store.fx_rates()
    correction = FXRate(f"fx-{tenant.tenant_id}-2", day, "USD", "INR", "daily", Decimal("90"))
    assert store.save_fx_rate(correction) is False  # immutable: no silent overwrite
    assert correction not in store.fx_rates()


def test_invoices_reconciliation_and_variance(store: Store, tenant: Tenant) -> None:
    t = tenant.tenant_id
    line = ProviderAggregateCost("pa-1", date(2026, 11, 1), date(2026, 11, 30), "m1", Decimal("100"))
    store.save_invoice_lines(t, "invoice_csv", [line])
    assert store.save_invoice_lines(t, "invoice_csv", [line]) == 1  # re-import replaces, no error

    def result(month: int, rated: str, billed: str, cause: str = "matched") -> ReconciliationResult:
        end = date(2026, month, 28)
        return ReconciliationResult(
            "pa-1",
            "monthly_invoice",
            end.replace(day=1),
            end,
            "m1",
            Decimal(rated),
            Decimal(billed),
            Decimal(0),
            Decimal(0),
            cause,
            "within_tolerance",
        )

    store.save_reconciliation(
        t, [result(10, "99", "100"), result(11, "97", "100"), result(11, "0", "50", "not_routed")]
    )
    assert store.monthly_variances(t, months=2) == [Decimal("1.00"), Decimal("3.00")]


def test_connector_runs_and_audit(store: Store, tenant: Tenant) -> None:
    t = tenant.tenant_id
    start, end = datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 2, tzinfo=UTC)
    store.start_connector_run(ConnectorRun("r1", t, "openai_costs", "pa-1", start, end))
    assert store.last_connector_success(t, "openai_costs", "pa-1") is None
    store.finish_connector_run(t, "r1", "success", 4)
    assert store.last_connector_success(t, "openai_costs", "pa-1") == end
    store.audit(AuditEntry(t, "tester", "a.b", "thing", "1", {"k": "v"}))
    (entry,) = store.list_audit(t)
    assert (entry.action, entry.details) == ("a.b", {"k": "v"}) and entry.created_at is not None


@pytest.mark.parametrize("source", ["anthropic_usage_report", "openai_usage"])
def test_usage_connector_runs_are_recorded(store: Store, tenant: Tenant, source: str) -> None:
    """Connectors-first usage pulls record their runs like cost pulls (migration 0004)."""
    t = tenant.tenant_id
    start, end = datetime(2026, 12, 1, tzinfo=UTC), datetime(2026, 12, 2, tzinfo=UTC)
    store.start_connector_run(ConnectorRun(f"u-{source}", t, source, "pa-1", start, end))
    store.finish_connector_run(t, f"u-{source}", "success", 12)
    assert store.last_connector_success(t, source, "pa-1") == end


# ------------------------------------------------------------------ PostgreSQL-only guarantees


@pytest.mark.parametrize("store", ["postgres"], indirect=True)
def test_row_level_security_isolates_tenants(store: Store) -> None:
    a, b = Tenant(f"ta-{secrets.token_hex(3)}", "A"), Tenant(f"tb-{secrets.token_hex(3)}", "B")
    store.ensure_tenant(a)
    store.ensure_tenant(b)
    _ingest(store, a, "secret-event")
    store.audit(AuditEntry(a.tenant_id, "x", "y", "z", "1"))
    assert store.get_ingested(b.tenant_id, "secret-event") is None
    assert store.rated_events(b.tenant_id, datetime(2026, 1, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC)) == []
    assert store.cost_summary(b.tenant_id, datetime(2026, 1, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC)) == []
    assert store.list_audit(b.tenant_id) == []
    # The same event id in another tenant is a different event.
    assert _ingest(store, b, "secret-event")[2] is True


@pytest.mark.parametrize("store", ["postgres"], indirect=True)
def test_app_role_cannot_bypass_rls_or_rewrite_history(store: Store) -> None:
    import psycopg
    from app.store.postgres import PostgresStore

    assert isinstance(store, PostgresStore)
    t = Tenant(f"tc-{secrets.token_hex(3)}", "C")
    store.ensure_tenant(t)
    _ingest(store, t, "e1")
    store.audit(AuditEntry(t.tenant_id, "x", "y", "z", "1"))
    with store.pool.connection() as conn:
        # No tenant set: fail closed.
        assert conn.execute("SELECT count(*) AS n FROM usage_event").fetchone()["n"] == 0  # type: ignore[index]
        conn.rollback()
        for statement in (
            "SELECT * FROM daily_cost_summary",
            "UPDATE audit_log SET actor = 'forged'",
            "DELETE FROM usage_event",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(statement)
            conn.rollback()
        # Cannot write rows for another tenant either.
        conn.execute("SELECT set_config('app.current_tenant_id', %s, false)", (t.tenant_id,))
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(
                "INSERT INTO audit_log (tenant_id, actor, action, resource_type, resource_id)"
                " VALUES ('other', 'a', 'b', 'c', 'd')"
            )
        conn.rollback()


# ------------------------------------------------------------------ Phase 2: tenancy, identity, keys, audit


def test_tenant_lifecycle_and_platform_listing(store: Store) -> None:
    from dataclasses import replace

    t = Tenant(f"tl-{secrets.token_hex(3)}", "Lifecycle", require_approval=True)
    store.ensure_tenant(t)
    record, raw = store.create_api_key(t.tenant_id, "k", "admin", "test")
    assert store.resolve_api_key(sha256_hex(raw)) is not None
    got = store.get_tenant(t.tenant_id)
    assert got is not None and got.status == "active" and got.require_approval is True
    assert t.tenant_id in {x.tenant_id for x in store.list_tenants()}

    store.save_tenant(replace(got, status="suspended", name="Renamed"))
    assert store.resolve_api_key(sha256_hex(raw)) is None  # inactive tenant: keys stop working
    store.save_tenant(replace(got, status="active"))
    assert store.revoke_all_api_keys(t.tenant_id) == 1
    assert store.resolve_api_key(sha256_hex(raw)) is None


def test_erase_requires_offboarding_and_keeps_audit(store: Store) -> None:
    from dataclasses import replace

    t = Tenant(f"te-{secrets.token_hex(3)}", "Erase me")
    store.ensure_tenant(t)
    _ingest(store, t, "e1")
    store.save_application(Application(t.tenant_id, "app", "node", "App"))
    store.audit(AuditEntry(t.tenant_id, "platform:x", "tenant.offboard", "tenant", t.tenant_id))
    with pytest.raises(Exception, match="offboarded"):
        store.erase_tenant_data(t.tenant_id)
    store.save_tenant(replace(t, status="offboarded"))
    store.erase_tenant_data(t.tenant_id)
    erased = store.get_tenant(t.tenant_id)
    assert erased is not None and erased.status == "erased"
    assert store.get_ingested(t.tenant_id, "e1") is None
    assert store.list_applications(t.tenant_id) == []
    assert len(store.audit_entries(t.tenant_id)) == 1


def test_platform_keys(store: Store) -> None:
    record, raw = store.create_platform_key("ops", "bootstrap")
    found = store.resolve_platform_key(sha256_hex(raw))
    assert found is not None and found.key_id == record.key_id and found.role == "platform_admin"
    assert store.resolve_platform_key(sha256_hex("nope")) is None


def test_custom_roles_and_idp(store: Store, tenant: Tenant) -> None:
    from app.store.base import CustomRole, TenantIdp

    store.save_role(CustomRole(tenant.tenant_id, "approver", ("read", "pricebook:approve"), "Approves prices"))
    store.save_role(CustomRole(tenant.tenant_id, "approver", ("read",), "Changed"))
    assert store.list_roles(tenant.tenant_id) == [CustomRole(tenant.tenant_id, "approver", ("read",), "Changed")]
    assert store.delete_role(tenant.tenant_id, "approver") is True
    assert store.list_roles(tenant.tenant_id) == []

    issuer = f"https://idp-{secrets.token_hex(3)}.example.test"
    idp = TenantIdp(tenant.tenant_id, issuer, "client-1", role_map={"FinOps Admins": "admin"})
    store.save_idp(idp)
    assert store.get_idp(tenant.tenant_id) == idp
    assert store.find_idp(issuer, "client-1") == idp
    assert store.find_idp(issuer, "other-client") is None
    other = Tenant(f"to-{secrets.token_hex(3)}", "Other")
    store.ensure_tenant(other)
    with pytest.raises(ValueError, match="issuer"):
        store.save_idp(TenantIdp(other.tenant_id, issuer, "client-1"))


def test_scim_users_and_groups(store: Store, tenant: Tenant) -> None:
    from app.store.base import ScimGroup, ScimUser

    t = tenant.tenant_id
    store.save_scim_user(ScimUser(t, "u1", "Ada@Example.test", "ext-1", "Ada", emails=("ada@example.test",)))
    store.save_scim_user(ScimUser(t, "u2", "bob@example.test"))
    with pytest.raises(ValueError, match="userName"):
        store.save_scim_user(ScimUser(t, "u3", "ada@example.test"))
    store.save_scim_group(ScimGroup(t, "g1", "FinOps Admins", members=("u1", "u2", "missing")))
    group = store.get_scim_group(t, "g1")
    assert group is not None and set(group.members) == {"u1", "u2"}
    with pytest.raises(ValueError, match="displayName"):
        store.save_scim_group(ScimGroup(t, "g2", "finops admins"))
    assert store.delete_scim_user(t, "u2") is True
    group = store.get_scim_group(t, "g1")
    assert group is not None and group.members == ("u1",)
    user = store.get_scim_user(t, "u1")
    assert user is not None and user.emails == ("ada@example.test",) and user.active
    assert [u.user_id for u in store.list_scim_users(t)] == ["u1"]
    assert store.delete_scim_group(t, "g1") is True and store.list_scim_groups(t) == []


def test_keys_secrets_and_crypto_shredding(store: Store, tenant: Tenant) -> None:
    import base64

    from app.keyring import Keyring, LocalKeyService

    keyring = Keyring(store, LocalKeyService(base64.b64decode(base64.b64encode(b"k" * 32))))
    first = keyring.provision(tenant.tenant_id)
    assert keyring.provision(tenant.tenant_id).key_version == first.key_version == 1  # idempotent
    keyring.put_secret(tenant.tenant_id, "salt", "s3cret", "test")
    stored = store.get_tenant_secret(tenant.tenant_id, "salt")
    assert stored is not None and b"s3cret" not in stored.ciphertext
    fresh = Keyring(store, LocalKeyService(b"k" * 32))  # no cached data key
    assert fresh.get_secret(tenant.tenant_id, "salt") == "s3cret"
    assert [s.name for s in store.list_tenant_secrets(tenant.tenant_id)] == ["salt"]
    assert fresh.destroy(tenant.tenant_id) == 1
    with pytest.raises(Exception, match="no active data key"):
        fresh.get_secret(tenant.tenant_id, "salt")


def test_change_requests_enforce_maker_checker(store: Store, tenant: Tenant) -> None:
    from dataclasses import replace

    from app.store.base import ChangeRequest

    req = ChangeRequest(
        tenant.tenant_id, "cr-1", "price_book.publish", "pb-a v2", {"price": Decimal("1.5")}, "user:maker", UTC_DAY
    )
    store.save_change_request(req)
    got = store.get_change_request(tenant.tenant_id, "cr-1")
    assert got is not None and got.payload == {"price": "1.5"} and got.status == "pending"
    with pytest.raises(Exception):  # noqa: B017 - ValueError (memory) or CheckViolation (PostgreSQL)
        store.save_change_request(replace(req, status="approved", decided_by="user:maker", decided_at=UTC_DAY))
    store.save_change_request(replace(req, status="approved", decided_by="user:checker", decided_at=UTC_DAY))
    assert [r.status for r in store.list_change_requests(tenant.tenant_id)] == ["approved"]
    assert store.list_change_requests(tenant.tenant_id, "pending") == []


def test_api_key_owner_defaults_to_creator(store: Store, tenant: Tenant) -> None:
    own, _ = store.create_api_key(tenant.tenant_id, "a", "viewer", "key:ak-1", owner="user:ana@x.example")
    legacy, raw = store.create_api_key(tenant.tenant_id, "b", "viewer", "key:ak-1")
    assert own.person == "user:ana@x.example" and legacy.person == "key:ak-1"
    resolved = store.resolve_api_key(sha256_hex(raw))
    assert resolved is not None and resolved.person == "key:ak-1"


def test_change_requests_compare_people_and_are_claimed_once(store: Store, tenant: Tenant) -> None:
    from dataclasses import replace

    from app.store.base import ChangeRequest

    req = ChangeRequest(
        tenant.tenant_id, "cr-2", "tenant.settings", "off", {}, "key:ak-a", UTC_DAY, requested_by_person="user:ana"
    )
    store.save_change_request(req)
    # A different key of the same person cannot decide it.
    with pytest.raises(Exception):  # noqa: B017 - ValueError (memory) or CheckViolation (PostgreSQL)
        store.save_change_request(
            replace(req, status="approved", decided_by="key:ak-b", decided_by_person="user:ana", decided_at=UTC_DAY)
        )
    claimed = store.claim_change_request(tenant.tenant_id, "cr-2", "key:ak-c", "user:ben")
    assert claimed is not None and claimed.status == "approving" and claimed.decided_by_person == "user:ben"
    assert store.claim_change_request(tenant.tenant_id, "cr-2", "key:ak-d", "user:cat") is None  # already claimed
    done = replace(claimed, status="approved", decided_at=UTC_DAY)
    store.save_change_request(done)
    # A decided request is final: a late write does not overwrite it.
    store.save_change_request(replace(done, status="failed", decision_reason="late"))
    got = store.get_change_request(tenant.tenant_id, "cr-2")
    assert got is not None and got.status == "approved" and got.requester == "user:ana"
    assert store.claim_change_request(tenant.tenant_id, "cr-2", "key:ak-d", "user:cat") is None


def test_audit_chain_verifies_and_detects_tampering(store: Store, tenant: Tenant) -> None:
    from dataclasses import replace

    from app.audit_chain import GENESIS, verify

    assert store.audit_head(tenant.tenant_id) == (0, GENESIS)
    for i in range(3):
        store.audit(AuditEntry(tenant.tenant_id, "tester", "x.y", "thing", str(i), {"n": i, "amount": Decimal("1.10")}))
    entries = store.audit_entries(tenant.tenant_id)
    head = store.audit_head(tenant.tenant_id)
    assert [e.seq for e in entries] == [1, 2, 3] and head == (3, entries[-1].entry_hash)
    assert entries[0].details == {"n": 0, "amount": "1.10"}
    assert verify(entries, head).ok
    tampered = [entries[0], replace(entries[1], actor="someone-else"), entries[2]]
    assert not verify(tampered, head).ok
    assert not verify([entries[0], entries[2]], head).ok  # deletion
    assert not verify(entries[:2], head).ok  # truncation is caught by the head


@pytest.mark.parametrize("store", ["postgres"], indirect=True)
def test_every_tenant_table_fails_closed(store: Store) -> None:
    """Every table with a tenant_id column has RLS, and with no tenant set the
    application role sees no rows in any of them."""
    from app.store.postgres import PostgresStore

    assert isinstance(store, PostgresStore)
    t = Tenant(f"tf-{secrets.token_hex(3)}", "F")
    store.ensure_tenant(t)
    _ingest(store, t, "e1")
    store.audit(AuditEntry(t.tenant_id, "x", "y", "z", "1"))
    with store.pool.connection() as conn:
        tables = [
            r["table_name"]
            for r in conn.execute(
                """SELECT c.table_name FROM information_schema.columns c
                   JOIN information_schema.tables t USING (table_schema, table_name)
                   WHERE c.table_schema = 'public' AND c.column_name = 'tenant_id' AND t.table_type = 'BASE TABLE'"""
            ).fetchall()
        ]
        assert len(tables) >= 25
        rls = {
            r["relname"]: r["relrowsecurity"]
            for r in conn.execute("SELECT relname, relrowsecurity FROM pg_class WHERE relname = ANY(%s)", (tables,))
        }
        assert all(rls[name] for name in tables), [n for n in tables if not rls[n]]
        for name in tables:
            n = conn.execute(f"SELECT count(*) AS n FROM {name}").fetchone()  # noqa: S608 - catalogue names
            assert n is not None and n["n"] == 0, name


@pytest.mark.parametrize("store", ["postgres"], indirect=True)
def test_audit_log_is_immutable_even_for_its_owner(store: Store, postgres_admin_url: str) -> None:
    import psycopg

    t = Tenant(f"ti-{secrets.token_hex(3)}", "I")
    store.ensure_tenant(t)
    store.audit(AuditEntry(t.tenant_id, "x", "y", "z", "1"))
    with psycopg.connect(postgres_admin_url) as conn:
        for statement in ("UPDATE audit_log SET actor = 'forged'", "DELETE FROM audit_log", "TRUNCATE audit_log"):
            with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
                conn.execute(statement)
            conn.rollback()


def test_outcome_totals_count_units_per_use_case_and_outcome(store: Store, tenant: Tenant) -> None:
    assert store.add_outcome(tenant.tenant_id, "uc-a", "wf-1", "ticket_resolved", 2) == 2
    assert store.add_outcome(tenant.tenant_id, "uc-a", "wf-2", "ticket_resolved", 3) == 5
    assert store.add_outcome(tenant.tenant_id, "uc-a", "wf-3", "escalated", 1) == 1
    assert store.add_outcome(tenant.tenant_id, "uc-b", "wf-4", "ticket_resolved", 1) == 1
