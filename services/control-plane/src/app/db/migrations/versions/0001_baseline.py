"""Baseline schema for v1.0.

Replaces the pre-release SQL files (001-004). Works on plain PostgreSQL 16 and, when
the extension is available, uses TimescaleDB hypertables and continuous aggregates.

Row-level security
- Every tenant table has a fail-closed policy on tenant_id = app_current_tenant().
- RLS is FORCEd (applies to the table owner too) except where the owner must read
  across tenants: api_key, read by the SECURITY DEFINER function auth_api_key()
  before a tenant is known, and, with TimescaleDB, usage_event and rated_usage, which
  the continuous-aggregate refresh jobs read as the owner.
- Superusers and BYPASSRLS roles skip RLS by design. The application connects as a
  member of finops_app_rw, which is neither.
- Aggregates are not covered by RLS, so the application reads them only through the
  *_tenant views, which filter on app_current_tenant().

Revision ID: 0001
"""

from __future__ import annotations

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

TENANT_TABLES = (
    "tenant",
    "org_node",
    "application",
    "use_case",
    "credential",
    "provider_account",
    "allocation_rule",
    "price_book",
    "price_rate",
    "usage_event_key",
    "usage_event",
    "rating_run",
    "rated_usage",
    "connector_run",
    "invoice_line",
    "reconciliation",
    "budget",
    "optimisation_opportunity",
    "business_outcome",
    "audit_log",
)

SCHEMA = r"""
CREATE OR REPLACE FUNCTION app_current_tenant() RETURNS TEXT AS $$
    SELECT NULLIF(current_setting('app.current_tenant_id', true), '')
$$ LANGUAGE sql STABLE;

CREATE TABLE tenant (
    tenant_id            TEXT PRIMARY KEY,
    name                 TEXT NOT NULL,
    home_region          TEXT NOT NULL DEFAULT 'ap-south-1',
    allowed_regions      TEXT[] NOT NULL DEFAULT ARRAY['ap-south-1'],
    reporting_currency   CHAR(3) NOT NULL DEFAULT 'USD',
    fx_policy            TEXT NOT NULL DEFAULT 'daily' CHECK (fx_policy IN ('daily', 'month_end', 'budget')),
    retention_days_meta  INT NOT NULL DEFAULT 395,
    grace_period_ends_at TIMESTAMPTZ,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE org_node (
    tenant_id        TEXT NOT NULL REFERENCES tenant(tenant_id) ON DELETE CASCADE,
    node_id          TEXT NOT NULL,
    parent_id        TEXT,
    node_type        TEXT NOT NULL CHECK (node_type IN ('business_unit', 'cost_centre', 'team', 'project')),
    name             TEXT NOT NULL,
    cost_centre_code TEXT,
    owner            TEXT NOT NULL,
    valid_from       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    valid_to         TIMESTAMPTZ NOT NULL DEFAULT '9999-12-31T00:00:00Z',
    PRIMARY KEY (tenant_id, node_id, valid_from)
);

CREATE TABLE application (
    tenant_id     TEXT NOT NULL REFERENCES tenant(tenant_id) ON DELETE CASCADE,
    app_id        TEXT NOT NULL,
    owner_node_id TEXT NOT NULL,
    name          TEXT NOT NULL,
    app_type      TEXT NOT NULL DEFAULT 'internal'
                  CHECK (app_type IN ('internal', 'third_party_byok', 'vendor_embedded')),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, app_id)
);

CREATE TABLE use_case (
    tenant_id      TEXT NOT NULL REFERENCES tenant(tenant_id) ON DELETE CASCADE,
    use_case_id    TEXT NOT NULL,
    app_id         TEXT NOT NULL,
    name           TEXT NOT NULL,
    unit_of_work   TEXT NOT NULL,
    batch_eligible BOOLEAN,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, use_case_id)
);

-- Gateway virtual keys. Only the SHA-256 digest of a key is stored.
CREATE TABLE credential (
    tenant_id           TEXT NOT NULL REFERENCES tenant(tenant_id) ON DELETE CASCADE,
    credential_id       TEXT NOT NULL,
    app_id              TEXT NOT NULL,
    key_sha256          TEXT NOT NULL UNIQUE,
    key_prefix          TEXT NOT NULL,
    environment         TEXT NOT NULL CHECK (environment IN ('prod', 'staging', 'dev', 'test')),
    default_use_case_id TEXT,
    allowed_models      TEXT[] NOT NULL DEFAULT ARRAY[]::TEXT[],
    allowed_regions     TEXT[] NOT NULL DEFAULT ARRAY[]::TEXT[],
    home_region         TEXT NOT NULL DEFAULT 'ap-south-1',
    rate_limit_rpm      INT NOT NULL DEFAULT 600,
    spend_limit_usd     NUMERIC(14, 4),
    status              TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'revoked', 'expired')),
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, credential_id),
    FOREIGN KEY (tenant_id, app_id) REFERENCES application(tenant_id, app_id)
);

CREATE TABLE provider_account (
    tenant_id              TEXT NOT NULL REFERENCES tenant(tenant_id) ON DELETE CASCADE,
    provider_account_id    TEXT NOT NULL,
    provider               TEXT NOT NULL,
    platform               TEXT NOT NULL,
    is_default_for_provider BOOLEAN NOT NULL DEFAULT FALSE,
    billing_currency       CHAR(3) NOT NULL DEFAULT 'USD',
    created_at             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, provider_account_id)
);
CREATE UNIQUE INDEX provider_account_default ON provider_account (tenant_id, provider)
    WHERE is_default_for_provider;

-- Allocation tiers 2-5. Tier 1 is application.owner_node_id; tier 6 is the unallocated pool.
CREATE TABLE allocation_rule (
    tenant_id   TEXT NOT NULL REFERENCES tenant(tenant_id) ON DELETE CASCADE,
    rule_type   TEXT NOT NULL CHECK (rule_type IN ('provider_key', 'cloud_resource', 'service_principal', 'pct_split')),
    match_key   TEXT NOT NULL,
    org_node_id TEXT NOT NULL,
    weight      NUMERIC(7, 6) NOT NULL DEFAULT 1 CHECK (weight > 0 AND weight <= 1),
    PRIMARY KEY (tenant_id, rule_type, match_key, org_node_id)
);

CREATE TABLE price_book (
    tenant_id        TEXT NOT NULL REFERENCES tenant(tenant_id) ON DELETE CASCADE,
    price_book_id    TEXT NOT NULL,
    version          INT NOT NULL,
    provider         TEXT NOT NULL,
    platform         TEXT NOT NULL,
    pricing_currency CHAR(3) NOT NULL DEFAULT 'USD',
    effective_from   TIMESTAMPTZ NOT NULL,
    effective_to     TIMESTAMPTZ NOT NULL DEFAULT '9999-12-31T00:00:00Z',
    recorded_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    superseded_at    TIMESTAMPTZ,
    status           TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'validated', 'approved', 'superseded')),
    source_ref       TEXT,
    approved_by      TEXT,
    approved_at      TIMESTAMPTZ,
    PRIMARY KEY (tenant_id, price_book_id, version)
);

CREATE TABLE price_rate (
    tenant_id        TEXT NOT NULL,
    price_book_id    TEXT NOT NULL,
    version          INT NOT NULL,
    model_version    TEXT NOT NULL,
    token_class      TEXT NOT NULL CHECK (token_class IN (
        'input_uncached', 'input_cache_read', 'input_cache_write_5m', 'input_cache_write_1h', 'output')),
    service_tier     TEXT NOT NULL DEFAULT 'standard',
    region           TEXT NOT NULL DEFAULT 'global',
    sku_id           TEXT NOT NULL,
    unit             TEXT NOT NULL DEFAULT 'per_1m_tokens',
    list_price       NUMERIC(20, 10) NOT NULL CHECK (list_price >= 0),
    contracted_price NUMERIC(20, 10) NOT NULL CHECK (contracted_price >= 0),
    PRIMARY KEY (tenant_id, price_book_id, version, model_version, token_class, service_tier, region),
    FOREIGN KEY (tenant_id, price_book_id, version)
        REFERENCES price_book(tenant_id, price_book_id, version) ON DELETE CASCADE
);

-- Reference data shared by all tenants (no RLS).
CREATE TABLE fx_rate (
    fx_rate_id    TEXT PRIMARY KEY,
    rate_date     DATE NOT NULL,
    from_currency CHAR(3) NOT NULL,
    to_currency   CHAR(3) NOT NULL,
    rate_type     TEXT NOT NULL CHECK (rate_type IN ('daily', 'month_end', 'budget')),
    rate          NUMERIC(18, 8) NOT NULL CHECK (rate > 0),
    source        TEXT NOT NULL DEFAULT 'manual',
    UNIQUE (rate_date, from_currency, to_currency, rate_type)
);

-- Idempotency key for ingestion. usage_event may be a hypertable, whose unique
-- indexes must include ts_start, so (tenant_id, event_id) is enforced here.
CREATE TABLE usage_event_key (
    tenant_id     TEXT NOT NULL REFERENCES tenant(tenant_id),
    event_id      TEXT NOT NULL,
    ts_start      TIMESTAMPTZ NOT NULL,
    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, event_id)
);

-- The immutable metering ledger. Configuration tables are deliberately not foreign
-- keys here: an event is accepted even when its credential or account is unknown.
CREATE TABLE usage_event (
    tenant_id               TEXT NOT NULL REFERENCES tenant(tenant_id),
    event_id                TEXT NOT NULL,
    schema_version          TEXT NOT NULL,
    credential_id           TEXT,
    provider_account_id     TEXT,
    app_id                  TEXT,
    use_case_id             TEXT,
    project_id              TEXT,
    environment             TEXT,
    workflow_id             TEXT,
    agent_run_id            TEXT,
    step_id                 TEXT,
    trace_id                TEXT,
    span_id                 TEXT,
    session_id_hash         TEXT,
    end_user_id_hash        TEXT,
    request_id              TEXT NOT NULL,
    provider_request_id     TEXT,
    provider                TEXT NOT NULL,
    platform                TEXT NOT NULL,
    region                  TEXT NOT NULL,
    model_requested         TEXT NOT NULL,
    model_served            TEXT NOT NULL,
    service_tier            TEXT NOT NULL,
    api_mode                TEXT NOT NULL CHECK (api_mode IN ('sync', 'batch')),
    stream                  BOOLEAN NOT NULL,
    input_uncached          BIGINT,
    input_cache_read        BIGINT,
    input_cache_write_5m    BIGINT,
    input_cache_write_1h    BIGINT,
    output_tokens           BIGINT,
    reasoning_tokens        BIGINT,
    non_token_units         JSONB NOT NULL DEFAULT '{}'::JSONB,
    usage_source            TEXT NOT NULL,
    mapper_version          TEXT NOT NULL,
    raw_usage               JSONB NOT NULL,
    status_code             INT NOT NULL,
    error_category          TEXT,
    finish_reason           TEXT,
    attempt_number          INT NOT NULL DEFAULT 1,
    retry_of                TEXT,
    fallback_from_model     TEXT,
    billed_on_failure       BOOLEAN NOT NULL DEFAULT FALSE,
    client_disconnected     BOOLEAN NOT NULL DEFAULT FALSE,
    tokens_after_disconnect BIGINT,
    latency_total_ms        INT,
    latency_ttft_ms         INT,
    gateway_overhead_ms     INT,
    prompt_id               TEXT,
    prompt_version          TEXT,
    prefix_hash             TEXT,
    request_hash            TEXT,
    context_window          INT,
    context_utilization     DOUBLE PRECISION,
    budget_decision         TEXT NOT NULL DEFAULT 'allow',
    content_captured        BOOLEAN NOT NULL DEFAULT FALSE,
    redaction_status        TEXT NOT NULL DEFAULT 'not_captured' CHECK (redaction_status IN (
        'not_captured', 'redacted', 'dropped_backpressure', 'dropped_fail_closed')),
    data_quality_flags      TEXT[] NOT NULL DEFAULT ARRAY[]::TEXT[],
    ts_start                TIMESTAMPTZ NOT NULL,
    ts_end                  TIMESTAMPTZ NOT NULL,
    ingested_at             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, event_id, ts_start)
);
CREATE INDEX usage_event_tenant_ts ON usage_event (tenant_id, ts_start DESC);

CREATE TABLE rating_run (
    tenant_id      TEXT NOT NULL REFERENCES tenant(tenant_id),
    rating_run_id  TEXT NOT NULL,
    reason         TEXT NOT NULL CHECK (reason IN ('ingest', 'rerate')),
    period_start   TIMESTAMPTZ,
    period_end     TIMESTAMPTZ,
    as_of_tx_time  TIMESTAMPTZ,
    requested_by   TEXT NOT NULL,
    events_rated   INT NOT NULL DEFAULT 0,
    restated_delta NUMERIC(20, 10) NOT NULL DEFAULT 0,
    started_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    completed_at   TIMESTAMPTZ,
    PRIMARY KEY (tenant_id, rating_run_id)
);

-- One row per event per rating run; exactly one is_current row per event.
-- Event attributes used by the cost aggregate are copied here so that the
-- aggregate reads a single table.
CREATE TABLE rated_usage (
    tenant_id                       TEXT NOT NULL REFERENCES tenant(tenant_id),
    event_id                        TEXT NOT NULL,
    ts_start                        TIMESTAMPTZ NOT NULL,
    rating_run_id                   TEXT NOT NULL,
    app_id                          TEXT,
    use_case_id                     TEXT,
    environment                     TEXT,
    provider                        TEXT NOT NULL,
    platform                        TEXT NOT NULL,
    model_served                    TEXT NOT NULL,
    provider_account_id             TEXT,
    is_waste                        BOOLEAN NOT NULL DEFAULT FALSE,
    price_book_id                   TEXT NOT NULL,
    price_book_version              INT NOT NULL,
    fx_rate_id                      TEXT,
    pricing_currency                CHAR(3) NOT NULL,
    reporting_currency              CHAR(3) NOT NULL,
    list_cost                       NUMERIC(20, 10) NOT NULL,
    contracted_cost                 NUMERIC(20, 10) NOT NULL,
    effective_cost                  NUMERIC(20, 10) NOT NULL,
    realised_cache_saving           NUMERIC(20, 10) NOT NULL,
    list_cost_reporting             NUMERIC(20, 10) NOT NULL,
    contracted_cost_reporting       NUMERIC(20, 10) NOT NULL,
    effective_cost_reporting        NUMERIC(20, 10) NOT NULL,
    realised_cache_saving_reporting NUMERIC(20, 10) NOT NULL,
    class_costs                     JSONB NOT NULL DEFAULT '[]'::JSONB,
    is_unpriced                     BOOLEAN NOT NULL,
    fx_missing                      BOOLEAN NOT NULL,
    is_current                      BOOLEAN NOT NULL DEFAULT TRUE,
    rated_at                        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, event_id, ts_start, rating_run_id)
);
CREATE INDEX rated_usage_current ON rated_usage (tenant_id, ts_start DESC) WHERE is_current;

CREATE TABLE connector_run (
    tenant_id           TEXT NOT NULL REFERENCES tenant(tenant_id),
    run_id              TEXT NOT NULL,
    provider_account_id TEXT,
    source              TEXT NOT NULL CHECK (source IN (
        'openai_costs', 'anthropic_cost_report', 'invoice_csv', 'cur_2_0', 'azure_export',
        'gcp_bigquery', 'vllm_prometheus')),
    window_start        TIMESTAMPTZ NOT NULL,
    window_end          TIMESTAMPTZ NOT NULL,
    status              TEXT NOT NULL CHECK (status IN ('running', 'success', 'failed')),
    row_count           INT NOT NULL DEFAULT 0,
    error_message       TEXT,
    started_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    completed_at        TIMESTAMPTZ,
    PRIMARY KEY (tenant_id, run_id)
);

CREATE TABLE invoice_line (
    tenant_id           TEXT NOT NULL REFERENCES tenant(tenant_id),
    invoice_line_id     TEXT NOT NULL,
    provider_account_id TEXT NOT NULL,
    connector_run_id    TEXT,
    source              TEXT NOT NULL,
    period_start        DATE NOT NULL,
    period_end          DATE NOT NULL,
    model_or_meter      TEXT NOT NULL,
    billed_cost         NUMERIC(20, 10) NOT NULL,
    billing_currency    CHAR(3) NOT NULL DEFAULT 'USD',
    imported_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, invoice_line_id)
);
-- Re-importing the same period replaces lines rather than double counting them.
CREATE UNIQUE INDEX invoice_line_natural ON invoice_line
    (tenant_id, provider_account_id, source, period_start, period_end, model_or_meter);

CREATE TABLE reconciliation (
    tenant_id              TEXT NOT NULL REFERENCES tenant(tenant_id),
    recon_id               TEXT NOT NULL,
    provider_account_id    TEXT NOT NULL,
    grain                  TEXT NOT NULL CHECK (grain IN ('daily_api', 'monthly_invoice')),
    period_start           DATE NOT NULL,
    period_end             DATE NOT NULL,
    model_or_meter         TEXT NOT NULL,
    rated_cost             NUMERIC(20, 10) NOT NULL,
    provider_reported_cost NUMERIC(20, 10) NOT NULL,
    variance_amount        NUMERIC(20, 10) NOT NULL,
    variance_pct           NUMERIC(12, 4) NOT NULL,
    variance_cause         TEXT NOT NULL CHECK (variance_cause IN (
        'matched', 'bypass_traffic', 'not_routed', 'unpriced_sku', 'timing_lag', 'credits_or_tax', 'rounding')),
    status                 TEXT NOT NULL CHECK (status IN ('within_tolerance', 'open', 'adjusted', 'accepted')),
    created_at             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, recon_id)
);
CREATE INDEX reconciliation_period ON reconciliation (tenant_id, grain, period_end DESC);

CREATE TABLE budget (
    tenant_id        TEXT NOT NULL REFERENCES tenant(tenant_id),
    budget_id        TEXT NOT NULL,
    scope_type       TEXT NOT NULL CHECK (scope_type IN ('tenant', 'application', 'use_case', 'credential')),
    scope_id         TEXT NOT NULL,
    owner            TEXT NOT NULL,
    amount_reporting NUMERIC(16, 4) NOT NULL CHECK (amount_reporting > 0),
    enforcement_mode TEXT NOT NULL DEFAULT 'notify' CHECK (enforcement_mode IN ('notify', 'throttle', 'block')),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, budget_id),
    UNIQUE (tenant_id, scope_type, scope_id)
);

CREATE TABLE optimisation_opportunity (
    tenant_id                   TEXT NOT NULL REFERENCES tenant(tenant_id),
    opportunity_id              TEXT NOT NULL,
    natural_key                 TEXT NOT NULL,
    use_case_id                 TEXT,
    app_id                      TEXT,
    lever_id                    TEXT NOT NULL,
    lever_name                  TEXT NOT NULL,
    title                       TEXT NOT NULL,
    baseline_monthly_usd        NUMERIC(14, 4) NOT NULL,
    est_monthly_saving_usd      NUMERIC(14, 4) NOT NULL,
    est_annual_saving_usd       NUMERIC(14, 4) NOT NULL,
    realised_monthly_saving_usd NUMERIC(14, 4),
    confidence                  TEXT NOT NULL,
    effort                      TEXT NOT NULL,
    risk_level                  TEXT NOT NULL,
    priority_score              NUMERIC(6, 2) NOT NULL,
    owner                       TEXT NOT NULL,
    quality_tradeoff            TEXT NOT NULL,
    status                      TEXT NOT NULL DEFAULT 'identified' CHECK (status IN (
        'identified', 'estimated', 'approved', 'in_progress', 'realised', 'validated', 'rejected')),
    rejection_reason            TEXT,
    detected_at                 TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at                  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, opportunity_id),
    UNIQUE (tenant_id, natural_key)
);

CREATE TABLE business_outcome (
    tenant_id       TEXT NOT NULL REFERENCES tenant(tenant_id),
    outcome_id      BIGSERIAL,
    use_case_id     TEXT NOT NULL,
    workflow_id     TEXT NOT NULL,
    outcome         TEXT NOT NULL,
    units_completed INT NOT NULL CHECK (units_completed >= 0),
    recorded_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, outcome_id)
);

CREATE TABLE audit_log (
    tenant_id     TEXT NOT NULL,
    audit_id      BIGSERIAL,
    actor         TEXT NOT NULL,
    action        TEXT NOT NULL,
    resource_type TEXT NOT NULL,
    resource_id   TEXT NOT NULL,
    details       JSONB NOT NULL DEFAULT '{}'::JSONB,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, audit_id)
);

-- Control-plane API keys. Only the SHA-256 digest is stored.
CREATE TABLE api_key (
    key_id       TEXT PRIMARY KEY,
    tenant_id    TEXT NOT NULL REFERENCES tenant(tenant_id) ON DELETE CASCADE,
    name         TEXT NOT NULL,
    key_sha256   TEXT NOT NULL UNIQUE,
    key_prefix   TEXT NOT NULL,
    role         TEXT NOT NULL CHECK (role IN ('admin', 'finance', 'viewer', 'ingest')),
    status       TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'revoked')),
    expires_at   TIMESTAMPTZ,
    created_by   TEXT NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_used_at TIMESTAMPTZ
);

-- Resolves an API key digest to its tenant and role before any tenant is set.
-- Owned by the migration role, which owns api_key; RLS on api_key is not FORCEd,
-- so the owner can read it here. Returns nothing for revoked or expired keys.
CREATE FUNCTION auth_api_key(p_key_sha256 TEXT)
RETURNS TABLE (key_id TEXT, tenant_id TEXT, role TEXT)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
    SELECT k.key_id, k.tenant_id, k.role
    FROM api_key k
    WHERE k.key_sha256 = p_key_sha256
      AND k.status = 'active'
      AND (k.expires_at IS NULL OR k.expires_at > NOW())
$$;
REVOKE ALL ON FUNCTION auth_api_key(TEXT) FROM PUBLIC;
"""

TIMESCALE_SETUP = r"""
SELECT create_hypertable('usage_event', 'ts_start', chunk_time_interval => INTERVAL '1 day');
SELECT create_hypertable('rated_usage', 'ts_start', chunk_time_interval => INTERVAL '1 day');

CREATE MATERIALIZED VIEW hourly_usage_summary
WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS
SELECT time_bucket('1 hour', ts_start) AS bucket, tenant_id, app_id, use_case_id, provider, platform,
       model_served, environment, {usage_columns}
FROM usage_event
GROUP BY bucket, tenant_id, app_id, use_case_id, provider, platform, model_served, environment
WITH NO DATA;

CREATE MATERIALIZED VIEW daily_cost_summary
WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS
SELECT time_bucket('1 day', ts_start) AS bucket, tenant_id, app_id, use_case_id, provider, platform,
       model_served, environment, provider_account_id, reporting_currency, {cost_columns}
FROM rated_usage
WHERE is_current
GROUP BY bucket, tenant_id, app_id, use_case_id, provider, platform, model_served, environment,
         provider_account_id, reporting_currency
WITH NO DATA;

SELECT add_continuous_aggregate_policy('hourly_usage_summary',
    start_offset => INTERVAL '3 days', end_offset => INTERVAL '1 hour', schedule_interval => INTERVAL '30 minutes');
SELECT add_continuous_aggregate_policy('daily_cost_summary',
    start_offset => INTERVAL '35 days', end_offset => INTERVAL '1 hour', schedule_interval => INTERVAL '1 hour');
"""

PLAIN_SETUP = r"""
CREATE VIEW hourly_usage_summary WITH (security_invoker = true) AS
SELECT date_trunc('hour', ts_start) AS bucket, tenant_id, app_id, use_case_id, provider, platform,
       model_served, environment, {usage_columns}
FROM usage_event
GROUP BY 1, tenant_id, app_id, use_case_id, provider, platform, model_served, environment;

CREATE VIEW daily_cost_summary WITH (security_invoker = true) AS
SELECT date_trunc('day', ts_start) AS bucket, tenant_id, app_id, use_case_id, provider, platform,
       model_served, environment, provider_account_id, reporting_currency, {cost_columns}
FROM rated_usage
WHERE is_current
GROUP BY 1, tenant_id, app_id, use_case_id, provider, platform, model_served, environment,
         provider_account_id, reporting_currency;
"""

USAGE_COLUMNS = """COUNT(*) AS request_count,
       SUM(COALESCE(input_uncached, 0)) AS input_uncached,
       SUM(COALESCE(input_cache_read, 0)) AS input_cache_read,
       SUM(COALESCE(input_cache_write_5m, 0) + COALESCE(input_cache_write_1h, 0)) AS input_cache_write,
       SUM(COALESCE(output_tokens, 0)) AS output_tokens,
       SUM(COALESCE(reasoning_tokens, 0)) AS reasoning_tokens,
       SUM(CASE WHEN client_disconnected THEN 1 ELSE 0 END) AS disconnected_count,
       SUM(CASE WHEN attempt_number > 1 OR billed_on_failure THEN 1 ELSE 0 END) AS retry_or_failure_count,
       SUM(COALESCE(gateway_overhead_ms, 0)) AS gateway_overhead_ms_sum,
       COUNT(gateway_overhead_ms) AS gateway_overhead_samples"""

COST_COLUMNS = """COUNT(*) AS event_count,
       SUM(list_cost_reporting) AS list_cost,
       SUM(contracted_cost_reporting) AS contracted_cost,
       SUM(effective_cost_reporting) AS effective_cost,
       SUM(realised_cache_saving_reporting) AS realised_cache_saving,
       SUM(CASE WHEN is_waste THEN effective_cost_reporting ELSE 0 END) AS waste_cost,
       SUM(CASE WHEN is_unpriced THEN 1 ELSE 0 END) AS unpriced_count,
       SUM(CASE WHEN fx_missing THEN 1 ELSE 0 END) AS fx_missing_count"""

SECURITY = r"""
-- Tenant-filtered views: the only way the application reads the aggregates.
CREATE VIEW hourly_usage_summary_tenant WITH (security_barrier = true) AS
SELECT * FROM hourly_usage_summary WHERE tenant_id = app_current_tenant();
CREATE VIEW daily_cost_summary_tenant WITH (security_barrier = true) AS
SELECT * FROM daily_cost_summary WHERE tenant_id = app_current_tenant();

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'finops_app_rw') THEN
        CREATE ROLE finops_app_rw NOLOGIN NOSUPERUSER NOBYPASSRLS;
    END IF;
END $$;

GRANT USAGE ON SCHEMA public TO finops_app_rw;
GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA public TO finops_app_rw;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO finops_app_rw;
-- Append-only audit trail; no deletes anywhere for the application.
REVOKE UPDATE ON audit_log FROM finops_app_rw;
-- FX rates are append-only: a correction is a new rate, never an edit.
REVOKE UPDATE ON fx_rate FROM finops_app_rw;
-- Allocation rules are replaced as a set.
GRANT DELETE ON allocation_rule TO finops_app_rw;
-- Aggregates only through the tenant-filtered views.
REVOKE ALL ON hourly_usage_summary, daily_cost_summary FROM finops_app_rw;
GRANT SELECT ON hourly_usage_summary_tenant, daily_cost_summary_tenant TO finops_app_rw;
GRANT EXECUTE ON FUNCTION auth_api_key(TEXT) TO finops_app_rw;
"""


def _rls(table: str, force: bool) -> str:
    return (
        f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;\n"
        + (f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY;\n" if force else "")
        + f"CREATE POLICY tenant_isolation ON {table} "
        "USING (tenant_id = app_current_tenant()) WITH CHECK (tenant_id = app_current_tenant());\n"
    )


def upgrade() -> None:
    bind = op.get_bind()
    has_timescale = (
        bind.exec_driver_sql("SELECT 1 FROM pg_available_extensions WHERE name = 'timescaledb'").scalar() is not None
    )
    if has_timescale:
        op.execute("CREATE EXTENSION IF NOT EXISTS timescaledb")

    op.execute(SCHEMA)
    setup = TIMESCALE_SETUP if has_timescale else PLAIN_SETUP
    op.execute(setup.format(usage_columns=USAGE_COLUMNS, cost_columns=COST_COLUMNS))
    owner_reads = {"usage_event", "rated_usage"} if has_timescale else set()
    for table in TENANT_TABLES:
        op.execute(_rls(table, force=table not in owner_reads))
    op.execute(_rls("api_key", force=False))
    op.execute(SECURITY)


def downgrade() -> None:
    raise NotImplementedError("The baseline cannot be downgraded; restore from backup instead.")
