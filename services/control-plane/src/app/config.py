"""Control-plane settings, read once from the environment."""

from __future__ import annotations

import os
from dataclasses import dataclass, field

PLACEHOLDER_SECRETS = {"", "replace_with_internal_service_token", "change_me", "changeme"}


def _flag(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


def _list(name: str, default: str = "") -> list[str]:
    return [v.strip() for v in os.getenv(name, default).split(",") if v.strip()]


def _role_map(raw: str) -> dict[str, str]:
    """``"finops-admins=admin,finance-team=finance"`` -> {group: role}."""
    out = {}
    for pair in raw.split(","):
        if "=" in pair:
            group, role = pair.split("=", 1)
            out[group.strip()] = role.strip()
    return out


@dataclass(frozen=True)
class OidcSettings:
    issuer: str
    audience: str
    jwks_url: str | None = None
    role_claim: str = "groups"
    role_map: dict[str, str] = field(default_factory=dict)
    tenant_claim: str | None = None
    default_role: str | None = None  # role for authenticated users with no mapped group


@dataclass(frozen=True)
class Settings:
    default_tenant_id: str = "org-default"
    default_tenant_name: str = "Default organisation"
    reporting_currency: str = "USD"
    database_url: str | None = None
    demo_data: bool = False
    # Bootstrap keys, registered (as digests) at startup if not already present.
    bootstrap_admin_key: str | None = None
    bootstrap_ingest_key: str | None = None
    # Multi-tenant operation: a platform operator key (onboarding and offboarding only).
    bootstrap_platform_key: str | None = None
    auth_disabled: bool = False
    cors_allow_origins: tuple[str, ...] = ("http://localhost:3000",)
    oidc: OidcSettings | None = None
    valkey_url: str | None = None
    use_price_catalogue: bool = True
    # Hosts a tenant's identity provider may use although they resolve to private
    # addresses (for example an on-premises Keycloak). Everything else must be public.
    oidc_private_hosts: tuple[str, ...] = ()

    @classmethod
    def from_env(cls) -> Settings:
        oidc = None
        if os.getenv("OIDC_ISSUER"):
            oidc = OidcSettings(
                issuer=os.environ["OIDC_ISSUER"].rstrip("/"),
                audience=os.getenv("OIDC_AUDIENCE", "llm-finops"),
                jwks_url=os.getenv("OIDC_JWKS_URL") or None,
                role_claim=os.getenv("OIDC_ROLE_CLAIM", "groups"),
                role_map=_role_map(os.getenv("OIDC_ROLE_MAP", "")),
                tenant_claim=os.getenv("OIDC_TENANT_CLAIM") or None,
                default_role=os.getenv("OIDC_DEFAULT_ROLE") or None,
            )
        return cls(
            default_tenant_id=os.getenv("DEFAULT_TENANT_ID", os.getenv("CONTROL_PLANE_TENANT_ID", "org-default")),
            default_tenant_name=os.getenv("DEFAULT_TENANT_NAME", "Default organisation"),
            reporting_currency=os.getenv("REPORTING_CURRENCY", "USD"),
            database_url=os.getenv("DATABASE_URL") or None,
            demo_data=_flag("CONTROL_PLANE_DEMO_DATA"),
            bootstrap_admin_key=os.getenv("CONTROL_PLANE_API_KEY") or None,
            bootstrap_ingest_key=os.getenv("GATEWAY_INGEST_KEY") or None,
            bootstrap_platform_key=os.getenv("PLATFORM_ADMIN_KEY") or None,
            auth_disabled=_flag("CONTROL_PLANE_AUTH_DISABLED"),
            cors_allow_origins=tuple(_list("CORS_ALLOW_ORIGINS", "http://localhost:3000")),
            oidc=oidc,
            valkey_url=os.getenv("VALKEY_URL") or None,
            use_price_catalogue=_flag("USE_PRICE_CATALOGUE", "true"),
            oidc_private_hosts=tuple(_list("OIDC_PRIVATE_HOSTS")),
        )

    def validate(self) -> None:
        """Refuse to start with placeholder secrets."""
        for name, value in (
            ("CONTROL_PLANE_API_KEY", self.bootstrap_admin_key),
            ("GATEWAY_INGEST_KEY", self.bootstrap_ingest_key),
            ("PLATFORM_ADMIN_KEY", self.bootstrap_platform_key),
        ):
            if value is not None and (value in PLACEHOLDER_SECRETS or len(value) < 24):
                raise RuntimeError(f"{name} is a placeholder or shorter than 24 characters; set a random value.")
        if not self.auth_disabled and not (self.bootstrap_admin_key or self.oidc or self.bootstrap_platform_key):
            raise RuntimeError(
                "No way to sign in: set CONTROL_PLANE_API_KEY (bootstrap admin key) and/or OIDC_ISSUER, "
                "or CONTROL_PLANE_AUTH_DISABLED=true for local development only."
            )
        if self.auth_disabled and self.database_url:
            raise RuntimeError("CONTROL_PLANE_AUTH_DISABLED is for the in-memory demo only, not with DATABASE_URL.")
