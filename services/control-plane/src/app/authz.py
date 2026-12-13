"""Permissions and roles.

Every API route checks one permission. A role is a named set of permissions:
built-in roles cover the usual duties, and a tenant can define its own roles from
the same permissions (``PUT /v1/admin/roles/{name}``). A person signed in through
single sign-on can hold several roles; they get the union of the permissions.

Maker-checker: changes that move money or controls (price books, allocation rules,
savings validation, tenant settings) are proposed with one permission and approved
with another, by a different person (see ``app.approvals``).
"""

from __future__ import annotations

import re

# permission -> what it allows
PERMISSIONS: dict[str, str] = {
    "read": "Dashboards, reports, exports, the savings register, prices and configuration",
    "savings:manage": "Run detectors and move opportunities through the savings workflow",
    "savings:approve": "Approve a savings validation proposed by someone else",
    "invoice:upload": "Upload invoices and reconcile them",
    "rating:run": "Re-rate a period",
    "pricebook:propose": "Propose a price book version",
    "pricebook:approve": "Approve a price book proposed by someone else",
    "fx:write": "Record FX rates",
    "allocation:propose": "Propose allocation rules",
    "allocation:approve": "Approve allocation rules proposed by someone else",
    "budget:write": "Create and change budgets",
    "config:write": "Applications, use cases and provider accounts",
    "credentials:manage": "Gateway virtual keys",
    "keys:manage": "Control-plane API keys",
    "roles:manage": "Custom roles",
    "identity:manage": "Single sign-on and SCIM provisioning",
    "settings:manage": "Tenant settings, connector secrets; approve settings changes",
    "audit:read": "The audit log, chain verification and evidence export",
    "ingest": "Send usage events and outcomes; read the gateway credential feed",
    "scim": "SCIM provisioning endpoints (for an identity provider)",
}

_TENANT_ADMIN = frozenset(p for p in PERMISSIONS if p not in ("ingest", "scim"))
_FINANCE = frozenset(
    {
        "read",
        "savings:manage",
        "savings:approve",
        "invoice:upload",
        "rating:run",
        "pricebook:propose",
        "pricebook:approve",
        "fx:write",
        "allocation:propose",
        "allocation:approve",
        "budget:write",
    }
)

BUILTIN_ROLES: dict[str, frozenset[str]] = {
    "viewer": frozenset({"read"}),
    "finance": _FINANCE,
    "admin": _TENANT_ADMIN,
    "auditor": frozenset({"read", "audit:read"}),
    "ingest": frozenset({"ingest"}),
    "scim": frozenset({"scim"}),
}
# Roles a person may hold through sign-in (never the machine roles).
MACHINE_ROLES = frozenset({"ingest", "scim"})
PLATFORM_ROLE = "platform_admin"


def person_id(name: str) -> str:
    """How a person is recorded: ``user:`` and their lower-cased sign-in name or email,
    so their SSO sessions and the API keys they own compare equal."""
    return f"user:{name.strip().lower()}"


ROLE_NAME = re.compile(r"^[a-z][a-z0-9_-]{1,39}$")


def validate_custom_role(name: str, permissions: list[str]) -> None:
    """Raise ValueError unless this is an acceptable tenant-defined role."""
    if not ROLE_NAME.match(name):
        raise ValueError("Role names are 2-40 characters: lower-case letters, digits, '-' and '_'")
    if name in BUILTIN_ROLES or name == PLATFORM_ROLE:
        raise ValueError(f"{name!r} is a built-in role")
    unknown = sorted(set(permissions) - set(PERMISSIONS))
    if unknown:
        raise ValueError(f"Unknown permissions: {', '.join(unknown)}")
    machine = sorted(set(permissions) & {"ingest", "scim"})
    if machine:
        raise ValueError(f"Custom roles cannot include machine permissions: {', '.join(machine)}")
    if not permissions:
        raise ValueError("A role needs at least one permission")


def permissions_for(roles: list[str] | tuple[str, ...], custom: dict[str, frozenset[str]]) -> frozenset[str]:
    out: set[str] = set()
    for role in roles:
        out |= BUILTIN_ROLES.get(role) or custom.get(role) or frozenset()
    return frozenset(out)
