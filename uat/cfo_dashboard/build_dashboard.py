"""Build the CFO dashboard from the UAT-16 dummy dataset, using the platform itself.

Every number on the page comes from the control plane's own code paths, driven the way
production drives them:

1. ``generate.py`` produces 101 days of traffic, provider reports and invoices.
2. Gateway events and provider usage buckets (connectors-first mode) go through
   ``service.ingest`` (normalise -> rate -> store), day by day.
3. On 15 October Finance publishes the negotiated Anthropic contract (effective
   1 October) and re-rates October; the restatement is recorded, usage never changes.
4. The savings detectors run on 15 October and on 11 December; opportunities move
   through the savings workflow (one is validated, one rejected with a reason).
5. Month-end invoices for September to November and the last seven days of provider
   cost reports are reconciled; the chargeback gate is evaluated.
6. The view model is computed from the store (cost aggregate, rated events,
   allocation engine, budget and anomaly alerts) and written as JSON, then embedded
   in ``template.html``.

    python uat/cfo_dashboard/build_dashboard.py     # -> build/cfo_dashboard/index.html
"""

from __future__ import annotations

import json
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))

from app import service  # noqa: E402
from app.allocation.engine import AllocationEngine  # noqa: E402
from app.connectors.providers import (  # noqa: E402
    compute_vllm_effective_rate_per_1m,
    parse_anthropic_cost_report,
    parse_openai_cost_bucket,
    parse_saas_invoice_csv,
)
from app.connectors.usage import USAGE_SOURCE, mappings_from_config, parse_openai_usage_completions  # noqa: E402
from app.governance.alerts_and_focus import SpendAlert, evaluate_daily_anomalies  # noqa: E402
from app.pricing.catalogue import default_catalogue  # noqa: E402
from app.rating.engine import PriceBook, PriceRate  # noqa: E402
from app.reconciliation.engine import ReconciliationEngine  # noqa: E402
from app.store.base import Application, Budget, ProviderAccount, Tenant, UseCase, is_waste  # noqa: E402
from app.store.memory import MemoryStore  # noqa: E402
from app.worker import pull_usage  # noqa: E402
from generate import Dataset, generate  # noqa: E402

ZERO = Decimal("0")
FRONTIER = {"claude-opus-5-5", "gpt-4o", "gemini-2.5-pro"}
MODEL_CLASS = {
    "claude-opus-5-5": "Frontier",
    "gpt-4o": "Frontier",
    "gemini-2.5-pro": "Frontier",
    "claude-sonnet-5-5": "Mid-tier",
    "claude-haiku-5-5": "Small",
    "gpt-4o-mini": "Small",
    "llama-3.3-70b-instruct": "Self-hosted",
}
PROVIDER_LABEL = {
    ("anthropic", "anthropic_direct"): "Anthropic",
    ("openai", "openai_direct"): "OpenAI",
    ("anthropic", "aws_bedrock"): "AWS Bedrock",
    ("google", "vertex_ai"): "Google Vertex AI",
    ("vllm", "vllm"): "Self-hosted vLLM",
}
ACTORS = {"finance": "finance.lead@acme.example", "finops": "finops@acme.example", "cfo": "cfo@acme.example"}


def m(x: Decimal | float | int) -> float:
    """Money for the page: rounded to the cent (the ledger keeps 10 decimal places)."""
    return float(Decimal(x).quantize(Decimal("0.01")))


def day_of(ts: datetime) -> date:
    return ts.astimezone(UTC).date()


def month_of(d: date) -> str:
    return f"{d.year}-{d.month:02d}"


def at(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=UTC)


# --------------------------------------------------------------------------- platform run


@dataclass
class Run:
    ds: Dataset
    store: MemoryStore
    tenant: Tenant
    pricing: service.PricingCache
    restatement: Any = None
    replay_new_events: int = -1
    timeline: list[dict[str, str]] = field(default_factory=list)


def _book(
    sc_book: dict[str, Any],
    tenant_id: str,
    platform: str,
    version: int,
    *,
    contracted_factor: Decimal,
    effective_from: date,
    recorded_at: date,
    rate_override: Decimal | None = None,
) -> PriceBook:
    book = PriceBook(
        price_book_id=f"pb-{platform}",
        version=version,
        tenant_id=tenant_id,
        provider=sc_book["provider"],
        platform=platform,
        pricing_currency="USD",
        effective_from=at(effective_from),
        effective_to=datetime(2099, 12, 31, tzinfo=UTC),
        recorded_at=at(recorded_at),
        superseded_at=None,
        status="approved",
        approved_by=ACTORS["finance"],
    )
    models = sc_book.get("list") or {sc_book["model"]: {"input_uncached": "0", "output": "0"}}
    for model, classes in models.items():
        for token_class, price in classes.items():
            list_price = rate_override if rate_override is not None else Decimal(price)
            for tier in ("standard", "batch") if platform == "anthropic_direct" else ("standard",):
                lp = list_price / 2 if tier == "batch" else list_price
                if tier == "batch" and token_class not in ("input_uncached", "output"):
                    continue
                book.add_rate(
                    PriceRate(
                        sku_id=f"{platform}:{model}:{tier}:{token_class}:v{version}",
                        provider=sc_book["provider"],
                        platform=platform,
                        model_version=model,
                        token_class=token_class,
                        service_tier=tier,
                        region="global",
                        list_price=lp,
                        contracted_price=lp * contracted_factor,
                    )
                )
    return book


def run_platform(ds: Dataset) -> Run:
    sc = ds.scenario
    tid = sc["tenant"]["tenant_id"]
    home = sc["tenant"]["home_region"]
    store = MemoryStore()
    tenant = Tenant(
        tid, sc["tenant"]["name"], reporting_currency="USD", home_region=home, allowed_regions=(home, "global")
    )
    store.ensure_tenant(tenant)
    for acc in sc["provider_accounts"]:
        store.save_provider_account(
            ProviderAccount(tid, acc["provider_account_id"], acc["provider"], acc["platform"], acc["gateway"])
        )
    for app in sc["applications"]:
        store.save_application(Application(tid, app["app_id"], app["team_id"], app["name"], app["app_type"]))
        uc = app["use_case"]
        store.save_use_case(UseCase(tid, uc["id"], app["app_id"], uc["name"], uc["unit"], uc["batch_eligible"]))
        if app.get("monthly_budget"):
            store.save_budget(
                Budget(
                    f"b-{app['app_id']}",
                    tid,
                    "application",
                    app["app_id"],
                    f"{app['team_id']}@acme.example",
                    Decimal(str(app["monthly_budget"])),
                )
            )
    total_budget = sum(Decimal(str(bu["monthly_budget"])) for bu in sc["org"]["business_units"])
    store.save_budget(Budget("b-tenant", tid, "tenant", tid, ACTORS["cfo"], total_budget))

    books = sc["price_books"]
    sep1 = date.fromisoformat(sc["period"]["start"])
    store.save_price_book(
        _book(
            books["anthropic_direct"],
            tid,
            "anthropic_direct",
            1,
            contracted_factor=Decimal(1),
            effective_from=sep1,
            recorded_at=date(2026, 8, 25),
        )
    )
    bedrock_factor = 1 - Decimal(books["aws_bedrock"]["discount_pct"]) / 100
    store.save_price_book(
        _book(
            books["aws_bedrock"],
            tid,
            "aws_bedrock",
            1,
            contracted_factor=bedrock_factor,
            effective_from=sep1,
            recorded_at=date(2026, 8, 25),
        )
    )
    store.save_price_book(
        _book(
            books["vertex_ai"],
            tid,
            "vertex_ai",
            1,
            contracted_factor=Decimal(1),
            effective_from=sep1,
            recorded_at=date(2026, 8, 25),
        )
    )
    v = books["vllm"]
    infra = {k: Decimal(x) for k, x in v["infra_monthly"].items()}
    vllm_rate = compute_vllm_effective_rate_per_1m(
        infra["gpu"],
        infra["cpu_storage_network"],
        infra["monitoring_operations"],
        infra["amortised_setup"],
        v["planned_monthly_tokens"],
    )
    store.save_price_book(
        _book(
            books["vllm"],
            tid,
            "vllm",
            1,
            contracted_factor=Decimal(1),
            effective_from=sep1,
            recorded_at=date(2026, 8, 25),
            rate_override=vllm_rate,
        )
    )

    pricing = service.PricingCache(store, default_catalogue(), ttl_seconds=3600)
    run = Run(ds, store, tenant, pricing)

    usage_cfg = sc["connector_usage"]["openai"]
    mappings = mappings_from_config(usage_cfg["mappings"])
    connector_by_day: dict[date, list[dict[str, Any]]] = defaultdict(list)
    for page in ds.usage_pages["openai"]:
        for payload in parse_openai_usage_completions(tid, usage_cfg["account"], page, mappings):
            connector_by_day[date.fromisoformat(payload["ts_start"][:10])].append(payload)
    events_by_day: dict[date, list[dict[str, Any]]] = defaultdict(list)
    for ev in ds.gateway_events:
        events_by_day[date.fromisoformat(ev["ts_start"][:10])].append(ev)
    outcomes_by_day: dict[date, list[dict[str, Any]]] = defaultdict(list)
    for o in ds.outcomes:
        outcomes_by_day[date.fromisoformat(o["day"])].append(o)

    end = date.fromisoformat(sc["period"]["end_inclusive"])
    contract = books["anthropic_direct"]["contract"]
    signed = date.fromisoformat(contract["signed_on"])
    d = sep1
    while d <= end:
        if d == signed:
            _publish_contract(run, books["anthropic_direct"], contract)
            _detect(run, d, "Detectors run on the first 14 days of October")
            _move(
                run,
                "L17",
                "ml-sandbox",
                ["approved", "in_progress"],
                d,
                "Platform team adds a small-model allow-list for dev",
            )
            _move(run, "L10", "support-assistant", ["approved"], d, "Cancel upstream generation on client disconnect")
        if d == date(2026, 11, 1):
            _move(run, "L10", "support-assistant", ["in_progress"], d, "Gateway change scheduled with the support team")
        if d == date(2026, 11, 15):
            _realise_sandbox(run, d)
        if d == date(2026, 12, 5):
            _move(run, "L17", "ml-sandbox", ["validated"], d, "Validated over a full month (November)")
        for ev in events_by_day.get(d, []):
            service.ingest(store, pricing, tenant, ev)
        for payload in connector_by_day.get(d, []):
            service.ingest(store, pricing, tenant, payload)
        for o in outcomes_by_day.get(d, []):
            store.add_outcome(tid, o["use_case_id"], f"daily-{o['day']}", "success", o["units"])
        d += timedelta(days=1)

    today = date.fromisoformat(sc["period"]["today"])
    run.replay_new_events = _replay_usage_pull(run, usage_cfg["account"], connector_by_day, today)
    _detect(run, today, "Detectors run on the last 14 days")
    _move(
        run,
        "L02",
        "invoice-extractor",
        ["estimated", "approved"],
        today,
        "Finance Ops agrees to move the nightly run to the Batch API",
    )
    _move(
        run, "L03", "ticket-triage", ["estimated"], today, "Evaluation on a small model scheduled by the support team"
    )
    _move(run, "L01", "code-review-bot", ["estimated"], today, "Prompt caching for the review guide prefix")
    _move(
        run,
        "L08",
        "ops-agent",
        ["rejected"],
        today,
        "Retries follow Bedrock timeouts; tackled by the provisioned-throughput review",
        reason="Retries follow provider timeouts; covered by the Bedrock capacity review",
    )
    _reconcile(run)
    return run


def _publish_contract(run: Run, sc_book: dict[str, Any], contract: dict[str, Any]) -> None:
    tid = run.tenant.tenant_id
    factor = 1 - Decimal(contract["discount_pct"]) / 100
    signed = date.fromisoformat(contract["signed_on"])
    eff = date.fromisoformat(contract["effective_from"])
    run.store.save_price_book(
        _book(sc_book, tid, "anthropic_direct", 2, contracted_factor=factor, effective_from=eff, recorded_at=signed)
    )
    run.restatement = service.rerate(run.store, run.pricing, run.tenant, at(eff), at(signed), ACTORS["finance"])
    run.timeline.append(
        {
            "date": signed.isoformat(),
            "event": f"Anthropic contract published ({contract['discount_pct']}% off from {eff:%d %b}); "
            "October re-rated",
        }
    )


def _detect(run: Run, d: date, note: str) -> None:
    n = service.run_detectors(run.store, run.tenant, at(d), window_days=14)
    run.timeline.append({"date": d.isoformat(), "event": f"{note}: {n} opportunities added or refreshed"})


def _find(run: Run, lever: str, app_id: str) -> Any:
    for o in run.store.list_opportunities(run.tenant.tenant_id):
        if o.lever_id == lever and o.app_id == app_id:
            return o
    return None


def _move(
    run: Run,
    lever: str,
    app_id: str,
    states: list[str],
    d: date,
    note: str,
    reason: str | None = None,
    realised: Decimal | None = None,
) -> None:
    opp = _find(run, lever, app_id)
    if opp is None:
        raise AssertionError(f"expected a {lever} opportunity for {app_id}")
    for state in states:
        service.transition(
            run.store,
            run.tenant.tenant_id,
            opp.opportunity_id,
            state,
            reason if state == "rejected" else None,
            ACTORS["finops"],
            realised if state == "realised" else None,
        )
    run.timeline.append({"date": d.isoformat(), "event": f"{lever} {app_id} -> {states[-1]}: {note}"})


def _realise_sandbox(run: Run, d: date) -> None:
    """Measured saving: October run-rate minus the run-rate since the allow-list."""
    tid = run.tenant.tenant_id

    def cost(start: date, end: date) -> Decimal:
        rows = run.store.cost_summary(tid, at(start), at(end))
        return sum((r.effective_cost for r in rows if r.app_id == "ml-sandbox"), ZERO)

    before = cost(date(2026, 10, 1), date(2026, 11, 1))
    after = cost(date(2026, 11, 1), d) * Decimal(31) / Decimal((d - date(2026, 11, 1)).days)
    _move(
        run,
        "L17",
        "ml-sandbox",
        ["realised"],
        d,
        f"Measured: ${before:.0f}/month before, ${after:.0f}/month after",
        realised=before - after,
    )


class _ReplayUsageClient:
    """The provider usage endpoint as the worker would see it (already-ingested days)."""

    source = "openai_usage"
    provider = "openai"

    def __init__(self, account: str, by_day: dict[date, list[dict[str, Any]]]) -> None:
        self.provider_account_id = account
        self.by_day = by_day

    def fetch_usage(self, tenant_id: str, start: date, end_exclusive: date) -> list[dict[str, Any]]:
        return [p for d, ps in sorted(self.by_day.items()) if start <= d < end_exclusive for p in ps]


def _replay_usage_pull(run: Run, account: str, by_day: dict[date, list[dict[str, Any]]], today: date) -> int:
    """A scheduled worker pull over the last 30 days: every bucket is already in the
    ledger, so nothing may be counted twice."""
    new = pull_usage(run.store, run.pricing, run.tenant, _ReplayUsageClient(account, by_day), today)
    run.timeline.append(
        {
            "date": today.isoformat(),
            "event": f"Worker re-pulled 30 days of OpenAI usage: {new} new buckets (idempotent)",
        }
    )
    return new


def _reconcile(run: Run) -> None:
    tid = run.tenant.tenant_id
    for month, accounts in sorted(run.ds.invoice_csvs.items()):
        for account, text in sorted(accounts.items()):
            lines = parse_saas_invoice_csv(account, text)
            service.reconcile_lines(run.store, tid, lines, "invoice_csv", "monthly_invoice", ACTORS["finops"])
        run.timeline.append({"date": f"{month}-close", "event": f"Invoices for {month} reconciled"})
    for page in run.ds.anthropic_cost_pages:
        lines = parse_anthropic_cost_report("pa-anthropic-main", page)
        service.reconcile_lines(
            run.store, tid, lines, "anthropic_cost_report", "daily_api", "connector:anthropic_cost_report"
        )
    for account, pages in sorted(run.ds.openai_cost_pages.items()):
        for page in pages:
            lines = parse_openai_cost_bucket(account, page)
            service.reconcile_lines(run.store, tid, lines, "openai_costs", "daily_api", "connector:openai_costs")


# --------------------------------------------------------------------------- view model


def build_view(run: Run) -> dict[str, Any]:  # noqa: PLR0915 - one pass over the ledger, kept linear
    sc = run.ds.scenario
    tid = run.tenant.tenant_id
    store = run.store
    start = date.fromisoformat(sc["period"]["start"])
    as_of = date.fromisoformat(sc["period"]["end_inclusive"])
    today = date.fromisoformat(sc["period"]["today"])
    month_start = as_of.replace(day=1)
    days_elapsed = (as_of - month_start).days + 1
    days_in_month = 31
    prev_month = month_of(month_start - timedelta(days=1))
    cur_month = month_of(as_of)

    apps = {a["app_id"]: a for a in sc["applications"]}
    teams = {t["team_id"]: t for t in sc["org"]["teams"]}
    bus = {b["bu_id"]: b for b in sc["org"]["business_units"]}
    uc_app = {a["use_case"]["id"]: a["app_id"] for a in sc["applications"]}

    pairs = store.rated_events(tid, at(start), at(today))
    registry = store.allocation_registry(tid)
    alloc_engine = AllocationEngine()

    daily_total: dict[date, Decimal] = defaultdict(Decimal)
    daily_provider: dict[date, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    daily_app: dict[str, dict[date, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    month_layers: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    month_app: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    month_uc: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    month_method: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    model_mtd: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    model_prev: dict[str, Decimal] = defaultdict(Decimal)
    path_month: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    unallocated_keys: dict[str, Decimal] = defaultdict(Decimal)
    waste_mtd: dict[str, Decimal] = defaultdict(Decimal)
    eng: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"calls": 0, "lat": [], "cache_read": 0, "input": 0, "cache_saving": ZERO, "cost": ZERO, "waste": ZERO}
    )
    overhead: list[int] = []
    flags: dict[str, int] = defaultdict(int)
    vllm_tokens_30d = 0
    vllm_cost_30d = ZERO
    window30 = as_of - timedelta(days=29)
    calls_mtd = 0
    tokens_mtd = 0

    for ev, rated in pairs:
        d = day_of(ev.ts_start)
        mo = month_of(d)
        cost = rated.effective_cost_reporting
        prov = PROVIDER_LABEL.get((ev.provider, ev.platform), ev.provider)
        daily_total[d] += cost
        daily_provider[d][prov] += cost
        if ev.app_id:
            daily_app[ev.app_id][d] += cost
        layers = month_layers[mo]
        layers["list"] += rated.list_cost_reporting
        layers["contracted"] += rated.contracted_cost_reporting
        layers["effective"] += cost
        layers["cache_saving"] += rated.realised_cache_saving_reporting
        if is_waste(ev):
            layers["waste"] += cost
        month_app[(mo, ev.app_id or "unattributed")] += cost
        if ev.use_case_id:
            month_uc[(mo, ev.use_case_id)] += cost
        (alloc,) = alloc_engine.allocate_event(ev, rated, registry)
        month_method[mo][alloc.allocation_method] += alloc.allocated_cost_reporting
        if alloc.allocation_method == "unallocated_pool" and mo == cur_month:
            unallocated_keys[ev.credential_id or "unknown"] += cost
        path = "connector" if ev.usage_source == USAGE_SOURCE else "gateway"
        path_month[mo][path] += cost
        for f in ev.data_quality_flags:
            flags[f] += 1
        if rated.is_unpriced:
            flags["unpriced"] += 1
        if ev.platform == "vllm" and d >= window30:
            vllm_tokens_30d += ev.usage.total_billable_tokens
            vllm_cost_30d += cost
        if mo == prev_month:
            model_prev[ev.model_served] += cost
        if mo != cur_month:
            continue
        # ---- month to date
        model_mtd[(ev.model_served, prov)] += cost
        calls_mtd += (ev.raw_usage.get("num_model_requests") or 1) if path == "connector" else 1
        tokens_mtd += ev.usage.total_billable_tokens
        if ev.client_disconnected:
            waste_mtd["Abandoned streams"] += cost
        elif ev.finish_reason == "length" or (ev.attempt_number > 1 and ev.app_id == "invoice-extractor"):
            waste_mtd["Truncation re-runs"] += cost
        elif ev.billed_on_failure or ev.attempt_number > 1:
            waste_mtd["Retries and billed failures"] += cost
        elif ev.environment in ("dev", "test"):
            waste_mtd["Non-production"] += cost
        if path == "gateway" and ev.app_id:
            e = eng[ev.app_id]
            e["calls"] += 1
            e["cost"] += cost
            if ev.latency_total_ms is not None:
                e["lat"].append(ev.latency_total_ms)
            e["cache_read"] += ev.usage.input_cache_read or 0
            e["input"] += ev.usage.total_input_tokens
            e["cache_saving"] += rated.realised_cache_saving_reporting
            if is_waste(ev):
                e["waste"] += cost
            if ev.gateway_overhead_ms is not None:
                overhead.append(ev.gateway_overhead_ms)

    months = sorted(month_layers)
    closed_months = [mo for mo in months if mo != cur_month]

    # ---- billed (invoices) and reconciliation
    invoice_by_month: dict[str, Decimal] = defaultdict(Decimal)
    saas_by_month: dict[str, Decimal] = defaultdict(Decimal)
    saas_lines: list[dict[str, Any]] = []
    for mo, accounts in run.ds.invoice_csvs.items():
        for account, text in accounts.items():
            for line in parse_saas_invoice_csv(account, text):
                if account == "pa-saas-tools":
                    saas_by_month[mo] += line.provider_reported_cost
                    if mo == closed_months[-1]:
                        saas_lines.append({"meter": line.model_or_meter, "amount": m(line.provider_reported_cost)})
                else:
                    invoice_by_month[mo] += line.provider_reported_cost
    variances = store.monthly_variances(tid, months=len(closed_months))
    gate = ReconciliationEngine.chargeback_gate_passed(variances)
    recon_rows = store.reconciliations[tid]
    account_label = {a["provider_account_id"]: a["label"] for a in sc["provider_accounts"]}
    recon_month: list[dict[str, Any]] = []
    latest: dict[tuple[str, str, str], Any] = {}
    for r in recon_rows:
        if r.grain == "monthly_invoice":
            latest[(month_of(r.period_end), r.provider_account_id, r.model_or_meter)] = r
    for (mo, account, model), r in sorted(latest.items()):
        recon_month.append(
            {
                "month": mo,
                "account": account_label.get(account, account),
                "meter": model,
                "rated": m(r.rated_cost),
                "billed": m(r.provider_reported_cost),
                "variance": m(r.variance_amount),
                "variance_pct": float(r.variance_pct),
                "cause": r.variance_cause,
                "status": r.status,
            }
        )
    recon_daily = [
        {
            "day": r.period_start.isoformat(),
            "account": account_label.get(r.provider_account_id, r.provider_account_id),
            "meter": r.model_or_meter,
            "rated": m(r.rated_cost),
            "billed": m(r.provider_reported_cost),
            "variance_pct": float(r.variance_pct),
            "cause": r.variance_cause,
        }
        for r in recon_rows
        if r.grain == "daily_api"
    ]

    # ---- month-to-date, budget and forecast
    mtd = month_layers[cur_month]["effective"]
    forecast = mtd / days_elapsed * days_in_month
    budget_total = sum(Decimal(str(b["monthly_budget"])) for b in bus.values())
    cfo = service.cfo_dashboard(store, run.tenant, as_of)
    totals = cfo["totals"]
    assert abs(totals.effective_cost - mtd) < Decimal("0.000001"), "dashboard KPI must equal the ledger"

    # ---- spend by business unit, team and application
    app_rows = []
    bu_mtd: dict[str, Decimal] = defaultdict(Decimal)
    bu_prev: dict[str, Decimal] = defaultdict(Decimal)
    team_mtd: dict[str, Decimal] = defaultdict(Decimal)
    for app_id, a in apps.items():
        cur = month_app.get((cur_month, app_id), ZERO)
        prev = month_app.get((prev_month, app_id), ZERO)
        bu = teams[a["team_id"]]["bu_id"]
        bu_mtd[bu] += cur
        bu_prev[bu] += prev
        team_mtd[a["team_id"]] += cur
        budget = a.get("monthly_budget")
        app_rows.append(
            {
                "app_id": app_id,
                "name": a["name"],
                "team": teams[a["team_id"]]["name"],
                "bu": bus[bu]["name"],
                "capture": a["capture"],
                "app_type": a["app_type"],
                "mtd": m(cur),
                "forecast": m(cur / days_elapsed * days_in_month),
                "prev_month": m(prev),
                "budget": budget,
                "budget_used_pct": round(float(cur / Decimal(str(budget)) * 100), 1) if budget else None,
                "trend": [m(month_app.get((mo, app_id), ZERO)) for mo in months],
            }
        )
    app_rows.sort(key=lambda r: -r["mtd"])
    unattributed_mtd = month_app.get((cur_month, "unattributed"), ZERO)
    bu_rows = [
        {
            "bu_id": b,
            "name": bus[b]["name"],
            "mtd": m(bu_mtd[b]),
            "forecast": m(bu_mtd[b] / days_elapsed * days_in_month),
            "budget": bus[b]["monthly_budget"],
            "prev_month": m(bu_prev[b]),
            "teams": [{"name": teams[t]["name"], "mtd": m(team_mtd[t])} for t in teams if teams[t]["bu_id"] == b],
        }
        for b in bus
    ]
    bu_rows.sort(key=lambda r: -r["mtd"])

    # ---- unit economics
    units: dict[tuple[str, str], int] = defaultdict(int)
    for o in run.ds.outcomes:
        units[(month_of(date.fromisoformat(o["day"])), o["use_case_id"])] += o["units"]
    unit_rows = []
    for app in sc["applications"]:
        uc = app["use_case"]["id"]
        series = []
        for mo in months:
            cost, n = month_uc.get((mo, uc), ZERO), units.get((mo, uc), 0)
            series.append(round(float(cost / n), 4) if n else None)
        cur_units = units.get((cur_month, uc), 0)
        unit_rows.append(
            {
                "use_case": app["use_case"]["name"],
                "app": app["name"],
                "unit": app["use_case"]["unit"],
                "units_mtd": cur_units,
                "cost_per_unit": series,
                "app_id": uc_app[uc],
            }
        )

    # ---- alerts
    alerts: list[SpendAlert] = list(cfo["alerts"])
    days_all = [start + timedelta(days=i) for i in range((as_of - start).days + 1)]
    for app_id, a in apps.items():
        series_d = [(d, daily_app[app_id].get(d, ZERO)) for d in days_all]
        alerts += evaluate_daily_anomalies(f"application:{app_id}", f"{a['team_id']}@acme.example", series_d)
    alerts += evaluate_daily_anomalies("tenant", ACTORS["cfo"], [(d, daily_total.get(d, ZERO)) for d in days_all])
    for key, cost in sorted(unallocated_keys.items(), key=lambda kv: -kv[1]):
        if cost >= 25:
            alerts.append(
                SpendAlert(
                    "ungoverned_spend",
                    "warning",
                    key,
                    f"Provider key {key.removeprefix('provider-key:')} has ${cost:.2f} of spend this month "
                    "and no owner",
                    cost,
                    ACTORS["finops"],
                )
            )
    over = [r for r in recon_month if r["status"] == "open" and r["cause"] != "not_routed"]
    for r in over:
        alerts.append(
            SpendAlert(
                "reconciliation_variance",
                "warning",
                r["account"],
                f"{r['month']} {r['account']} {r['meter']}: billed ${r['billed']:.2f} vs rated ${r['rated']:.2f} "
                f"({r['variance_pct']}%, {r['cause'].replace('_', ' ')})",
                Decimal(str(abs(r["variance"]))),
                ACTORS["finops"],
            )
        )
    sev = {"critical": 0, "warning": 1, "info": 2}
    alert_rows = [
        {
            "type": a.alert_type,
            "severity": a.severity,
            "scope": a.scope,
            "message": a.message,
            "impact": m(a.dollar_impact),
            "owner": a.owner,
        }
        for a in sorted(alerts, key=lambda a: (sev.get(a.severity, 3), -a.dollar_impact))
    ]

    # ---- savings register
    opps = store.list_opportunities(tid)
    pipeline: dict[str, Decimal] = defaultdict(Decimal)
    opp_rows = []
    for o in opps:
        saving = (
            o.realised_monthly_saving_usd
            if o.status in ("realised", "validated") and o.realised_monthly_saving_usd
            else o.est_monthly_saving_usd
        )
        pipeline[o.status] += saving
        opp_rows.append(
            {
                "lever_id": o.lever_id,
                "lever": o.lever_name,
                "title": o.title,
                "app": apps.get(o.app_id or "", {}).get("name", o.app_id),
                "baseline": m(o.baseline_monthly_usd),
                "monthly": m(saving),
                "annual": m(saving * 12),
                "confidence": o.confidence,
                "effort": o.effort,
                "score": o.priority_score,
                "owner": o.owner,
                "status": o.status,
                "tradeoff": o.quality_tradeoff,
                "rejection_reason": o.rejection_reason,
            }
        )
    status_order = ["identified", "estimated", "approved", "in_progress", "realised", "validated", "rejected"]
    opp_rows.sort(key=lambda r: (status_order.index(r["status"]), -r["score"]))

    # ---- attribution
    methods_cur = month_method[cur_month]
    direct = methods_cur.get("direct_virtual_key", ZERO) + methods_cur.get("provider_key_workspace", ZERO)
    coverage = direct / mtd * 100 if mtd else Decimal(100)
    coverage_trend = []
    for mo in months:
        tot = sum(month_method[mo].values(), ZERO)
        dmo = month_method[mo].get("direct_virtual_key", ZERO) + month_method[mo].get("provider_key_workspace", ZERO)
        coverage_trend.append(round(float(dmo / tot * 100), 2) if tot else None)

    # ---- engineering
    def pct(values: list[int], q: float) -> int | None:
        if not values:
            return None
        values = sorted(values)
        return values[min(len(values) - 1, int(q * len(values)))]

    eng_rows = []
    for app_id, e in sorted(eng.items(), key=lambda kv: -kv[1]["cost"]):
        eng_rows.append(
            {
                "app": apps[app_id]["name"],
                "model": _model_now(apps[app_id]),
                "calls": e["calls"],
                "cost_per_call": round(float(e["cost"] / e["calls"]), 4) if e["calls"] else None,
                "p50_ms": pct(e["lat"], 0.5),
                "p95_ms": pct(e["lat"], 0.95),
                "cache_hit_pct": round(e["cache_read"] / e["input"] * 100, 1) if e["input"] else None,
                "cache_saving": m(e["cache_saving"]),
                "waste": m(e["waste"]),
            }
        )

    # ---- model mix
    model_rows = []
    for (model, prov), cost in sorted(model_mtd.items(), key=lambda kv: -kv[1]):
        model_rows.append(
            {
                "model": model,
                "provider": prov,
                "class": MODEL_CLASS.get(model, "Other"),
                "mtd": m(cost),
                "share_pct": round(float(cost / mtd * 100), 1),
                "prev_month": m(model_prev.get(model, ZERO)),
            }
        )
    frontier_share = sum((c for (mdl, _), c in model_mtd.items() if mdl in FRONTIER), ZERO) / mtd * 100

    # ---- self-hosted economics
    v = sc["price_books"]["vllm"]
    infra = sum((Decimal(x) for x in v["infra_monthly"].values()), ZERO)
    planned = Decimal(v["planned_monthly_tokens"])
    api_alt = Decimal(vllm_tokens_30d) * Decimal("0.30") / Decimal(1_000_000)  # gemini-2.5-flash input list price
    self_hosted = {
        "infra_monthly": m(infra),
        "planned_tokens": int(planned),
        "tokens_30d": vllm_tokens_30d,
        "utilisation_pct": round(float(Decimal(vllm_tokens_30d) / planned * 100), 1),
        "effective_rate_per_1m": float((infra / planned * 1_000_000).quantize(Decimal("0.01"))),
        "rated_30d": m(vllm_cost_30d),
        "api_alternative_30d": m(api_alt),
        "api_alternative_model": "gemini-2.5-flash (input-heavy, list price)",
    }

    # ---- totals and KPIs
    prev = month_layers[prev_month]
    pipeline_open = sum((pipeline[s] for s in ("identified", "estimated", "approved", "in_progress")), ZERO)
    kpis = {
        "mtd_effective": m(mtd),
        "mtd_list": m(month_layers[cur_month]["list"]),
        "forecast_month_end": m(forecast),
        "budget": m(budget_total),
        "forecast_vs_budget_pct": round(float(forecast / budget_total * 100), 1),
        "prev_month_effective": m(prev["effective"]),
        "prev_month_billed": m(invoice_by_month.get(prev_month, ZERO)),
        "prev_month_saas": m(saas_by_month.get(prev_month, ZERO)),
        "effective_discount_pct": round(float((1 - mtd / month_layers[cur_month]["list"]) * 100), 1),
        "attribution_coverage_pct": round(float(coverage), 1),
        "unallocated_mtd": m(methods_cur.get("unallocated_pool", ZERO)),
        "unattributed_mtd": m(unattributed_mtd),
        "variance_last_close_pct": float(variances[-1]) if variances else None,
        "variances": [
            {"month": mo, "pct": float(vv)} for mo, vv in zip(closed_months[-len(variances) :], variances, strict=True)
        ],
        "chargeback_gate_passed": gate,
        "pipeline_open_monthly": m(pipeline_open),
        "pipeline_validated_monthly": m(pipeline.get("validated", ZERO) + pipeline.get("realised", ZERO)),
        "cache_saving_mtd": m(month_layers[cur_month]["cache_saving"]),
        "waste_mtd": m(sum(waste_mtd.values(), ZERO)),
        "waste_ratio_pct": round(float(sum(waste_mtd.values(), ZERO) / mtd * 100), 1),
        "frontier_share_pct": round(float(frontier_share), 1),
        "calls_mtd": calls_mtd,
        "tokens_mtd": tokens_mtd,
        "days_elapsed": days_elapsed,
        "days_in_month": days_in_month,
        "gateway_overhead_p50_ms": pct(overhead, 0.5),
        "gateway_overhead_p99_ms": pct(overhead, 0.99),
    }

    monthly = []
    for mo in months:
        lay = month_layers[mo]
        monthly.append(
            {
                "month": mo,
                "closed": mo != cur_month,
                "list": m(lay["list"]),
                "contracted": m(lay["contracted"]),
                "effective": m(lay["effective"]),
                "billed": m(invoice_by_month[mo]) if mo in invoice_by_month else None,
                "saas": m(saas_by_month[mo]) if mo in saas_by_month else None,
                "cache_saving": m(lay["cache_saving"]),
                "waste": m(lay["waste"]),
                "gateway": m(path_month[mo]["gateway"]),
                "connector": m(path_month[mo]["connector"]),
                "methods": {k: m(vv) for k, vv in month_method[mo].items()},
            }
        )

    providers = sorted({p for d in daily_provider.values() for p in d})
    daily = [
        {
            "day": d.isoformat(),
            "total": m(daily_total.get(d, ZERO)),
            **{p: m(daily_provider[d].get(p, ZERO)) for p in providers},
        }
        for d in days_all
    ]

    rr = run.restatement
    return {
        "meta": {
            "org": sc["tenant"]["name"],
            "tenant_id": tid,
            "currency": "USD",
            "as_of": as_of.isoformat(),
            "period_start": start.isoformat(),
            "month": cur_month,
            "prev_month": prev_month,
            "dataset_sha256": run.ds.sha256(),
            "gateway_events": len(run.ds.gateway_events),
            "connector_buckets": sum(1 for e, _ in pairs if e.usage_source == USAGE_SOURCE),
            "ledger_events": len(pairs),
            "generated_at": datetime.now(UTC).replace(microsecond=0).isoformat(),
            "providers": providers,
        },
        "kpis": kpis,
        "monthly": monthly,
        "daily": daily,
        "bu": bu_rows,
        "apps": app_rows,
        "models": model_rows,
        "unit_economics": {"months": months, "rows": unit_rows},
        "attribution": {
            "coverage_trend": coverage_trend,
            "methods_mtd": {k: m(vv) for k, vv in methods_cur.items()},
            "unallocated_keys": [
                {"key": k.removeprefix("provider-key:"), "mtd": m(vv)} for k, vv in unallocated_keys.items()
            ],
        },
        "reconciliation": {"monthly": recon_month, "daily": recon_daily, "saas_lines": saas_lines, "gate": gate},
        "savings": {"rows": opp_rows, "pipeline": {s: m(pipeline.get(s, ZERO)) for s in status_order}},
        "alerts": alert_rows,
        "waste_mtd": {k: m(vv) for k, vv in sorted(waste_mtd.items(), key=lambda kv: -kv[1])},
        "engineering": eng_rows,
        "self_hosted": self_hosted,
        "restatement": {
            "run_id": rr.rating_run_id,
            "events": rr.events_rated,
            "delta": m(rr.restated_delta),
            "period": f"{rr.period_start.date().isoformat()} to "
            f"{(rr.period_end - timedelta(days=1)).date().isoformat()}",
        },
        "data_quality": {
            "untagged_events": flags.get("untagged", 0),
            "unpriced_events": flags.get("unpriced", 0),
            "estimated_events": flags.get("estimated_usage", 0),
            "replay_new_events": run.replay_new_events,
            "connector_runs": len(store.connector_runs[tid]),
        },
        "timeline": run.timeline,
    }


def _model_now(app: dict[str, Any]) -> str:
    return (app.get("model_after") or {}).get("model") or app.get("model", "")


# --------------------------------------------------------------------------- CLI


def render(view: dict[str, Any], out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    data = json.dumps(view, separators=(",", ":"))
    (out_dir / "dashboard_data.json").write_text(json.dumps(view, indent=1), encoding="utf-8")
    html = (
        (HERE / "template.html")
        .read_text(encoding="utf-8")
        .replace("/*__DASHBOARD_DATA__*/null", data.replace("</", "<\\/"))
    )
    target = out_dir / "index.html"
    target.write_text(html, encoding="utf-8")
    return target


def main() -> int:
    t0 = datetime.now(UTC)
    ds = generate()
    run = run_platform(ds)
    view = build_view(run)
    target = render(view, ROOT / "build" / "cfo_dashboard")
    secs = (datetime.now(UTC) - t0).total_seconds()
    k = view["kpis"]
    print(
        f"ledger events {view['meta']['ledger_events']}, MTD ${k['mtd_effective']:,.2f}, "
        f"forecast ${k['forecast_month_end']:,.2f} "
        f"vs budget ${k['budget']:,.2f}, coverage {k['attribution_coverage_pct']}%, gate {k['chargeback_gate_passed']}"
    )
    print(f"{target} ({secs:.0f}s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
