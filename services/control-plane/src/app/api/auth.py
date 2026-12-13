"""Authentication and authorisation.

Credentials, all sent as ``Authorization: Bearer <token>`` (API keys also as
``X-API-Key``):

- **Tenant API keys** for services and scripts: stored as SHA-256 digests; each
  belongs to one tenant and has one role.
- **Platform keys** for the operator of a multi-tenant deployment: they can onboard
  and offboard tenants and nothing else; they cannot read any tenant's data.
- **OpenID Connect ID tokens** for people. The deployment-wide identity provider
  (``OIDC_ISSUER``) serves the default tenant; each tenant can also register its own
  (``PUT /v1/admin/identity-provider``). A token is routed to a tenant by its issuer
  and audience, then verified against that provider's published keys.

A person's roles come from their groups, mapped through the tenant's role map. When
the tenant provisions users with SCIM, SCIM is authoritative: a user who is not
provisioned, or has been deactivated, is refused even with a valid token, and their
groups come from SCIM rather than from the token.

The tenant always comes from the credential, never from the request.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

import jwt
from app.authz import BUILTIN_ROLES, MACHINE_ROLES, PLATFORM_ROLE, permissions_for, person_id
from app.config import OidcSettings
from app.security.urls import UrlPolicy
from app.store.base import Store, TenantIdp, sha256_hex
from fastapi import HTTPException

log = logging.getLogger("control_plane")

# Permissions only the machine roles hold (see app.authz.MACHINE_ROLES).
MACHINE_PERMISSIONS = frozenset().union(*(BUILTIN_ROLES[r] for r in MACHINE_ROLES))
_ROLE_RANK = {"viewer": 1, "auditor": 1, "finance": 2, "admin": 3}
_ALGORITHMS = ["RS256", "RS384", "RS512", "ES256", "ES384", "PS256"]


@dataclass(frozen=True)
class Principal:
    tenant_id: str  # "" for a platform operator
    roles: tuple[str, ...]
    actor: str  # recorded in the audit log
    via: str  # api_key | oidc | platform_key | dev
    permissions: frozenset[str] = field(default_factory=frozenset)
    # The person behind the credential: a signed-in user, or an API key's owner.
    # Maker-checker compares people, so one person's two keys cannot approve each other.
    owner: str | None = None

    @property
    def person(self) -> str:
        return self.owner or self.actor

    @property
    def role(self) -> str:
        """The principal's main role, for display."""
        builtin = [r for r in self.roles if r in _ROLE_RANK]
        if builtin:
            return max(builtin, key=lambda r: _ROLE_RANK[r])
        return self.roles[0] if self.roles else ""

    @property
    def is_platform(self) -> bool:
        return PLATFORM_ROLE in self.roles

    def can(self, permission: str) -> bool:
        return permission in self.permissions


def platform_principal(key_id: str) -> Principal:
    return Principal("", (PLATFORM_ROLE,), f"platform:{key_id}", "platform_key", frozenset({"platform"}))


def custom_roles(store: Store, tenant_id: str) -> dict[str, frozenset[str]]:
    return {r.name: frozenset(r.permissions) for r in store.list_roles(tenant_id)}


def role_permissions(store: Store, tenant_id: str, role: str) -> frozenset[str] | None:
    """The permissions a role grants, or None if the tenant has no such role."""
    if role in BUILTIN_ROLES:
        return BUILTIN_ROLES[role]
    return custom_roles(store, tenant_id).get(role)


def check_can_grant(p: Principal, permissions: frozenset[str] | set[str], what: str) -> None:
    """Nobody grants permissions they do not hold themselves: a key manager cannot
    issue an admin key, a role manager cannot write a role wider than their own.
    The machine permissions (``ingest``, ``scim``) are exempt: people never hold them,
    and issuing gateway and SCIM keys is what key management is for."""
    missing = sorted(set(permissions) - p.permissions - MACHINE_PERMISSIONS)
    if missing:
        raise HTTPException(
            status_code=403, detail=f"You cannot grant {what} with permissions you do not hold: {', '.join(missing)}"
        )


class JwksClient(Protocol):
    def get_signing_key_from_jwt(self, token: str) -> Any: ...


JwksFactory = Callable[[str, str | None], JwksClient]


def default_jwks_factory(
    issuer: str, jwks_url: str | None, check_url: Callable[[str], None] | None = None
) -> JwksClient:
    """A JWKS client for an issuer. ``check_url`` vets every URL fetched for a tenant's
    provider, including the key-set URL found by discovery."""
    if jwks_url is None:
        import httpx  # noqa: PLC0415 - only needed when OIDC is configured

        discovery = f"{issuer.rstrip('/')}/.well-known/openid-configuration"
        if check_url is not None:
            check_url(discovery)
        resp = httpx.get(discovery, timeout=10, follow_redirects=False)
        resp.raise_for_status()
        doc = resp.json()
        if str(doc.get("issuer", "")).rstrip("/") != issuer.rstrip("/"):
            raise ValueError("OIDC discovery document names a different issuer")
        jwks_url = str(doc["jwks_uri"])
    if check_url is not None:
        check_url(jwks_url)
    return jwt.PyJWKClient(jwks_url, cache_keys=True, lifespan=3600)


@dataclass(frozen=True)
class _Provider:
    tenant_id: str | None  # None: the deployment-wide provider (tenant from a claim or the default)
    issuer: str
    audience: str
    jwks_url: str | None
    role_claim: str
    role_map: dict[str, str]
    default_role: str | None
    tenant_claim: str | None = None


class IdpRegistry:
    """Routes ID tokens to the right identity provider and turns them into principals.
    Results are cached for up to 30 seconds (never past the token's expiry), so a
    SCIM deactivation takes effect within 30 seconds."""

    CACHE_SECONDS = 30.0

    def __init__(
        self,
        store: Store,
        deployment: OidcSettings | None,
        default_tenant_id: str,
        jwks_factory: JwksFactory = default_jwks_factory,
        url_policy: UrlPolicy | None = None,
    ) -> None:
        self.store = store
        self.deployment = deployment
        self.default_tenant_id = default_tenant_id
        self.jwks_factory = jwks_factory
        # Tenant-supplied provider URLs are vetted; the operator's own provider is trusted.
        self.url_policy = url_policy or UrlPolicy()
        self._jwks: dict[tuple[str, str | None], JwksClient] = {}
        self._cache: dict[str, tuple[float, Principal]] = {}
        self._lock = threading.Lock()

    def _provider(self, issuer: str, audiences: list[str]) -> _Provider | None:
        d = self.deployment
        if d is not None and issuer == d.issuer and d.audience in audiences:
            return _Provider(
                None, d.issuer, d.audience, d.jwks_url, d.role_claim, d.role_map, d.default_role, d.tenant_claim
            )
        for aud in audiences:
            idp: TenantIdp | None = self.store.find_idp(issuer, aud)
            if idp is not None:
                return _Provider(
                    idp.tenant_id,
                    idp.issuer,
                    idp.audience,
                    idp.jwks_url,
                    idp.role_claim,
                    idp.role_map,
                    idp.default_role,
                )
        return None

    def _client(self, provider: _Provider) -> JwksClient:
        key = (provider.issuer, provider.jwks_url)
        with self._lock:
            client = self._jwks.get(key)
        if client is None:
            if provider.tenant_id is None:
                client = self.jwks_factory(provider.issuer, provider.jwks_url)
            else:
                check = self.url_policy.check
                check(provider.issuer)
                if provider.jwks_url:
                    check(provider.jwks_url)
                if self.jwks_factory is default_jwks_factory:
                    client = default_jwks_factory(provider.issuer, provider.jwks_url, check_url=check)
                else:
                    client = self.jwks_factory(provider.issuer, provider.jwks_url)
            with self._lock:
                self._jwks[key] = client
        return client

    def verify(self, token: str) -> Principal:
        cache_key = hashlib.sha256(token.encode()).hexdigest()
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(cache_key)
            if hit and hit[0] > now:
                return hit[1]
        try:
            unverified = jwt.decode(token, options={"verify_signature": False})
        except jwt.PyJWTError as exc:
            raise HTTPException(status_code=401, detail="Invalid or expired token") from exc
        aud = unverified.get("aud")
        audiences = [aud] if isinstance(aud, str) else [str(a) for a in aud or []]
        provider = self._provider(str(unverified.get("iss", "")), audiences)
        if provider is None:
            raise HTTPException(status_code=401, detail="Token issuer is not registered")
        try:
            key = self._client(provider).get_signing_key_from_jwt(token)
            claims: dict[str, Any] = jwt.decode(
                token,
                key.key,
                algorithms=_ALGORITHMS,
                audience=provider.audience,
                issuer=provider.issuer,
                options={"require": ["exp", "iat", "iss", "aud", "sub"]},
                leeway=30,
            )
        except (jwt.PyJWTError, jwt.PyJWKClientError) as exc:
            raise HTTPException(status_code=401, detail="Invalid or expired token") from exc
        except ValueError as exc:  # the provider's URLs failed the outbound URL policy
            log.warning("Identity provider %s refused: %s", provider.issuer, exc)
            raise HTTPException(status_code=401, detail="The identity provider is not reachable") from exc
        principal = self._principal(provider, claims)
        ttl = min(self.CACHE_SECONDS, max(0.0, float(claims["exp"]) - time.time()))
        with self._lock:
            if len(self._cache) > 10_000:
                self._cache.clear()
            self._cache[cache_key] = (now + ttl, principal)
        return principal

    def _principal(self, provider: _Provider, claims: dict[str, Any]) -> Principal:
        if provider.tenant_id is not None:
            tenant_id = provider.tenant_id
        elif provider.tenant_claim and claims.get(provider.tenant_claim):
            tenant_id = str(claims[provider.tenant_claim])
        else:
            tenant_id = self.default_tenant_id
        actor_name = str(claims.get("email") or claims.get("preferred_username") or claims["sub"])

        groups: list[str]
        if self.store.has_scim_users(tenant_id):
            names = {str(claims[c]).lower() for c in ("email", "preferred_username", "upn") if claims.get(c)}
            ids = {str(claims[c]) for c in ("sub", "oid") if claims.get(c)}
            user = self.store.find_scim_user(tenant_id, names, ids)
            if user is None:
                raise HTTPException(status_code=403, detail="Signed in, but not provisioned for this organisation")
            if not user.active:
                raise HTTPException(status_code=403, detail="This user has been deactivated")
            groups = self.store.scim_group_names(tenant_id, user.user_id)
            actor_name = user.user_name
        else:
            raw = claims.get(provider.role_claim) or []
            groups = [raw] if isinstance(raw, str) else [str(g) for g in raw]

        custom = custom_roles(self.store, tenant_id)
        human = {r for r in BUILTIN_ROLES if r not in MACHINE_ROLES} | set(custom)
        roles = sorted({provider.role_map[g] for g in groups if provider.role_map.get(g) in human})
        if not roles and provider.default_role in human:
            roles = [str(provider.default_role)]
        if not roles:
            raise HTTPException(status_code=403, detail="Signed in, but no role is assigned to this user")
        return Principal(
            tenant_id=tenant_id,
            roles=tuple(roles),
            actor=f"user:{actor_name}",
            via="oidc",
            permissions=permissions_for(roles, custom),
            owner=person_id(actor_name),
        )


def _looks_like_jwt(token: str) -> bool:
    return token.count(".") == 2


def authenticate(
    store: Store,
    idps: IdpRegistry | None,
    authorization: str | None,
    x_api_key: str | None,
) -> Principal:
    token = x_api_key
    if token is None and authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    if not token:
        raise HTTPException(status_code=401, detail="Missing credentials", headers={"WWW-Authenticate": "Bearer"})
    if idps is not None and x_api_key is None and _looks_like_jwt(token):
        return idps.verify(token)
    digest = sha256_hex(token)
    record = store.resolve_api_key(digest)
    if record is not None:
        if record.role in BUILTIN_ROLES:
            perms = BUILTIN_ROLES[record.role]
        else:
            perms = custom_roles(store, record.tenant_id).get(record.role, frozenset())
        return Principal(record.tenant_id, (record.role,), f"key:{record.key_id}", "api_key", perms, record.person)
    platform = store.resolve_platform_key(digest)
    if platform is not None:
        return platform_principal(platform.key_id)
    raise HTTPException(status_code=401, detail="Invalid API key", headers={"WWW-Authenticate": "Bearer"})
