"""PostgreSQL store. Every call runs in one transaction with ``app.current_tenant_id``
set (``SET LOCAL``), so the database's row-level security scopes it to that tenant.
The connection role must not be a superuser or have BYPASSRLS."""

from __future__ import annotations

import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import psycopg
from app.allocation.engine import AllocationRegistry
from app.audit_chain import GENESIS, entry_hash, jsonable
from app.keyring import TenantKey, TenantSecret
from app.metering.normalizer import NormalizedUsageEvent
from app.optimisation.detectors import SavingsOpportunity
from app.rating.engine import FXRate, PriceBook, PriceRate, RatedUsage
from app.reconciliation.engine import ProviderAggregateCost, ReconciliationResult
from app.store.base import (
    INGEST_RUN_ID,
    AllocationRule,
    ApiKey,
    Application,
    AuditEntry,
    Budget,
    ChangeRequest,
    ConnectorRun,
    CostSummaryRow,
    Credential,
    CustomRole,
    ProviderAccount,
    RatingRun,
    ScimGroup,
    ScimUser,
    Tenant,
    TenantIdp,
    UseCase,
    is_waste,
    new_secret,
    opportunity_natural_key,
    sha256_hex,
)
from app.store.codec import (
    EVENT_COLUMNS,
    JSON_EVENT_COLUMNS,
    event_from_row,
    event_to_row,
    rated_from_row,
    rated_to_row,
)
from app.store.variance import monthly_variance_pcts
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

_RATED_INSERT_COLUMNS = (
    "tenant_id", "event_id", "ts_start", "rating_run_id", "app_id", "use_case_id", "environment",
    "provider", "platform", "model_served", "provider_account_id", "is_waste", "price_book_id", "price_book_version",
    "fx_rate_id", "pricing_currency", "reporting_currency", "list_cost", "contracted_cost",
    "effective_cost", "realised_cache_saving", "list_cost_reporting", "contracted_cost_reporting",
    "effective_cost_reporting", "realised_cache_saving_reporting", "class_costs", "is_unpriced",
    "fx_missing", "is_current",
)  # fmt: skip
_OPP_COLUMNS = (
    "use_case_id", "app_id", "lever_id", "lever_name", "title", "baseline_monthly_usd",
    "est_monthly_saving_usd", "est_annual_saving_usd", "realised_monthly_saving_usd", "confidence",
    "effort", "risk_level", "priority_score", "owner", "quality_tradeoff", "status", "rejection_reason",
)  # fmt: skip


def _insert_sql(table: str, columns: tuple[str, ...], suffix: str = "") -> str:
    cols = ", ".join(columns)
    params = ", ".join(f"%({c})s" for c in columns)
    return f"INSERT INTO {table} ({cols}) VALUES ({params}) {suffix}"  # noqa: S608 - fixed identifiers


def _tenant_from_row(row: dict[str, Any]) -> Tenant:
    return Tenant(
        tenant_id=row["tenant_id"],
        name=row["name"],
        reporting_currency=row["reporting_currency"],
        fx_policy=row["fx_policy"],
        home_region=row["home_region"],
        allowed_regions=tuple(row["allowed_regions"]),
        status=row["status"],
        require_approval=row["require_approval"],
        created_at=row["created_at"],
    )


def _audit_from_row(r: dict[str, Any]) -> AuditEntry:
    return AuditEntry(
        tenant_id=r["tenant_id"],
        actor=r["actor"],
        action=r["action"],
        resource_type=r["resource_type"],
        resource_id=r["resource_id"],
        details=r["details"],
        created_at=r["created_at"].astimezone(UTC),
        seq=r["seq"],
        prev_hash=r["prev_hash"],
        entry_hash=r["entry_hash"],
    )


def _idp_from_row(r: dict[str, Any]) -> TenantIdp:
    return TenantIdp(
        tenant_id=r["tenant_id"],
        issuer=r["issuer"],
        audience=r["audience"],
        jwks_url=r["jwks_url"],
        role_claim=r["role_claim"],
        role_map=dict(r["role_map"]),
        default_role=r["default_role"],
        enabled=r["enabled"],
    )


def _scim_user_from_row(r: dict[str, Any]) -> ScimUser:
    return ScimUser(
        tenant_id=r["tenant_id"],
        user_id=r["user_id"],
        user_name=r["user_name"],
        external_id=r["external_id"],
        display_name=r["display_name"],
        given_name=r["given_name"],
        family_name=r["family_name"],
        emails=tuple(r["emails"]),
        active=r["active"],
        created_at=r["created_at"],
        updated_at=r["updated_at"],
    )


def _change_from_row(r: dict[str, Any]) -> ChangeRequest:
    return ChangeRequest(
        tenant_id=r["tenant_id"],
        request_id=r["request_id"],
        kind=r["kind"],
        summary=r["summary"],
        payload=r["payload"],
        requested_by=r["requested_by"],
        requested_at=r["requested_at"],
        status=r["status"],
        decided_by=r["decided_by"],
        decided_at=r["decided_at"],
        decision_reason=r["decision_reason"],
        requested_by_person=r.get("requested_by_person"),
        decided_by_person=r.get("decided_by_person"),
    )


def _key_from_row(r: dict[str, Any]) -> TenantKey:
    return TenantKey(
        tenant_id=r["tenant_id"],
        key_version=r["key_version"],
        provider=r["provider"],
        key_ref=r["key_ref"],
        wrapped_dek=bytes(r["wrapped_dek"]) if r["wrapped_dek"] is not None else None,
        status=r["status"],
        created_at=r["created_at"],
    )


def _opp_from_row(row: dict[str, Any]) -> SavingsOpportunity:
    values = {c: row[c] for c in _OPP_COLUMNS}
    values["priority_score"] = float(values["priority_score"])
    return SavingsOpportunity(opportunity_id=row["opportunity_id"], tenant_id=row["tenant_id"], **values)


class PostgresStore:
    def __init__(self, dsn: str, min_size: int = 1, max_size: int = 10) -> None:
        self.pool = ConnectionPool(
            dsn, min_size=min_size, max_size=max_size, kwargs={"row_factory": dict_row}, open=True
        )

    def close(self) -> None:
        self.pool.close()

    @contextmanager
    def _tx(self, tenant_id: str | None) -> Iterator[psycopg.Connection[dict[str, Any]]]:
        with self.pool.connection() as conn, conn.transaction():
            if tenant_id is not None:
                conn.execute("SELECT set_config('app.current_tenant_id', %s, true)", (tenant_id,))
            yield conn  # type: ignore[misc]

    # ------------------------------------------------------------ tenants & reference data
    def ensure_tenant(self, tenant: Tenant) -> None:
        with self._tx(tenant.tenant_id) as conn:
            conn.execute(
                """INSERT INTO tenant (tenant_id, name, reporting_currency, fx_policy, home_region, allowed_regions,
                       status, require_approval)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (tenant_id) DO NOTHING""",
                (
                    tenant.tenant_id,
                    tenant.name,
                    tenant.reporting_currency,
                    tenant.fx_policy,
                    tenant.home_region,
                    list(tenant.allowed_regions),
                    tenant.status,
                    tenant.require_approval,
                ),
            )
            conn.execute(
                """INSERT INTO rating_run (tenant_id, rating_run_id, reason, requested_by)
                   VALUES (%s, %s, 'ingest', 'system') ON CONFLICT DO NOTHING""",
                (tenant.tenant_id, INGEST_RUN_ID),
            )

    def get_tenant(self, tenant_id: str) -> Tenant | None:
        with self._tx(tenant_id) as conn:
            row = conn.execute("SELECT * FROM tenant WHERE tenant_id = %s", (tenant_id,)).fetchone()
        return _tenant_from_row(row) if row else None

    def save_tenant(self, tenant: Tenant) -> None:
        with self._tx(tenant.tenant_id) as conn:
            conn.execute(
                """UPDATE tenant SET name = %s, home_region = %s, allowed_regions = %s, reporting_currency = %s,
                       require_approval = %s,
                       status_changed_at = CASE WHEN status <> %s THEN NOW() ELSE status_changed_at END,
                       status = %s
                   WHERE tenant_id = %s""",
                (
                    tenant.name,
                    tenant.home_region,
                    list(tenant.allowed_regions),
                    tenant.reporting_currency,
                    tenant.require_approval,
                    tenant.status,
                    tenant.status,
                    tenant.tenant_id,
                ),
            )

    def list_tenants(self) -> list[Tenant]:
        with self._tx(None) as conn:
            rows = conn.execute("SELECT * FROM platform_list_tenants()").fetchall()
        return [_tenant_from_row(r) for r in rows]

    def erase_tenant_data(self, tenant_id: str) -> None:
        with self._tx(tenant_id) as conn:
            conn.execute("SELECT erase_tenant_data(%s)", (tenant_id,))

    def price_books(self, tenant_id: str) -> list[PriceBook]:
        with self._tx(tenant_id) as conn:
            books = conn.execute("SELECT * FROM price_book ORDER BY price_book_id, version").fetchall()
            rates = conn.execute("SELECT * FROM price_rate").fetchall()
        out: dict[tuple[str, int], PriceBook] = {}
        for b in books:
            out[(b["price_book_id"], b["version"])] = PriceBook(
                price_book_id=b["price_book_id"],
                version=b["version"],
                tenant_id=b["tenant_id"],
                provider=b["provider"],
                platform=b["platform"],
                pricing_currency=b["pricing_currency"],
                effective_from=b["effective_from"],
                effective_to=b["effective_to"],
                recorded_at=b["recorded_at"],
                superseded_at=b["superseded_at"],
                status=b["status"],
                approved_by=b["approved_by"],
            )
        for r in rates:
            book = out.get((r["price_book_id"], r["version"]))
            if book is not None:
                book.add_rate(
                    PriceRate(
                        sku_id=r["sku_id"],
                        provider=book.provider,
                        platform=book.platform,
                        model_version=r["model_version"],
                        token_class=r["token_class"],
                        service_tier=r["service_tier"],
                        region=r["region"],
                        list_price=r["list_price"],
                        contracted_price=r["contracted_price"],
                        unit=r["unit"],
                    )
                )
        return list(out.values())

    def save_price_book(self, book: PriceBook) -> None:
        with self._tx(book.tenant_id) as conn:
            conn.execute(
                """INSERT INTO price_book (tenant_id, price_book_id, version, provider, platform, pricing_currency,
                       effective_from, effective_to, recorded_at, superseded_at, status, approved_by)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (tenant_id, price_book_id, version) DO UPDATE SET
                       superseded_at = EXCLUDED.superseded_at, status = EXCLUDED.status,
                       approved_by = EXCLUDED.approved_by""",
                (
                    book.tenant_id,
                    book.price_book_id,
                    book.version,
                    book.provider,
                    book.platform,
                    book.pricing_currency,
                    book.effective_from,
                    book.effective_to,
                    book.recorded_at,
                    book.superseded_at,
                    book.status,
                    book.approved_by,
                ),  # fmt: skip
            )
            with conn.cursor() as cur:
                cur.executemany(
                    """INSERT INTO price_rate (tenant_id, price_book_id, version, model_version, token_class,
                           service_tier, region, sku_id, unit, list_price, contracted_price)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                    [
                        (
                            book.tenant_id,
                            book.price_book_id,
                            book.version,
                            r.model_version,
                            r.token_class,
                            r.service_tier,
                            r.region,
                            r.sku_id,
                            r.unit,
                            r.list_price,
                            r.contracted_price,
                        )  # fmt: skip
                        for r in book.rates.values()
                    ],
                )

    def fx_rates(self) -> list[FXRate]:
        with self._tx(None) as conn:
            rows = conn.execute("SELECT * FROM fx_rate").fetchall()
        return [
            FXRate(r["fx_rate_id"], r["rate_date"], r["from_currency"], r["to_currency"], r["rate_type"], r["rate"])
            for r in rows
        ]

    def save_fx_rate(self, rate: FXRate) -> bool:
        with self._tx(None) as conn:
            row = conn.execute(
                """INSERT INTO fx_rate (fx_rate_id, rate_date, from_currency, to_currency, rate_type, rate)
                   VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING fx_rate_id""",
                (rate.fx_rate_id, rate.rate_date, rate.from_currency, rate.to_currency, rate.rate_type, rate.rate),
            ).fetchone()
        return row is not None

    def allocation_registry(self, tenant_id: str) -> AllocationRegistry:
        with self._tx(tenant_id) as conn:
            apps = conn.execute("SELECT app_id, owner_node_id FROM application").fetchall()
            rules = conn.execute("SELECT * FROM allocation_rule ORDER BY org_node_id").fetchall()
        by_type: dict[str, dict[str, str]] = {"provider_key": {}, "cloud_resource": {}, "service_principal": {}}
        splits: dict[str, list[tuple[str, Decimal]]] = {}
        for r in rules:
            if r["rule_type"] == "pct_split":
                splits.setdefault(r["match_key"], []).append((r["org_node_id"], r["weight"]))
            else:
                by_type[r["rule_type"]][r["match_key"]] = r["org_node_id"]
        return AllocationRegistry(
            app_to_node={a["app_id"]: a["owner_node_id"] for a in apps},
            provider_key_to_node=by_type["provider_key"],
            cloud_resource_to_node=by_type["cloud_resource"],
            service_principal_to_node=by_type["service_principal"],
            approved_pct_splits=splits,
        )

    def account_by_provider(self, tenant_id: str) -> dict[str, str]:
        with self._tx(tenant_id) as conn:
            rows = conn.execute(
                "SELECT provider, provider_account_id FROM provider_account WHERE is_default_for_provider"
            ).fetchall()
        return {r["provider"]: r["provider_account_id"] for r in rows}

    def batch_eligible_use_cases(self, tenant_id: str) -> set[str] | None:
        with self._tx(tenant_id) as conn:
            rows = conn.execute("SELECT use_case_id, batch_eligible FROM use_case").fetchall()
        if not rows or all(r["batch_eligible"] is None for r in rows):
            return None  # not configured: the detector falls back to its heuristic
        return {r["use_case_id"] for r in rows if r["batch_eligible"]}

    def budgets(self, tenant_id: str) -> list[Budget]:
        with self._tx(tenant_id) as conn:
            rows = conn.execute("SELECT * FROM budget ORDER BY budget_id").fetchall()
        return [
            Budget(
                budget_id=r["budget_id"],
                tenant_id=r["tenant_id"],
                scope_type=r["scope_type"],
                scope_id=r["scope_id"],
                owner=r["owner"],
                amount=r["amount_reporting"],
                enforcement_mode=r["enforcement_mode"],
            )
            for r in rows
        ]

    def save_budget(self, budget: Budget) -> None:
        b = budget
        with self._tx(b.tenant_id) as conn:
            conn.execute(
                """INSERT INTO budget (tenant_id, budget_id, scope_type, scope_id, owner, amount_reporting,
                       enforcement_mode) VALUES (%s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (tenant_id, budget_id) DO UPDATE SET scope_type = EXCLUDED.scope_type,
                       scope_id = EXCLUDED.scope_id, owner = EXCLUDED.owner,
                       amount_reporting = EXCLUDED.amount_reporting, enforcement_mode = EXCLUDED.enforcement_mode,
                       updated_at = NOW()""",
                (b.tenant_id, b.budget_id, b.scope_type, b.scope_id, b.owner, b.amount, b.enforcement_mode),
            )

    def save_application(self, application: Application) -> None:
        a = application
        with self._tx(a.tenant_id) as conn:
            conn.execute(
                """INSERT INTO application (tenant_id, app_id, owner_node_id, name, app_type)
                   VALUES (%s, %s, %s, %s, %s)
                   ON CONFLICT (tenant_id, app_id) DO UPDATE SET owner_node_id = EXCLUDED.owner_node_id,
                       name = EXCLUDED.name, app_type = EXCLUDED.app_type""",
                (a.tenant_id, a.app_id, a.owner_node_id, a.name, a.app_type),
            )

    def list_applications(self, tenant_id: str) -> list[Application]:
        with self._tx(tenant_id) as conn:
            rows = conn.execute("SELECT * FROM application ORDER BY app_id").fetchall()
        return [Application(r["tenant_id"], r["app_id"], r["owner_node_id"], r["name"], r["app_type"]) for r in rows]

    def save_use_case(self, use_case: UseCase) -> None:
        u = use_case
        with self._tx(u.tenant_id) as conn:
            conn.execute(
                """INSERT INTO use_case (tenant_id, use_case_id, app_id, name, unit_of_work, batch_eligible)
                   VALUES (%s, %s, %s, %s, %s, %s)
                   ON CONFLICT (tenant_id, use_case_id) DO UPDATE SET app_id = EXCLUDED.app_id,
                       name = EXCLUDED.name, unit_of_work = EXCLUDED.unit_of_work,
                       batch_eligible = EXCLUDED.batch_eligible""",
                (u.tenant_id, u.use_case_id, u.app_id, u.name, u.unit_of_work, u.batch_eligible),
            )

    def list_use_cases(self, tenant_id: str) -> list[UseCase]:
        with self._tx(tenant_id) as conn:
            rows = conn.execute("SELECT * FROM use_case ORDER BY use_case_id").fetchall()
        return [
            UseCase(r["tenant_id"], r["use_case_id"], r["app_id"], r["name"], r["unit_of_work"], r["batch_eligible"])
            for r in rows
        ]

    def save_provider_account(self, account: ProviderAccount) -> None:
        a = account
        with self._tx(a.tenant_id) as conn:
            if a.is_default_for_provider:
                conn.execute(
                    """UPDATE provider_account SET is_default_for_provider = FALSE
                       WHERE tenant_id = %s AND provider = %s AND provider_account_id <> %s""",
                    (a.tenant_id, a.provider, a.provider_account_id),
                )
            conn.execute(
                """INSERT INTO provider_account (tenant_id, provider_account_id, provider, platform,
                       is_default_for_provider, billing_currency) VALUES (%s, %s, %s, %s, %s, %s)
                   ON CONFLICT (tenant_id, provider_account_id) DO UPDATE SET provider = EXCLUDED.provider,
                       platform = EXCLUDED.platform, is_default_for_provider = EXCLUDED.is_default_for_provider,
                       billing_currency = EXCLUDED.billing_currency""",
                (
                    a.tenant_id,
                    a.provider_account_id,
                    a.provider,
                    a.platform,
                    a.is_default_for_provider,
                    a.billing_currency,
                ),  # fmt: skip
            )

    def list_provider_accounts(self, tenant_id: str) -> list[ProviderAccount]:
        with self._tx(tenant_id) as conn:
            rows = conn.execute("SELECT * FROM provider_account ORDER BY provider_account_id").fetchall()
        return [
            ProviderAccount(
                r["tenant_id"],
                r["provider_account_id"],
                r["provider"],
                r["platform"],
                r["is_default_for_provider"],
                r["billing_currency"],
            )  # fmt: skip
            for r in rows
        ]

    def replace_allocation_rules(self, tenant_id: str, rules: list[AllocationRule]) -> None:
        with self._tx(tenant_id) as conn:
            conn.execute("DELETE FROM allocation_rule WHERE tenant_id = %s", (tenant_id,))
            with conn.cursor() as cur:
                cur.executemany(
                    """INSERT INTO allocation_rule (tenant_id, rule_type, match_key, org_node_id, weight)
                       VALUES (%s, %s, %s, %s, %s)""",
                    [(tenant_id, r.rule_type, r.match_key, r.org_node_id, r.weight) for r in rules],
                )

    # ------------------------------------------------------------ authentication
    @staticmethod
    def _api_key_from_row(r: dict[str, Any]) -> ApiKey:
        return ApiKey(
            key_id=r["key_id"],
            tenant_id=r["tenant_id"],
            name=r["name"],
            key_prefix=r["key_prefix"],
            role=r["role"],
            status=r["status"],
            created_by=r["created_by"],
            created_at=r["created_at"],
            expires_at=r["expires_at"],
            owner=r.get("owner"),
        )

    def create_api_key(
        self,
        tenant_id: str,
        name: str,
        role: str,
        created_by: str,
        raw_key: str | None = None,
        owner: str | None = None,
    ) -> tuple[ApiKey, str]:
        raw = raw_key or new_secret("lfo_ak_")
        with self._tx(tenant_id) as conn:
            row = conn.execute(
                """INSERT INTO api_key (key_id, tenant_id, name, key_sha256, key_prefix, role, created_by, owner)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING *""",
                (
                    f"ak-{secrets.token_hex(6)}",
                    tenant_id,
                    name,
                    sha256_hex(raw),
                    raw[:12],
                    role,
                    created_by,
                    owner or created_by,
                ),
            ).fetchone()
        assert row is not None
        return self._api_key_from_row(row), raw

    def resolve_api_key(self, key_sha256: str) -> ApiKey | None:
        with self._tx(None) as conn:
            found = conn.execute("SELECT * FROM auth_api_key(%s)", (key_sha256,)).fetchone()
            if found is None:
                return None
            conn.execute("SELECT set_config('app.current_tenant_id', %s, true)", (found["tenant_id"],))
            row = conn.execute(
                "UPDATE api_key SET last_used_at = NOW() WHERE key_id = %s RETURNING *", (found["key_id"],)
            ).fetchone()
        return self._api_key_from_row(row) if row else None

    def list_api_keys(self, tenant_id: str) -> list[ApiKey]:
        with self._tx(tenant_id) as conn:
            rows = conn.execute("SELECT * FROM api_key ORDER BY created_at").fetchall()
        return [self._api_key_from_row(r) for r in rows]

    def revoke_api_key(self, tenant_id: str, key_id: str) -> bool:
        with self._tx(tenant_id) as conn:
            cur = conn.execute(
                "UPDATE api_key SET status = 'revoked' WHERE tenant_id = %s AND key_id = %s", (tenant_id, key_id)
            )
            return cur.rowcount == 1

    def revoke_all_api_keys(self, tenant_id: str) -> int:
        with self._tx(tenant_id) as conn:
            return conn.execute(
                "UPDATE api_key SET status = 'revoked' WHERE tenant_id = %s AND status = 'active'", (tenant_id,)
            ).rowcount

    def create_platform_key(self, name: str, created_by: str, raw_key: str | None = None) -> tuple[ApiKey, str]:
        raw = raw_key or new_secret("lfo_pk_")
        with self._tx(None) as conn:
            row = conn.execute(
                """INSERT INTO platform_api_key (key_id, name, key_sha256, key_prefix, created_by)
                   VALUES (%s, %s, %s, %s, %s) RETURNING *""",
                (f"pk-{secrets.token_hex(6)}", name, sha256_hex(raw), raw[:12], created_by),
            ).fetchone()
        assert row is not None
        return self._platform_key_from_row(row), raw

    @staticmethod
    def _platform_key_from_row(r: dict[str, Any]) -> ApiKey:
        return ApiKey(
            key_id=r["key_id"],
            tenant_id="",
            name=r["name"],
            key_prefix=r["key_prefix"],
            role="platform_admin",
            status=r["status"],
            created_by=r["created_by"],
            created_at=r["created_at"],
        )

    def resolve_platform_key(self, key_sha256: str) -> ApiKey | None:
        with self._tx(None) as conn:
            row = conn.execute(
                """UPDATE platform_api_key SET last_used_at = NOW()
                   WHERE key_sha256 = %s AND status = 'active' RETURNING *""",
                (key_sha256,),
            ).fetchone()
        return self._platform_key_from_row(row) if row else None

    # ------------------------------------------------------------ roles & identity
    def save_role(self, role: CustomRole) -> None:
        with self._tx(role.tenant_id) as conn:
            conn.execute(
                """INSERT INTO tenant_role (tenant_id, name, permissions, description) VALUES (%s, %s, %s, %s)
                   ON CONFLICT (tenant_id, name) DO UPDATE SET permissions = EXCLUDED.permissions,
                       description = EXCLUDED.description""",
                (role.tenant_id, role.name, list(role.permissions), role.description),
            )

    def list_roles(self, tenant_id: str) -> list[CustomRole]:
        with self._tx(tenant_id) as conn:
            rows = conn.execute("SELECT * FROM tenant_role ORDER BY name").fetchall()
        return [CustomRole(r["tenant_id"], r["name"], tuple(r["permissions"]), r["description"]) for r in rows]

    def delete_role(self, tenant_id: str, name: str) -> bool:
        with self._tx(tenant_id) as conn:
            return (
                conn.execute("DELETE FROM tenant_role WHERE tenant_id = %s AND name = %s", (tenant_id, name)).rowcount
                == 1
            )

    def save_idp(self, idp: TenantIdp) -> None:
        try:
            with self._tx(idp.tenant_id) as conn:
                conn.execute(
                    """INSERT INTO tenant_idp (tenant_id, issuer, audience, jwks_url, role_claim, role_map,
                           default_role, enabled)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                       ON CONFLICT (tenant_id) DO UPDATE SET issuer = EXCLUDED.issuer,
                           audience = EXCLUDED.audience, jwks_url = EXCLUDED.jwks_url,
                           role_claim = EXCLUDED.role_claim, role_map = EXCLUDED.role_map,
                           default_role = EXCLUDED.default_role, enabled = EXCLUDED.enabled, updated_at = NOW()""",
                    (
                        idp.tenant_id,
                        idp.issuer,
                        idp.audience,
                        idp.jwks_url,
                        idp.role_claim,
                        Jsonb(idp.role_map),
                        idp.default_role,
                        idp.enabled,
                    ),
                )
        except psycopg.errors.UniqueViolation as exc:
            raise ValueError("Another tenant already uses this issuer and client ID") from exc

    def get_idp(self, tenant_id: str) -> TenantIdp | None:
        with self._tx(tenant_id) as conn:
            row = conn.execute("SELECT * FROM tenant_idp").fetchone()
        return _idp_from_row(row) if row else None

    def find_idp(self, issuer: str, audience: str) -> TenantIdp | None:
        with self._tx(None) as conn:
            row = conn.execute("SELECT * FROM idp_lookup(%s, %s)", (issuer, audience)).fetchone()
        return _idp_from_row(row) if row else None

    def save_scim_user(self, user: ScimUser) -> None:
        u = user
        try:
            with self._tx(u.tenant_id) as conn:
                conn.execute(
                    """INSERT INTO scim_user (tenant_id, user_id, user_name, external_id, display_name, given_name,
                           family_name, emails, active)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                       ON CONFLICT (tenant_id, user_id) DO UPDATE SET user_name = EXCLUDED.user_name,
                           external_id = EXCLUDED.external_id, display_name = EXCLUDED.display_name,
                           given_name = EXCLUDED.given_name, family_name = EXCLUDED.family_name,
                           emails = EXCLUDED.emails, active = EXCLUDED.active, updated_at = NOW()""",
                    (
                        u.tenant_id,
                        u.user_id,
                        u.user_name,
                        u.external_id,
                        u.display_name,
                        u.given_name,
                        u.family_name,
                        list(u.emails),
                        u.active,
                    ),
                )
        except psycopg.errors.UniqueViolation as exc:
            raise ValueError("userName is already in use") from exc

    def get_scim_user(self, tenant_id: str, user_id: str) -> ScimUser | None:
        with self._tx(tenant_id) as conn:
            row = conn.execute("SELECT * FROM scim_user WHERE user_id = %s", (user_id,)).fetchone()
        return _scim_user_from_row(row) if row else None

    def list_scim_users(self, tenant_id: str) -> list[ScimUser]:
        with self._tx(tenant_id) as conn:
            rows = conn.execute(
                "SELECT * FROM scim_user WHERE tenant_id = %s ORDER BY created_at, user_id", (tenant_id,)
            ).fetchall()
        return [_scim_user_from_row(r) for r in rows]

    def has_scim_users(self, tenant_id: str) -> bool:
        with self._tx(tenant_id) as conn:
            row = conn.execute("SELECT 1 FROM scim_user WHERE tenant_id = %s LIMIT 1", (tenant_id,)).fetchone()
        return row is not None

    def find_scim_user(self, tenant_id: str, names: set[str], ids: set[str]) -> ScimUser | None:
        if not names and not ids:
            return None
        with self._tx(tenant_id) as conn:
            # userName and externalId matches win over an email match (as in MemoryStore).
            row = conn.execute(
                """SELECT * FROM scim_user WHERE tenant_id = %s
                       AND (lower(user_name) = ANY(%s) OR external_id = ANY(%s)
                            OR EXISTS (SELECT 1 FROM unnest(emails) e WHERE lower(e) = ANY(%s)))
                   ORDER BY (lower(user_name) = ANY(%s) OR external_id = ANY(%s)) DESC, created_at, user_id
                   LIMIT 1""",
                (tenant_id, list(names), list(ids), list(names), list(names), list(ids)),
            ).fetchone()
        return _scim_user_from_row(row) if row else None

    def scim_group_names(self, tenant_id: str, user_id: str) -> list[str]:
        with self._tx(tenant_id) as conn:
            rows = conn.execute(
                """SELECT g.display_name FROM scim_group_member m
                   JOIN scim_group g ON g.tenant_id = m.tenant_id AND g.group_id = m.group_id
                   WHERE m.tenant_id = %s AND m.user_id = %s ORDER BY g.display_name""",
                (tenant_id, user_id),
            ).fetchall()
        return [r["display_name"] for r in rows]

    def delete_scim_user(self, tenant_id: str, user_id: str) -> bool:
        with self._tx(tenant_id) as conn:
            return (
                conn.execute(
                    "DELETE FROM scim_user WHERE tenant_id = %s AND user_id = %s", (tenant_id, user_id)
                ).rowcount
                == 1
            )

    def save_scim_group(self, group: ScimGroup) -> None:
        g = group
        try:
            with self._tx(g.tenant_id) as conn:
                conn.execute(
                    """INSERT INTO scim_group (tenant_id, group_id, display_name, external_id)
                       VALUES (%s, %s, %s, %s)
                       ON CONFLICT (tenant_id, group_id) DO UPDATE SET display_name = EXCLUDED.display_name,
                           external_id = EXCLUDED.external_id, updated_at = NOW()""",
                    (g.tenant_id, g.group_id, g.display_name, g.external_id),
                )
                conn.execute(
                    "DELETE FROM scim_group_member WHERE tenant_id = %s AND group_id = %s", (g.tenant_id, g.group_id)
                )
                for user_id in dict.fromkeys(g.members):
                    conn.execute(
                        """INSERT INTO scim_group_member (tenant_id, group_id, user_id)
                           SELECT %s, %s, user_id FROM scim_user WHERE user_id = %s""",
                        (g.tenant_id, g.group_id, user_id),
                    )
        except psycopg.errors.UniqueViolation as exc:
            raise ValueError("displayName is already in use") from exc

    def _groups(
        self, conn: psycopg.Connection[dict[str, Any]], where: str = "", args: tuple[Any, ...] = ()
    ) -> list[ScimGroup]:
        rows = conn.execute(f"SELECT * FROM scim_group {where} ORDER BY created_at, group_id", args).fetchall()  # noqa: S608 - fixed SQL
        members: dict[str, list[str]] = {}
        for m in conn.execute("SELECT group_id, user_id FROM scim_group_member ORDER BY user_id").fetchall():
            members.setdefault(m["group_id"], []).append(m["user_id"])
        return [
            ScimGroup(
                tenant_id=r["tenant_id"],
                group_id=r["group_id"],
                display_name=r["display_name"],
                external_id=r["external_id"],
                members=tuple(members.get(r["group_id"], [])),
                created_at=r["created_at"],
                updated_at=r["updated_at"],
            )
            for r in rows
        ]

    def get_scim_group(self, tenant_id: str, group_id: str) -> ScimGroup | None:
        with self._tx(tenant_id) as conn:
            found = self._groups(conn, "WHERE group_id = %s", (group_id,))
        return found[0] if found else None

    def list_scim_groups(self, tenant_id: str) -> list[ScimGroup]:
        with self._tx(tenant_id) as conn:
            return self._groups(conn)

    def delete_scim_group(self, tenant_id: str, group_id: str) -> bool:
        with self._tx(tenant_id) as conn:
            return (
                conn.execute(
                    "DELETE FROM scim_group WHERE tenant_id = %s AND group_id = %s", (tenant_id, group_id)
                ).rowcount
                == 1
            )

    # ------------------------------------------------------------ tenant keys & secrets
    def active_tenant_key(self, tenant_id: str) -> TenantKey | None:
        with self._tx(tenant_id) as conn:
            row = conn.execute(
                "SELECT * FROM tenant_key WHERE status = 'active' ORDER BY key_version DESC LIMIT 1"
            ).fetchone()
        return _key_from_row(row) if row else None

    def save_tenant_key(self, key: TenantKey) -> None:
        with self._tx(key.tenant_id) as conn:
            conn.execute(
                """INSERT INTO tenant_key (tenant_id, key_version, provider, key_ref, wrapped_dek, status)
                   VALUES (%s, %s, %s, %s, %s, %s)""",
                (key.tenant_id, key.key_version, key.provider, key.key_ref, key.wrapped_dek, key.status),
            )

    def tenant_keys(self, tenant_id: str) -> list[TenantKey]:
        with self._tx(tenant_id) as conn:
            rows = conn.execute("SELECT * FROM tenant_key ORDER BY key_version").fetchall()
        return [_key_from_row(r) for r in rows]

    def destroy_tenant_keys(self, tenant_id: str) -> int:
        with self._tx(tenant_id) as conn:
            return conn.execute(
                """UPDATE tenant_key SET wrapped_dek = NULL, status = 'destroyed', destroyed_at = NOW()
                   WHERE tenant_id = %s AND status = 'active'""",
                (tenant_id,),
            ).rowcount

    def put_tenant_secret(self, secret: TenantSecret) -> None:
        with self._tx(secret.tenant_id) as conn:
            conn.execute(
                """INSERT INTO tenant_secret (tenant_id, name, ciphertext, key_version, updated_by)
                   VALUES (%s, %s, %s, %s, %s)
                   ON CONFLICT (tenant_id, name) DO UPDATE SET ciphertext = EXCLUDED.ciphertext,
                       key_version = EXCLUDED.key_version, updated_by = EXCLUDED.updated_by, updated_at = NOW()""",
                (secret.tenant_id, secret.name, secret.ciphertext, secret.key_version, secret.updated_by),
            )

    @staticmethod
    def _secret_from_row(r: dict[str, Any]) -> TenantSecret:
        return TenantSecret(
            r["tenant_id"], r["name"], bytes(r["ciphertext"]), r["key_version"], r["updated_by"], r["updated_at"]
        )

    def get_tenant_secret(self, tenant_id: str, name: str) -> TenantSecret | None:
        with self._tx(tenant_id) as conn:
            row = conn.execute("SELECT * FROM tenant_secret WHERE name = %s", (name,)).fetchone()
        return self._secret_from_row(row) if row else None

    def list_tenant_secrets(self, tenant_id: str) -> list[TenantSecret]:
        with self._tx(tenant_id) as conn:
            rows = conn.execute("SELECT * FROM tenant_secret ORDER BY name").fetchall()
        return [self._secret_from_row(r) for r in rows]

    # ------------------------------------------------------------ maker-checker
    def save_change_request(self, request: ChangeRequest) -> None:
        r = request
        with self._tx(r.tenant_id) as conn:
            conn.execute(
                """INSERT INTO change_request (tenant_id, request_id, kind, summary, payload, requested_by,
                       requested_at, status, decided_by, decided_at, decision_reason, requested_by_person,
                       decided_by_person)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (tenant_id, request_id) DO UPDATE SET status = EXCLUDED.status,
                       decided_by = EXCLUDED.decided_by, decided_at = EXCLUDED.decided_at,
                       decision_reason = EXCLUDED.decision_reason,
                       decided_by_person = EXCLUDED.decided_by_person
                   WHERE change_request.status IN ('pending', 'approving')""",
                (
                    r.tenant_id,
                    r.request_id,
                    r.kind,
                    r.summary,
                    Jsonb(jsonable(r.payload)),
                    r.requested_by,
                    r.requested_at,
                    r.status,
                    r.decided_by,
                    r.decided_at,
                    r.decision_reason,
                    r.requested_by_person,
                    r.decided_by_person,
                ),
            )

    def claim_change_request(
        self, tenant_id: str, request_id: str, decided_by: str, decided_by_person: str
    ) -> ChangeRequest | None:
        with self._tx(tenant_id) as conn:
            row = conn.execute(
                """UPDATE change_request SET status = 'approving', decided_by = %s, decided_by_person = %s
                   WHERE request_id = %s AND status = 'pending' RETURNING *""",
                (decided_by, decided_by_person, request_id),
            ).fetchone()
        return _change_from_row(row) if row else None

    def get_change_request(self, tenant_id: str, request_id: str) -> ChangeRequest | None:
        with self._tx(tenant_id) as conn:
            row = conn.execute("SELECT * FROM change_request WHERE request_id = %s", (request_id,)).fetchone()
        return _change_from_row(row) if row else None

    def list_change_requests(self, tenant_id: str, status: str | None = None) -> list[ChangeRequest]:
        with self._tx(tenant_id) as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM change_request WHERE status = %s ORDER BY requested_at DESC", (status,)
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM change_request ORDER BY requested_at DESC").fetchall()
        return [_change_from_row(r) for r in rows]

    # ------------------------------------------------------------ gateway credentials
    def save_credential(self, credential: Credential) -> None:
        c = credential
        with self._tx(c.tenant_id) as conn:
            conn.execute(
                """INSERT INTO credential (tenant_id, credential_id, app_id, key_sha256, key_prefix, environment,
                       default_use_case_id, allowed_models, allowed_regions, home_region, rate_limit_rpm,
                       spend_limit_usd, status)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (tenant_id, credential_id) DO UPDATE SET
                       default_use_case_id = EXCLUDED.default_use_case_id,
                       allowed_models = EXCLUDED.allowed_models, allowed_regions = EXCLUDED.allowed_regions,
                       home_region = EXCLUDED.home_region, rate_limit_rpm = EXCLUDED.rate_limit_rpm,
                       spend_limit_usd = EXCLUDED.spend_limit_usd, status = EXCLUDED.status, updated_at = NOW()""",
                (
                    c.tenant_id,
                    c.credential_id,
                    c.app_id,
                    c.key_sha256,
                    c.key_prefix,
                    c.environment,
                    c.default_use_case_id,
                    list(c.allowed_models),
                    list(c.allowed_regions),
                    c.home_region,
                    c.rate_limit_rpm,
                    c.spend_limit_usd,
                    c.status,
                ),  # fmt: skip
            )

    def list_credentials(self, tenant_id: str) -> list[Credential]:
        with self._tx(tenant_id) as conn:
            rows = conn.execute("SELECT * FROM credential ORDER BY credential_id").fetchall()
        return [
            Credential(
                credential_id=r["credential_id"],
                tenant_id=r["tenant_id"],
                app_id=r["app_id"],
                key_sha256=r["key_sha256"],
                key_prefix=r["key_prefix"],
                environment=r["environment"],
                default_use_case_id=r["default_use_case_id"],
                allowed_models=tuple(r["allowed_models"]),
                allowed_regions=tuple(r["allowed_regions"]),
                home_region=r["home_region"],
                rate_limit_rpm=r["rate_limit_rpm"],
                spend_limit_usd=r["spend_limit_usd"],
                status=r["status"],
            )
            for r in rows
        ]

    def revoke_credential(self, tenant_id: str, credential_id: str) -> bool:
        with self._tx(tenant_id) as conn:
            cur = conn.execute(
                """UPDATE credential SET status = 'revoked', updated_at = NOW()
                   WHERE tenant_id = %s AND credential_id = %s""",
                (tenant_id, credential_id),
            )
            return cur.rowcount == 1

    def revoke_all_credentials(self, tenant_id: str) -> int:
        with self._tx(tenant_id) as conn:
            return conn.execute(
                """UPDATE credential SET status = 'revoked', updated_at = NOW()
                   WHERE tenant_id = %s AND status = 'active'""",
                (tenant_id,),
            ).rowcount

    # ------------------------------------------------------------ metering & rating
    def ingest(self, event: NormalizedUsageEvent, rated: RatedUsage, provider_account_id: str | None) -> bool:
        with self._tx(event.tenant_id) as conn:
            inserted = conn.execute(
                """INSERT INTO usage_event_key (tenant_id, event_id, ts_start) VALUES (%s, %s, %s)
                   ON CONFLICT DO NOTHING RETURNING event_id""",
                (event.tenant_id, event.event_id, event.ts_start),
            ).fetchone()
            if inserted is None:
                return False
            row = event_to_row(event)
            for col in JSON_EVENT_COLUMNS:
                row[col] = Jsonb(row[col])
            conn.execute(_insert_sql("usage_event", EVENT_COLUMNS), row)
            self._insert_rated(conn, rated, event, provider_account_id)
        return True

    @staticmethod
    def _insert_rated(
        conn: psycopg.Connection[Any], rated: RatedUsage, event: NormalizedUsageEvent, provider_account_id: str | None
    ) -> None:
        row = rated_to_row(rated, event, is_waste(event), provider_account_id)
        row["class_costs"] = Jsonb(row["class_costs"])
        conn.execute(_insert_sql("rated_usage", _RATED_INSERT_COLUMNS), row)

    def get_ingested(self, tenant_id: str, event_id: str) -> tuple[NormalizedUsageEvent, RatedUsage] | None:
        with self._tx(tenant_id) as conn:
            ev = conn.execute("SELECT * FROM usage_event WHERE event_id = %s", (event_id,)).fetchone()
            if ev is None:
                return None
            rated = conn.execute(
                "SELECT * FROM rated_usage WHERE event_id = %s AND ts_start = %s AND is_current",
                (event_id, ev["ts_start"]),
            ).fetchone()
        assert rated is not None
        return event_from_row(ev), rated_from_row(rated)

    def rated_events(
        self, tenant_id: str, start: datetime, end: datetime, limit: int | None = None
    ) -> list[tuple[NormalizedUsageEvent, RatedUsage]]:
        query = """SELECT * FROM usage_event WHERE tenant_id = %s AND ts_start >= %s AND ts_start < %s
                   ORDER BY ts_start, event_id"""
        params: tuple[Any, ...] = (tenant_id, start, end)
        if limit is not None:
            query += " LIMIT %s"
            params = (*params, limit)
        with self._tx(tenant_id) as conn:
            events = conn.execute(query, params).fetchall()
            if not events:
                return []
            # Only the ratings of the events returned (bounded by the limit), not the whole window.
            rated_rows = conn.execute(
                """SELECT * FROM rated_usage WHERE tenant_id = %s AND ts_start >= %s AND ts_start <= %s
                       AND is_current AND event_id = ANY(%s)""",
                (tenant_id, events[0]["ts_start"], events[-1]["ts_start"], [r["event_id"] for r in events]),
            ).fetchall()
        rated_by_id = {r["event_id"]: rated_from_row(r) for r in rated_rows}
        return [(event_from_row(row), rated_by_id[row["event_id"]]) for row in events]

    def record_rerate(self, run: RatingRun, rated: list[RatedUsage]) -> None:
        with self._tx(run.tenant_id) as conn:
            conn.execute(
                """INSERT INTO rating_run (tenant_id, rating_run_id, reason, period_start, period_end, as_of_tx_time,
                       requested_by, events_rated, restated_delta, completed_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())""",
                (
                    run.tenant_id,
                    run.rating_run_id,
                    run.reason,
                    run.period_start,
                    run.period_end,
                    run.as_of_tx_time,
                    run.requested_by,
                    run.events_rated,
                    run.restated_delta,
                ),  # fmt: skip
            )
            for r in rated:
                ev_row = conn.execute("SELECT * FROM usage_event WHERE event_id = %s", (r.event_id,)).fetchone()
                if ev_row is None:
                    continue
                old = conn.execute(
                    """UPDATE rated_usage SET is_current = FALSE
                       WHERE event_id = %s AND ts_start = %s AND is_current RETURNING provider_account_id""",
                    (r.event_id, ev_row["ts_start"]),
                ).fetchone()
                account = old["provider_account_id"] if old else None
                self._insert_rated(conn, replace(r, is_current=True), event_from_row(ev_row), account)

    def cost_summary(self, tenant_id: str, start: datetime, end: datetime) -> list[CostSummaryRow]:
        with self._tx(tenant_id) as conn:
            rows = conn.execute(
                """SELECT * FROM daily_cost_summary_tenant WHERE bucket >= %s AND bucket < %s""",
                (start, end),
            ).fetchall()
        return [
            CostSummaryRow(
                day=r["bucket"],
                app_id=r["app_id"],
                use_case_id=r["use_case_id"],
                provider=r["provider"],
                platform=r["platform"],
                model_served=r["model_served"],
                environment=r["environment"],
                provider_account_id=r["provider_account_id"],
                reporting_currency=r["reporting_currency"],
                event_count=int(r["event_count"]),
                list_cost=r["list_cost"],
                contracted_cost=r["contracted_cost"],
                effective_cost=r["effective_cost"],
                realised_cache_saving=r["realised_cache_saving"],
                waste_cost=r["waste_cost"],
                unpriced_count=int(r["unpriced_count"]),
                fx_missing_count=int(r["fx_missing_count"]),
            )
            for r in rows
        ]

    # ------------------------------------------------------------ optimisation register
    def upsert_opportunities(self, tenant_id: str, opportunities: list[SavingsOpportunity]) -> int:
        changed = 0
        with self._tx(tenant_id) as conn:
            for opp in opportunities:
                values = {c: getattr(opp, c) for c in _OPP_COLUMNS}
                values.update(
                    tenant_id=tenant_id,
                    opportunity_id=f"opp-{secrets.token_hex(6)}",
                    natural_key=opportunity_natural_key(opp),
                    status="identified",
                    realised_monthly_saving_usd=None,
                    rejection_reason=None,
                )
                # New finding: insert. Known and still open: refresh the estimate.
                # Known and already acted on: leave it alone.
                cur = conn.execute(
                    _insert_sql(
                        "optimisation_opportunity",
                        ("tenant_id", "opportunity_id", "natural_key", *_OPP_COLUMNS),
                        """ON CONFLICT (tenant_id, natural_key) DO UPDATE SET
                               baseline_monthly_usd = EXCLUDED.baseline_monthly_usd,
                               est_monthly_saving_usd = EXCLUDED.est_monthly_saving_usd,
                               est_annual_saving_usd = EXCLUDED.est_annual_saving_usd,
                               confidence = EXCLUDED.confidence, priority_score = EXCLUDED.priority_score,
                               title = EXCLUDED.title, updated_at = NOW()
                           WHERE optimisation_opportunity.status IN ('identified', 'estimated')""",
                    ),
                    values,
                )
                changed += cur.rowcount
        return changed

    def list_opportunities(self, tenant_id: str) -> list[SavingsOpportunity]:
        with self._tx(tenant_id) as conn:
            rows = conn.execute(
                "SELECT * FROM optimisation_opportunity ORDER BY priority_score DESC, opportunity_id"
            ).fetchall()
        return [_opp_from_row(r) for r in rows]

    def get_opportunity(self, tenant_id: str, opportunity_id: str) -> SavingsOpportunity | None:
        with self._tx(tenant_id) as conn:
            row = conn.execute(
                "SELECT * FROM optimisation_opportunity WHERE opportunity_id = %s", (opportunity_id,)
            ).fetchone()
        return _opp_from_row(row) if row else None

    def update_opportunity(self, opportunity: SavingsOpportunity) -> None:
        with self._tx(opportunity.tenant_id) as conn:
            conn.execute(
                """UPDATE optimisation_opportunity SET status = %s, rejection_reason = %s,
                       realised_monthly_saving_usd = %s, updated_at = NOW()
                   WHERE tenant_id = %s AND opportunity_id = %s""",
                (
                    opportunity.status,
                    opportunity.rejection_reason,
                    opportunity.realised_monthly_saving_usd,
                    opportunity.tenant_id,
                    opportunity.opportunity_id,
                ),
            )

    # ------------------------------------------------------------ outcomes, invoices, connectors
    def add_outcome(self, tenant_id: str, use_case_id: str, workflow_id: str, outcome: str, units: int) -> int:
        with self._tx(tenant_id) as conn:
            conn.execute(
                """INSERT INTO business_outcome (tenant_id, use_case_id, workflow_id, outcome, units_completed)
                   VALUES (%s, %s, %s, %s, %s)""",
                (tenant_id, use_case_id, workflow_id, outcome, units),
            )
            row = conn.execute(
                """SELECT COALESCE(SUM(units_completed), 0) AS total FROM business_outcome
                   WHERE use_case_id = %s AND outcome = %s""",
                (use_case_id, outcome),
            ).fetchone()
        return int(row["total"]) if row else 0

    def save_invoice_lines(
        self, tenant_id: str, source: str, lines: list[ProviderAggregateCost], connector_run_id: str | None = None
    ) -> int:
        with self._tx(tenant_id) as conn, conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO invoice_line (tenant_id, invoice_line_id, provider_account_id, connector_run_id, source,
                       period_start, period_end, model_or_meter, billed_cost, billing_currency, credits_applied,
                       tax_amount)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (tenant_id, provider_account_id, source, period_start, period_end, model_or_meter)
                   DO UPDATE SET billed_cost = EXCLUDED.billed_cost, connector_run_id = EXCLUDED.connector_run_id,
                       billing_currency = EXCLUDED.billing_currency, credits_applied = EXCLUDED.credits_applied,
                       tax_amount = EXCLUDED.tax_amount, imported_at = NOW()""",
                [
                    (
                        tenant_id,
                        f"il-{secrets.token_hex(8)}",
                        line.provider_account_id,
                        connector_run_id,
                        source,
                        line.period_start,
                        line.period_end,
                        line.model_or_meter,
                        line.provider_reported_cost,
                        line.currency or "USD",
                        line.credits_applied,
                        line.tax_amount,
                    )  # fmt: skip
                    for line in lines
                ],
            )
        return len(lines)

    def save_reconciliation(self, tenant_id: str, results: list[ReconciliationResult]) -> None:
        with self._tx(tenant_id) as conn, conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO reconciliation (tenant_id, recon_id, provider_account_id, grain, period_start,
                       period_end, model_or_meter, rated_cost, provider_reported_cost, variance_amount,
                       variance_pct, variance_cause, status)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                [
                    (
                        tenant_id,
                        f"rc-{secrets.token_hex(8)}",
                        r.provider_account_id,
                        r.grain,
                        r.period_start,
                        r.period_end,
                        r.model_or_meter,
                        r.rated_cost,
                        r.provider_reported_cost,
                        r.variance_amount,
                        r.variance_pct,
                        r.variance_cause,
                        r.status,
                    )  # fmt: skip
                    for r in results
                ],
            )

    def monthly_variances(self, tenant_id: str, months: int = 2) -> list[Decimal]:
        with self._tx(tenant_id) as conn:
            rows = conn.execute(
                "SELECT * FROM reconciliation WHERE grain = 'monthly_invoice' ORDER BY created_at"
            ).fetchall()
        results = [
            ReconciliationResult(
                provider_account_id=r["provider_account_id"],
                grain=r["grain"],
                period_start=r["period_start"],
                period_end=r["period_end"],
                model_or_meter=r["model_or_meter"],
                rated_cost=r["rated_cost"],
                provider_reported_cost=r["provider_reported_cost"],
                variance_amount=r["variance_amount"],
                variance_pct=r["variance_pct"],
                variance_cause=r["variance_cause"],
                status=r["status"],
            )
            for r in rows
        ]
        return monthly_variance_pcts(results, months)

    def start_connector_run(self, run: ConnectorRun) -> None:
        with self._tx(run.tenant_id) as conn:
            conn.execute(
                """INSERT INTO connector_run (tenant_id, run_id, provider_account_id, source, window_start,
                       window_end, status) VALUES (%s, %s, %s, %s, %s, %s, 'running')""",
                (run.tenant_id, run.run_id, run.provider_account_id, run.source, run.window_start, run.window_end),
            )

    def finish_connector_run(
        self, tenant_id: str, run_id: str, status: str, row_count: int, error: str | None = None
    ) -> None:
        with self._tx(tenant_id) as conn:
            conn.execute(
                """UPDATE connector_run SET status = %s, row_count = %s, error_message = %s, completed_at = NOW()
                   WHERE tenant_id = %s AND run_id = %s""",
                (status, row_count, error, tenant_id, run_id),
            )

    def last_connector_success(self, tenant_id: str, source: str, provider_account_id: str) -> datetime | None:
        with self._tx(tenant_id) as conn:
            row = conn.execute(
                """SELECT MAX(window_end) AS w FROM connector_run
                   WHERE source = %s AND provider_account_id = %s AND status = 'success'""",
                (source, provider_account_id),
            ).fetchone()
        return row["w"] if row else None

    # ------------------------------------------------------------ audit
    def audit(self, entry: AuditEntry) -> AuditEntry:
        details = jsonable(entry.details)
        with self._tx(entry.tenant_id) as conn:
            conn.execute(
                """INSERT INTO audit_head (tenant_id, last_seq, last_hash) VALUES (%s, 0, %s)
                   ON CONFLICT (tenant_id) DO NOTHING""",
                (entry.tenant_id, GENESIS),
            )
            head = conn.execute(
                "SELECT last_seq, last_hash FROM audit_head WHERE tenant_id = %s FOR UPDATE", (entry.tenant_id,)
            ).fetchone()
            assert head is not None
            # Taken after the chain lock, so timestamps follow sequence numbers.
            created = (entry.created_at or datetime.now(UTC)).astimezone(UTC)
            seq = head["last_seq"] + 1
            digest = entry_hash(
                seq=seq,
                tenant_id=entry.tenant_id,
                created_at=created,
                actor=entry.actor,
                action=entry.action,
                resource_type=entry.resource_type,
                resource_id=entry.resource_id,
                details=details,
                prev_hash=head["last_hash"],
            )
            conn.execute(
                """INSERT INTO audit_log (tenant_id, actor, action, resource_type, resource_id, details, created_at,
                       seq, prev_hash, entry_hash)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (
                    entry.tenant_id,
                    entry.actor,
                    entry.action,
                    entry.resource_type,
                    entry.resource_id,
                    Jsonb(details),
                    created,
                    seq,
                    head["last_hash"],
                    digest,
                ),
            )
            conn.execute(
                "UPDATE audit_head SET last_seq = %s, last_hash = %s WHERE tenant_id = %s",
                (seq, digest, entry.tenant_id),
            )
        return replace(
            entry, details=details, created_at=created, seq=seq, prev_hash=head["last_hash"], entry_hash=digest
        )

    def list_audit(self, tenant_id: str, limit: int = 100) -> list[AuditEntry]:
        with self._tx(tenant_id) as conn:
            rows = conn.execute("SELECT * FROM audit_log ORDER BY seq DESC LIMIT %s", (limit,)).fetchall()
        return [_audit_from_row(r) for r in rows]

    def audit_entries(
        self, tenant_id: str, start: datetime | None = None, end: datetime | None = None
    ) -> list[AuditEntry]:
        with self._tx(tenant_id) as conn:
            rows = conn.execute(
                """SELECT * FROM audit_log
                   WHERE (%s::timestamptz IS NULL OR created_at >= %s) AND (%s::timestamptz IS NULL OR created_at < %s)
                   ORDER BY seq""",
                (start, start, end, end),
            ).fetchall()
        return [_audit_from_row(r) for r in rows]

    def audit_head(self, tenant_id: str) -> tuple[int, str]:
        with self._tx(tenant_id) as conn:
            row = conn.execute("SELECT last_seq, last_hash FROM audit_head").fetchone()
        return (row["last_seq"], row["last_hash"]) if row else (0, GENESIS)
