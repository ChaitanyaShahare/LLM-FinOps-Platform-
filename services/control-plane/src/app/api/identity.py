"""Tenant administration of identity and settings: the tenant's own single sign-on
provider, custom roles, tenant settings (including maker-checker) and encrypted
connector secrets."""

from __future__ import annotations

import json
from typing import Any

from app import approvals
from app.api import governance
from app.api.auth import Principal, check_can_grant, custom_roles
from app.api.context import Ctx
from app.api.models import ConnectorSecretRequest, IdpRequest, RoleRequest, TenantSettingsRequest
from app.authz import BUILTIN_ROLES, MACHINE_ROLES, PERMISSIONS, validate_custom_role
from app.keyring import KeyringUnavailableError
from app.store.base import CustomRole, TenantIdp
from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import JSONResponse

CONNECTOR_SOURCES = ("anthropic", "openai")


def idp_json(i: TenantIdp) -> dict[str, Any]:
    return {
        "issuer": i.issuer,
        "client_id": i.audience,
        "jwks_url": i.jwks_url,
        "role_claim": i.role_claim,
        "role_map": i.role_map,
        "default_role": i.default_role,
        "enabled": i.enabled,
        "redirect_note": "Register <web UI URL>/api/auth/callback as a redirect URI with the provider.",
    }


def register(app: FastAPI, ctx: Ctx) -> None:
    store, require = ctx.store, ctx.require

    def human_roles(tenant_id: str) -> set[str]:
        return {r for r in BUILTIN_ROLES if r not in MACHINE_ROLES} | set(custom_roles(store, tenant_id))

    # ------------------------------------------------------------ roles
    @app.get("/v1/permissions")
    def list_permissions(p: Principal = Depends(require("read"))) -> dict[str, str]:
        return PERMISSIONS

    @app.get("/v1/admin/roles")
    def list_roles(p: Principal = Depends(require("roles:manage"))) -> list[dict[str, Any]]:
        out = [{"name": n, "builtin": True, "permissions": sorted(v)} for n, v in BUILTIN_ROLES.items()]
        out += [
            {"name": r.name, "builtin": False, "permissions": sorted(r.permissions), "description": r.description}
            for r in store.list_roles(p.tenant_id)
        ]
        return out

    @app.put("/v1/admin/roles/{name}")
    def put_role(name: str, body: RoleRequest, p: Principal = Depends(require("roles:manage"))) -> dict[str, Any]:
        try:
            validate_custom_role(name, body.permissions)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        check_can_grant(p, set(body.permissions), f"role {name!r}")
        store.save_role(CustomRole(p.tenant_id, name, tuple(sorted(set(body.permissions))), body.description))
        ctx.audit(p, "role.save", "role", name, permissions=sorted(set(body.permissions)))
        return {"name": name, "permissions": sorted(set(body.permissions))}

    @app.delete("/v1/admin/roles/{name}")
    def delete_role(name: str, p: Principal = Depends(require("roles:manage"))) -> dict[str, str]:
        in_use = [k.key_id for k in store.list_api_keys(p.tenant_id) if k.role == name and k.status == "active"]
        idp = store.get_idp(p.tenant_id)
        if in_use or (idp and (name in idp.role_map.values() or idp.default_role == name)):
            raise HTTPException(status_code=409, detail="The role is used by an API key or the SSO role map")
        if not store.delete_role(p.tenant_id, name):
            raise HTTPException(status_code=404, detail="Role not found")
        ctx.audit(p, "role.delete", "role", name)
        return {"name": name, "status": "deleted"}

    # ------------------------------------------------------------ single sign-on
    @app.get("/v1/admin/identity-provider")
    def get_idp(p: Principal = Depends(require("identity:manage"))) -> dict[str, Any] | None:
        idp = store.get_idp(p.tenant_id)
        return idp_json(idp) if idp else None

    @app.put("/v1/admin/identity-provider")
    def put_idp(body: IdpRequest, p: Principal = Depends(require("identity:manage"))) -> dict[str, Any]:
        allowed = human_roles(p.tenant_id)
        bad = sorted({r for r in body.role_map.values() if r not in allowed})
        if bad or (body.default_role and body.default_role not in allowed):
            raise HTTPException(status_code=422, detail=f"Unknown roles: {', '.join(bad or [str(body.default_role)])}")
        custom = custom_roles(store, p.tenant_id)
        for role in {*body.role_map.values(), *([body.default_role] if body.default_role else [])}:
            check_can_grant(p, BUILTIN_ROLES.get(role) or custom.get(role) or frozenset(), f"role {role!r} through SSO")
        try:
            ctx.idps.url_policy.check(body.issuer)
            if body.jwks_url:
                ctx.idps.url_policy.check(body.jwks_url)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=f"Identity provider URL refused: {exc}") from exc
        idp = TenantIdp(
            tenant_id=p.tenant_id,
            issuer=body.issuer.rstrip("/"),
            audience=body.client_id,
            jwks_url=body.jwks_url,
            role_claim=body.role_claim,
            role_map=body.role_map,
            default_role=body.default_role,
            enabled=body.enabled,
        )
        try:
            store.save_idp(idp)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        ctx.audit(p, "identity_provider.save", "tenant", p.tenant_id, issuer=idp.issuer, client_id=idp.audience,
                  role_map=idp.role_map, enabled=idp.enabled)  # fmt: skip
        return idp_json(idp)

    @app.get("/v1/public/tenants/{tenant_id}/sign-in")
    def sign_in_config(tenant_id: str) -> dict[str, Any]:
        """Public: where the web UI sends a member of this organisation to sign in.
        Reveals only the issuer and client ID, which the provider shows publicly too."""
        tenant = store.get_tenant(tenant_id)
        idp = store.get_idp(tenant_id) if tenant and tenant.status == "active" else None
        if idp is None or not idp.enabled:
            raise HTTPException(status_code=404, detail="No single sign-on for this organisation")
        return {"tenant_id": tenant_id, "issuer": idp.issuer, "client_id": idp.audience}

    # ------------------------------------------------------------ settings
    @app.get("/v1/admin/settings")
    def get_settings(p: Principal = Depends(require("read"))) -> dict[str, Any]:
        t = ctx.tenant_of(p)
        return {
            "tenant_id": t.tenant_id,
            "name": t.name,
            "require_approval": t.require_approval,
            "home_region": t.home_region,
            "allowed_regions": list(t.allowed_regions),
            "reporting_currency": t.reporting_currency,
            "version": approvals.settings_version(t),
        }

    @app.put("/v1/admin/settings", response_model=None)
    def put_settings(
        body: TenantSettingsRequest, p: Principal = Depends(require("settings:manage"))
    ) -> dict[str, Any] | JSONResponse:
        changes = body.model_dump(exclude_none=True, exclude={"base_version"})
        if not changes:
            raise HTTPException(status_code=422, detail="Nothing to change")
        tenant = ctx.tenant_of(p)
        current = approvals.settings_version(tenant)
        if body.base_version is not None and body.base_version != current:
            raise HTTPException(status_code=409, detail="Settings changed since you read them; reload and retry")
        if tenant.require_approval:
            request = approvals.propose(
                store, p.tenant_id, "tenant.settings", f"Change settings: {', '.join(sorted(changes))}",
                {**changes, "base": current}, p.actor, ctx.clock(), person=p.person,
            )  # fmt: skip
            return JSONResponse(governance.pending_json(request), status_code=202)
        updated = approvals.apply_settings(store, tenant, changes)
        ctx.audit(p, "tenant.settings", "tenant", p.tenant_id, changes=changes)
        return {
            "require_approval": updated.require_approval,
            "allowed_regions": list(updated.allowed_regions),
            "version": approvals.settings_version(updated),
        }

    # ------------------------------------------------------------ connector secrets
    @app.get("/v1/admin/connectors")
    def list_connectors(p: Principal = Depends(require("settings:manage"))) -> list[dict[str, Any]]:
        out = []
        for s in store.list_tenant_secrets(p.tenant_id):
            if s.name.startswith("connector:"):
                out.append(
                    {
                        "source": s.name.split(":", 1)[1],
                        "updated_by": s.updated_by,
                        "updated_at": s.updated_at.isoformat() if s.updated_at else None,
                    }
                )
        return out

    @app.put("/v1/admin/connectors/{source}")
    def put_connector(
        source: str, body: ConnectorSecretRequest, p: Principal = Depends(require("settings:manage"))
    ) -> dict[str, Any]:
        """Store a provider admin key for the cost connector, encrypted with the
        tenant's data key. Write-only: it is never returned. With ``ingest_usage`` the
        worker also records the provider's usage report as usage (connectors-first)."""
        if source not in CONNECTOR_SOURCES:
            raise HTTPException(status_code=404, detail=f"Unknown connector; use one of {', '.join(CONNECTOR_SOURCES)}")
        value = json.dumps(
            {
                "admin_key": body.admin_key,
                "provider_account_id": body.provider_account_id,
                "ingest_usage": body.ingest_usage,
                "usage_mappings": {k: m.model_dump() for k, m in body.usage_mappings.items()},
            }
        )
        try:
            ctx.keyring.provision(p.tenant_id)
            ctx.keyring.put_secret(p.tenant_id, f"connector:{source}", value, p.actor)
        except KeyringUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        ctx.audit(
            p,
            "connector.secret.save",
            "connector",
            source,
            provider_account_id=body.provider_account_id,
            ingest_usage=body.ingest_usage,
            usage_mappings=len(body.usage_mappings),
        )
        return {
            "source": source,
            "provider_account_id": body.provider_account_id,
            "ingest_usage": body.ingest_usage,
            "usage_mappings": len(body.usage_mappings),
            "stored": True,
        }
