"""Operator commands: ``llm-finops <command>`` (or ``python -m app.cli``).

    create-api-key --name NAME --role {admin,finance,viewer,ingest}
    apply-config tenant.yaml     configuration as code (see deploy/tenant.example.yaml)
    seed-demo                    load the demo data set into an empty tenant
    rebuild-spend-counters       recompute this month's budget counters in Valkey from
                                 the database (after a restore, or if Valkey lost data)

All commands use DATABASE_URL and DEFAULT_TENANT_ID, as the API does.
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml

from app.authz import person_id
from app.config import Settings
from app.store.base import AllocationRule, Application, AuditEntry, Budget, ProviderAccount, Store, Tenant, UseCase


def apply_config(store: Store, tenant_id: str, doc: dict[str, Any], actor: str = "cli") -> dict[str, int]:
    """Create or update the configuration in ``doc``. Allocation rules are replaced
    as a set; everything else is upserted by id. Returns counts per section."""
    unknown = set(doc) - {"applications", "use_cases", "provider_accounts", "budgets", "allocation_rules"}
    if unknown:
        raise ValueError(f"unknown sections: {', '.join(sorted(unknown))}")
    counts: dict[str, int] = {}
    for a in doc.get("applications", []):
        store.save_application(
            Application(
                tenant_id, a["app_id"], a["owner_node_id"], a.get("name", a["app_id"]), a.get("app_type", "internal")
            )
        )
    counts["applications"] = len(doc.get("applications", []))
    for u in doc.get("use_cases", []):
        store.save_use_case(
            UseCase(
                tenant_id,
                u["use_case_id"],
                u["app_id"],
                u.get("name", u["use_case_id"]),
                u["unit_of_work"],
                u.get("batch_eligible"),
            )
        )
    counts["use_cases"] = len(doc.get("use_cases", []))
    for p in doc.get("provider_accounts", []):
        store.save_provider_account(
            ProviderAccount(
                tenant_id,
                p["provider_account_id"],
                p["provider"],
                p["platform"],
                bool(p.get("default", False)),
                p.get("billing_currency", "USD"),
            )
        )
    counts["provider_accounts"] = len(doc.get("provider_accounts", []))
    for b in doc.get("budgets", []):
        store.save_budget(
            Budget(
                b["budget_id"],
                tenant_id,
                b["scope_type"],
                b.get("scope_id", tenant_id),
                b["owner"],
                Decimal(str(b["amount"])),
                b.get("enforcement_mode", "notify"),
            )
        )
    counts["budgets"] = len(doc.get("budgets", []))
    if "allocation_rules" in doc:
        rules = [
            AllocationRule(
                tenant_id, r["rule_type"], r["match_key"], r["org_node_id"], Decimal(str(r.get("weight", "1")))
            )
            for r in doc["allocation_rules"]
        ]
        splits: dict[str, Decimal] = {}
        for r in rules:
            if r.rule_type == "pct_split":
                splits[r.match_key] = splits.get(r.match_key, Decimal(0)) + r.weight
        bad = [k for k, total in splits.items() if total != 1]
        if bad:
            raise ValueError(f"split weights must sum to 1 for: {', '.join(bad)}")
        store.replace_allocation_rules(tenant_id, rules)
        counts["allocation_rules"] = len(rules)
    store.audit(AuditEntry(tenant_id, actor, "config.apply", "tenant", tenant_id, dict(counts)))
    return counts


def _store(settings: Settings) -> Store:
    if not settings.database_url:
        raise SystemExit("DATABASE_URL is not set; these commands change the database.")
    from app.store.postgres import PostgresStore  # noqa: PLC0415

    return PostgresStore(settings.database_url)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="llm-finops", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)
    key = sub.add_parser("create-api-key", help="create an API key and print it once")
    key.add_argument("--name", required=True)
    key.add_argument("--role", required=True, choices=["admin", "finance", "viewer", "auditor", "ingest", "scim"])
    key.add_argument(
        "--owner", help="the person the key belongs to (sign-in name or email); maker-checker compares owners"
    )
    plat = sub.add_parser(
        "create-platform-key", help="create a platform operator key (tenant onboarding only) and print it once"
    )
    plat.add_argument("--name", required=True)
    cfg = sub.add_parser("apply-config", help="apply a tenant configuration file")
    cfg.add_argument("file", type=Path)
    sub.add_parser("seed-demo", help="load demo data into an empty tenant")
    sub.add_parser("rebuild-spend-counters", help="recompute this month's budget counters from the database")
    args = parser.parse_args(argv)

    settings = Settings.from_env()
    store = _store(settings)
    tenant = Tenant(
        settings.default_tenant_id, settings.default_tenant_name, reporting_currency=settings.reporting_currency
    )
    store.ensure_tenant(tenant)

    if args.command == "create-api-key":
        owner = person_id(args.owner) if args.owner else None  # default: owned by "cli"
        record, raw = store.create_api_key(tenant.tenant_id, args.name, args.role, created_by="cli", owner=owner)
        store.audit(
            AuditEntry(tenant.tenant_id, "cli", "api_key.create", "api_key", record.key_id, {"role": args.role})
        )
        print(f"key_id={record.key_id} role={record.role}", file=sys.stderr)
        print(raw)  # stdout carries only the secret, for piping into a secret manager
    elif args.command == "create-platform-key":
        record, raw = store.create_platform_key(args.name, "cli")
        print(f"key_id={record.key_id} role=platform_admin", file=sys.stderr)
        print(raw)
    elif args.command == "apply-config":
        doc = yaml.safe_load(args.file.read_text(encoding="utf-8")) or {}
        print(apply_config(store, tenant.tenant_id, doc))
    elif args.command == "seed-demo":
        if store.list_applications(tenant.tenant_id):
            raise SystemExit("The tenant already has applications; seed-demo only loads into an empty tenant.")
        from app.demo import seed_demo  # noqa: PLC0415
        from app.pricing.catalogue import default_catalogue  # noqa: PLC0415
        from app.service import PricingCache  # noqa: PLC0415

        seed_demo(store, tenant, PricingCache(store, default_catalogue()), today=datetime.now(UTC).date())
        print("demo data loaded")
    elif args.command == "rebuild-spend-counters":
        if not settings.valkey_url:
            raise SystemExit("VALKEY_URL is not set.")
        from app.service import month_bounds  # noqa: PLC0415
        from app.spend import ValkeySpendCounters, month_to_date_by_scope  # noqa: PLC0415

        now = datetime.now(UTC)
        start, end = month_bounds(now.date())
        totals = month_to_date_by_scope(store.rated_events(tenant.tenant_id, start, end, limit=10_000_000))
        ValkeySpendCounters.from_url(settings.valkey_url).replace_month(tenant.tenant_id, now.strftime("%Y-%m"), totals)
        print(f"{len(totals)} counters rebuilt for {now:%Y-%m}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
