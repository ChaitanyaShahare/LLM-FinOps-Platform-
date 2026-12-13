"""In-memory store: tests and the zero-dependency demo. Not for production: data is
lost on restart and it serves one process only."""

from __future__ import annotations

import copy
import secrets
import threading
from collections import defaultdict
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

from app.allocation.engine import AllocationRegistry
from app.audit_chain import GENESIS, entry_hash, jsonable
from app.keyring import TenantKey, TenantSecret
from app.metering.normalizer import NormalizedUsageEvent
from app.optimisation.detectors import SavingsOpportunity
from app.rating.engine import FXRate, PriceBook, RatedUsage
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
from app.store.variance import monthly_variance_pcts


class MemoryStore:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.tenants: dict[str, Tenant] = {}
        self.books: dict[str, list[PriceBook]] = defaultdict(list)
        self.fx: list[FXRate] = []
        self.applications: dict[str, dict[str, Application]] = defaultdict(dict)
        self.use_cases: dict[str, dict[str, UseCase]] = defaultdict(dict)
        self.provider_accounts: dict[str, dict[str, ProviderAccount]] = defaultdict(dict)
        self.allocation_rules: dict[str, list[AllocationRule]] = defaultdict(list)
        self.budget_rows: dict[str, list[Budget]] = defaultdict(list)
        self.api_keys: dict[str, tuple[ApiKey, str]] = {}  # key_id -> (record, digest)
        self.credentials: dict[str, dict[str, Credential]] = defaultdict(dict)
        self.events: dict[str, dict[str, NormalizedUsageEvent]] = defaultdict(dict)
        self.current: dict[str, dict[str, RatedUsage]] = defaultdict(dict)
        self.event_accounts: dict[str, dict[str, str | None]] = defaultdict(dict)
        self.rating_history: dict[str, list[RatedUsage]] = defaultdict(list)
        self.rating_runs: dict[str, list[RatingRun]] = defaultdict(list)
        self.opportunities: dict[str, dict[str, SavingsOpportunity]] = defaultdict(dict)
        self.outcomes: dict[str, list[tuple[str, str, str, int]]] = defaultdict(list)
        self.invoice_lines: dict[str, dict[tuple[str, str, object, object, str], ProviderAggregateCost]] = defaultdict(
            dict
        )
        self.reconciliations: dict[str, list[ReconciliationResult]] = defaultdict(list)
        self.connector_runs: dict[str, dict[str, ConnectorRun]] = defaultdict(dict)
        self.audit_log: dict[str, list[AuditEntry]] = defaultdict(list)
        self.platform_keys: dict[str, tuple[ApiKey, str]] = {}
        self.roles: dict[str, dict[str, CustomRole]] = defaultdict(dict)
        self.idps: dict[str, TenantIdp] = {}
        self.scim_users: dict[str, dict[str, ScimUser]] = defaultdict(dict)
        self.scim_groups: dict[str, dict[str, ScimGroup]] = defaultdict(dict)
        self.keys: dict[str, list[TenantKey]] = defaultdict(list)
        self.secrets: dict[str, dict[str, TenantSecret]] = defaultdict(dict)
        self.change_requests: dict[str, dict[str, ChangeRequest]] = defaultdict(dict)

    # ------------------------------------------------------------ tenants & reference data
    def ensure_tenant(self, tenant: Tenant) -> None:
        with self._lock:
            if tenant.tenant_id not in self.tenants:
                self.tenants[tenant.tenant_id] = replace(tenant, created_at=tenant.created_at or datetime.now(UTC))

    def get_tenant(self, tenant_id: str) -> Tenant | None:
        return self.tenants.get(tenant_id)

    def save_tenant(self, tenant: Tenant) -> None:
        with self._lock:
            old = self.tenants.get(tenant.tenant_id)
            if old is not None:
                self.tenants[tenant.tenant_id] = replace(tenant, created_at=old.created_at)

    def list_tenants(self) -> list[Tenant]:
        return sorted(self.tenants.values(), key=lambda t: t.tenant_id)

    def erase_tenant_data(self, tenant_id: str) -> None:
        with self._lock:
            tenant = self.tenants.get(tenant_id)
            if tenant is None or tenant.status != "offboarded":
                raise ValueError(f"tenant {tenant_id} must be offboarded before its data is erased")
            for attr in (
                "books", "applications", "use_cases", "provider_accounts", "allocation_rules", "budget_rows",
                "credentials", "events", "current", "event_accounts", "rating_history", "rating_runs",
                "opportunities", "outcomes", "invoice_lines", "reconciliations", "connector_runs", "roles",
                "scim_users", "scim_groups", "secrets", "change_requests",
            ):  # fmt: skip
                getattr(self, attr).pop(tenant_id, None)
            self.idps.pop(tenant_id, None)
            self.api_keys = {k: v for k, v in self.api_keys.items() if v[0].tenant_id != tenant_id}
            self.tenants[tenant_id] = replace(tenant, status="erased")

    def price_books(self, tenant_id: str) -> list[PriceBook]:
        with self._lock:
            return list(self.books[tenant_id])

    def save_price_book(self, book: PriceBook) -> None:
        with self._lock:
            books = self.books[book.tenant_id]
            books[:] = [b for b in books if (b.price_book_id, b.version) != (book.price_book_id, book.version)]
            books.append(book)

    def fx_rates(self) -> list[FXRate]:
        return list(self.fx)

    def save_fx_rate(self, rate: FXRate) -> bool:
        key = (rate.rate_date, rate.from_currency, rate.to_currency, rate.rate_type)
        with self._lock:
            if any(
                r.fx_rate_id == rate.fx_rate_id or (r.rate_date, r.from_currency, r.to_currency, r.rate_type) == key
                for r in self.fx
            ):
                return False
            self.fx.append(rate)
            return True

    def allocation_registry(self, tenant_id: str) -> AllocationRegistry:
        by_type: dict[str, dict[str, str]] = {"provider_key": {}, "cloud_resource": {}, "service_principal": {}}
        splits: dict[str, list[tuple[str, Decimal]]] = {}
        for r in sorted(self.allocation_rules[tenant_id], key=lambda r: r.org_node_id):
            if r.rule_type == "pct_split":
                splits.setdefault(r.match_key, []).append((r.org_node_id, r.weight))
            else:
                by_type[r.rule_type][r.match_key] = r.org_node_id
        return AllocationRegistry(
            app_to_node={a.app_id: a.owner_node_id for a in self.applications[tenant_id].values()},
            provider_key_to_node=by_type["provider_key"],
            cloud_resource_to_node=by_type["cloud_resource"],
            service_principal_to_node=by_type["service_principal"],
            approved_pct_splits=splits,
        )

    def account_by_provider(self, tenant_id: str) -> dict[str, str]:
        return {
            a.provider: a.provider_account_id
            for a in self.provider_accounts[tenant_id].values()
            if a.is_default_for_provider
        }

    def batch_eligible_use_cases(self, tenant_id: str) -> set[str] | None:
        cases = self.use_cases[tenant_id].values()
        if not cases or all(c.batch_eligible is None for c in cases):
            return None
        return {c.use_case_id for c in cases if c.batch_eligible}

    def budgets(self, tenant_id: str) -> list[Budget]:
        return sorted(self.budget_rows[tenant_id], key=lambda b: b.budget_id)

    def save_budget(self, budget: Budget) -> None:
        with self._lock:
            rows = [b for b in self.budget_rows[budget.tenant_id] if b.budget_id != budget.budget_id]
            self.budget_rows[budget.tenant_id] = [*rows, budget]

    def save_application(self, application: Application) -> None:
        with self._lock:
            self.applications[application.tenant_id][application.app_id] = application

    def list_applications(self, tenant_id: str) -> list[Application]:
        return sorted(self.applications[tenant_id].values(), key=lambda a: a.app_id)

    def save_use_case(self, use_case: UseCase) -> None:
        with self._lock:
            self.use_cases[use_case.tenant_id][use_case.use_case_id] = use_case

    def list_use_cases(self, tenant_id: str) -> list[UseCase]:
        return sorted(self.use_cases[tenant_id].values(), key=lambda u: u.use_case_id)

    def save_provider_account(self, account: ProviderAccount) -> None:
        with self._lock:
            accounts = self.provider_accounts[account.tenant_id]
            if account.is_default_for_provider:
                for key, other in list(accounts.items()):
                    if other.provider == account.provider and other.is_default_for_provider:
                        accounts[key] = replace(other, is_default_for_provider=False)
            accounts[account.provider_account_id] = account

    def list_provider_accounts(self, tenant_id: str) -> list[ProviderAccount]:
        return sorted(self.provider_accounts[tenant_id].values(), key=lambda a: a.provider_account_id)

    def replace_allocation_rules(self, tenant_id: str, rules: list[AllocationRule]) -> None:
        with self._lock:
            self.allocation_rules[tenant_id] = list(rules)

    # ------------------------------------------------------------ authentication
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
        record = ApiKey(
            key_id=f"ak-{secrets.token_hex(6)}",
            tenant_id=tenant_id,
            name=name,
            key_prefix=raw[:12],
            role=role,
            status="active",
            created_by=created_by,
            created_at=datetime.now(UTC),
            owner=owner or created_by,
        )
        with self._lock:
            self.api_keys[record.key_id] = (record, sha256_hex(raw))
        return record, raw

    def resolve_api_key(self, key_sha256: str) -> ApiKey | None:
        now = datetime.now(UTC)
        for record, digest in self.api_keys.values():
            tenant = self.tenants.get(record.tenant_id)
            if (
                digest == key_sha256
                and record.status == "active"
                and tenant is not None
                and tenant.status == "active"
                and (record.expires_at is None or record.expires_at > now)
            ):
                return record
        return None

    def list_api_keys(self, tenant_id: str) -> list[ApiKey]:
        return [r for r, _ in self.api_keys.values() if r.tenant_id == tenant_id]

    def revoke_api_key(self, tenant_id: str, key_id: str) -> bool:
        with self._lock:
            found = self.api_keys.get(key_id)
            if not found or found[0].tenant_id != tenant_id:
                return False
            self.api_keys[key_id] = (replace(found[0], status="revoked"), found[1])
            return True

    def revoke_all_api_keys(self, tenant_id: str) -> int:
        with self._lock:
            ids = [k for k, (r, _) in self.api_keys.items() if r.tenant_id == tenant_id and r.status == "active"]
            for k in ids:
                record, digest = self.api_keys[k]
                self.api_keys[k] = (replace(record, status="revoked"), digest)
            return len(ids)

    def create_platform_key(self, name: str, created_by: str, raw_key: str | None = None) -> tuple[ApiKey, str]:
        raw = raw_key or new_secret("lfo_pk_")
        record = ApiKey(
            f"pk-{secrets.token_hex(6)}", "", name, raw[:12], "platform_admin", "active", created_by, datetime.now(UTC)
        )
        with self._lock:
            self.platform_keys[record.key_id] = (record, sha256_hex(raw))
        return record, raw

    def resolve_platform_key(self, key_sha256: str) -> ApiKey | None:
        for record, digest in self.platform_keys.values():
            if digest == key_sha256 and record.status == "active":
                return record
        return None

    # ------------------------------------------------------------ roles & identity
    def save_role(self, role: CustomRole) -> None:
        with self._lock:
            self.roles[role.tenant_id][role.name] = role

    def list_roles(self, tenant_id: str) -> list[CustomRole]:
        return sorted(self.roles[tenant_id].values(), key=lambda r: r.name)

    def delete_role(self, tenant_id: str, name: str) -> bool:
        with self._lock:
            return self.roles[tenant_id].pop(name, None) is not None

    def save_idp(self, idp: TenantIdp) -> None:
        with self._lock:
            for other in self.idps.values():
                if other.tenant_id != idp.tenant_id and (other.issuer, other.audience) == (idp.issuer, idp.audience):
                    raise ValueError("Another tenant already uses this issuer and client ID")
            self.idps[idp.tenant_id] = idp

    def get_idp(self, tenant_id: str) -> TenantIdp | None:
        return self.idps.get(tenant_id)

    def find_idp(self, issuer: str, audience: str) -> TenantIdp | None:
        for idp in self.idps.values():
            tenant = self.tenants.get(idp.tenant_id)
            if (
                (idp.issuer, idp.audience) == (issuer, audience)
                and idp.enabled
                and tenant
                and tenant.status == "active"
            ):
                return idp
        return None

    def save_scim_user(self, user: ScimUser) -> None:
        with self._lock:
            users = self.scim_users[user.tenant_id]
            for other in users.values():
                if other.user_id != user.user_id and other.user_name.lower() == user.user_name.lower():
                    raise ValueError("userName is already in use")
            now = datetime.now(UTC)
            old = users.get(user.user_id)
            users[user.user_id] = replace(user, created_at=old.created_at if old else now, updated_at=now)

    def get_scim_user(self, tenant_id: str, user_id: str) -> ScimUser | None:
        return self.scim_users[tenant_id].get(user_id)

    def list_scim_users(self, tenant_id: str) -> list[ScimUser]:
        return list(self.scim_users[tenant_id].values())

    def has_scim_users(self, tenant_id: str) -> bool:
        return bool(self.scim_users[tenant_id])

    def find_scim_user(self, tenant_id: str, names: set[str], ids: set[str]) -> ScimUser | None:
        for u in self.list_scim_users(tenant_id):
            if u.user_name.lower() in names or (u.external_id and u.external_id in ids):
                return u
        for u in self.list_scim_users(tenant_id):
            if names & {e.lower() for e in u.emails}:
                return u
        return None

    def scim_group_names(self, tenant_id: str, user_id: str) -> list[str]:
        return sorted(g.display_name for g in self.list_scim_groups(tenant_id) if user_id in g.members)

    def delete_scim_user(self, tenant_id: str, user_id: str) -> bool:
        with self._lock:
            if self.scim_users[tenant_id].pop(user_id, None) is None:
                return False
            for gid, g in self.scim_groups[tenant_id].items():
                if user_id in g.members:
                    self.scim_groups[tenant_id][gid] = replace(g, members=tuple(m for m in g.members if m != user_id))
            return True

    def save_scim_group(self, group: ScimGroup) -> None:
        with self._lock:
            groups = self.scim_groups[group.tenant_id]
            for other in groups.values():
                if other.group_id != group.group_id and other.display_name.lower() == group.display_name.lower():
                    raise ValueError("displayName is already in use")
            users = self.scim_users[group.tenant_id]
            members = tuple(sorted(m for m in dict.fromkeys(group.members) if m in users))
            now = datetime.now(UTC)
            old = groups.get(group.group_id)
            groups[group.group_id] = replace(
                group, members=members, created_at=old.created_at if old else now, updated_at=now
            )

    def get_scim_group(self, tenant_id: str, group_id: str) -> ScimGroup | None:
        return self.scim_groups[tenant_id].get(group_id)

    def list_scim_groups(self, tenant_id: str) -> list[ScimGroup]:
        return list(self.scim_groups[tenant_id].values())

    def delete_scim_group(self, tenant_id: str, group_id: str) -> bool:
        with self._lock:
            return self.scim_groups[tenant_id].pop(group_id, None) is not None

    # ------------------------------------------------------------ tenant keys & secrets
    def active_tenant_key(self, tenant_id: str) -> TenantKey | None:
        active = [k for k in self.keys[tenant_id] if k.status == "active"]
        return max(active, key=lambda k: k.key_version) if active else None

    def save_tenant_key(self, key: TenantKey) -> None:
        with self._lock:
            if any(k.key_version == key.key_version for k in self.keys[key.tenant_id]):
                raise ValueError("key version exists")
            self.keys[key.tenant_id].append(replace(key, created_at=key.created_at or datetime.now(UTC)))

    def tenant_keys(self, tenant_id: str) -> list[TenantKey]:
        return sorted(self.keys[tenant_id], key=lambda k: k.key_version)

    def destroy_tenant_keys(self, tenant_id: str) -> int:
        with self._lock:
            n = sum(1 for k in self.keys[tenant_id] if k.status == "active")
            self.keys[tenant_id] = [replace(k, wrapped_dek=None, status="destroyed") for k in self.keys[tenant_id]]
            return n

    def put_tenant_secret(self, secret: TenantSecret) -> None:
        with self._lock:
            self.secrets[secret.tenant_id][secret.name] = secret

    def get_tenant_secret(self, tenant_id: str, name: str) -> TenantSecret | None:
        return self.secrets[tenant_id].get(name)

    def list_tenant_secrets(self, tenant_id: str) -> list[TenantSecret]:
        return sorted(self.secrets[tenant_id].values(), key=lambda s: s.name)

    # ------------------------------------------------------------ maker-checker
    def save_change_request(self, request: ChangeRequest) -> None:
        if request.status in ("approved", "rejected") and (
            request.decided_by == request.requested_by
            or (request.decided_by_person or request.decided_by) == request.requester
        ):
            raise ValueError("The person who requested a change cannot decide it")
        with self._lock:
            existing = self.change_requests[request.tenant_id].get(request.request_id)
            if existing is not None and existing.status not in ("pending", "approving"):
                return  # decided requests are final, as in the database
            self.change_requests[request.tenant_id][request.request_id] = replace(
                request, payload=jsonable(request.payload)
            )

    def claim_change_request(
        self, tenant_id: str, request_id: str, decided_by: str, decided_by_person: str
    ) -> ChangeRequest | None:
        with self._lock:
            existing = self.change_requests[tenant_id].get(request_id)
            if existing is None or existing.status != "pending":
                return None
            claimed = replace(existing, status="approving", decided_by=decided_by, decided_by_person=decided_by_person)
            self.change_requests[tenant_id][request_id] = claimed
            return claimed

    def get_change_request(self, tenant_id: str, request_id: str) -> ChangeRequest | None:
        return self.change_requests[tenant_id].get(request_id)

    def list_change_requests(self, tenant_id: str, status: str | None = None) -> list[ChangeRequest]:
        found = [r for r in self.change_requests[tenant_id].values() if status is None or r.status == status]
        return sorted(found, key=lambda r: r.requested_at, reverse=True)

    # ------------------------------------------------------------ gateway credentials
    def save_credential(self, credential: Credential) -> None:
        with self._lock:
            self.credentials[credential.tenant_id][credential.credential_id] = credential

    def list_credentials(self, tenant_id: str) -> list[Credential]:
        return list(self.credentials[tenant_id].values())

    def revoke_credential(self, tenant_id: str, credential_id: str) -> bool:
        with self._lock:
            cred = self.credentials[tenant_id].get(credential_id)
            if cred is None:
                return False
            self.credentials[tenant_id][credential_id] = replace(cred, status="revoked")
            return True

    def revoke_all_credentials(self, tenant_id: str) -> int:
        with self._lock:
            active = [c for c in self.credentials[tenant_id].values() if c.status == "active"]
            for c in active:
                self.credentials[tenant_id][c.credential_id] = replace(c, status="revoked")
            return len(active)

    # ------------------------------------------------------------ metering & rating
    def ingest(self, event: NormalizedUsageEvent, rated: RatedUsage, provider_account_id: str | None) -> bool:
        with self._lock:
            if event.event_id in self.events[event.tenant_id]:
                return False
            self.events[event.tenant_id][event.event_id] = event
            self.event_accounts[event.tenant_id][event.event_id] = provider_account_id
            self.current[event.tenant_id][event.event_id] = rated
            self.rating_history[event.tenant_id].append(rated)
            return True

    def get_ingested(self, tenant_id: str, event_id: str) -> tuple[NormalizedUsageEvent, RatedUsage] | None:
        ev = self.events[tenant_id].get(event_id)
        return (ev, self.current[tenant_id][event_id]) if ev else None

    def rated_events(
        self, tenant_id: str, start: datetime, end: datetime, limit: int | None = None
    ) -> list[tuple[NormalizedUsageEvent, RatedUsage]]:
        with self._lock:
            rows = sorted(
                (
                    (e, self.current[tenant_id][e.event_id])
                    for e in self.events[tenant_id].values()
                    if start <= e.ts_start < end
                ),
                key=lambda pair: (pair[0].ts_start, pair[0].event_id),
            )
        return rows[:limit] if limit is not None else rows

    def record_rerate(self, run: RatingRun, rated: list[RatedUsage]) -> None:
        with self._lock:
            for r in rated:
                if r.event_id in self.current[run.tenant_id]:
                    self.current[run.tenant_id][r.event_id] = r
                    self.rating_history[run.tenant_id].append(r)
            self.rating_runs[run.tenant_id].append(run)

    def cost_summary(self, tenant_id: str, start: datetime, end: datetime) -> list[CostSummaryRow]:
        GroupKey = tuple[datetime, str | None, str | None, str, str, str, str | None, str | None, str]
        groups: dict[GroupKey, list[tuple[NormalizedUsageEvent, RatedUsage]]] = defaultdict(list)
        for ev, rated in self.rated_events(tenant_id, start, end):
            day = datetime(ev.ts_start.year, ev.ts_start.month, ev.ts_start.day, tzinfo=UTC)
            key = (
                day, ev.app_id, ev.use_case_id, ev.provider, ev.platform, ev.model_served,
                ev.environment, self.event_accounts[tenant_id].get(ev.event_id), rated.reporting_currency,
            )  # fmt: skip
            groups[key].append((ev, rated))
        out = []
        zero = Decimal("0")
        for key, pairs in groups.items():
            day, app_id, use_case_id, provider, platform, model, env, account, ccy = key
            out.append(
                CostSummaryRow(
                    day=day,
                    app_id=app_id,
                    use_case_id=use_case_id,
                    provider=provider,
                    platform=platform,
                    model_served=model,
                    environment=env,
                    provider_account_id=account,
                    reporting_currency=ccy,
                    event_count=len(pairs),
                    list_cost=sum((r.list_cost_reporting for _, r in pairs), zero),
                    contracted_cost=sum((r.contracted_cost_reporting for _, r in pairs), zero),
                    effective_cost=sum((r.effective_cost_reporting for _, r in pairs), zero),
                    realised_cache_saving=sum((r.realised_cache_saving_reporting for _, r in pairs), zero),
                    waste_cost=sum((r.effective_cost_reporting for e, r in pairs if is_waste(e)), zero),
                    unpriced_count=sum(1 for _, r in pairs if r.is_unpriced),
                    fx_missing_count=sum(1 for _, r in pairs if r.fx_missing),
                )
            )
        return out

    # ------------------------------------------------------------ optimisation register
    def upsert_opportunities(self, tenant_id: str, opportunities: list[SavingsOpportunity]) -> int:
        changed = 0
        with self._lock:
            by_key = {opportunity_natural_key(o): o for o in self.opportunities[tenant_id].values()}
            for opp in opportunities:
                existing = by_key.get(opportunity_natural_key(opp))
                if existing is None:
                    new = replace(opp, opportunity_id=f"opp-{secrets.token_hex(6)}", tenant_id=tenant_id)
                    self.opportunities[tenant_id][new.opportunity_id] = new
                    changed += 1
                elif existing.status in ("identified", "estimated"):
                    updated = replace(opp, opportunity_id=existing.opportunity_id, status=existing.status)
                    self.opportunities[tenant_id][existing.opportunity_id] = updated
                    changed += 1
        return changed

    def list_opportunities(self, tenant_id: str) -> list[SavingsOpportunity]:
        return sorted(
            (copy.copy(o) for o in self.opportunities[tenant_id].values()),
            key=lambda o: o.priority_score,
            reverse=True,
        )

    def get_opportunity(self, tenant_id: str, opportunity_id: str) -> SavingsOpportunity | None:
        opp = self.opportunities[tenant_id].get(opportunity_id)
        return copy.copy(opp) if opp else None

    def update_opportunity(self, opportunity: SavingsOpportunity) -> None:
        with self._lock:
            self.opportunities[opportunity.tenant_id][opportunity.opportunity_id] = copy.copy(opportunity)

    # ------------------------------------------------------------ outcomes, invoices, connectors
    def add_outcome(self, tenant_id: str, use_case_id: str, workflow_id: str, outcome: str, units: int) -> int:
        with self._lock:
            self.outcomes[tenant_id].append((use_case_id, workflow_id, outcome, units))
            return sum(u for uc, _, o, u in self.outcomes[tenant_id] if uc == use_case_id and o == outcome)

    def save_invoice_lines(
        self, tenant_id: str, source: str, lines: list[ProviderAggregateCost], connector_run_id: str | None = None
    ) -> int:
        with self._lock:
            for line in lines:
                key = (line.provider_account_id, source, line.period_start, line.period_end, line.model_or_meter)
                self.invoice_lines[tenant_id][key] = line
        return len(lines)

    def save_reconciliation(self, tenant_id: str, results: list[ReconciliationResult]) -> None:
        with self._lock:
            self.reconciliations[tenant_id].extend(results)

    def monthly_variances(self, tenant_id: str, months: int = 2) -> list[Decimal]:
        return monthly_variance_pcts(self.reconciliations[tenant_id], months)

    def start_connector_run(self, run: ConnectorRun) -> None:
        with self._lock:
            self.connector_runs[run.tenant_id][run.run_id] = run

    def finish_connector_run(
        self, tenant_id: str, run_id: str, status: str, row_count: int, error: str | None = None
    ) -> None:
        with self._lock:
            run = self.connector_runs[tenant_id][run_id]
            self.connector_runs[tenant_id][run_id] = replace(
                run, status=status, row_count=row_count, error_message=error
            )

    def last_connector_success(self, tenant_id: str, source: str, provider_account_id: str) -> datetime | None:
        ends = [
            r.window_end
            for r in self.connector_runs[tenant_id].values()
            if r.source == source and r.provider_account_id == provider_account_id and r.status == "success"
        ]
        return max(ends) if ends else None

    # ------------------------------------------------------------ audit
    def audit(self, entry: AuditEntry) -> AuditEntry:
        details = jsonable(entry.details)
        with self._lock:
            chain = self.audit_log[entry.tenant_id]
            seq, prev = (chain[-1].seq or 0, chain[-1].entry_hash or GENESIS) if chain else (0, GENESIS)
            created = (entry.created_at or datetime.now(UTC)).astimezone(UTC)
            digest = entry_hash(
                seq=seq + 1,
                tenant_id=entry.tenant_id,
                created_at=created,
                actor=entry.actor,
                action=entry.action,
                resource_type=entry.resource_type,
                resource_id=entry.resource_id,
                details=details,
                prev_hash=prev,
            )
            stored = replace(entry, details=details, created_at=created, seq=seq + 1, prev_hash=prev, entry_hash=digest)
            chain.append(stored)
            return stored

    def list_audit(self, tenant_id: str, limit: int = 100) -> list[AuditEntry]:
        return list(reversed(self.audit_log[tenant_id]))[:limit]

    def audit_entries(
        self, tenant_id: str, start: datetime | None = None, end: datetime | None = None
    ) -> list[AuditEntry]:
        return [
            e
            for e in self.audit_log[tenant_id]
            if e.created_at is not None
            and (start is None or e.created_at >= start)
            and (end is None or e.created_at < end)
        ]

    def audit_head(self, tenant_id: str) -> tuple[int, str]:
        chain = self.audit_log[tenant_id]
        return (chain[-1].seq or 0, chain[-1].entry_hash or GENESIS) if chain else (0, GENESIS)


__all__ = ["INGEST_RUN_ID", "MemoryStore"]
