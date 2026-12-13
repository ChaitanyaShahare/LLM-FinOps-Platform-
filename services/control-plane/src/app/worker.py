"""Scheduled jobs: provider usage pulls (connectors-first mode), provider cost pulls
with daily reconciliation, and the savings detectors. Run as its own process next to the API:

    python -m app.worker            # loop forever
    python -m app.worker --once     # run every job once and exit (cron, tests)

Every active tenant is processed. A tenant's connectors come from its encrypted
connector secrets (``PUT /v1/admin/connectors/{source}``); for the deployment's
default tenant they can also come from the environment, an admin key plus the
provider account it bills to:
    ANTHROPIC_ADMIN_KEY + ANTHROPIC_COST_ACCOUNT_ID
    OPENAI_ADMIN_KEY    + OPENAI_COST_ACCOUNT_ID
Connectors-first mode (no gateway in front of an account) also pulls the provider's
usage report and records it as usage: set ``ingest_usage`` and ``usage_mappings`` in
the connector secret, or ANTHROPIC_USAGE_INGEST / OPENAI_USAGE_INGEST=true and
USAGE_KEY_MAPPINGS='{"<api key, project or workspace id>": {"app_id": "..."}}'.
Intervals: COST_PULL_INTERVAL_SECONDS (default 6 h), DETECTOR_INTERVAL_SECONDS (24 h).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import secrets
import time
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta

from app import service
from app.config import Settings
from app.connectors.clients import (
    AnthropicCostClient,
    AnthropicUsageClient,
    CostApiClient,
    OpenAICostClient,
    OpenAIUsageClient,
    UsageApiClient,
)
from app.connectors.usage import mappings_from_config
from app.keyring import Keyring, key_service_from_env
from app.pricing.catalogue import default_catalogue
from app.reconciliation.engine import ProviderAggregateCost, ReconciliationResult
from app.store.base import ConnectorRun, Store, Tenant

log = logging.getLogger("worker")

# Days re-read on every pull: providers revise the most recent days.
RESTATEMENT_DAYS = 3
# First pull for a new connector.
BACKFILL_DAYS = 30


def connectors_from_env() -> list[CostApiClient]:
    out: list[CostApiClient] = []
    if os.getenv("ANTHROPIC_ADMIN_KEY") and os.getenv("ANTHROPIC_COST_ACCOUNT_ID"):
        out.append(AnthropicCostClient(os.environ["ANTHROPIC_ADMIN_KEY"], os.environ["ANTHROPIC_COST_ACCOUNT_ID"]))
    if os.getenv("OPENAI_ADMIN_KEY") and os.getenv("OPENAI_COST_ACCOUNT_ID"):
        out.append(OpenAICostClient(os.environ["OPENAI_ADMIN_KEY"], os.environ["OPENAI_COST_ACCOUNT_ID"]))
    return out


CLIENTS: dict[str, type[AnthropicCostClient] | type[OpenAICostClient]] = {
    "anthropic": AnthropicCostClient,
    "openai": OpenAICostClient,
}
USAGE_CLIENTS: dict[str, type[AnthropicUsageClient] | type[OpenAIUsageClient]] = {
    "anthropic": AnthropicUsageClient,
    "openai": OpenAIUsageClient,
}


def _truthy(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes", "on")


def usage_connectors_from_env() -> list[UsageApiClient]:
    """Usage clients for the default tenant, where the environment turns them on."""
    mappings = mappings_from_config(json.loads(os.getenv("USAGE_KEY_MAPPINGS") or "{}"))
    out: list[UsageApiClient] = []
    for source, flag, key, account in (
        ("anthropic", "ANTHROPIC_USAGE_INGEST", "ANTHROPIC_ADMIN_KEY", "ANTHROPIC_COST_ACCOUNT_ID"),
        ("openai", "OPENAI_USAGE_INGEST", "OPENAI_ADMIN_KEY", "OPENAI_COST_ACCOUNT_ID"),
    ):
        if _truthy(flag) and os.getenv(key) and os.getenv(account):
            out.append(USAGE_CLIENTS[source](os.environ[key], os.environ[account], mappings=mappings))
    return out


def usage_connectors_for_tenant(keyring: Keyring, tenant_id: str) -> list[UsageApiClient]:
    """Usage clients from connector secrets that set ``ingest_usage``."""
    out: list[UsageApiClient] = []
    if not keyring.available:
        return out
    for secret in keyring.store.list_tenant_secrets(tenant_id):
        source = secret.name.removeprefix("connector:")
        if not secret.name.startswith("connector:") or source not in USAGE_CLIENTS:
            continue
        value = keyring.get_secret(tenant_id, secret.name)
        if not value:
            continue
        config = json.loads(value)
        if config.get("ingest_usage"):
            out.append(
                USAGE_CLIENTS[source](
                    config["admin_key"],
                    config["provider_account_id"],
                    mappings=mappings_from_config(config.get("usage_mappings")),
                )
            )
    return out


class GatewayRoutedAccountError(RuntimeError):
    """Usage ingestion was asked for an account the gateway routes (double counting)."""


def pull_usage(store: Store, pricing: service.PricingCache, tenant: Tenant, client: UsageApiClient, today: date) -> int:
    """Ingest complete days of the provider's usage report as usage events. Returns
    the number of new events (re-pulled buckets are recognised as duplicates)."""
    gateway_accounts = {
        a.provider_account_id for a in store.list_provider_accounts(tenant.tenant_id) if a.is_default_for_provider
    }
    if client.provider_account_id in gateway_accounts:
        raise GatewayRoutedAccountError(
            f"{client.provider_account_id} is the gateway's default account for {client.provider}; "
            "its usage is already metered by the gateway"
        )
    last = store.last_connector_success(tenant.tenant_id, client.source, client.provider_account_id)
    start = (last.date() - timedelta(days=RESTATEMENT_DAYS)) if last else today - timedelta(days=BACKFILL_DAYS)
    end_exclusive = today  # today is incomplete
    if start >= end_exclusive:
        return 0
    run_id = f"cr-{client.source}-{datetime.now(UTC):%Y%m%d%H%M%S}-{secrets.token_hex(3)}"
    store.start_connector_run(
        ConnectorRun(
            run_id,
            tenant.tenant_id,
            client.source,
            client.provider_account_id,
            datetime.combine(start, datetime.min.time(), UTC),
            datetime.combine(end_exclusive, datetime.min.time(), UTC),
        )
    )
    new = 0
    try:
        for payload in client.fetch_usage(tenant.tenant_id, start, end_exclusive):
            if not service.ingest(store, pricing, tenant, payload).duplicate:
                new += 1
    except Exception as exc:
        store.finish_connector_run(tenant.tenant_id, run_id, "failed", new, f"{type(exc).__name__}: {exc}"[:500])
        raise
    store.finish_connector_run(tenant.tenant_id, run_id, "success", new)
    log.info("%s: %d new usage buckets for %s..%s", client.source, new, start, end_exclusive)
    return new


def connectors_for_tenant(keyring: Keyring, tenant_id: str) -> list[CostApiClient]:
    """The tenant's connectors from its encrypted connector secrets."""
    out: list[CostApiClient] = []
    if not keyring.available:
        return out
    for secret in keyring.store.list_tenant_secrets(tenant_id):
        source = secret.name.removeprefix("connector:")
        if not secret.name.startswith("connector:") or source not in CLIENTS:
            continue
        value = keyring.get_secret(tenant_id, secret.name)
        if value:
            config = json.loads(value)
            out.append(CLIENTS[source](config["admin_key"], config["provider_account_id"]))
    return out


def pull_costs(store: Store, tenant: Tenant, client: CostApiClient, today: date) -> list[ReconciliationResult]:
    """Pull complete days since the last successful run (minus a restatement margin),
    store the lines and reconcile each day against rated usage."""
    last = store.last_connector_success(tenant.tenant_id, client.source, client.provider_account_id)
    start = (last.date() - timedelta(days=RESTATEMENT_DAYS)) if last else today - timedelta(days=BACKFILL_DAYS)
    end_exclusive = today  # today is incomplete
    if start >= end_exclusive:
        return []
    run_id = f"cr-{client.source}-{datetime.now(UTC):%Y%m%d%H%M%S}-{secrets.token_hex(3)}"
    window = (
        datetime.combine(start, datetime.min.time(), UTC),
        datetime.combine(end_exclusive, datetime.min.time(), UTC),
    )
    store.start_connector_run(
        ConnectorRun(run_id, tenant.tenant_id, client.source, client.provider_account_id, window[0], window[1])
    )
    try:
        lines = client.fetch(start, end_exclusive)
        by_day: dict[date, list[ProviderAggregateCost]] = defaultdict(list)
        for line in lines:
            by_day[line.period_start].append(line)
        results: list[ReconciliationResult] = []
        for day in sorted(by_day):
            results += service.reconcile_lines(
                store, tenant.tenant_id, by_day[day], client.source, "daily_api", f"connector:{client.source}", run_id
            )
    except Exception as exc:
        store.finish_connector_run(tenant.tenant_id, run_id, "failed", 0, f"{type(exc).__name__}: {exc}"[:500])
        raise
    store.finish_connector_run(tenant.tenant_id, run_id, "success", len(lines))
    log.info("%s: %d lines for %s..%s, %d reconciled", client.source, len(lines), start, end_exclusive, len(results))
    return results


def pull_all(
    store: Store,
    tenant: Tenant,
    connectors: list[CostApiClient],
    today: date,
    usage_connectors: list[UsageApiClient] | None = None,
    pricing: service.PricingCache | None = None,
) -> dict[str, int]:
    """Pull every connector; a failing one does not stop the others (it is recorded
    as a failed connector run). Usage is pulled first so that the cost pull reconciles
    against it. Returns new usage events or reconciled lines per source, -1 on failure."""
    summary: dict[str, int] = {}
    if usage_connectors:
        pricing = pricing or service.PricingCache(store, default_catalogue())
        for usage_client in usage_connectors:
            try:
                summary[usage_client.source] = pull_usage(store, pricing, tenant, usage_client, today)
            except Exception:  # noqa: BLE001 - recorded on the connector run; keep going
                log.exception("%s pull failed", usage_client.source)
                summary[usage_client.source] = -1
    for client in connectors:
        try:
            summary[client.source] = len(pull_costs(store, tenant, client, today))
        except Exception:  # noqa: BLE001 - recorded on the connector run; keep going
            log.exception("%s pull failed", client.source)
            summary[client.source] = -1
    return summary


def run_once(store: Store, tenant: Tenant, connectors: list[CostApiClient], now: datetime) -> dict[str, int]:
    """Every job once."""
    summary = pull_all(store, tenant, connectors, now.date())
    summary["detectors"] = service.run_detectors(store, tenant, now)
    return summary


def run_all_tenants(
    store: Store,
    keyring: Keyring,
    default_tenant_id: str,
    env_connectors: list[CostApiClient],
    now: datetime,
    pull: bool = True,
    detect: bool = True,
    env_usage_connectors: list[UsageApiClient] | None = None,
) -> dict[str, dict[str, int]]:
    """Run the jobs for every active tenant. One tenant's failure does not stop the
    others."""
    summary: dict[str, dict[str, int]] = {}
    pricing = service.PricingCache(store, default_catalogue()) if pull else None
    for tenant in store.list_tenants():
        if tenant.status != "active":
            continue
        result: dict[str, int] = {}
        try:
            if pull:
                connectors = connectors_for_tenant(keyring, tenant.tenant_id)
                usage = usage_connectors_for_tenant(keyring, tenant.tenant_id)
                if tenant.tenant_id == default_tenant_id:
                    have = {c.source for c in connectors}
                    connectors += [c for c in env_connectors if c.source not in have]
                    have_usage = {c.source for c in usage}
                    usage += [c for c in env_usage_connectors or [] if c.source not in have_usage]
                result.update(pull_all(store, tenant, connectors, now.date(), usage, pricing))
            if detect:
                result["detectors"] = service.run_detectors(store, tenant, now)
        except Exception:  # noqa: BLE001 - keep going for the other tenants
            log.exception("jobs failed for tenant %s", tenant.tenant_id)
            result["error"] = 1
        summary[tenant.tenant_id] = result
    return summary


def _loop(jobs: list[tuple[float, Callable[[], object]]]) -> None:
    due = [0.0] * len(jobs)
    while True:
        now = time.monotonic()
        for i, (interval, job) in enumerate(jobs):
            if now >= due[i]:
                try:
                    job()
                except Exception:  # noqa: BLE001 - keep the worker alive
                    log.exception("job failed")
                due[i] = now + interval
        time.sleep(max(1.0, min(due) - time.monotonic()))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--once", action="store_true", help="run every job once and exit")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

    settings = Settings.from_env()
    if not settings.database_url:
        raise SystemExit("DATABASE_URL is not set; the worker needs the database.")
    from app.store.postgres import PostgresStore  # noqa: PLC0415

    store = PostgresStore(settings.database_url)
    tenant = Tenant(
        settings.default_tenant_id, settings.default_tenant_name, reporting_currency=settings.reporting_currency
    )
    store.ensure_tenant(tenant)
    keyring = Keyring(store, key_service_from_env())
    env_connectors = connectors_from_env()
    env_usage = usage_connectors_from_env()
    log.info(
        "worker started: environment connectors=%s",
        [c.source for c in env_usage] + [c.source for c in env_connectors] or "none",
    )

    def jobs_for(pull: bool, detect: bool) -> dict[str, dict[str, int]]:
        return run_all_tenants(
            store,
            keyring,
            settings.default_tenant_id,
            env_connectors,
            datetime.now(UTC),
            pull=pull,
            detect=detect,
            env_usage_connectors=env_usage,
        )

    if args.once:
        log.info("%s", jobs_for(True, True))
        return 0
    pull_every = float(os.getenv("COST_PULL_INTERVAL_SECONDS", str(6 * 3600)))
    detect_every = float(os.getenv("DETECTOR_INTERVAL_SECONDS", str(24 * 3600)))
    jobs: list[tuple[float, Callable[[], object]]] = [
        (pull_every, lambda: jobs_for(True, False)),
        (detect_every, lambda: jobs_for(False, True)),
    ]
    _loop(jobs)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
