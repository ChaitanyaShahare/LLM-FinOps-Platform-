"""Control-plane HTTP API.

Run with ``uvicorn --factory app.api.main:create_app``. Storage is PostgreSQL when
DATABASE_URL is set, otherwise process memory (demo and tests only).

Every route except /health requires a credential (see ``app.api.auth``); the tenant
comes from the credential. Each route checks one permission (see ``app.authz``);
controlled changes go through maker-checker when the tenant requires it (see
``app.approvals``).

Money is returned as decimal strings, never JSON numbers.
"""

from __future__ import annotations

import csv
import io
import json
import logging
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from app import __version__, approvals, service
from app.api import governance, identity, platform, scim
from app.api.auth import (
    IdpRegistry,
    JwksFactory,
    Principal,
    authenticate,
    check_can_grant,
    default_jwks_factory,
    role_permissions,
)
from app.api.context import Ctx
from app.api.models import (
    AllocationRuleRequest,
    ApiKeyCreate,
    ApplicationRequest,
    BudgetRequest,
    CredentialRequest,
    FxRateRequest,
    InvoiceCsvPayload,
    OutcomePayload,
    PriceBookRequest,
    ProviderAccountRequest,
    RerateRequest,
    TransitionPayload,
    UseCaseRequest,
)
from app.authz import PLATFORM_ROLE
from app.config import Settings
from app.connectors.providers import parse_saas_invoice_csv
from app.governance.alerts_and_focus import FOCUS_COLUMNS
from app.keyring import Keyring, KeyService, key_service_from_env
from app.optimisation.detectors import SavingsOpportunity
from app.pricing.catalogue import default_catalogue
from app.rating.engine import FXRate, RatingEngine
from app.security.urls import UrlPolicy
from app.store.base import (
    ApiKey,
    Application,
    AuditEntry,
    Budget,
    Credential,
    ProviderAccount,
    Store,
    Tenant,
    UseCase,
    new_secret,
    sha256_hex,
)
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response

log = logging.getLogger("control_plane")


def money(value: Decimal | None, places: str = "0.0001") -> str | None:
    return None if value is None else str(value.quantize(Decimal(places)))


def pct(value: Decimal) -> str:
    return str(value.quantize(Decimal("0.01")))


def day_start(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=UTC)


# ------------------------------------------------------------------------- serialisers


def opportunity_json(o: SavingsOpportunity) -> dict[str, Any]:
    return {
        **asdict(o),
        "baseline_monthly_usd": money(o.baseline_monthly_usd),
        "est_monthly_saving_usd": money(o.est_monthly_saving_usd),
        "est_annual_saving_usd": money(o.est_annual_saving_usd),
        "realised_monthly_saving_usd": money(o.realised_monthly_saving_usd),
    }


def api_key_json(k: ApiKey) -> dict[str, Any]:
    return {
        "key_id": k.key_id,
        "name": k.name,
        "role": k.role,
        "status": k.status,
        "key_prefix": k.key_prefix,
        "created_by": k.created_by,
        "owner": k.person,
        "created_at": k.created_at.isoformat(),
    }


def credential_json(c: Credential) -> dict[str, Any]:
    out = asdict(c)
    out["allowed_models"] = list(c.allowed_models)
    out["allowed_regions"] = list(c.allowed_regions)
    out["spend_limit_usd"] = money(c.spend_limit_usd)
    return out


def ingest_json(result: service.IngestResult) -> dict[str, Any]:
    ev, rated = result.event, result.rated
    return {
        "event_id": ev.event_id,
        "duplicate": result.duplicate,
        "total_billable_tokens": ev.usage.total_billable_tokens,
        "effective_cost_reporting": money(rated.effective_cost_reporting, "0.0000000001"),
        "reporting_currency": rated.reporting_currency,
        "price_book_id": rated.price_book_id,
        "is_unpriced": rated.is_unpriced,
        "fx_missing": rated.fx_missing,
        "data_quality_flags": ev.data_quality_flags,
    }


# ------------------------------------------------------------------------- application


def build_store(settings: Settings) -> Store:
    if settings.database_url:
        from app.store.postgres import PostgresStore  # noqa: PLC0415 - optional at import time

        return PostgresStore(settings.database_url)
    from app.store.memory import MemoryStore  # noqa: PLC0415

    return MemoryStore()


def create_app(
    settings: Settings | None = None,
    store: Store | None = None,
    counters: service.SpendCounters | None = None,
    jwks_factory: JwksFactory = default_jwks_factory,
    key_service: KeyService | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    url_policy: UrlPolicy | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    settings.validate()
    store = store or build_store(settings)
    if counters is None and settings.valkey_url:
        from app.spend import ValkeySpendCounters  # noqa: PLC0415

        counters = ValkeySpendCounters.from_url(settings.valkey_url)
    idps = IdpRegistry(
        store,
        settings.oidc,
        settings.default_tenant_id,
        jwks_factory,
        url_policy or UrlPolicy(settings.oidc_private_hosts),
    )
    keyring = Keyring(store, key_service if key_service is not None else key_service_from_env())
    catalogue = default_catalogue() if settings.use_price_catalogue else None
    pricing = service.PricingCache(store, catalogue)

    default_tenant = Tenant(
        tenant_id=settings.default_tenant_id,
        name=settings.default_tenant_name,
        reporting_currency=settings.reporting_currency,
    )
    store.ensure_tenant(default_tenant)
    for raw, role, name in (
        (settings.bootstrap_admin_key, "admin", "bootstrap-admin"),
        (settings.bootstrap_ingest_key, "ingest", "bootstrap-gateway"),
    ):
        if raw and store.resolve_api_key(sha256_hex(raw)) is None:
            store.create_api_key(settings.default_tenant_id, name, role, created_by="bootstrap", raw_key=raw)
    if (
        settings.bootstrap_platform_key
        and store.resolve_platform_key(sha256_hex(settings.bootstrap_platform_key)) is None
    ):
        store.create_platform_key("bootstrap-platform", "bootstrap", raw_key=settings.bootstrap_platform_key)
    if settings.demo_data and not store.list_applications(settings.default_tenant_id):
        from app.demo import seed_demo  # noqa: PLC0415

        seed_demo(store, default_tenant, pricing, today=clock().date())

    app = FastAPI(title="LLM Token Optimisation Platform - Control Plane", version=__version__)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.cors_allow_origins),
        allow_methods=["GET", "POST", "PUT", "DELETE"],
        allow_headers=["Authorization", "Content-Type", "X-API-Key", "If-None-Match"],
    )
    app.state.store = store
    app.state.pricing = pricing

    def principal(
        authorization: str | None = Header(default=None),
        x_api_key: str | None = Header(default=None),
    ) -> Principal:
        if settings.auth_disabled:
            from app.authz import BUILTIN_ROLES  # noqa: PLC0415

            return Principal(settings.default_tenant_id, ("admin",), "dev", "dev", BUILTIN_ROLES["admin"])
        p = authenticate(store, idps, authorization, x_api_key)
        if not p.is_platform:
            tenant = store.get_tenant(p.tenant_id)
            if tenant is None or tenant.status != "active":
                raise HTTPException(status_code=403, detail="This organisation is not active")
        return p

    def require(permission: str) -> Callable[..., Principal]:
        def dependency(p: Principal = Depends(principal)) -> Principal:
            if not p.can(permission):
                raise HTTPException(status_code=403, detail=f"Your role ({p.role}) does not allow this ({permission})")
            return p

        return dependency

    def tenant_of(p: Principal) -> Tenant:
        tenant = store.get_tenant(p.tenant_id)
        if tenant is None:
            raise HTTPException(status_code=403, detail="Unknown tenant")
        return tenant

    def audit(p: Principal, action: str, resource_type: str, resource_id: str, **details: Any) -> AuditEntry:
        return store.audit(AuditEntry(p.tenant_id, p.actor, action, resource_type, resource_id, details))

    ctx = Ctx(store, settings, pricing, keyring, idps, clock, principal, require, tenant_of, audit)
    app.state.ctx = ctx

    # --------------------------------------------------------------- health & identity
    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "component": "control-plane", "version": __version__, "storage": type(store).__name__}

    @app.get("/v1/me")
    def me(p: Principal = Depends(principal)) -> dict[str, Any]:
        out: dict[str, Any] = {
            "tenant_id": p.tenant_id,
            "role": p.role,
            "roles": list(p.roles),
            "permissions": sorted(p.permissions),
            "actor": p.actor,
            "via": p.via,
        }
        if not p.is_platform:
            out["require_approval"] = tenant_of(p).require_approval
        return out

    # --------------------------------------------------------------- ingestion (gateway)
    def _ingest_one(tenant: Tenant, payload: dict[str, Any]) -> service.IngestResult:
        try:
            return service.ingest(store, pricing, tenant, payload, counters)
        except service.TenantMismatchError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (KeyError, ValueError, TypeError) as exc:
            raise HTTPException(status_code=422, detail=f"Invalid usage event: {exc}") from exc

    @app.post("/v1/events/ingest")
    def ingest_event(payload: dict[str, Any], p: Principal = Depends(require("ingest"))) -> dict[str, Any]:
        return ingest_json(_ingest_one(tenant_of(p), payload))

    @app.post("/v1/events/ingest-batch")
    def ingest_batch(payloads: list[dict[str, Any]], p: Principal = Depends(require("ingest"))) -> dict[str, Any]:
        """Acknowledges each event separately, so a sender can drop exactly the events
        that were accepted (or were duplicates) and keep the rest for retry."""
        if len(payloads) > 1000:
            raise HTTPException(status_code=413, detail="At most 1000 events per batch")
        tenant = tenant_of(p)
        results = []
        for payload in payloads:
            try:
                results.append({"status": "accepted", **ingest_json(_ingest_one(tenant, payload))})
            except HTTPException as exc:
                results.append({"status": "rejected", "event_id": payload.get("event_id"), "error": exc.detail})
        return {"results": results}

    @app.post("/v1/outcomes")
    def record_outcome(payload: OutcomePayload, p: Principal = Depends(require("ingest"))) -> dict[str, Any]:
        total = store.add_outcome(
            p.tenant_id, payload.use_case_id, payload.workflow_id, payload.outcome, payload.units_completed
        )
        return {"use_case_id": payload.use_case_id, "total_outcomes": total}

    @app.get("/v1/gateway/credentials", response_model=None)
    def gateway_credentials(
        if_none_match: str | None = Header(default=None),
        p: Principal = Depends(require("ingest")),
    ) -> dict[str, Any] | Response:
        """Credential digests and enforced budgets for the gateway to cache. Supports
        If-None-Match, so an unchanged set costs the gateway one small round trip."""
        tenant = tenant_of(p)
        budgets = [b for b in store.budgets(p.tenant_id) if b.enforcement_mode != "notify"]

        def applies(b: Budget, c: Credential) -> bool:
            return (
                b.scope_type == "tenant"
                or (b.scope_type == "application" and b.scope_id == c.app_id)
                or (b.scope_type == "credential" and b.scope_id == c.credential_id)
            )

        def budget_json(b: Budget) -> dict[str, Any]:
            return {
                "scope": "tenant" if b.scope_type == "tenant" else f"{b.scope_type}:{b.scope_id}",
                "amount": money(b.amount),
                "currency": tenant.reporting_currency,
                "mode": b.enforcement_mode,
            }

        def spend_limit_json(c: Credential) -> dict[str, Any] | None:
            """A credential's USD spend limit in the reporting currency, the currency of the
            spend counters the gateway compares it with."""
            if c.spend_limit_usd is None:
                return None
            reporting = tenant.reporting_currency
            out: dict[str, Any] = {"usd": money(c.spend_limit_usd), "currency": reporting}
            rates = pricing.fx_rates()
            try:
                fx = RatingEngine.resolve_fx(rates, "USD", reporting, clock().date())
                rate, rate_id = fx.rate, fx.fx_rate_id
            except ValueError:
                try:
                    inverse = RatingEngine.resolve_fx(rates, reporting, "USD", clock().date())
                except ValueError:
                    # The gateway treats an unconvertible limit as reached (fails closed).
                    return {**out, "amount": None, "error": f"No FX rate USD->{reporting}"}
                rate, rate_id = Decimal(1) / inverse.rate, f"{inverse.fx_rate_id} (inverse)"
            return {**out, "amount": money(c.spend_limit_usd * rate), "fx_rate_id": rate_id}

        salt = None
        if keyring.available and store.get_tenant_secret(p.tenant_id, "hash_salt") is not None:
            salt = keyring.get_secret(p.tenant_id, "hash_salt")
        body = {
            "tenant_id": p.tenant_id,
            "tenant_hash_salt": salt,
            "tenant_allowed_regions": list(tenant.allowed_regions),
            # Use-case budgets apply to whichever use case a call names (x-llm-use-case),
            # so they are sent once per tenant rather than per credential.
            "use_case_budgets": {b.scope_id: budget_json(b) for b in budgets if b.scope_type == "use_case"},
            "credentials": [
                {
                    **credential_json(c),
                    "spend_limit": spend_limit_json(c),
                    "budgets": [budget_json(b) for b in budgets if applies(b, c)],
                }
                for c in store.list_credentials(p.tenant_id)
            ],
        }
        etag = '"' + sha256_hex(json.dumps(body, sort_keys=True, default=str))[:32] + '"'
        if if_none_match == etag:
            return Response(status_code=304, headers={"ETag": etag})
        return JSONResponse({**body, "generated_at": clock().isoformat()}, headers={"ETag": etag})

    # --------------------------------------------------------------- dashboards & reports
    @app.get("/v1/dashboards/cfo")
    def dashboard_cfo(p: Principal = Depends(require("read"))) -> dict[str, Any]:
        d = service.cfo_dashboard(store, tenant_of(p), clock().date())
        t: service.Totals = d["totals"]
        variances: list[Decimal] = d["variances"]
        return {
            "reporting_currency": d["reporting_currency"],
            "period_start": d["period_start"],
            "period_end": d["period_end"],
            "kpis": {
                "total_list_cost": money(t.list_cost),
                "total_effective_cost": money(t.effective_cost),
                "mtd_effective_cost": money(t.effective_cost),
                "effective_discount_pct": pct((1 - t.effective_cost / t.list_cost) * 100) if t.list_cost else "0.00",
                "realised_cache_saving": money(t.cache_saving),
                "waste_ratio_pct": pct(t.waste / t.effective_cost * 100) if t.effective_cost else "0.00",
                "attribution_coverage_pct": pct(t.direct / t.effective_cost * 100) if t.effective_cost else "100.00",
                "unallocated_spend": money(t.unallocated),
                "chargeback_gate_passed": d["chargeback_gate_passed"],
                "latest_reconciliation_variance_pct": pct(variances[-1]) if variances else None,
                "savings_pipeline_identified_monthly": money(d["pipeline_identified"]),
                "savings_validated_monthly": money(d["pipeline_validated"]),
                "event_count": t.events,
                "unpriced_event_count": t.unpriced,
                "fx_missing_event_count": t.fx_missing,
            },
            "alerts": [{**asdict(a), "dollar_impact": money(a.dollar_impact)} for a in d["alerts"]],
        }

    @app.get("/v1/reports/spend")
    def spend_report(
        start: date,
        end: date,
        group_by: Literal["app_id", "use_case_id", "model_served", "provider", "environment"] = "app_id",
        p: Principal = Depends(require("read")),
    ) -> dict[str, Any]:
        """Spend between two dates (inclusive) grouped by one attribute."""
        if end < start or (end - start).days > 366:
            raise HTTPException(status_code=422, detail="end must be on or after start, at most 366 days later")
        rows = store.cost_summary(p.tenant_id, day_start(start), day_start(end) + timedelta(days=1))
        groups: dict[str, list[Decimal]] = {}
        for r in rows:
            g = groups.setdefault(str(getattr(r, group_by) or "(none)"), [Decimal(0), Decimal(0), Decimal(0)])
            g[0] += r.list_cost
            g[1] += r.effective_cost
            g[2] += r.event_count
        ordered = sorted(groups.items(), key=lambda kv: kv[1][1], reverse=True)
        return {
            "group_by": group_by,
            "rows": [
                {"key": k, "list_cost": money(v[0]), "effective_cost": money(v[1]), "events": int(v[2])}
                for k, v in ordered
            ],
        }

    @app.get("/v1/exports/focus-1.5", response_model=None)
    def export_focus(
        start: date | None = None,
        end: date | None = None,
        format: Literal["json", "csv", "parquet"] = "json",  # noqa: A002 - public query parameter name
        p: Principal = Depends(require("read")),
    ) -> list[dict[str, Any]] | Response:
        """FOCUS 1.5 rows for [start, end] (inclusive; default: the current month), at
        most 31 days, as JSON, CSV or Parquet."""
        today = clock().date()
        start = start or service.month_bounds(today)[0].date()
        end = end or today
        if end < start or (end - start).days > 31:
            raise HTTPException(status_code=422, detail="end must be on or after start, at most 31 days later")
        rows = service.focus_rows(store, p.tenant_id, day_start(start), day_start(end) + timedelta(days=1))
        if format == "json":
            return rows
        name = f"focus-1.5_{p.tenant_id}_{start.isoformat()}_{end.isoformat()}.{format}"
        disposition = {"Content-Disposition": f'attachment; filename="{name}"'}
        if format == "csv":
            buf = io.StringIO()
            writer = csv.DictWriter(buf, fieldnames=list(FOCUS_COLUMNS), extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
            return Response(buf.getvalue(), media_type="text/csv; charset=utf-8", headers=disposition)
        import pyarrow as pa  # noqa: PLC0415 - only needed for Parquet
        import pyarrow.parquet as pq  # noqa: PLC0415

        columns = {c: [None if r.get(c) is None else str(r.get(c)) for r in rows] for c in FOCUS_COLUMNS}
        sink = io.BytesIO()
        pq.write_table(pa.table({c: pa.array(v, type=pa.string()) for c, v in columns.items()}), sink)
        return Response(sink.getvalue(), media_type="application/vnd.apache.parquet", headers=disposition)

    # --------------------------------------------------------------- savings register
    @app.get("/v1/optimisations")
    def list_optimisations(p: Principal = Depends(require("read"))) -> list[dict[str, Any]]:
        return [opportunity_json(o) for o in store.list_opportunities(p.tenant_id)]

    @app.post("/v1/optimisations/detect")
    def detect(
        window_days: int = Query(7, ge=1, le=31), p: Principal = Depends(require("savings:manage"))
    ) -> dict[str, Any]:
        changed = service.run_detectors(store, tenant_of(p), clock(), window_days=window_days)
        audit(p, "optimisation.detect", "tenant", p.tenant_id, window_days=window_days, changed=changed)
        return {"changed": changed}

    @app.post("/v1/optimisations/{opportunity_id}/transition")
    def transition_opp(
        opportunity_id: str, payload: TransitionPayload, p: Principal = Depends(require("savings:manage"))
    ) -> Any:
        if payload.new_status == "validated":
            opp = store.get_opportunity(p.tenant_id, opportunity_id)
            if opp is None:
                raise HTTPException(status_code=404, detail="Opportunity not found")
            if opp.status != "realised":
                raise HTTPException(status_code=400, detail=f"Invalid transition {opp.status} -> validated")
            if tenant_of(p).require_approval:
                request = approvals.propose(
                    store,
                    p.tenant_id,
                    "optimisation.validate",
                    f"Validate saving: {opp.title}",
                    {"opportunity_id": opportunity_id, "realised_monthly_saving_usd": opp.realised_monthly_saving_usd},
                    p.actor,
                    clock(),
                    person=p.person,
                )
                return JSONResponse(governance.pending_json(request), status_code=202)
            if not p.can("savings:approve"):
                raise HTTPException(status_code=403, detail="Validating a saving needs savings:approve")
        try:
            opp = service.transition(
                store,
                p.tenant_id,
                opportunity_id,
                payload.new_status,
                payload.rejection_reason,
                p.actor,
                payload.realised_monthly_saving_usd,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if opp is None:
            raise HTTPException(status_code=404, detail="Opportunity not found")
        return {
            "opportunity_id": opp.opportunity_id,
            "status": opp.status,
            "realised_monthly_saving_usd": money(opp.realised_monthly_saving_usd),
        }

    # --------------------------------------------------------------- invoices & rating
    @app.post("/v1/invoices/upload")
    def upload_invoice(payload: InvoiceCsvPayload, p: Principal = Depends(require("invoice:upload"))) -> dict[str, Any]:
        try:
            lines = parse_saas_invoice_csv(payload.provider_account_id, payload.csv_text)
        except (KeyError, ValueError, ArithmeticError) as exc:
            raise HTTPException(status_code=422, detail=f"Invalid invoice CSV: {exc}") from exc
        try:
            results = service.reconcile_lines(store, p.tenant_id, lines, "invoice_csv", "monthly_invoice", p.actor)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {
            "lines_imported": len(lines),
            "reconciliation": [
                {
                    "model_or_meter": r.model_or_meter,
                    "period_start": r.period_start.isoformat(),
                    "period_end": r.period_end.isoformat(),
                    "rated_cost": money(r.rated_cost),
                    "billed_cost": money(r.provider_reported_cost),
                    "variance_pct": pct(r.variance_pct),
                    "cause": r.variance_cause,
                    "status": r.status,
                }
                for r in results
            ],
        }

    @app.post("/v1/rating/runs")
    def rerate(body: RerateRequest, p: Principal = Depends(require("rating:run"))) -> dict[str, Any]:
        if body.period_end < body.period_start or (body.period_end - body.period_start).days > 92:
            raise HTTPException(status_code=422, detail="period_end must be on or after period_start, at most 92 days")
        run = service.rerate(
            store,
            pricing,
            tenant_of(p),
            day_start(body.period_start),
            day_start(body.period_end) + timedelta(days=1),
            p.actor,
            as_of=body.as_of or clock(),
        )
        return {
            "rating_run_id": run.rating_run_id,
            "events_rated": run.events_rated,
            "restated_delta": money(run.restated_delta),
        }

    # --------------------------------------------------------------- prices & FX
    @app.get("/v1/price-books")
    def list_price_books(p: Principal = Depends(require("read"))) -> list[dict[str, Any]]:
        return [
            {
                "price_book_id": b.price_book_id,
                "version": b.version,
                "provider": b.provider,
                "platform": b.platform,
                "pricing_currency": b.pricing_currency,
                "status": b.status,
                "source": "catalogue" if b.version == 0 else "tenant",
                "rates": len(b.rates),
            }
            for b in pricing.price_books(p.tenant_id)
        ]

    @app.post("/v1/price-books", status_code=201, response_model=None)
    def create_price_book(
        body: PriceBookRequest, p: Principal = Depends(require("pricebook:propose"))
    ) -> dict[str, Any] | JSONResponse:
        try:
            approvals.check_publishable(store.price_books(p.tenant_id), body)
        except approvals.ConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if tenant_of(p).require_approval:
            request = approvals.propose(
                store,
                p.tenant_id,
                "price_book.publish",
                f"Publish {body.price_book_id} v{body.version} ({body.provider}, {len(body.rates)} rates)",
                body.model_dump(mode="json"),
                p.actor,
                clock(),
                person=p.person,
            )
            return JSONResponse(governance.pending_json(request), status_code=202)
        if not p.can("pricebook:approve"):
            raise HTTPException(status_code=403, detail="Publishing directly needs pricebook:approve")
        try:
            book = approvals.publish_price_book(store, pricing, p.tenant_id, body, p.actor, clock())
        except approvals.ConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        audit(p, "price_book.publish", "price_book", f"{book.price_book_id}@{book.version}", rates=len(book.rates))
        return {"price_book_id": book.price_book_id, "version": book.version, "rates": len(book.rates)}

    @app.post("/v1/fx-rates", status_code=201)
    def add_fx_rate(body: FxRateRequest, p: Principal = Depends(require("fx:write"))) -> dict[str, Any]:
        src, dst = body.from_currency.upper(), body.to_currency.upper()
        rate_id = f"fx-{src}-{dst}-{body.rate_type}-{body.rate_date.isoformat()}".lower()
        if not store.save_fx_rate(FXRate(rate_id, body.rate_date, src, dst, body.rate_type, body.rate)):
            raise HTTPException(
                status_code=409, detail="A rate for this date, currency pair and type exists; rates are immutable"
            )
        pricing.invalidate()
        audit(p, "fx_rate.add", "fx_rate", rate_id, rate=str(body.rate))
        return {"fx_rate_id": rate_id}

    # --------------------------------------------------------------- tenant configuration
    @app.get("/v1/config")
    def get_config(p: Principal = Depends(require("read"))) -> dict[str, Any]:
        return {
            "applications": [asdict(a) for a in store.list_applications(p.tenant_id)],
            "use_cases": [asdict(u) for u in store.list_use_cases(p.tenant_id)],
            "provider_accounts": [asdict(a) for a in store.list_provider_accounts(p.tenant_id)],
            "budgets": [
                {**asdict(b), "amount": money(b.amount), "currency": tenant_of(p).reporting_currency}
                for b in store.budgets(p.tenant_id)
            ],
        }

    @app.put("/v1/config/applications/{app_id}")
    def put_application(
        app_id: str, body: ApplicationRequest, p: Principal = Depends(require("config:write"))
    ) -> dict[str, str]:
        store.save_application(Application(p.tenant_id, app_id, body.owner_node_id, body.name, body.app_type))
        audit(p, "config.application", "application", app_id, owner_node_id=body.owner_node_id)
        return {"app_id": app_id}

    @app.put("/v1/config/use-cases/{use_case_id}")
    def put_use_case(
        use_case_id: str, body: UseCaseRequest, p: Principal = Depends(require("config:write"))
    ) -> dict[str, str]:
        store.save_use_case(
            UseCase(p.tenant_id, use_case_id, body.app_id, body.name, body.unit_of_work, body.batch_eligible)
        )
        audit(p, "config.use_case", "use_case", use_case_id)
        return {"use_case_id": use_case_id}

    @app.put("/v1/config/provider-accounts/{account_id}")
    def put_account(
        account_id: str, body: ProviderAccountRequest, p: Principal = Depends(require("config:write"))
    ) -> dict[str, str]:
        store.save_provider_account(
            ProviderAccount(
                p.tenant_id,
                account_id,
                body.provider,
                body.platform,
                body.is_default_for_provider,
                body.billing_currency.upper(),
            )
        )
        audit(p, "config.provider_account", "provider_account", account_id)
        return {"provider_account_id": account_id}

    @app.put("/v1/config/allocation-rules", response_model=None)
    def put_rules(
        body: list[AllocationRuleRequest], p: Principal = Depends(require("allocation:propose"))
    ) -> dict[str, int] | JSONResponse:
        try:
            approvals.validate_rules(body)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if tenant_of(p).require_approval:
            request = approvals.propose(
                store,
                p.tenant_id,
                "allocation_rules.replace",
                f"Replace allocation rules ({len(body)} rules)",
                {
                    "rules": [r.model_dump(mode="json") for r in body],
                    "base": approvals.rules_fingerprint(store, p.tenant_id),
                },
                p.actor,
                clock(),
                person=p.person,
            )
            return JSONResponse(governance.pending_json(request), status_code=202)
        if not p.can("allocation:approve"):
            raise HTTPException(status_code=403, detail="Changing rules directly needs allocation:approve")
        n = approvals.replace_rules(store, p.tenant_id, body)
        audit(p, "config.allocation_rules", "tenant", p.tenant_id, rules=n)
        return {"rules": n}

    @app.put("/v1/config/budgets/{budget_id}")
    def put_budget(
        budget_id: str, body: BudgetRequest, p: Principal = Depends(require("budget:write"))
    ) -> dict[str, str]:
        reporting = tenant_of(p).reporting_currency
        if body.currency is not None and body.currency.upper() != reporting:
            raise HTTPException(
                status_code=422,
                detail=f"Budgets are in the reporting currency ({reporting}); convert {body.currency.upper()} first",
            )
        store.save_budget(
            Budget(
                budget_id, p.tenant_id, body.scope_type, body.scope_id, body.owner, body.amount, body.enforcement_mode
            )
        )
        audit(p, "config.budget", "budget", budget_id, amount=str(body.amount), mode=body.enforcement_mode)
        return {"budget_id": budget_id}

    # --------------------------------------------------------------- administration
    @app.get("/v1/admin/api-keys")
    def list_keys(p: Principal = Depends(require("keys:manage"))) -> list[dict[str, Any]]:
        return [api_key_json(k) for k in store.list_api_keys(p.tenant_id)]

    @app.post("/v1/admin/api-keys", status_code=201)
    def create_key(body: ApiKeyCreate, p: Principal = Depends(require("keys:manage"))) -> dict[str, Any]:
        granted = None if body.role == PLATFORM_ROLE else role_permissions(store, p.tenant_id, body.role)
        if granted is None:
            raise HTTPException(status_code=422, detail=f"Unknown role {body.role!r}")
        check_can_grant(p, granted, f"a {body.role!r} key")
        # A key belongs to the person who creates it: keys made by keys share an owner,
        # so they cannot approve each other's changes (maker-checker compares people).
        record, raw = store.create_api_key(p.tenant_id, body.name, body.role, created_by=p.actor, owner=p.person)
        audit(p, "api_key.create", "api_key", record.key_id, role=body.role)
        return {**api_key_json(record), "api_key": raw, "note": "Shown once. Store it in your secret manager."}

    @app.delete("/v1/admin/api-keys/{key_id}")
    def revoke_key(key_id: str, p: Principal = Depends(require("keys:manage"))) -> dict[str, str]:
        if not store.revoke_api_key(p.tenant_id, key_id):
            raise HTTPException(status_code=404, detail="API key not found")
        audit(p, "api_key.revoke", "api_key", key_id)
        return {"key_id": key_id, "status": "revoked"}

    @app.get("/v1/admin/credentials")
    def list_creds(p: Principal = Depends(require("credentials:manage"))) -> list[dict[str, Any]]:
        return [credential_json(c) for c in store.list_credentials(p.tenant_id)]

    @app.post("/v1/admin/credentials", status_code=201)
    def create_cred(body: CredentialRequest, p: Principal = Depends(require("credentials:manage"))) -> dict[str, Any]:
        if body.app_id not in {a.app_id for a in store.list_applications(p.tenant_id)}:
            raise HTTPException(status_code=422, detail="Register the application first")
        if body.credential_id in {c.credential_id for c in store.list_credentials(p.tenant_id)}:
            raise HTTPException(status_code=409, detail="Credential exists; revoke it and create a new one to rotate")
        raw = new_secret("vk_")
        cred = Credential(
            credential_id=body.credential_id,
            tenant_id=p.tenant_id,
            app_id=body.app_id,
            key_sha256=sha256_hex(raw),
            key_prefix=raw[:8],
            environment=body.environment,
            default_use_case_id=body.default_use_case_id,
            allowed_models=tuple(body.allowed_models),
            allowed_regions=tuple(body.allowed_regions),
            home_region=body.home_region,
            rate_limit_rpm=body.rate_limit_rpm,
            spend_limit_usd=body.spend_limit_usd,
        )
        store.save_credential(cred)
        audit(p, "credential.create", "credential", cred.credential_id, app_id=body.app_id)
        return {**credential_json(cred), "virtual_key": raw, "note": "Shown once. Give it to the application owner."}

    @app.delete("/v1/admin/credentials/{credential_id}")
    def revoke_cred(credential_id: str, p: Principal = Depends(require("credentials:manage"))) -> dict[str, str]:
        if not store.revoke_credential(p.tenant_id, credential_id):
            raise HTTPException(status_code=404, detail="Credential not found")
        audit(p, "credential.revoke", "credential", credential_id)
        return {"credential_id": credential_id, "status": "revoked"}

    platform.register(app, ctx)
    identity.register(app, ctx)
    governance.register(app, ctx)
    scim.register(app, ctx)

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception) -> JSONResponse:
        log.exception("unhandled error on %s %s", request.method, request.url.path)
        return JSONResponse(status_code=500, content={"detail": "Internal error"})

    return app
