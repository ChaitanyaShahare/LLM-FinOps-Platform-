"""What route modules share: storage, settings, the clock and the auth helpers."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from app import service
from app.api.auth import IdpRegistry, Principal
from app.config import Settings
from app.keyring import Keyring
from app.store.base import AuditEntry, Store, Tenant


@dataclass(frozen=True)
class Ctx:
    store: Store
    settings: Settings
    pricing: service.PricingCache
    keyring: Keyring
    idps: IdpRegistry
    clock: Callable[[], datetime]
    principal: Callable[..., Principal]  # FastAPI dependency: any credential
    require: Callable[[str], Callable[..., Principal]]  # FastAPI dependency factory
    tenant_of: Callable[[Principal], Tenant]
    audit: Callable[..., AuditEntry]  # audit(principal, action, resource_type, resource_id, **details)
