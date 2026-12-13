"""Request bodies for the control-plane API."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field


class OutcomePayload(BaseModel):
    use_case_id: str
    workflow_id: str
    outcome: str
    units_completed: int = Field(default=1, ge=0)


class TransitionPayload(BaseModel):
    new_status: str
    rejection_reason: str | None = None
    # The measured monthly saving, recorded when an opportunity is marked realised.
    realised_monthly_saving_usd: Decimal | None = Field(default=None, ge=0)


class InvoiceCsvPayload(BaseModel):
    provider_account_id: str
    csv_text: str


class RerateRequest(BaseModel):
    period_start: date
    period_end: date  # inclusive
    as_of: datetime | None = None


class CredentialRequest(BaseModel):
    credential_id: str = Field(min_length=1, max_length=100)
    app_id: str
    environment: Literal["prod", "staging", "dev", "test"]
    default_use_case_id: str | None = None
    allowed_models: list[str] = []
    allowed_regions: list[str] = []
    home_region: str = "ap-south-1"
    rate_limit_rpm: int = Field(default=600, ge=1)
    spend_limit_usd: Decimal | None = Field(default=None, ge=0)  # 0 blocks dev/test, flags prod


class ApplicationRequest(BaseModel):
    owner_node_id: str
    name: str
    app_type: Literal["internal", "third_party_byok", "vendor_embedded"] = "internal"


class UseCaseRequest(BaseModel):
    app_id: str
    name: str
    unit_of_work: str
    batch_eligible: bool | None = None


class ProviderAccountRequest(BaseModel):
    provider: str
    platform: str
    is_default_for_provider: bool = False
    billing_currency: str = Field(default="USD", min_length=3, max_length=3)


class AllocationRuleRequest(BaseModel):
    rule_type: Literal["provider_key", "cloud_resource", "service_principal", "pct_split"]
    match_key: str
    org_node_id: str
    weight: Decimal = Decimal("1")


class BudgetRequest(BaseModel):
    scope_type: Literal["tenant", "application", "use_case", "credential"]
    scope_id: str
    owner: str
    amount: Decimal = Field(gt=0)
    enforcement_mode: Literal["notify", "throttle", "block"] = "notify"
    # Budgets are in the tenant's reporting currency (the currency of the spend counters).
    # Optional: when given it must be that currency, so a USD figure is not mistaken.
    currency: str | None = Field(default=None, min_length=3, max_length=3)


class PriceRateRequest(BaseModel):
    model_version: str
    token_class: Literal[
        "input_uncached",
        "input_cache_read",
        "input_cache_write_5m",
        "input_cache_write_1h",
        "output",
        "audio_input_tokens",
        "audio_output_tokens",
        "web_search_calls",
    ]
    # Defaults to the class's usual unit: per 1M tokens, or per 1k web searches.
    unit: Literal["per_1m_tokens", "per_1k_units", "per_unit"] | None = None
    service_tier: str = "standard"
    region: str = "global"
    list_price: Decimal = Field(ge=0)
    contracted_price: Decimal = Field(ge=0)


class PriceBookRequest(BaseModel):
    price_book_id: str
    version: int = Field(ge=1)
    provider: str
    platform: str
    pricing_currency: str = Field(default="USD", min_length=3, max_length=3)
    effective_from: datetime
    effective_to: datetime = datetime(9999, 12, 31, tzinfo=UTC)
    rates: list[PriceRateRequest] = Field(min_length=1)


class FxRateRequest(BaseModel):
    rate_date: date
    from_currency: str = Field(min_length=3, max_length=3)
    to_currency: str = Field(min_length=3, max_length=3)
    rate_type: Literal["daily", "month_end", "budget"] = "daily"
    rate: Decimal = Field(gt=0)


class ApiKeyCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    role: str = Field(min_length=2, max_length=40)


class DecisionPayload(BaseModel):
    reason: str | None = Field(default=None, max_length=1000)


class TenantSettingsRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    require_approval: bool | None = None
    home_region: str | None = None
    allowed_regions: list[str] | None = None
    # The "version" from GET /v1/admin/settings; refused with 409 if the settings changed since.
    base_version: str | None = None


class TenantCreateRequest(BaseModel):
    tenant_id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{2,62}$")
    name: str = Field(min_length=1, max_length=200)
    reporting_currency: str = Field(default="USD", min_length=3, max_length=3)
    home_region: str = "ap-south-1"
    allowed_regions: list[str] = ["ap-south-1"]
    require_approval: bool = True
    admin_key_name: str = "initial-admin"
    # The person the first admin key belongs to (their sign-in name or email).
    admin_owner: str | None = Field(default=None, min_length=3, max_length=200)


class PlatformApiKeyCreate(BaseModel):
    """A tenant API key issued by a platform operator for a named person. This is how a
    tenant without single sign-on gets keys for two different people (maker-checker)."""

    name: str = Field(min_length=1, max_length=100)
    role: str = Field(min_length=2, max_length=40)
    owner: str = Field(min_length=3, max_length=200)


class EraseRequest(BaseModel):
    confirm_tenant_id: str


class IdpRequest(BaseModel):
    issuer: str = Field(pattern=r"^https://")
    client_id: str = Field(min_length=1)
    jwks_url: str | None = Field(default=None, pattern=r"^https://")
    role_claim: str = "groups"
    role_map: dict[str, str] = {}
    default_role: str | None = None
    enabled: bool = True


class RoleRequest(BaseModel):
    permissions: list[str]
    description: str = Field(default="", max_length=500)


class UsageMappingModel(BaseModel):
    app_id: str = Field(min_length=1)
    use_case_id: str | None = None
    environment: str | None = None


class ConnectorSecretRequest(BaseModel):
    admin_key: str = Field(min_length=10)
    provider_account_id: str = Field(min_length=1)
    # Connectors-first mode: also record the provider's usage report as usage. Only for
    # accounts the gateway does not route (the worker refuses the gateway's account).
    ingest_usage: bool = False
    # Provider API key, project or workspace id -> owning application.
    usage_mappings: dict[str, UsageMappingModel] = Field(default_factory=dict)
