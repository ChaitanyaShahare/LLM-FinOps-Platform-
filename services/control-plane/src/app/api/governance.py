"""Change requests (maker-checker), the audit log, chain verification and the
evidence pack."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal

from app import approvals
from app.api.auth import Principal
from app.api.context import Ctx
from app.api.models import DecisionPayload
from app.audit_chain import verify
from app.authz import BUILTIN_ROLES
from app.store.base import AuditEntry, ChangeRequest
from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import Response


def pending_json(r: ChangeRequest) -> dict[str, Any]:
    return {
        "status": "pending_approval",
        "request_id": r.request_id,
        "kind": r.kind,
        "summary": r.summary,
        "note": "Recorded for approval by a second person: POST /v1/change-requests/{id}/approve",
    }


def request_json(r: ChangeRequest) -> dict[str, Any]:
    return {
        "request_id": r.request_id,
        "kind": r.kind,
        "summary": r.summary,
        "payload": r.payload,
        "status": r.status,
        "requested_by": r.requested_by,
        "requested_by_person": r.requester,
        "requested_at": r.requested_at.isoformat(),
        "decided_by": r.decided_by,
        "decided_by_person": r.decided_by_person or r.decided_by,
        "decided_at": r.decided_at.isoformat() if r.decided_at else None,
        "decision_reason": r.decision_reason,
        "approve_permission": approvals.KINDS[r.kind].approve,
    }


def audit_json(e: AuditEntry) -> dict[str, Any]:
    return {**asdict(e), "created_at": e.created_at.isoformat() if e.created_at else None}


def register(app: FastAPI, ctx: Ctx) -> None:
    store, require = ctx.store, ctx.require

    def load(p: Principal, request_id: str) -> ChangeRequest:
        r = store.get_change_request(p.tenant_id, request_id)
        if r is None:
            raise HTTPException(status_code=404, detail="Change request not found")
        return approvals.current(store, r, ctx.clock())

    # ------------------------------------------------------------ change requests
    @app.get("/v1/change-requests")
    def list_requests(
        status: Literal["pending", "approving", "approved", "rejected", "withdrawn", "expired", "failed"] | None = None,
        p: Principal = Depends(require("read")),
    ) -> list[dict[str, Any]]:
        out = [approvals.current(store, r, ctx.clock()) for r in store.list_change_requests(p.tenant_id)]
        return [request_json(r) for r in out if status is None or r.status == status]

    @app.get("/v1/change-requests/{request_id}")
    def get_request(request_id: str, p: Principal = Depends(require("read"))) -> dict[str, Any]:
        return request_json(load(p, request_id))

    def _decide(p: Principal, request_id: str, decision: str, reason: str | None) -> dict[str, Any]:
        r = load(p, request_id)
        if decision != "withdraw" and not p.can(approvals.KINDS[r.kind].approve):
            raise HTTPException(
                status_code=403, detail=f"Deciding this request needs {approvals.KINDS[r.kind].approve}"
            )
        try:
            done, result = approvals.decide(
                store, ctx.pricing, ctx.tenant_of(p), r, decision, p.actor, reason, ctx.clock(), person=p.person
            )
        except approvals.ConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except approvals.DecisionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        return {**request_json(done), "result": result}

    @app.post("/v1/change-requests/{request_id}/approve")
    def approve(
        request_id: str, body: DecisionPayload | None = None, p: Principal = Depends(require("read"))
    ) -> dict[str, Any]:
        return _decide(p, request_id, "approve", body.reason if body else None)

    @app.post("/v1/change-requests/{request_id}/reject")
    def reject(request_id: str, body: DecisionPayload, p: Principal = Depends(require("read"))) -> dict[str, Any]:
        return _decide(p, request_id, "reject", body.reason)

    @app.post("/v1/change-requests/{request_id}/withdraw")
    def withdraw(request_id: str, p: Principal = Depends(require("read"))) -> dict[str, Any]:
        return _decide(p, request_id, "withdraw", None)

    # ------------------------------------------------------------ audit
    @app.get("/v1/admin/audit-log")
    def audit_log(
        limit: int = Query(100, ge=1, le=1000), p: Principal = Depends(require("audit:read"))
    ) -> list[dict[str, Any]]:
        return [audit_json(e) for e in store.list_audit(p.tenant_id, limit)]

    @app.get("/v1/audit/verify")
    def verify_chain(p: Principal = Depends(require("audit:read"))) -> dict[str, Any]:
        head = store.audit_head(p.tenant_id)
        check = verify(store.audit_entries(p.tenant_id), head)
        return {
            "ok": check.ok,
            "entries_checked": check.entries_checked,
            "head": {"seq": head[0], "hash": head[1]},
            "problems": check.problems,
            "checked_at": ctx.clock().isoformat(),
        }

    @app.get("/v1/audit/evidence")
    def evidence(start: date, end: date, p: Principal = Depends(require("audit:read"))) -> Response:
        """An evidence pack for an audit period [start, end]: the audit entries, a
        verification of the whole chain, an access review (keys, roles, SSO and SCIM
        users with their roles), the change requests and the price book approvals.
        ``manifest.sha256`` is the SHA-256 of the pack's other fields (canonical JSON),
        and ``chain_head`` lets a later pack prove nothing was removed since."""
        if end < start or (end - start).days > 400:
            raise HTTPException(status_code=422, detail="end must be on or after start, at most 400 days later")
        t0 = datetime(start.year, start.month, start.day, tzinfo=UTC)
        t1 = datetime(end.year, end.month, end.day, tzinfo=UTC) + timedelta(days=1)
        tenant = ctx.tenant_of(p)
        head = store.audit_head(p.tenant_id)
        full = store.audit_entries(p.tenant_id)
        check = verify(full, head)
        roles = {r.name: list(r.permissions) for r in store.list_roles(p.tenant_id)}
        idp = store.get_idp(p.tenant_id)
        groups = store.list_scim_groups(p.tenant_id)
        role_map = idp.role_map if idp else {}
        users = [
            {
                "user_name": u.user_name,
                "active": u.active,
                "groups": sorted(g.display_name for g in groups if u.user_id in g.members),
                "roles": sorted(
                    {role_map[g.display_name] for g in groups if u.user_id in g.members and g.display_name in role_map}
                ),
            }
            for u in store.list_scim_users(p.tenant_id)
        ]
        pack: dict[str, Any] = {
            "pack_version": 1,
            "tenant": {"tenant_id": tenant.tenant_id, "name": tenant.name, "require_approval": tenant.require_approval},
            "period": {"start": start.isoformat(), "end": end.isoformat()},
            "generated_at": ctx.clock().isoformat(),
            "generated_by": p.actor,
            "chain_verification": {
                "ok": check.ok,
                "entries_checked": check.entries_checked,
                "problems": check.problems,
            },
            "chain_head": {"seq": head[0], "hash": head[1]},
            "audit_entries": [audit_json(e) for e in full if e.created_at and t0 <= e.created_at < t1],
            "access_review": {
                "builtin_roles": {k: sorted(v) for k, v in BUILTIN_ROLES.items()},
                "custom_roles": roles,
                "api_keys": [
                    {
                        "key_id": k.key_id,
                        "name": k.name,
                        "role": k.role,
                        "status": k.status,
                        "created_by": k.created_by,
                        "created_at": k.created_at.isoformat(),
                    }
                    for k in store.list_api_keys(p.tenant_id)
                ],
                "identity_provider": (
                    {"issuer": idp.issuer, "client_id": idp.audience, "role_map": idp.role_map, "enabled": idp.enabled}
                    if idp
                    else None
                ),
                "scim_users": users,
            },
            "change_requests": [
                request_json(r)
                for r in store.list_change_requests(p.tenant_id)
                if t0 <= r.requested_at < t1 or (r.decided_at and t0 <= r.decided_at < t1)
            ],
            "price_books": [
                {
                    "price_book_id": b.price_book_id,
                    "version": b.version,
                    "status": b.status,
                    "approved_by": b.approved_by,
                    "recorded_at": b.recorded_at.isoformat() if b.recorded_at else None,
                }
                for b in store.price_books(p.tenant_id)
            ],
        }
        canonical = json.dumps(pack, sort_keys=True, separators=(",", ":"), default=str)
        pack["manifest"] = {
            "sha256": hashlib.sha256(canonical.encode()).hexdigest(),
            "canonicalisation": "JSON, sorted keys, no spaces",
        }
        ctx.audit(p, "audit.evidence_export", "tenant", p.tenant_id, start=start.isoformat(), end=end.isoformat())
        name = f"evidence_{p.tenant_id}_{start.isoformat()}_{end.isoformat()}.json"
        return Response(
            json.dumps(pack, indent=2, default=str),
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="{name}"'},
        )
