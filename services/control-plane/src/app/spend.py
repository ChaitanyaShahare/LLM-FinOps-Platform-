"""Running spend counters in Valkey (Redis protocol) for gateway budget enforcement.

The control plane adds each rated event's effective cost to one counter per scope
and month; the gateway reads them before forwarding a call. Counters are floats and
eventually consistent: they gate traffic, they are never used for reporting, which
always comes from the database.

Key layout: ``spend:{tenant_id}:{YYYY-MM}:{scope}``, where scope is ``tenant``,
``application:<id>``, ``use_case:<id>`` or ``credential:<id>``. Keys expire after
40 days.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

TTL_SECONDS = 40 * 24 * 3600


def spend_key(tenant_id: str, month: str, scope: str) -> str:
    return f"spend:{tenant_id}:{month}:{scope}"


class ValkeySpendCounters:
    def __init__(self, client: Any) -> None:
        self.client = client

    @classmethod
    def from_url(cls, url: str) -> ValkeySpendCounters:
        import redis  # noqa: PLC0415 - optional dependency

        return cls(redis.Redis.from_url(url, socket_timeout=0.5, socket_connect_timeout=0.5))

    def add(self, tenant_id: str, scopes: list[str], amount: Decimal, month: str) -> None:
        try:
            pipe = self.client.pipeline(transaction=False)
            for scope in scopes:
                key = spend_key(tenant_id, month, scope)
                pipe.incrbyfloat(key, float(amount))
                pipe.expire(key, TTL_SECONDS)
            pipe.execute()
        except Exception:  # noqa: BLE001 - counters must never block ingestion
            import logging  # noqa: PLC0415

            logging.getLogger("control_plane").warning("spend counter update failed", exc_info=True)

    def get(self, tenant_id: str, month: str, scopes: list[str]) -> dict[str, Decimal]:
        values = self.client.mget([spend_key(tenant_id, month, s) for s in scopes])
        return {
            s: Decimal(v.decode() if isinstance(v, bytes) else v) if v else Decimal(0)
            for s, v in zip(scopes, values, strict=True)
        }

    def replace_month(self, tenant_id: str, month: str, totals: dict[str, Decimal]) -> None:
        """Overwrite a month's counters, e.g. after restoring the database."""
        pipe = self.client.pipeline(transaction=True)
        for key in self.client.scan_iter(match=spend_key(tenant_id, month, "*")):
            pipe.delete(key)
        for scope, amount in totals.items():
            pipe.set(spend_key(tenant_id, month, scope), str(amount), ex=TTL_SECONDS)
        pipe.execute()


def month_to_date_by_scope(pairs: list[tuple[Any, Any]]) -> dict[str, Decimal]:
    """Effective cost per budget scope from (event, rating) pairs, matching what
    ingestion adds to the counters."""
    totals: dict[str, Decimal] = {}
    for event, rated in pairs:
        amount = rated.effective_cost_reporting
        if amount <= 0:
            continue
        scopes = ["tenant"]
        if event.app_id:
            scopes.append(f"application:{event.app_id}")
        if event.use_case_id:
            scopes.append(f"use_case:{event.use_case_id}")
        if event.credential_id:
            scopes.append(f"credential:{event.credential_id}")
        for scope in scopes:
            totals[scope] = totals.get(scope, Decimal(0)) + amount
    return totals
