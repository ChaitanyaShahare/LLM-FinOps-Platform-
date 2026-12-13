"""Phase 2 foundations: tenant lifecycle, per-tenant keys and secrets, custom roles,
per-tenant single sign-on, SCIM, maker-checker requests and a hash-chained audit log.

- ``tenant`` gains a status (active, suspended, offboarded, erased) and the
  maker-checker setting. Its RLS is no longer FORCEd, so that SECURITY DEFINER
  functions owned by the migration role can list tenants for platform operations and
  look up identity providers; the application role is still bound by RLS on it.
- ``audit_log`` entries are chained per tenant (seq, prev_hash, entry_hash); existing
  entries are chained in their original order. A trigger refuses UPDATE, DELETE and
  TRUNCATE on it for every role, including its owner.
- ``erase_tenant_data()`` deletes an offboarded tenant's data (not its audit log).

Revision ID: 0002
"""

from __future__ import annotations

import json

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

NEW_TENANT_TABLES = (
    "tenant_role",
    "tenant_idp",
    "scim_user",
    "scim_group",
    "scim_group_member",
    "tenant_key",
    "tenant_secret",
    "change_request",
    "audit_head",
)
# Read by SECURITY DEFINER functions as the owner, so RLS is not FORCEd on them.
OWNER_READ = {"tenant_idp"}

# Children before parents. The tenant row and audit_log/audit_head are kept.
ERASE_ORDER = (
    "scim_group_member",
    "scim_group",
    "scim_user",
    "tenant_role",
    "tenant_idp",
    "tenant_secret",
    "change_request",
    "api_key",
    "credential",
    "budget",
    "business_outcome",
    "optimisation_opportunity",
    "reconciliation",
    "invoice_line",
    "connector_run",
    "rated_usage",
    "rating_run",
    "usage_event",
    "usage_event_key",
    "price_rate",
    "price_book",
    "allocation_rule",
    "provider_account",
    "use_case",
    "application",
    "org_node",
)

SCHEMA = r"""
ALTER TABLE tenant
    ADD COLUMN status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'suspended', 'offboarded', 'erased')),
    ADD COLUMN require_approval BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN status_changed_at TIMESTAMPTZ;
ALTER TABLE tenant NO FORCE ROW LEVEL SECURITY;

-- Roles are validated by the application (built-in or the tenant's custom roles).
ALTER TABLE api_key DROP CONSTRAINT IF EXISTS api_key_role_check;

-- Platform operators' keys: not tenant data, digests only.
CREATE TABLE platform_api_key (
    key_id       TEXT PRIMARY KEY,
    name         TEXT NOT NULL,
    key_sha256   TEXT NOT NULL UNIQUE,
    key_prefix   TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'revoked')),
    created_by   TEXT NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_used_at TIMESTAMPTZ
);

CREATE TABLE tenant_role (
    tenant_id   TEXT NOT NULL REFERENCES tenant(tenant_id) ON DELETE CASCADE,
    name        TEXT NOT NULL,
    permissions TEXT[] NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (tenant_id, name)
);

CREATE TABLE tenant_idp (
    tenant_id    TEXT PRIMARY KEY REFERENCES tenant(tenant_id) ON DELETE CASCADE,
    issuer       TEXT NOT NULL,
    audience     TEXT NOT NULL,
    jwks_url     TEXT,
    role_claim   TEXT NOT NULL DEFAULT 'groups',
    role_map     JSONB NOT NULL DEFAULT '{}'::JSONB,
    default_role TEXT,
    enabled      BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (issuer, audience)
);

CREATE TABLE scim_user (
    tenant_id    TEXT NOT NULL REFERENCES tenant(tenant_id) ON DELETE CASCADE,
    user_id      TEXT NOT NULL,
    user_name    TEXT NOT NULL,
    external_id  TEXT,
    display_name TEXT,
    given_name   TEXT,
    family_name  TEXT,
    emails       TEXT[] NOT NULL DEFAULT '{}',
    active       BOOLEAN NOT NULL DEFAULT TRUE,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, user_id)
);
CREATE UNIQUE INDEX scim_user_name ON scim_user (tenant_id, lower(user_name));

CREATE TABLE scim_group (
    tenant_id    TEXT NOT NULL REFERENCES tenant(tenant_id) ON DELETE CASCADE,
    group_id     TEXT NOT NULL,
    display_name TEXT NOT NULL,
    external_id  TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, group_id)
);
CREATE UNIQUE INDEX scim_group_name ON scim_group (tenant_id, lower(display_name));

CREATE TABLE scim_group_member (
    tenant_id TEXT NOT NULL,
    group_id  TEXT NOT NULL,
    user_id   TEXT NOT NULL,
    PRIMARY KEY (tenant_id, group_id, user_id),
    FOREIGN KEY (tenant_id, group_id) REFERENCES scim_group(tenant_id, group_id) ON DELETE CASCADE,
    FOREIGN KEY (tenant_id, user_id) REFERENCES scim_user(tenant_id, user_id) ON DELETE CASCADE
);

CREATE TABLE tenant_key (
    tenant_id    TEXT NOT NULL REFERENCES tenant(tenant_id),
    key_version  INT NOT NULL,
    provider     TEXT NOT NULL,
    key_ref      TEXT NOT NULL,
    wrapped_dek  BYTEA,
    status       TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'destroyed')),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    destroyed_at TIMESTAMPTZ,
    PRIMARY KEY (tenant_id, key_version),
    CHECK ((status = 'active') = (wrapped_dek IS NOT NULL))
);

CREATE TABLE tenant_secret (
    tenant_id   TEXT NOT NULL REFERENCES tenant(tenant_id) ON DELETE CASCADE,
    name        TEXT NOT NULL,
    ciphertext  BYTEA NOT NULL,
    key_version INT NOT NULL,
    updated_by  TEXT NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, name)
);

CREATE TABLE change_request (
    tenant_id       TEXT NOT NULL REFERENCES tenant(tenant_id),
    request_id      TEXT NOT NULL,
    kind            TEXT NOT NULL CHECK (kind IN (
        'price_book.publish', 'allocation_rules.replace', 'optimisation.validate', 'tenant.settings')),
    summary         TEXT NOT NULL,
    payload         JSONB NOT NULL,
    requested_by    TEXT NOT NULL,
    requested_at    TIMESTAMPTZ NOT NULL,
    status          TEXT NOT NULL DEFAULT 'pending' CHECK (status IN (
        'pending', 'approved', 'rejected', 'withdrawn', 'expired', 'failed')),
    decided_by      TEXT,
    decided_at      TIMESTAMPTZ,
    decision_reason TEXT,
    PRIMARY KEY (tenant_id, request_id),
    -- Maker-checker, enforced by the database as well as the application.
    CHECK (status NOT IN ('approved', 'rejected') OR decided_by IS DISTINCT FROM requested_by)
);

ALTER TABLE audit_log
    ADD COLUMN seq BIGINT,
    ADD COLUMN prev_hash TEXT,
    ADD COLUMN entry_hash TEXT;

CREATE TABLE audit_head (
    tenant_id TEXT PRIMARY KEY,
    last_seq  BIGINT NOT NULL,
    last_hash TEXT NOT NULL
);
"""

FINISH = r"""
ALTER TABLE audit_log
    ALTER COLUMN seq SET NOT NULL,
    ALTER COLUMN prev_hash SET NOT NULL,
    ALTER COLUMN entry_hash SET NOT NULL;
CREATE UNIQUE INDEX audit_log_seq ON audit_log (tenant_id, seq);

CREATE FUNCTION audit_log_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'audit_log is append-only';
END $$;
CREATE TRIGGER audit_log_no_update BEFORE UPDATE OR DELETE ON audit_log
    FOR EACH ROW EXECUTE FUNCTION audit_log_immutable();
CREATE TRIGGER audit_log_no_truncate BEFORE TRUNCATE ON audit_log
    FOR EACH STATEMENT EXECUTE FUNCTION audit_log_immutable();

-- Platform operations: list every tenant (tenant metadata only).
CREATE FUNCTION platform_list_tenants()
RETURNS SETOF tenant LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT * FROM tenant ORDER BY tenant_id
$$;
REVOKE ALL ON FUNCTION platform_list_tenants() FROM PUBLIC;

-- Which tenant a token's issuer and audience belong to, before any tenant is known.
CREATE FUNCTION idp_lookup(p_issuer TEXT, p_audience TEXT)
RETURNS SETOF tenant_idp LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT i.* FROM tenant_idp i JOIN tenant t ON t.tenant_id = i.tenant_id
    WHERE i.issuer = p_issuer AND i.audience = p_audience AND i.enabled AND t.status = 'active'
$$;
REVOKE ALL ON FUNCTION idp_lookup(TEXT, TEXT) FROM PUBLIC;

-- API keys of inactive tenants stop working.
CREATE OR REPLACE FUNCTION auth_api_key(p_key_sha256 TEXT)
RETURNS TABLE (key_id TEXT, tenant_id TEXT, role TEXT)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT k.key_id, k.tenant_id, k.role
    FROM api_key k JOIN tenant t ON t.tenant_id = k.tenant_id
    WHERE k.key_sha256 = p_key_sha256
      AND k.status = 'active'
      AND t.status = 'active'
      AND (k.expires_at IS NULL OR k.expires_at > NOW())
$$;

CREATE FUNCTION erase_tenant_data(p_tenant TEXT)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
DECLARE
    v_status TEXT;
    v_table TEXT;
    v_cagg RECORD;
BEGIN
    SELECT status INTO v_status FROM tenant WHERE tenant_id = p_tenant;
    IF v_status IS DISTINCT FROM 'offboarded' THEN
        RAISE EXCEPTION 'tenant % must be offboarded before its data is erased (status %)', p_tenant, v_status;
    END IF;
    IF p_tenant IS DISTINCT FROM app_current_tenant() THEN
        RAISE EXCEPTION 'erase_tenant_data must run in the tenant''s own transaction';
    END IF;
    FOREACH v_table IN ARRAY ARRAY[{erase_tables}] LOOP
        EXECUTE format('DELETE FROM %I WHERE tenant_id = $1', v_table) USING p_tenant;
    END LOOP;
    -- TimescaleDB continuous aggregates keep materialised rows of their own.
    IF to_regclass('timescaledb_information.continuous_aggregates') IS NOT NULL THEN
        FOR v_cagg IN
            SELECT materialization_hypertable_schema AS s, materialization_hypertable_name AS n
            FROM timescaledb_information.continuous_aggregates
            WHERE view_name IN ('hourly_usage_summary', 'daily_cost_summary')
        LOOP
            EXECUTE format('DELETE FROM %I.%I WHERE tenant_id = $1', v_cagg.s, v_cagg.n) USING p_tenant;
        END LOOP;
    END IF;
    UPDATE tenant SET status = 'erased', status_changed_at = NOW() WHERE tenant_id = p_tenant;
END $$;
REVOKE ALL ON FUNCTION erase_tenant_data(TEXT) FROM PUBLIC;

GRANT SELECT, INSERT, UPDATE ON platform_api_key, tenant_key, change_request, audit_head TO finops_app_rw;
GRANT SELECT, INSERT, UPDATE, DELETE ON tenant_role, tenant_idp, scim_user, scim_group, scim_group_member,
    tenant_secret TO finops_app_rw;
GRANT EXECUTE ON FUNCTION platform_list_tenants(), idp_lookup(TEXT, TEXT), erase_tenant_data(TEXT)
    TO finops_app_rw;
"""


def _rls(table: str, force: bool) -> str:
    return (
        f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;\n"
        + (f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY;\n" if force else "")
        + f"CREATE POLICY tenant_isolation ON {table} "
        "USING (tenant_id = app_current_tenant()) WITH CHECK (tenant_id = app_current_tenant());\n"
    )


def _chain_existing_audit(bind: sa.Connection) -> None:
    from app.audit_chain import GENESIS, entry_hash  # noqa: PLC0415 - application code, at migration time

    rows = bind.execute(
        sa.text(
            "SELECT tenant_id, audit_id, actor, action, resource_type, resource_id, details, created_at "
            "FROM audit_log ORDER BY tenant_id, audit_id"
        )
    ).mappings()
    heads: dict[str, tuple[int, str]] = {}
    for r in list(rows):
        seq, prev = heads.get(r["tenant_id"], (0, GENESIS))
        details = r["details"] if isinstance(r["details"], dict) else json.loads(r["details"])
        digest = entry_hash(
            seq=seq + 1,
            tenant_id=r["tenant_id"],
            created_at=r["created_at"],
            actor=r["actor"],
            action=r["action"],
            resource_type=r["resource_type"],
            resource_id=r["resource_id"],
            details=details,
            prev_hash=prev,
        )
        bind.execute(
            sa.text("UPDATE audit_log SET seq = :seq, prev_hash = :prev, entry_hash = :h WHERE audit_id = :id"),
            {"seq": seq + 1, "prev": prev, "h": digest, "id": r["audit_id"]},
        )
        heads[r["tenant_id"]] = (seq + 1, digest)
    for tenant_id, (seq, digest) in heads.items():
        bind.execute(
            sa.text("INSERT INTO audit_head (tenant_id, last_seq, last_hash) VALUES (:t, :s, :h)"),
            {"t": tenant_id, "s": seq, "h": digest},
        )


def upgrade() -> None:
    op.execute(SCHEMA)
    for table in NEW_TENANT_TABLES:
        op.execute(_rls(table, force=table not in OWNER_READ))
    _chain_existing_audit(op.get_bind())
    op.execute(FINISH.replace("{erase_tables}", ", ".join(f"'{t}'" for t in ERASE_ORDER)))


def downgrade() -> None:
    raise NotImplementedError("Restore from a backup taken before the upgrade.")
