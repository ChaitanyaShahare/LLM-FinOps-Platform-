"""Storage interface for the control plane.

Two implementations share this contract and one test suite:
- ``MemoryStore``: process memory, for tests and the zero-dependency demo.
- ``PostgresStore``: PostgreSQL (with or without TimescaleDB); every call runs in a
  transaction scoped to one tenant, so row-level security applies.

Every method that touches tenant data takes ``tenant_id`` explicitly.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Protocol

from app.allocation.engine import AllocationRegistry
from app.keyring import TenantKey, TenantSecret
from app.metering.normalizer import NormalizedUsageEvent
from app.optimisation.detectors import SavingsOpportunity
from app.rating.engine import FXRate, PriceBook, RatedUsage
from app.reconciliation.engine import ProviderAggregateCost, ReconciliationResult

TENANT_STATUSES = ("active", "suspended", "offboarded", "erased")
INGEST_RUN_ID = "ingest"


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def new_secret(prefix: str) -> str:
    """A new random key, e.g. ``lfo_ak_<43 url-safe chars>``."""
    return f"{prefix}{secrets.token_urlsafe(32)}"


@dataclass(frozen=True)
class Tenant:
    tenant_id: str
    name: str
    reporting_currency: str = "USD"
    fx_policy: str = "daily"
    home_region: str = "ap-south-1"
    allowed_regions: tuple[str, ...] = ("ap-south-1",)
    status: str = "active"  # active | suspended | offboarded | erased
    require_approval: bool = False  # maker-checker on controlled changes
    created_at: datetime | None = None


@dataclass(frozen=True)
class ApiKey:
    key_id: str
    tenant_id: str
    name: str
    key_prefix: str
    role: str
    status: str
    created_by: str
    created_at: datetime
    expires_at: datetime | None = None
    # The person accountable for the key (e.g. "user:ana@bank.example"); maker-checker
    # compares people, not keys. Keys created before owners were recorded: created_by.
    owner: str | None = None

    @property
    def person(self) -> str:
        return self.owner or self.created_by


@dataclass(frozen=True)
class Credential:
    """A gateway virtual key and its policy. Only the key digest is stored."""

    credential_id: str
    tenant_id: str
    app_id: str
    key_sha256: str
    key_prefix: str
    environment: str
    default_use_case_id: str | None = None
    allowed_models: tuple[str, ...] = ()
    allowed_regions: tuple[str, ...] = ()
    home_region: str = "ap-south-1"
    rate_limit_rpm: int = 600
    spend_limit_usd: Decimal | None = None
    status: str = "active"


@dataclass(frozen=True)
class Application:
    tenant_id: str
    app_id: str
    owner_node_id: str
    name: str
    app_type: str = "internal"


@dataclass(frozen=True)
class UseCase:
    tenant_id: str
    use_case_id: str
    app_id: str
    name: str
    unit_of_work: str
    batch_eligible: bool | None = None


@dataclass(frozen=True)
class ProviderAccount:
    tenant_id: str
    provider_account_id: str
    provider: str
    platform: str
    is_default_for_provider: bool = False
    billing_currency: str = "USD"


@dataclass(frozen=True)
class AllocationRule:
    tenant_id: str
    rule_type: str  # provider_key | cloud_resource | service_principal | pct_split
    match_key: str
    org_node_id: str
    weight: Decimal = Decimal("1")


@dataclass(frozen=True)
class Budget:
    budget_id: str
    tenant_id: str
    scope_type: str  # tenant | application | use_case | credential
    scope_id: str
    owner: str
    amount: Decimal
    enforcement_mode: str = "notify"  # notify | throttle | block


@dataclass(frozen=True)
class CostSummaryRow:
    """One row of the daily cost aggregate (current ratings only)."""

    day: datetime
    app_id: str | None
    use_case_id: str | None
    provider: str
    platform: str
    model_served: str
    environment: str | None
    provider_account_id: str | None
    reporting_currency: str
    event_count: int
    list_cost: Decimal
    contracted_cost: Decimal
    effective_cost: Decimal
    realised_cache_saving: Decimal
    waste_cost: Decimal
    unpriced_count: int
    fx_missing_count: int


@dataclass(frozen=True)
class RatingRun:
    rating_run_id: str
    tenant_id: str
    reason: str  # ingest | rerate
    requested_by: str
    period_start: datetime | None = None
    period_end: datetime | None = None
    as_of_tx_time: datetime | None = None
    events_rated: int = 0
    restated_delta: Decimal = Decimal("0")


@dataclass(frozen=True)
class AuditEntry:
    tenant_id: str
    actor: str
    action: str
    resource_type: str
    resource_id: str
    details: dict[str, object] = field(default_factory=dict)
    created_at: datetime | None = None
    # Set by the store when the entry joins the tenant's hash chain.
    seq: int | None = None
    prev_hash: str | None = None
    entry_hash: str | None = None


@dataclass(frozen=True)
class CustomRole:
    tenant_id: str
    name: str
    permissions: tuple[str, ...]
    description: str = ""


@dataclass(frozen=True)
class TenantIdp:
    """A tenant's own OpenID Connect identity provider."""

    tenant_id: str
    issuer: str
    audience: str  # the client ID the tokens are issued to
    jwks_url: str | None = None
    role_claim: str = "groups"
    role_map: dict[str, str] = field(default_factory=dict)  # group -> role
    default_role: str | None = None
    enabled: bool = True


@dataclass(frozen=True)
class ScimUser:
    tenant_id: str
    user_id: str
    user_name: str
    external_id: str | None = None
    display_name: str | None = None
    given_name: str | None = None
    family_name: str | None = None
    emails: tuple[str, ...] = ()
    active: bool = True
    created_at: datetime | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True)
class ScimGroup:
    tenant_id: str
    group_id: str
    display_name: str
    external_id: str | None = None
    members: tuple[str, ...] = ()  # user IDs
    created_at: datetime | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True)
class ChangeRequest:
    """A controlled change waiting for a second person (maker-checker)."""

    tenant_id: str
    request_id: str
    kind: str  # price_book.publish | allocation_rules.replace | optimisation.validate | tenant.settings
    summary: str
    payload: dict[str, Any]  # JSON object, shaped by ``kind``
    requested_by: str
    requested_at: datetime
    status: str = "pending"  # pending | approving | approved | rejected | withdrawn | expired | failed
    decided_by: str | None = None
    decided_at: datetime | None = None
    decision_reason: str | None = None
    # The people behind the credentials (see ApiKey.person); None on older requests.
    requested_by_person: str | None = None
    decided_by_person: str | None = None

    @property
    def requester(self) -> str:
        return self.requested_by_person or self.requested_by


@dataclass(frozen=True)
class ConnectorRun:
    run_id: str
    tenant_id: str
    source: str
    provider_account_id: str | None
    window_start: datetime
    window_end: datetime
    status: str = "running"
    row_count: int = 0
    error_message: str | None = None


def is_waste(event: NormalizedUsageEvent) -> bool:
    """Spend the waste-ratio KPI counts: retries, billed failures, abandoned streams and
    non-production traffic."""
    return (
        event.attempt_number > 1
        or event.billed_on_failure
        or event.client_disconnected
        or event.environment in ("dev", "test")
    )


def opportunity_natural_key(opp: SavingsOpportunity) -> str:
    return f"{opp.lever_id}|{opp.app_id or ''}|{opp.use_case_id or ''}"


class Store(Protocol):
    # ---- tenants and reference data
    def ensure_tenant(self, tenant: Tenant) -> None:
        """Create the tenant if it does not exist; never changes an existing one."""
        ...

    def get_tenant(self, tenant_id: str) -> Tenant | None: ...
    def save_tenant(self, tenant: Tenant) -> None:
        """Update an existing tenant's name, regions, status and settings."""
        ...

    def list_tenants(self) -> list[Tenant]:
        """Every tenant (platform operations only)."""
        ...

    def erase_tenant_data(self, tenant_id: str) -> None:
        """Delete an offboarded tenant's data. Keeps the tenant row (marked erased)
        and its audit log."""
        ...

    def price_books(self, tenant_id: str) -> list[PriceBook]: ...
    def save_price_book(self, book: PriceBook) -> None: ...
    def fx_rates(self) -> list[FXRate]: ...
    def save_fx_rate(self, rate: FXRate) -> bool:
        """Record a rate. Rates are immutable: returns False, changing nothing, if one
        already exists for the same date, currency pair and rate type."""
        ...

    def allocation_registry(self, tenant_id: str) -> AllocationRegistry: ...
    def account_by_provider(self, tenant_id: str) -> dict[str, str]: ...
    def batch_eligible_use_cases(self, tenant_id: str) -> set[str] | None: ...
    def budgets(self, tenant_id: str) -> list[Budget]: ...
    def save_budget(self, budget: Budget) -> None: ...
    def save_application(self, application: Application) -> None: ...
    def list_applications(self, tenant_id: str) -> list[Application]: ...
    def save_use_case(self, use_case: UseCase) -> None: ...
    def list_use_cases(self, tenant_id: str) -> list[UseCase]: ...
    def save_provider_account(self, account: ProviderAccount) -> None: ...
    def list_provider_accounts(self, tenant_id: str) -> list[ProviderAccount]: ...
    def replace_allocation_rules(self, tenant_id: str, rules: list[AllocationRule]) -> None: ...

    # ---- authentication
    def create_api_key(
        self,
        tenant_id: str,
        name: str,
        role: str,
        created_by: str,
        raw_key: str | None = None,
        owner: str | None = None,
    ) -> tuple[ApiKey, str]: ...
    def resolve_api_key(self, key_sha256: str) -> ApiKey | None:
        """The active key with this digest, if its tenant is active."""
        ...

    def list_api_keys(self, tenant_id: str) -> list[ApiKey]: ...
    def revoke_api_key(self, tenant_id: str, key_id: str) -> bool: ...
    def revoke_all_api_keys(self, tenant_id: str) -> int: ...
    def create_platform_key(self, name: str, created_by: str, raw_key: str | None = None) -> tuple[ApiKey, str]: ...
    def resolve_platform_key(self, key_sha256: str) -> ApiKey | None: ...

    # ---- roles and identity
    def save_role(self, role: CustomRole) -> None: ...
    def list_roles(self, tenant_id: str) -> list[CustomRole]: ...
    def delete_role(self, tenant_id: str, name: str) -> bool: ...
    def save_idp(self, idp: TenantIdp) -> None:
        """Raises ValueError if another tenant already uses this issuer and audience."""
        ...

    def get_idp(self, tenant_id: str) -> TenantIdp | None: ...
    def find_idp(self, issuer: str, audience: str) -> TenantIdp | None:
        """The enabled IdP of an active tenant with this issuer and audience."""
        ...

    def save_scim_user(self, user: ScimUser) -> None:
        """Insert or replace. Raises ValueError if the userName is taken by another user."""
        ...

    def get_scim_user(self, tenant_id: str, user_id: str) -> ScimUser | None: ...
    def list_scim_users(self, tenant_id: str) -> list[ScimUser]: ...
    def has_scim_users(self, tenant_id: str) -> bool:
        """True once SCIM has provisioned anyone: from then on only provisioned users sign in."""
        ...

    def find_scim_user(self, tenant_id: str, names: set[str], ids: set[str]) -> ScimUser | None:
        """The user whose userName or an email matches one of ``names`` (lower case), or
        whose externalId is one of ``ids``. Indexed lookup, not a scan."""
        ...

    def scim_group_names(self, tenant_id: str, user_id: str) -> list[str]:
        """Display names of the groups the user belongs to."""
        ...

    def delete_scim_user(self, tenant_id: str, user_id: str) -> bool: ...
    def save_scim_group(self, group: ScimGroup) -> None:
        """Insert or replace, including the member list. Raises ValueError if the
        displayName is taken by another group."""
        ...

    def get_scim_group(self, tenant_id: str, group_id: str) -> ScimGroup | None: ...
    def list_scim_groups(self, tenant_id: str) -> list[ScimGroup]: ...
    def delete_scim_group(self, tenant_id: str, group_id: str) -> bool: ...

    # ---- tenant keys and secrets (see app.keyring)
    def active_tenant_key(self, tenant_id: str) -> TenantKey | None: ...
    def save_tenant_key(self, key: TenantKey) -> None: ...
    def tenant_keys(self, tenant_id: str) -> list[TenantKey]: ...
    def destroy_tenant_keys(self, tenant_id: str) -> int: ...
    def put_tenant_secret(self, secret: TenantSecret) -> None: ...
    def get_tenant_secret(self, tenant_id: str, name: str) -> TenantSecret | None: ...
    def list_tenant_secrets(self, tenant_id: str) -> list[TenantSecret]: ...

    # ---- maker-checker
    def save_change_request(self, request: ChangeRequest) -> None:
        """Insert a request, or update one that is still pending or being approved. A
        decided request (approved, rejected, ...) is never overwritten."""
        ...

    def claim_change_request(
        self, tenant_id: str, request_id: str, decided_by: str, decided_by_person: str
    ) -> ChangeRequest | None:
        """Atomically move a pending request to ``approving`` on behalf of a checker and
        return it; None if it is no longer pending (someone else is deciding it)."""
        ...

    def get_change_request(self, tenant_id: str, request_id: str) -> ChangeRequest | None: ...
    def list_change_requests(self, tenant_id: str, status: str | None = None) -> list[ChangeRequest]: ...

    # ---- gateway credentials
    def save_credential(self, credential: Credential) -> None: ...
    def list_credentials(self, tenant_id: str) -> list[Credential]: ...
    def revoke_credential(self, tenant_id: str, credential_id: str) -> bool: ...
    def revoke_all_credentials(self, tenant_id: str) -> int: ...

    # ---- metering and rating
    def ingest(self, event: NormalizedUsageEvent, rated: RatedUsage, provider_account_id: str | None) -> bool:
        """Store a new event and its rating; False (and no change) if already ingested.
        ``provider_account_id`` is the billing account the traffic is attributed to."""
        ...

    def get_ingested(self, tenant_id: str, event_id: str) -> tuple[NormalizedUsageEvent, RatedUsage] | None: ...
    def rated_events(
        self, tenant_id: str, start: datetime, end: datetime, limit: int | None = None
    ) -> list[tuple[NormalizedUsageEvent, RatedUsage]]: ...
    def record_rerate(self, run: RatingRun, rated: list[RatedUsage]) -> None: ...
    def cost_summary(self, tenant_id: str, start: datetime, end: datetime) -> list[CostSummaryRow]: ...

    # ---- optimisation register
    def upsert_opportunities(self, tenant_id: str, opportunities: list[SavingsOpportunity]) -> int: ...
    def list_opportunities(self, tenant_id: str) -> list[SavingsOpportunity]: ...
    def get_opportunity(self, tenant_id: str, opportunity_id: str) -> SavingsOpportunity | None: ...
    def update_opportunity(self, opportunity: SavingsOpportunity) -> None: ...

    # ---- outcomes, invoices, reconciliation, connectors
    def add_outcome(self, tenant_id: str, use_case_id: str, workflow_id: str, outcome: str, units: int) -> int:
        """Record a business outcome; return the units recorded so far for this use case
        and outcome name."""
        ...

    def save_invoice_lines(
        self, tenant_id: str, source: str, lines: list[ProviderAggregateCost], connector_run_id: str | None = None
    ) -> int: ...
    def save_reconciliation(self, tenant_id: str, results: list[ReconciliationResult]) -> None: ...
    def monthly_variances(self, tenant_id: str, months: int = 2) -> list[Decimal]: ...
    def start_connector_run(self, run: ConnectorRun) -> None: ...
    def finish_connector_run(
        self, tenant_id: str, run_id: str, status: str, row_count: int, error: str | None = None
    ) -> None: ...
    def last_connector_success(self, tenant_id: str, source: str, provider_account_id: str) -> datetime | None: ...

    # ---- audit (hash-chained per tenant; see app.audit_chain)
    def audit(self, entry: AuditEntry) -> AuditEntry:
        """Append to the tenant's chain; returns the entry with seq and hashes."""
        ...

    def list_audit(self, tenant_id: str, limit: int = 100) -> list[AuditEntry]:
        """Newest first."""
        ...

    def audit_entries(
        self, tenant_id: str, start: datetime | None = None, end: datetime | None = None
    ) -> list[AuditEntry]:
        """Oldest first, created_at in [start, end)."""
        ...

    def audit_head(self, tenant_id: str) -> tuple[int, str]:
        """(last seq, last hash); (0, GENESIS) for an empty chain."""
        ...
