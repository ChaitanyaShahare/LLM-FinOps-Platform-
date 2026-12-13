"""SCIM 2.0 provisioning (RFC 7643, RFC 7644) for Users and Groups.

Point an identity provider (Microsoft Entra ID, Okta, OneLogin, Keycloak with a SCIM
plugin) at ``<control plane>/scim/v2`` with a tenant API key that has the ``scim``
role. Once any user is provisioned, SCIM decides who may sign in and which groups
(hence roles) they hold; deactivating or deleting a user blocks them within 30
seconds even if they hold a valid token.

Supported: list with ``filter`` (``attribute eq "value"`` on userName, externalId,
displayName, id), ``startIndex`` and ``count``; create; get; replace (PUT); PATCH
with add, replace and remove (including Entra ID's capitalised operations and
"True"/"False" strings); delete. Not supported: bulk, sorting, ETags, /Me.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from app.api.auth import Principal
from app.api.context import Ctx
from app.store.base import ScimGroup, ScimUser
from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, Response

USER = "urn:ietf:params:scim:schemas:core:2.0:User"
GROUP = "urn:ietf:params:scim:schemas:core:2.0:Group"
LIST = "urn:ietf:params:scim:api:messages:2.0:ListResponse"
PATCH = "urn:ietf:params:scim:api:messages:2.0:PatchOp"
ERROR = "urn:ietf:params:scim:api:messages:2.0:Error"
MEDIA = "application/scim+json"
FILTER = re.compile(r'^\s*([A-Za-z.]+)\s+eq\s+"((?:[^"\\]|\\.)*)"\s*$', re.IGNORECASE)
MEMBER_PATH = re.compile(r'^members\[value eq "([^"]+)"\]$', re.IGNORECASE)


class ScimError(Exception):
    def __init__(self, status: int, detail: str, scim_type: str | None = None) -> None:
        super().__init__(detail)
        self.status, self.detail, self.scim_type = status, detail, scim_type


def _resp(body: Any, status: int = 200, location: str | None = None) -> JSONResponse:
    headers = {"Location": location} if location else None
    return JSONResponse(body, status_code=status, media_type=MEDIA, headers=headers)


def _bool(value: Any) -> bool:
    if isinstance(value, str):
        if value.strip().lower() in ("true", "false"):
            return value.strip().lower() == "true"
        raise ScimError(400, f"Not a boolean: {value!r}", "invalidValue")
    return bool(value)


def _time(value: datetime | None) -> str:
    return (value or datetime.now(UTC)).astimezone(UTC).isoformat()


def _filter(raw: str | None) -> tuple[str, str] | None:
    if not raw:
        return None
    m = FILTER.match(raw)
    if not m:
        raise ScimError(400, 'Only filters of the form: attribute eq "value"', "invalidFilter")
    return m.group(1).lower(), m.group(2).replace('\\"', '"')


def register(app: FastAPI, ctx: Ctx) -> None:
    store, require = ctx.store, ctx.require
    base = "/scim/v2"

    @app.exception_handler(ScimError)
    async def scim_error(request: Request, exc: ScimError) -> JSONResponse:
        body: dict[str, Any] = {"schemas": [ERROR], "status": str(exc.status), "detail": exc.detail}
        if exc.scim_type:
            body["scimType"] = exc.scim_type
        return JSONResponse(body, status_code=exc.status, media_type=MEDIA)

    async def body_of(request: Request) -> dict[str, Any]:
        try:
            data = await request.json()
        except ValueError as exc:
            raise ScimError(400, "Body must be JSON", "invalidSyntax") from exc
        if not isinstance(data, dict):
            raise ScimError(400, "Body must be a JSON object", "invalidSyntax")
        return data

    # ------------------------------------------------------------ representations
    def user_json(u: ScimUser, request: Request) -> dict[str, Any]:
        groups = [g for g in store.list_scim_groups(u.tenant_id) if u.user_id in g.members]
        out: dict[str, Any] = {
            "schemas": [USER],
            "id": u.user_id,
            "userName": u.user_name,
            "active": u.active,
            "name": {k: v for k, v in (("givenName", u.given_name), ("familyName", u.family_name)) if v},
            "emails": [{"value": e, "primary": i == 0} for i, e in enumerate(u.emails)],
            "groups": [{"value": g.group_id, "display": g.display_name} for g in groups],
            "meta": {
                "resourceType": "User",
                "created": _time(u.created_at),
                "lastModified": _time(u.updated_at),
                "location": str(request.url_for("scim_get_user", user_id=u.user_id)),
            },
        }
        if u.external_id:
            out["externalId"] = u.external_id
        if u.display_name:
            out["displayName"] = u.display_name
        return out

    def group_json(g: ScimGroup, request: Request, members: bool = True) -> dict[str, Any]:
        users = {u.user_id: u for u in store.list_scim_users(g.tenant_id)} if members else {}
        out: dict[str, Any] = {
            "schemas": [GROUP],
            "id": g.group_id,
            "displayName": g.display_name,
            "meta": {
                "resourceType": "Group",
                "created": _time(g.created_at),
                "lastModified": _time(g.updated_at),
                "location": str(request.url_for("scim_get_group", group_id=g.group_id)),
            },
        }
        if members:
            out["members"] = [{"value": m, "display": users[m].user_name} for m in g.members if m in users]
        if g.external_id:
            out["externalId"] = g.external_id
        return out

    def user_from(tenant_id: str, user_id: str, data: dict[str, Any], old: ScimUser | None = None) -> ScimUser:
        name = data.get("name") or {}
        emails = data.get("emails")
        if not data.get("userName") and not old:
            raise ScimError(400, "userName is required", "invalidValue")
        return ScimUser(
            tenant_id=tenant_id,
            user_id=user_id,
            user_name=str(data.get("userName") or (old.user_name if old else "")),
            external_id=data.get("externalId"),
            display_name=data.get("displayName"),
            given_name=name.get("givenName"),
            family_name=name.get("familyName"),
            emails=tuple(
                str(e["value"])
                for e in sorted(emails or [], key=lambda e: not e.get("primary", False))
                if isinstance(e, dict) and e.get("value")
            ),
            active=_bool(data.get("active", True)),
        )

    def save_user(p: Principal, user: ScimUser, action: str) -> ScimUser:
        try:
            store.save_scim_user(user)
        except ValueError as exc:
            raise ScimError(409, str(exc), "uniqueness") from exc
        ctx.audit(p, action, "scim_user", user.user_id, user_name=user.user_name, active=user.active)
        saved = store.get_scim_user(p.tenant_id, user.user_id)
        assert saved is not None
        return saved

    def save_group(p: Principal, group: ScimGroup, action: str) -> ScimGroup:
        try:
            store.save_scim_group(group)
        except ValueError as exc:
            raise ScimError(409, str(exc), "uniqueness") from exc
        ctx.audit(p, action, "scim_group", group.group_id, display_name=group.display_name, members=len(group.members))
        saved = store.get_scim_group(p.tenant_id, group.group_id)
        assert saved is not None
        return saved

    def page(resources: list[dict[str, Any]], start: int, count: int | None) -> dict[str, Any]:
        start = max(1, start)
        window = resources[start - 1 : start - 1 + count] if count is not None else resources[start - 1 :]
        return {
            "schemas": [LIST],
            "totalResults": len(resources),
            "startIndex": start,
            "itemsPerPage": len(window),
            "Resources": window,
        }

    # ------------------------------------------------------------ discovery
    @app.get(f"{base}/ServiceProviderConfig")
    def service_provider_config(p: Principal = Depends(require("scim"))) -> JSONResponse:
        return _resp(
            {
                "schemas": ["urn:ietf:params:scim:schemas:core:2.0:ServiceProviderConfig"],
                "patch": {"supported": True},
                "bulk": {"supported": False, "maxOperations": 0, "maxPayloadSize": 0},
                "filter": {"supported": True, "maxResults": 1000},
                "changePassword": {"supported": False},
                "sort": {"supported": False},
                "etag": {"supported": False},
                "authenticationSchemes": [
                    {
                        "type": "oauthbearertoken",
                        "name": "Bearer token",
                        "description": "A tenant API key with the scim role",
                    }
                ],
            }
        )

    @app.get(f"{base}/ResourceTypes")
    def resource_types(p: Principal = Depends(require("scim"))) -> JSONResponse:
        types = [
            {"schemas": ["urn:ietf:params:scim:schemas:core:2.0:ResourceType"], "id": n, "name": n,
             "endpoint": f"/{n}s", "schema": s}
            for n, s in (("User", USER), ("Group", GROUP))
        ]  # fmt: skip
        return _resp(page(types, 1, None))

    @app.get(f"{base}/Schemas")
    def schemas(p: Principal = Depends(require("scim"))) -> JSONResponse:
        return _resp(page([{"id": USER, "name": "User"}, {"id": GROUP, "name": "Group"}], 1, None))

    # ------------------------------------------------------------ users
    @app.get(f"{base}/Users")
    def list_users(
        request: Request,
        filter: str | None = None,  # noqa: A002 - SCIM parameter name
        startIndex: int = 1,  # noqa: N803 - SCIM parameter name
        count: int | None = None,
        p: Principal = Depends(require("scim")),
    ) -> JSONResponse:
        f = _filter(filter)
        users = store.list_scim_users(p.tenant_id)
        if f:
            attr, value = f
            getters = {
                "username": lambda u: u.user_name.lower() == value.lower(),
                "externalid": lambda u: u.external_id == value,
                "id": lambda u: u.user_id == value,
                "emails.value": lambda u: value.lower() in (e.lower() for e in u.emails),
            }
            if attr not in getters:
                raise ScimError(400, f"Cannot filter on {attr}", "invalidFilter")
            users = [u for u in users if getters[attr](u)]
        return _resp(page([user_json(u, request) for u in users], startIndex, count))

    @app.post(f"{base}/Users")
    async def create_user(request: Request, p: Principal = Depends(require("scim"))) -> JSONResponse:
        data = await body_of(request)
        user = save_user(p, user_from(p.tenant_id, str(uuid.uuid4()), data), "scim.user.create")
        body = user_json(user, request)
        return _resp(body, 201, body["meta"]["location"])

    @app.get(f"{base}/Users/{{user_id}}", name="scim_get_user")
    def get_user(user_id: str, request: Request, p: Principal = Depends(require("scim"))) -> JSONResponse:
        user = store.get_scim_user(p.tenant_id, user_id)
        if user is None:
            raise ScimError(404, "User not found")
        return _resp(user_json(user, request))

    @app.put(f"{base}/Users/{{user_id}}")
    async def replace_user(user_id: str, request: Request, p: Principal = Depends(require("scim"))) -> JSONResponse:
        old = store.get_scim_user(p.tenant_id, user_id)
        if old is None:
            raise ScimError(404, "User not found")
        user = save_user(p, user_from(p.tenant_id, user_id, await body_of(request), old), "scim.user.replace")
        return _resp(user_json(user, request))

    @app.patch(f"{base}/Users/{{user_id}}")
    async def patch_user(user_id: str, request: Request, p: Principal = Depends(require("scim"))) -> JSONResponse:
        user = store.get_scim_user(p.tenant_id, user_id)
        if user is None:
            raise ScimError(404, "User not found")
        for op in (await body_of(request)).get("Operations") or []:
            user = _patch_user(user, op)
        user = save_user(p, user, "scim.user.patch")
        return _resp(user_json(user, request))

    @app.delete(f"{base}/Users/{{user_id}}")
    def delete_user(user_id: str, p: Principal = Depends(require("scim"))) -> Response:
        if not store.delete_scim_user(p.tenant_id, user_id):
            raise ScimError(404, "User not found")
        ctx.audit(p, "scim.user.delete", "scim_user", user_id)
        return Response(status_code=204)

    # ------------------------------------------------------------ groups
    @app.get(f"{base}/Groups")
    def list_groups(
        request: Request,
        filter: str | None = None,  # noqa: A002 - SCIM parameter name
        startIndex: int = 1,  # noqa: N803 - SCIM parameter name
        count: int | None = None,
        excludedAttributes: str | None = None,  # noqa: N803 - SCIM parameter name
        p: Principal = Depends(require("scim")),
    ) -> JSONResponse:
        f = _filter(filter)
        groups = store.list_scim_groups(p.tenant_id)
        if f:
            attr, value = f
            getters = {
                "displayname": lambda g: g.display_name.lower() == value.lower(),
                "externalid": lambda g: g.external_id == value,
                "id": lambda g: g.group_id == value,
            }
            if attr not in getters:
                raise ScimError(400, f"Cannot filter on {attr}", "invalidFilter")
            groups = [g for g in groups if getters[attr](g)]
        members = "members" not in (excludedAttributes or "")
        return _resp(page([group_json(g, request, members) for g in groups], startIndex, count))

    @app.post(f"{base}/Groups")
    async def create_group(request: Request, p: Principal = Depends(require("scim"))) -> JSONResponse:
        data = await body_of(request)
        if not data.get("displayName"):
            raise ScimError(400, "displayName is required", "invalidValue")
        group = ScimGroup(
            p.tenant_id,
            str(uuid.uuid4()),
            str(data["displayName"]),
            data.get("externalId"),
            tuple(str(m["value"]) for m in data.get("members") or [] if isinstance(m, dict) and m.get("value")),
        )
        group = save_group(p, group, "scim.group.create")
        body = group_json(group, request)
        return _resp(body, 201, body["meta"]["location"])

    @app.get(f"{base}/Groups/{{group_id}}", name="scim_get_group")
    def get_group(group_id: str, request: Request, p: Principal = Depends(require("scim"))) -> JSONResponse:
        group = store.get_scim_group(p.tenant_id, group_id)
        if group is None:
            raise ScimError(404, "Group not found")
        return _resp(group_json(group, request))

    @app.put(f"{base}/Groups/{{group_id}}")
    async def replace_group(group_id: str, request: Request, p: Principal = Depends(require("scim"))) -> JSONResponse:
        if store.get_scim_group(p.tenant_id, group_id) is None:
            raise ScimError(404, "Group not found")
        data = await body_of(request)
        group = ScimGroup(
            p.tenant_id,
            group_id,
            str(data.get("displayName") or ""),
            data.get("externalId"),
            tuple(str(m["value"]) for m in data.get("members") or [] if isinstance(m, dict) and m.get("value")),
        )
        if not group.display_name:
            raise ScimError(400, "displayName is required", "invalidValue")
        return _resp(group_json(save_group(p, group, "scim.group.replace"), request))

    @app.patch(f"{base}/Groups/{{group_id}}")
    async def patch_group(group_id: str, request: Request, p: Principal = Depends(require("scim"))) -> Response:
        group = store.get_scim_group(p.tenant_id, group_id)
        if group is None:
            raise ScimError(404, "Group not found")
        for op in (await body_of(request)).get("Operations") or []:
            group = _patch_group(group, op)
        save_group(p, group, "scim.group.patch")
        return Response(status_code=204)

    @app.delete(f"{base}/Groups/{{group_id}}")
    def delete_group(group_id: str, p: Principal = Depends(require("scim"))) -> Response:
        if not store.delete_scim_group(p.tenant_id, group_id):
            raise ScimError(404, "Group not found")
        ctx.audit(p, "scim.group.delete", "scim_group", group_id)
        return Response(status_code=204)


# ------------------------------------------------------------------ PATCH semantics

_USER_PATHS = {
    "active": "active",
    "username": "user_name",
    "displayname": "display_name",
    "externalid": "external_id",
    "name.givenname": "given_name",
    "name.familyname": "family_name",
}


def _patch_user(user: ScimUser, op: dict[str, Any]) -> ScimUser:
    kind = str(op.get("op", "")).lower()
    path = str(op.get("path") or "").strip()
    value = op.get("value")
    if kind not in ("add", "replace", "remove"):
        raise ScimError(400, f"Unsupported op {op.get('op')!r}", "invalidValue")
    if not path:
        if not isinstance(value, dict):
            raise ScimError(400, "A PATCH without a path needs an object value", "invalidValue")
        for key, v in value.items():
            user = _patch_user(user, {"op": kind, "path": key, "value": v})
        return user
    lowered = path.lower()
    if lowered.startswith("emails"):
        if kind == "remove":
            return replace(user, emails=())
        values = [e["value"] for e in value if isinstance(e, dict)] if isinstance(value, list) else [str(value)]
        return replace(user, emails=tuple(values))
    if lowered == "name" and isinstance(value, dict):
        for key, v in value.items():
            user = _patch_user(user, {"op": kind, "path": f"name.{key}", "value": v})
        return user
    attr = _USER_PATHS.get(lowered)
    if attr is None:
        return user  # unknown attributes are ignored, as many providers send extensions
    if kind == "remove":
        if attr in ("active", "user_name"):
            raise ScimError(400, f"{path} cannot be removed", "mutability")
        cleared: dict[str, Any] = {attr: None}
        return replace(user, **cleared)
    changed: dict[str, Any] = {attr: _bool(value) if attr == "active" else (None if value is None else str(value))}
    return replace(user, **changed)


def _members(value: Any) -> list[str]:
    items = value if isinstance(value, list) else [value]
    return [str(m["value"]) for m in items if isinstance(m, dict) and m.get("value")]


def _patch_group(group: ScimGroup, op: dict[str, Any]) -> ScimGroup:
    kind = str(op.get("op", "")).lower()
    path = str(op.get("path") or "").strip()
    value = op.get("value")
    if kind not in ("add", "replace", "remove"):
        raise ScimError(400, f"Unsupported op {op.get('op')!r}", "invalidValue")
    members = list(group.members)
    if not path:
        if isinstance(value, dict):
            for key, v in value.items():
                group = _patch_group(group, {"op": kind, "path": key, "value": v})
            return group
        raise ScimError(400, "A PATCH without a path needs an object value", "invalidValue")
    m = MEMBER_PATH.match(path)
    if m and kind == "remove":
        return replace(group, members=tuple(x for x in members if x != m.group(1)))
    if path.lower() == "members":
        if kind == "add":
            return replace(group, members=tuple(dict.fromkeys(members + _members(value))))
        if kind == "replace":
            return replace(group, members=tuple(_members(value)))
        drop = set(_members(value)) if value else set(members)
        return replace(group, members=tuple(x for x in members if x not in drop))
    if path.lower() == "displayname" and kind != "remove":
        return replace(group, display_name=str(value))
    if path.lower() == "externalid":
        return replace(group, external_id=None if kind == "remove" else str(value))
    return group
