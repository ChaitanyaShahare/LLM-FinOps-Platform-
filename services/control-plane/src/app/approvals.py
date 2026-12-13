"""Controlled changes and maker-checker.

Four kinds of change move money or weaken controls: publishing a price book,
replacing allocation rules, validating a realised saving, and changing tenant
settings (including turning maker-checker off). When a tenant has
``require_approval`` on, each is recorded as a change request by one person (the
maker) and applied only when a different person with the approving permission (the
checker) approves it. The database refuses an approval by the requester as well.

Requests expire after 14 days. When approved, a request is re-checked against the
current state (a price book version that now exists, allocation rules that changed
since the request, an opportunity no longer awaiting validation) and fails rather
than overwrite someone else's change.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from app import service
from app.api.models import AllocationRuleRequest, PriceBookRequest
from app.rating.engine import NON_TOKEN_UNITS, PriceBook, PriceRate
from app.store.base import AllocationRule, AuditEntry, ChangeRequest, Store, Tenant

EXPIRY = timedelta(days=14)


@dataclass(frozen=True)
class Kind:
    propose: str
    approve: str


KINDS: dict[str, Kind] = {
    "price_book.publish": Kind("pricebook:propose", "pricebook:approve"),
    "allocation_rules.replace": Kind("allocation:propose", "allocation:approve"),
    "optimisation.validate": Kind("savings:manage", "savings:approve"),
    "tenant.settings": Kind("settings:manage", "settings:manage"),
}


class ConflictError(ValueError):
    """The change no longer fits the current state."""


class DecisionError(ValueError):
    """The decision is not allowed (wrong person, wrong state)."""


# ------------------------------------------------------------------ the changes themselves


def check_publishable(existing: list[PriceBook], body: PriceBookRequest) -> None:
    """Raise ConflictError if this version of the book exists. A tenant may hold several
    books for one provider and platform (rating looks rates up across all of them)."""
    if any(b.price_book_id == body.price_book_id and b.version == body.version for b in existing):
        raise ConflictError("This price book version exists; publish a new version")


def publish_price_book(
    store: Store, pricing: service.PricingCache, tenant_id: str, body: PriceBookRequest, approved_by: str, now: datetime
) -> PriceBook:
    existing = store.price_books(tenant_id)
    check_publishable(existing, body)
    book = PriceBook(
        price_book_id=body.price_book_id,
        version=body.version,
        tenant_id=tenant_id,
        provider=body.provider,
        platform=body.platform,
        pricing_currency=body.pricing_currency.upper(),
        effective_from=body.effective_from,
        effective_to=body.effective_to,
        recorded_at=now,
        superseded_at=None,
        status="approved",
        approved_by=approved_by,
    )
    for r in body.rates:
        book.add_rate(
            PriceRate(
                sku_id=f"{body.price_book_id}:{r.model_version}:{r.token_class}:{r.service_tier}",
                provider=body.provider,
                platform=body.platform,
                model_version=r.model_version,
                token_class=r.token_class,
                service_tier=r.service_tier,
                region=r.region,
                list_price=r.list_price,
                contracted_price=r.contracted_price,
                unit=r.unit or NON_TOKEN_UNITS.get(r.token_class, "per_1m_tokens"),
            )
        )
    # Earlier versions are superseded as of now (transaction time); they stay on
    # record, so re-rating "as of" an earlier date reproduces earlier figures.
    for old in existing:
        if old.price_book_id == book.price_book_id and old.superseded_at is None:
            old.superseded_at = now
            old.status = "superseded"
            store.save_price_book(old)
    store.save_price_book(book)
    pricing.invalidate()
    return book


def validate_rules(rules: list[AllocationRuleRequest]) -> None:
    splits: dict[str, Decimal] = {}
    for r in rules:
        if r.rule_type == "pct_split":
            splits[r.match_key] = splits.get(r.match_key, Decimal(0)) + r.weight
    bad = [k for k, total in splits.items() if total != 1]
    if bad:
        raise ValueError(f"Split weights must sum to 1 for: {', '.join(bad)}")


def rules_fingerprint(store: Store, tenant_id: str) -> str:
    reg = store.allocation_registry(tenant_id)
    body = json.dumps(
        {
            "provider_key": reg.provider_key_to_node,
            "cloud_resource": reg.cloud_resource_to_node,
            "service_principal": reg.service_principal_to_node,
            "splits": {
                k: sorted([n, format(w.normalize(), "f")] for n, w in v) for k, v in reg.approved_pct_splits.items()
            },
        },
        sort_keys=True,
    )
    return hashlib.sha256(body.encode()).hexdigest()


def replace_rules(store: Store, tenant_id: str, rules: list[AllocationRuleRequest]) -> int:
    validate_rules(rules)
    store.replace_allocation_rules(
        tenant_id, [AllocationRule(tenant_id, r.rule_type, r.match_key, r.org_node_id, r.weight) for r in rules]
    )
    return len(rules)


SETTINGS_FIELDS = ("name", "require_approval", "home_region", "allowed_regions")


def settings_version(tenant: Tenant) -> str:
    """A digest of the settings a change request can alter, so a request approved after
    someone else changed them is refused instead of silently overwriting them."""
    body = json.dumps(
        {
            "name": tenant.name,
            "require_approval": tenant.require_approval,
            "home_region": tenant.home_region,
            "allowed_regions": sorted(tenant.allowed_regions),
        },
        sort_keys=True,
    )
    return hashlib.sha256(body.encode()).hexdigest()[:32]


def apply_settings(store: Store, tenant: Tenant, changes: dict[str, Any]) -> Tenant:
    values = {k: v for k, v in changes.items() if k in SETTINGS_FIELDS and v is not None}
    if "allowed_regions" in values:
        values["allowed_regions"] = tuple(values["allowed_regions"])
    updated = replace(tenant, **values)
    store.save_tenant(updated)
    return updated


# ------------------------------------------------------------------ requests and decisions


def propose(
    store: Store,
    tenant_id: str,
    kind: str,
    summary: str,
    payload: dict[str, Any],
    actor: str,
    now: datetime,
    person: str | None = None,
) -> ChangeRequest:
    request = ChangeRequest(
        tenant_id=tenant_id,
        request_id=f"cr-{now:%Y%m%d}-{secrets.token_hex(4)}",
        kind=kind,
        summary=summary,
        payload=payload,
        requested_by=actor,
        requested_at=now,
        requested_by_person=person or actor,
    )
    store.save_change_request(request)
    store.audit(
        AuditEntry(
            tenant_id,
            actor,
            "change_request.create",
            "change_request",
            request.request_id,
            {"kind": kind, "summary": summary},
        )
    )
    return store.get_change_request(tenant_id, request.request_id) or request


def current(store: Store, request: ChangeRequest, now: datetime) -> ChangeRequest:
    """The request, marked expired if it has waited too long."""
    if request.status == "pending" and now - request.requested_at > EXPIRY:
        expired = replace(request, status="expired", decided_at=now, decision_reason="expired after 14 days")
        store.save_change_request(expired)
        return expired
    return request


def apply(
    store: Store, pricing: service.PricingCache, tenant: Tenant, request: ChangeRequest, approver: str, now: datetime
) -> dict[str, Any]:
    """Carry out an approved change. Raises ConflictError if it no longer applies."""
    p = request.payload
    if request.kind == "price_book.publish":
        book = publish_price_book(store, pricing, tenant.tenant_id, PriceBookRequest.model_validate(p), approver, now)
        store.audit(
            AuditEntry(
                tenant.tenant_id,
                approver,
                "price_book.publish",
                "price_book",
                f"{book.price_book_id}@{book.version}",
                {"rates": len(book.rates), "requested_by": request.requested_by, "request_id": request.request_id},
            )
        )
        return {"price_book_id": book.price_book_id, "version": book.version}
    if request.kind == "allocation_rules.replace":
        if p.get("base") != rules_fingerprint(store, tenant.tenant_id):
            raise ConflictError("Allocation rules changed since this request; submit a new request")
        rules = [AllocationRuleRequest.model_validate(r) for r in p["rules"]]
        n = replace_rules(store, tenant.tenant_id, rules)
        store.audit(
            AuditEntry(
                tenant.tenant_id,
                approver,
                "config.allocation_rules",
                "tenant",
                tenant.tenant_id,
                {"rules": n, "requested_by": request.requested_by, "request_id": request.request_id},
            )
        )
        return {"rules": n}
    if request.kind == "optimisation.validate":
        opp_id = str(p["opportunity_id"])
        opp = store.get_opportunity(tenant.tenant_id, opp_id)
        if opp is None or opp.status != "realised":
            raise ConflictError("The opportunity is no longer awaiting validation")
        service.transition(store, tenant.tenant_id, opp_id, "validated", None, approver)
        return {"opportunity_id": opp_id, "status": "validated"}
    if request.kind == "tenant.settings":
        if "base" in p and p["base"] != settings_version(tenant):
            raise ConflictError("Settings changed since this request; submit a new request")
        changes = {k: v for k, v in p.items() if k != "base"}
        updated = apply_settings(store, tenant, changes)
        store.audit(
            AuditEntry(
                tenant.tenant_id,
                approver,
                "tenant.settings",
                "tenant",
                tenant.tenant_id,
                {"changes": changes, "requested_by": request.requested_by, "request_id": request.request_id},
            )
        )
        return {"require_approval": updated.require_approval}
    raise ValueError(f"Unknown change kind {request.kind}")


def decide(
    store: Store,
    pricing: service.PricingCache,
    tenant: Tenant,
    request: ChangeRequest,
    decision: str,
    actor: str,
    reason: str | None,
    now: datetime,
    person: str | None = None,
) -> tuple[ChangeRequest, dict[str, Any] | None]:
    """approve | reject | withdraw. Returns the updated request and, for an approval,
    the result of the change. ``person`` is the person behind ``actor`` (an API key's
    owner): approvals and rejections need a different person from the requester."""
    person = person or actor
    request = current(store, request, now)
    if request.status != "pending":
        raise DecisionError(f"This request is {request.status}")
    if decision == "withdraw":
        if actor != request.requested_by and person != request.requester:
            raise DecisionError("Only the requester can withdraw a request")
        done = replace(request, status="withdrawn", decided_at=now, decision_reason=reason)
        store.save_change_request(done)
        store.audit(
            AuditEntry(tenant.tenant_id, actor, "change_request.withdraw", "change_request", request.request_id)
        )
        return done, None
    if actor == request.requested_by or person == request.requester:
        raise DecisionError(
            "A change must be approved or rejected by a different person from the requester "
            "(an API key counts as the person who owns it)"
        )
    if decision == "reject":
        if not reason:
            raise DecisionError("A rejection needs a reason")
        done = replace(
            request,
            status="rejected",
            decided_by=actor,
            decided_by_person=person,
            decided_at=now,
            decision_reason=reason,
        )
        if store.claim_change_request(tenant.tenant_id, request.request_id, actor, person) is None:
            raise DecisionError("This request is being decided by someone else")
        store.save_change_request(done)
        store.audit(
            AuditEntry(
                tenant.tenant_id,
                actor,
                "change_request.reject",
                "change_request",
                request.request_id,
                {"reason": reason},
            )
        )
        return done, None
    # Claim the request before applying it, so two concurrent approvals cannot both apply.
    if store.claim_change_request(tenant.tenant_id, request.request_id, actor, person) is None:
        raise DecisionError("This request is being decided by someone else")
    decided = replace(request, decided_by=actor, decided_by_person=person, decided_at=now)
    try:
        result = apply(store, pricing, tenant, request, actor, now)
    except Exception as exc:
        failed = replace(decided, status="failed", decision_reason=str(exc))
        store.save_change_request(failed)
        store.audit(
            AuditEntry(
                tenant.tenant_id,
                actor,
                "change_request.fail",
                "change_request",
                request.request_id,
                {"error": str(exc)},
            )
        )
        raise
    done = replace(decided, status="approved", decision_reason=reason)
    store.save_change_request(done)
    store.audit(
        AuditEntry(
            tenant.tenant_id,
            actor,
            "change_request.approve",
            "change_request",
            request.request_id,
            {"kind": request.kind},
        )
    )
    return done, result
