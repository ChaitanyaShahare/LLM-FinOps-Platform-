"""Platform operations for a multi-tenant deployment: onboard, suspend, resume,
offboard and erase tenants. Only platform keys (``PLATFORM_ADMIN_KEY`` or keys made
with ``llm-finops create-platform-key``) can call these, and they can call nothing
else: an operator never reads a tenant's data. Every action is written to the
tenant's own audit chain, so the tenant sees what the operator did."""

from __future__ import annotations

import secrets
from dataclasses import replace
from typing import Any

from app.api.auth import Principal, role_permissions
from app.api.context import Ctx
from app.api.models import EraseRequest, PlatformApiKeyCreate, TenantCreateRequest
from app.authz import PLATFORM_ROLE, person_id
from app.keyring import KeyringUnavailableError
from app.store.base import AuditEntry, Tenant
from fastapi import Depends, FastAPI, HTTPException


def tenant_json(t: Tenant) -> dict[str, Any]:
    return {
        "tenant_id": t.tenant_id,
        "name": t.name,
        "status": t.status,
        "reporting_currency": t.reporting_currency,
        "home_region": t.home_region,
        "allowed_regions": list(t.allowed_regions),
        "require_approval": t.require_approval,
        "created_at": t.created_at.isoformat() if t.created_at else None,
    }


def register(app: FastAPI, ctx: Ctx) -> None:
    store, require = ctx.store, ctx.require

    def get(tenant_id: str) -> Tenant:
        t = store.get_tenant(tenant_id)
        if t is None:
            raise HTTPException(status_code=404, detail="Tenant not found")
        return t

    def record(p: Principal, tenant_id: str, action: str, **details: Any) -> None:
        store.audit(AuditEntry(tenant_id, p.actor, action, "tenant", tenant_id, details))

    def set_status(p: Principal, tenant_id: str, status: str, allowed_from: set[str], action: str) -> Tenant:
        t = get(tenant_id)
        if t.status not in allowed_from:
            raise HTTPException(status_code=409, detail=f"Tenant is {t.status}")
        updated = replace(t, status=status)
        store.save_tenant(updated)
        record(p, tenant_id, action, previous_status=t.status)
        return updated

    @app.get("/v1/platform/tenants")
    def list_tenants(p: Principal = Depends(require("platform"))) -> list[dict[str, Any]]:
        return [tenant_json(t) for t in store.list_tenants()]

    @app.post("/v1/platform/tenants", status_code=201)
    def onboard(body: TenantCreateRequest, p: Principal = Depends(require("platform"))) -> dict[str, Any]:
        """Create a tenant with its own data key, hashing salt and a first admin key
        (shown once). The tenant's admin then sets up SSO, SCIM, keys and config."""
        if not ctx.keyring.available:
            raise HTTPException(
                status_code=503, detail="Onboarding needs a tenant key service: set TENANT_KEY_PROVIDER"
            )
        if store.get_tenant(body.tenant_id) is not None:
            raise HTTPException(status_code=409, detail="Tenant exists")
        tenant = Tenant(
            tenant_id=body.tenant_id,
            name=body.name,
            reporting_currency=body.reporting_currency.upper(),
            home_region=body.home_region,
            allowed_regions=tuple(body.allowed_regions),
            require_approval=body.require_approval,
        )
        store.ensure_tenant(tenant)
        try:
            key = ctx.keyring.provision(tenant.tenant_id)
            ctx.keyring.put_secret(tenant.tenant_id, "hash_salt", secrets.token_hex(32), p.actor)
        except (KeyringUnavailableError, OSError, ValueError) as exc:
            raise HTTPException(status_code=503, detail=f"Could not create the tenant's keys: {exc}") from exc
        owner = person_id(body.admin_owner) if body.admin_owner else f"tenant-admin:{tenant.tenant_id}"
        admin, raw = store.create_api_key(
            tenant.tenant_id, body.admin_key_name, "admin", created_by=p.actor, owner=owner
        )
        record(p, tenant.tenant_id, "tenant.onboard", key_provider=key.provider, admin_key_id=admin.key_id)
        return {
            **tenant_json(get(tenant.tenant_id)),
            "admin_api_key": raw,
            "note": "Shown once. Give it to the tenant's administrator over a secure channel.",
        }

    @app.post("/v1/platform/tenants/{tenant_id}/api-keys", status_code=201)
    def issue_key(
        tenant_id: str, body: PlatformApiKeyCreate, p: Principal = Depends(require("platform"))
    ) -> dict[str, Any]:
        """Issue a tenant API key owned by a named person (shown once). Keys a tenant
        creates itself belong to their creator; only an operator, or the person's own
        SSO session, can give a key to a different person."""
        t = get(tenant_id)
        if t.status != "active":
            raise HTTPException(status_code=409, detail=f"Tenant is {t.status}")
        if body.role == PLATFORM_ROLE or role_permissions(store, tenant_id, body.role) is None:
            raise HTTPException(status_code=422, detail=f"Unknown role {body.role!r}")
        key, raw = store.create_api_key(
            tenant_id, body.name, body.role, created_by=p.actor, owner=person_id(body.owner)
        )
        record(p, tenant_id, "api_key.issue", key_id=key.key_id, role=body.role, owner=key.person)
        return {"key_id": key.key_id, "role": key.role, "owner": key.person, "api_key": raw, "note": "Shown once."}

    @app.post("/v1/platform/tenants/{tenant_id}/suspend")
    def suspend(tenant_id: str, p: Principal = Depends(require("platform"))) -> dict[str, Any]:
        """Stop all access (keys, sign-in, gateway credential feed) without changing data."""
        return tenant_json(set_status(p, tenant_id, "suspended", {"active"}, "tenant.suspend"))

    @app.post("/v1/platform/tenants/{tenant_id}/resume")
    def resume(tenant_id: str, p: Principal = Depends(require("platform"))) -> dict[str, Any]:
        return tenant_json(set_status(p, tenant_id, "active", {"suspended"}, "tenant.resume"))

    @app.post("/v1/platform/tenants/{tenant_id}/offboard")
    def offboard(tenant_id: str, p: Principal = Depends(require("platform"))) -> dict[str, Any]:
        """Revoke every API key and gateway credential and close the tenant. Data stays
        until it is erased, so the tenant can still be given an export."""
        if tenant_id == ctx.settings.default_tenant_id:
            raise HTTPException(status_code=409, detail="The deployment's default tenant cannot be offboarded")
        t = set_status(p, tenant_id, "offboarded", {"active", "suspended"}, "tenant.offboard")
        keys = store.revoke_all_api_keys(tenant_id)
        creds = store.revoke_all_credentials(tenant_id)
        record(p, tenant_id, "tenant.revoke_access", api_keys=keys, credentials=creds)
        return {**tenant_json(t), "api_keys_revoked": keys, "credentials_revoked": creds}

    @app.post("/v1/platform/tenants/{tenant_id}/erase")
    def erase(tenant_id: str, body: EraseRequest, p: Principal = Depends(require("platform"))) -> dict[str, Any]:
        """Destroy the tenant's keys (crypto-shredding its secrets) and delete its data.
        The tenant record and its audit log are kept. Cannot be undone."""
        if body.confirm_tenant_id != tenant_id:
            raise HTTPException(status_code=422, detail="confirm_tenant_id must repeat the tenant ID")
        t = get(tenant_id)
        if t.status != "offboarded":
            raise HTTPException(status_code=409, detail="Offboard the tenant before erasing it")
        record(p, tenant_id, "tenant.erase.start")
        destroyed = ctx.keyring.destroy(tenant_id)
        store.erase_tenant_data(tenant_id)
        record(p, tenant_id, "tenant.erase", keys_destroyed=destroyed)
        return {**tenant_json(get(tenant_id)), "keys_destroyed": destroyed}
