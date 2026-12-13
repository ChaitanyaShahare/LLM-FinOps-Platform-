"""Hash-chained audit log.

Each tenant has its own chain. Entry ``n`` stores the hash of entry ``n-1``
(``prev_hash``) and its own hash over every field, so changing, deleting or
re-ordering any entry breaks every hash after it. The newest hash (the chain head)
is also kept separately and published in evidence exports, so removing entries from
the end is detected too.

    entry_hash = SHA-256( canonical JSON of {seq, tenant_id, created_at, actor, action,
                          resource_type, resource_id, details, prev_hash} )

The first entry's ``prev_hash`` is ``GENESIS``. ``created_at`` is UTC, ISO 8601 with
microseconds. ``details`` keeps only JSON types (strings, numbers, booleans, null,
lists, objects); anything else is converted to a string before hashing and storing.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

GENESIS = "0" * 64


def jsonable(value: Any) -> Any:
    """Reduce details to plain JSON values, so what is hashed is what is stored."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        items = [jsonable(v) for v in value]
        return sorted(items, key=str) if isinstance(value, (set, frozenset)) else items
    return str(value)


def timestamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def entry_hash(
    *,
    seq: int,
    tenant_id: str,
    created_at: datetime,
    actor: str,
    action: str,
    resource_type: str,
    resource_id: str,
    details: dict[str, Any],
    prev_hash: str,
) -> str:
    body = {
        "seq": seq,
        "tenant_id": tenant_id,
        "created_at": timestamp(created_at),
        "actor": actor,
        "action": action,
        "resource_type": resource_type,
        "resource_id": resource_id,
        "details": details,
        "prev_hash": prev_hash,
    }
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ChainCheck:
    ok: bool
    entries_checked: int
    first_seq: int | None
    last_seq: int | None
    last_hash: str | None
    problems: list[str]


def verify(entries: Iterable[Any], head: tuple[int, str] | None = None, from_genesis: bool = True) -> ChainCheck:
    """Check entries (oldest first; objects with the AuditEntry fields). With
    ``from_genesis`` the first entry must be seq 1. ``head`` is (last_seq, last_hash)
    as recorded separately; when given, the last entry must match it."""
    problems: list[str] = []
    prev_seq: int | None = None
    prev_hash: str | None = None
    first: int | None = None
    count = 0
    for e in entries:
        count += 1
        if first is None:
            first = e.seq
            if from_genesis and (e.seq != 1 or e.prev_hash != GENESIS):
                problems.append(f"chain does not start at seq 1 (starts at {e.seq})")
        elif e.seq != (prev_seq or 0) + 1:
            problems.append(f"gap or reordering: seq {e.seq} follows {prev_seq}")
        if prev_hash is not None and e.prev_hash != prev_hash:
            problems.append(f"seq {e.seq}: prev_hash does not match the hash of seq {prev_seq}")
        expected = entry_hash(
            seq=e.seq,
            tenant_id=e.tenant_id,
            created_at=e.created_at,
            actor=e.actor,
            action=e.action,
            resource_type=e.resource_type,
            resource_id=e.resource_id,
            details=e.details,
            prev_hash=e.prev_hash,
        )
        if expected != e.entry_hash:
            problems.append(f"seq {e.seq}: contents do not match its hash")
        prev_seq, prev_hash = e.seq, e.entry_hash
        if len(problems) >= 50:
            problems.append("stopped after 50 problems")
            break
    if head is not None and count and (prev_seq, prev_hash) != head:
        problems.append(f"the last entry (seq {prev_seq}) is not the recorded chain head (seq {head[0]})")
    if head is not None and not count and head[0] != 0:
        problems.append(f"no entries, but the chain head records seq {head[0]}")
    return ChainCheck(not problems, count, first, prev_seq, prev_hash, problems)
