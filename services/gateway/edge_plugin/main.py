"""Gateway edge guard and telemetry sidecar.

Sits on the data plane in front of Bifrost and, for every LLM call:
1. Authenticates the virtual key; the tenant, application and environment come from
   the credential, never from the request.
2. Requires use-case attribution (x-llm-use-case), with an optional grace period.
3. Enforces the credential's model allow-list and the tenant's region allow-list,
   using the region where the provider processes the call (PROVIDER_REGIONS).
4. Checks spend against budgets using the running counters in Valkey that the
   control plane maintains (block / throttle / warn), and the credential's
   requests-per-minute limit.
5. Streams responses through, passing the upstream status on, and cancels the
   upstream call as soon as the client disconnects (watched while the model is still
   generating, not only between chunks).
6. Ships a usage event to the control plane without delaying the caller. Events that
   cannot be delivered go to a bounded on-disk spool and are replayed in batches;
   each event is dropped from the spool only once the control plane acknowledged it.
7. Reports its own overhead in X-Gateway-Overhead-Ms (fractional milliseconds).

Credentials come from the control plane (CREDENTIALS_SOURCE=control_plane, refreshed
every CREDENTIALS_REFRESH_SECONDS, last good copy kept on disk so a restart works
while the control plane is down) or from a JSON file (CREDENTIALS_SOURCE=file,
the default, for demos and tests). One edge guard can serve several tenants: give it
one ingest key per tenant (CONTROL_PLANE_API_KEYS); it merges their credential feeds
and ships each tenant's events with that tenant's key.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

log = logging.getLogger("edge_guard")


def _flag(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


def _pairs(raw: str) -> dict[str, str]:
    """``"anthropic=us-east-1,bedrock=ap-south-1"`` -> {provider: region}."""
    out = {}
    for pair in raw.split(","):
        if "=" in pair:
            k, v = pair.split("=", 1)
            out[k.strip().lower()] = v.strip()
    return out


UPSTREAM_GATEWAY_URL = os.getenv("UPSTREAM_GATEWAY_URL", "http://bifrost-gateway:8080")
CONTROL_PLANE_URL = os.getenv("CONTROL_PLANE_URL", "http://control-plane:8090")
CONTROL_PLANE_API_KEY = os.getenv("CONTROL_PLANE_API_KEY", "")
# One ingest key per tenant this edge guard serves (comma-separated); defaults to the single key.
CONTROL_PLANE_API_KEYS = [
    k.strip() for k in (os.getenv("CONTROL_PLANE_API_KEYS") or CONTROL_PLANE_API_KEY).split(",") if k.strip()
]
DISCONNECT_POLL_SECONDS = float(os.getenv("DISCONNECT_POLL_SECONDS", "0.5"))
DEV_MODE = _flag("EDGE_GUARD_DEV_MODE")
TENANT_HASH_SALT = os.getenv("TENANT_HASH_SALT", "")
BUFFER_DIR = Path(os.getenv("BUFFER_DIR", "/var/spool/llm-finops"))
SPOOL_FILE = BUFFER_DIR / "undelivered-events.jsonl"
SPOOL_QUARANTINE = BUFFER_DIR / "undelivered-events.bad.jsonl"
CREDENTIALS_SNAPSHOT = BUFFER_DIR / "credentials-snapshot.json"
SPOOL_MAX_BYTES = int(os.getenv("SPOOL_MAX_BYTES", str(50 * 1024 * 1024)))
# Events the control plane refuses for good (403: tenant suspended, wrong tenant), or
# keeps refusing with 401 for longer than UNAUTHORIZED_RETRY_SECONDS, are moved out of
# the spool to one file per tenant, so they cannot fill it and crowd out valid events.
REFUSED_MAX_BYTES = int(os.getenv("REFUSED_MAX_BYTES", str(SPOOL_MAX_BYTES)))
UNAUTHORIZED_RETRY_SECONDS = float(os.getenv("UNAUTHORIZED_RETRY_SECONDS", str(24 * 3600)))
# Largest request body accepted (bytes); larger ones get 413 before any work is done.
MAX_REQUEST_BYTES = int(os.getenv("MAX_REQUEST_BYTES", str(20 * 1024 * 1024)))
# What a budget does while the spend counters (Valkey) are unreachable: "open" lets calls
# through (the default, usage is still recorded); "closed" refuses calls that are subject
# to a block budget or a spend limit, as a regulated tenant may require.
BUDGET_FAIL_MODE = os.getenv("BUDGET_FAIL_MODE", "open").strip().lower()
REPLAY_INTERVAL_SECONDS = float(os.getenv("SPOOL_REPLAY_INTERVAL_SECONDS", "30"))
REPLAY_BATCH_SIZE = int(os.getenv("SPOOL_REPLAY_BATCH_SIZE", "500"))
CREDENTIALS_SOURCE = os.getenv("CREDENTIALS_SOURCE", "file").strip().lower()
CREDENTIALS_REFRESH_SECONDS = float(os.getenv("CREDENTIALS_REFRESH_SECONDS", "30"))
VIRTUAL_KEYS_FILE = os.getenv("VIRTUAL_KEYS_FILE", str(Path(__file__).resolve().parent / "demo_virtual_keys.json"))
VALKEY_URL = os.getenv("VALKEY_URL", "")
SPEND_CACHE_SECONDS = float(os.getenv("SPEND_CACHE_SECONDS", "2"))
# Where each provider processes calls, as configured in Bifrost (e.g. the Bedrock or
# Azure region). Used for the residency check instead of trusting a client header.
PROVIDER_REGIONS = _pairs(os.getenv("PROVIDER_REGIONS", ""))
# Whether a client's x-llm-region header (or the credential's home region) may stand in
# for a provider missing from PROVIDER_REGIONS. Off by default outside dev mode: a
# residency check must not be decided by the caller, so such calls are refused when the
# credential or tenant restricts regions.
TRUST_CLIENT_REGION = _flag("TRUST_CLIENT_REGION") if os.getenv("TRUST_CLIENT_REGION") else DEV_MODE
RESIDENCY_VIOLATIONS = 0  # fallbacks that were served from a region outside policy
# Until this date (YYYY-MM-DD), a credential's default use case stands in for a
# missing x-llm-use-case header. Afterwards the header is mandatory.
ATTRIBUTION_GRACE_UNTIL = os.getenv("ATTRIBUTION_GRACE_UNTIL", "")

_PLACEHOLDER_SALTS = {"", "dev-salt-change-me", "replace_with_32_byte_random_hex_per_tenant"}
if TENANT_HASH_SALT in _PLACEHOLDER_SALTS:
    if not DEV_MODE:
        raise RuntimeError(
            "TENANT_HASH_SALT is unset or a placeholder. Set a random secret, or set "
            "EDGE_GUARD_DEV_MODE=true for local development only."
        )
    TENANT_HASH_SALT = "dev-only-salt"
if CREDENTIALS_SOURCE not in ("file", "control_plane"):
    raise RuntimeError("CREDENTIALS_SOURCE must be 'file' or 'control_plane'")
if BUDGET_FAIL_MODE not in ("open", "closed"):
    raise RuntimeError("BUDGET_FAIL_MODE must be 'open' or 'closed'")
if not PROVIDER_REGIONS and not TRUST_CLIENT_REGION:
    log.warning(
        "PROVIDER_REGIONS is empty: calls by credentials or tenants that restrict regions will be "
        "refused (403) until it is set (or TRUST_CLIENT_REGION=true, which lets callers declare it)"
    )

# Model-name prefixes -> (provider, platform). A "provider/model" name (Bifrost's
# convention) takes precedence over this table.
MODEL_PROVIDER_PREFIXES: list[tuple[str, str, str]] = [
    ("claude-", "anthropic", "anthropic_direct"),
    ("gpt-", "openai", "openai_direct"),
    ("chatgpt-", "openai", "openai_direct"),
    ("o1", "openai", "openai_direct"),
    ("o3", "openai", "openai_direct"),
    ("o4", "openai", "openai_direct"),
    ("gemini-", "google", "vertex_ai"),
    ("llama-", "vllm", "vllm"),
]
PROVIDER_PLATFORMS = {
    "openai": "openai_direct",
    "anthropic": "anthropic_direct",
    "azure": "azure_openai",
    "bedrock": "aws_bedrock",
    "vertex": "vertex_ai",
    "google": "vertex_ai",
    "vllm": "vllm",
}


# ----------------------------------------------------------------------------- credentials


def load_virtual_keys(path: str) -> dict[str, dict[str, Any]]:
    """Load credentials keyed by the SHA-256 hex digest of the raw virtual key.

    The file holds ``{"keys": [{"key_sha256": "...", "credential_id": ..., ...}]}`` so
    that raw keys never sit on disk. For test fixtures a mapping of raw key -> credential
    is also accepted and hashed on load.
    """
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    out: dict[str, dict[str, Any]] = {}
    if isinstance(raw, dict) and isinstance(raw.get("keys"), list):
        for item in raw["keys"]:
            entry = dict(item)
            out[entry.pop("key_sha256")] = entry
    elif isinstance(raw, dict):
        for raw_key, entry in raw.items():
            out[hashlib.sha256(raw_key.encode("utf-8")).hexdigest()] = dict(entry)
    else:
        raise ValueError(f"Unrecognised virtual key file format: {path}")
    return out


# Per-tenant hashing salts from the credential feed (multi-tenant control planes give
# each tenant its own); TENANT_HASH_SALT is used for tenants without one.
TENANT_SALTS: dict[str, str] = {}
# Per-tenant use-case budgets from the feed: tenant -> use case -> budget. They apply to
# the use case a call names, whatever credential it uses.
TENANT_USE_CASE_BUDGETS: dict[str, dict[str, dict[str, Any]]] = {}
SPEND_CACHE_MAX_ENTRIES = 10_000


def credentials_from_feed(feed: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Convert the control plane's /v1/gateway/credentials document to the cache. A
    ``{"feeds": [...]}`` document (several tenants, as snapshotted) is merged."""
    if "feeds" in feed:
        merged: dict[str, dict[str, Any]] = {}
        for one in feed["feeds"]:
            merged.update(credentials_from_feed(one))
        return merged
    tenant_regions = list(feed.get("tenant_allowed_regions") or [])
    if feed.get("tenant_id") and feed.get("tenant_hash_salt"):
        TENANT_SALTS[str(feed["tenant_id"])] = str(feed["tenant_hash_salt"])
    if feed.get("tenant_id"):
        TENANT_USE_CASE_BUDGETS[str(feed["tenant_id"])] = {
            str(uc): {"scope": b["scope"], "amount": float(b["amount"]), "mode": b["mode"]}
            for uc, b in (feed.get("use_case_budgets") or {}).items()
        }
    out: dict[str, dict[str, Any]] = {}
    for c in feed.get("credentials", []):
        limit = c.get("spend_limit_usd")
        out[c["key_sha256"]] = {
            "credential_id": c["credential_id"],
            "tenant_id": c["tenant_id"],
            "app_id": c["app_id"],
            "environment": c["environment"],
            "status": c.get("status", "active"),
            "default_use_case_id": c.get("default_use_case_id"),
            "allowed_models": list(c.get("allowed_models") or []),
            "allowed_regions": list(c.get("allowed_regions") or tenant_regions),
            "home_region": c.get("home_region"),
            "spend_limit_usd": float(limit) if limit is not None else None,
            # The same limit in the reporting currency (amount None: no FX rate, fail closed).
            "spend_limit": dict(c["spend_limit"]) if isinstance(c.get("spend_limit"), dict) else None,
            "rate_limit_rpm": c.get("rate_limit_rpm"),
            "budgets": [
                {"scope": b["scope"], "amount": float(b["amount"]), "mode": b["mode"]} for b in c.get("budgets", [])
            ],
        }
    return out


def _initial_credentials() -> dict[str, dict[str, Any]]:
    if CREDENTIALS_SOURCE == "file":
        return load_virtual_keys(VIRTUAL_KEYS_FILE)
    if CREDENTIALS_SNAPSHOT.exists():
        try:
            return credentials_from_feed(json.loads(CREDENTIALS_SNAPSHOT.read_text(encoding="utf-8")))
        except (ValueError, KeyError):
            log.exception("Ignoring unreadable credentials snapshot")
    return {}


VIRTUAL_KEY_CACHE: dict[str, dict[str, Any]] = _initial_credentials()
CREDENTIALS_STATE: dict[str, Any] = {"etag": None, "last_sync": None, "last_error": None}


# ----------------------------------------------------------------------------- clients

_upstream_client: httpx.AsyncClient | None = None
_control_plane_client: httpx.AsyncClient | None = None
_spend_client: Any = None
_spend_cache: dict[tuple[str, tuple[str, ...]], tuple[float, dict[str, float]]] = {}
# Per ingest key: the ETag and last good feed. Tenant -> the ingest key its events go with.
_FEEDS: dict[str, dict[str, Any]] = {}
TENANT_INGEST_KEYS: dict[str, str] = {}
# In-process requests-per-minute counters, used when Valkey is not available.
_local_rpm: dict[tuple[str, str, int], int] = {}
_background_tasks: set[asyncio.Task[Any]] = set()
_spool_lock = asyncio.Lock()
DROPPED_EVENTS = 0
REFUSED_EVENTS = 0  # moved to a refused-events file (see REFUSED_MAX_BYTES)
BUDGET_STATE = {"unenforced_calls": 0}  # calls let through while counters were unreachable


def upstream_client() -> httpx.AsyncClient:
    global _upstream_client  # noqa: PLW0603 - process-wide shared client
    if _upstream_client is None:
        _upstream_client = httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=5.0))
    return _upstream_client


def control_plane_client() -> httpx.AsyncClient:
    global _control_plane_client  # noqa: PLW0603 - process-wide shared client
    if _control_plane_client is None:
        _control_plane_client = httpx.AsyncClient(timeout=5.0)
    return _control_plane_client


def spend_client() -> Any:
    global _spend_client  # noqa: PLW0603 - process-wide shared client
    if _spend_client is None and VALKEY_URL:
        import redis.asyncio as redis  # noqa: PLC0415 - optional dependency

        _spend_client = redis.Redis.from_url(VALKEY_URL, socket_timeout=0.05, socket_connect_timeout=0.2)
    return _spend_client


def set_clients(upstream: httpx.AsyncClient | None, control_plane: httpx.AsyncClient | None, spend: Any = None) -> None:
    """Test hook: inject clients (for example with an httpx.MockTransport)."""
    global _upstream_client, _control_plane_client, _spend_client  # noqa: PLW0603 - test hook
    _upstream_client, _control_plane_client, _spend_client = upstream, control_plane, spend
    _spend_cache.clear()
    _FEEDS.clear()
    _local_rpm.clear()


def _ingest_headers(tenant_id: str | None) -> dict[str, str]:
    """The ingest key to use for a tenant's events: the one its feed came with."""
    key = TENANT_INGEST_KEYS.get(tenant_id or "") or (CONTROL_PLANE_API_KEYS[0] if CONTROL_PLANE_API_KEYS else "")
    return {"X-API-Key": key} if key else {}


async def refresh_credentials_once() -> bool:
    """Fetch the credential feed of every tenant this edge guard serves (one ingest key
    each) and merge them. Returns True if the cache changed. A tenant whose feed cannot
    be fetched (network error, 5xx) keeps its last good credentials; a tenant whose key
    is refused (401/403: revoked, suspended, offboarded) loses them."""
    global VIRTUAL_KEY_CACHE  # noqa: PLW0603 - swapped atomically as a whole
    changed = False
    errors: list[str] = []
    for key in CONTROL_PLANE_API_KEYS or [""]:
        state = _FEEDS.setdefault(hashlib.sha256(key.encode()).hexdigest(), {"etag": None, "feed": None})
        headers = {"X-API-Key": key} if key else {}
        if state["etag"]:
            headers["If-None-Match"] = state["etag"]
        try:
            resp = await control_plane_client().get(f"{CONTROL_PLANE_URL}/v1/gateway/credentials", headers=headers)
        except httpx.HTTPError as exc:
            errors.append(type(exc).__name__)
            continue
        CREDENTIALS_STATE["last_sync"] = datetime.now(UTC).isoformat()
        if resp.status_code == 304:
            continue
        if resp.status_code in (401, 403):
            # The control plane refuses this tenant (key revoked, tenant suspended or
            # offboarded): its credentials must stop working, unlike during an outage.
            errors.append(f"HTTP {resp.status_code}")
            if state["feed"] is not None:
                log.warning("Ingest key refused (HTTP %s); dropping its tenant's credentials", resp.status_code)
                state.update(etag=None, feed=None)
                changed = True
            continue
        if not resp.is_success:
            errors.append(f"HTTP {resp.status_code}")
            log.error("Credential refresh failed: HTTP %s", resp.status_code)
            continue
        feed = resp.json()
        state.update(etag=resp.headers.get("etag"), feed=feed)
        if key and feed.get("tenant_id"):
            TENANT_INGEST_KEYS[str(feed["tenant_id"])] = key
        changed = True
    first = next(iter(_FEEDS.values()), None)
    CREDENTIALS_STATE.update(etag=first["etag"] if first else None, last_error="; ".join(errors) or None)
    if not changed:
        return False
    feeds = [s["feed"] for s in _FEEDS.values() if s["feed"] is not None]
    VIRTUAL_KEY_CACHE = credentials_from_feed({"feeds": feeds})
    with contextlib.suppress(OSError):
        BUFFER_DIR.mkdir(parents=True, exist_ok=True)
        tmp = CREDENTIALS_SNAPSHOT.with_suffix(".tmp")
        tmp.write_text(json.dumps({"feeds": feeds}), encoding="utf-8")
        tmp.replace(CREDENTIALS_SNAPSHOT)
    return True


# ----------------------------------------------------------------------------- policy


def resolve_provider(model: str, body: dict[str, Any]) -> tuple[str, str, str]:
    """Return (provider, platform, bare_model) for a requested model name."""
    if "/" in model:
        provider, bare = model.split("/", 1)
        provider = provider.lower()
        return provider, PROVIDER_PLATFORMS.get(provider, f"{provider}_direct"), bare
    lowered = model.lower()
    for prefix, provider, platform in MODEL_PROVIDER_PREFIXES:
        if lowered.startswith(prefix):
            return provider, platform, model
    provider = str(body.get("provider") or "unknown")
    return provider, PROVIDER_PLATFORMS.get(provider, f"{provider}_direct"), model


def processing_region(provider: str, platform: str, cred: dict[str, Any], client_region: str | None) -> str | None:
    """The region a call is processed in: the provider's configured region if known.
    Otherwise, only when TRUST_CLIENT_REGION is on, the client's declared region or the
    credential's home region; else None (unknown)."""
    configured = PROVIDER_REGIONS.get(platform) or PROVIDER_REGIONS.get(provider)
    if configured:
        return configured
    if not TRUST_CLIENT_REGION:
        return None
    allowed = cred.get("allowed_regions") or []
    return client_region or cred.get("home_region") or (allowed[0] if allowed else "global")


def _grace_active(cred: dict[str, Any]) -> bool:
    if cred.get("grace_period_active"):
        return True
    if ATTRIBUTION_GRACE_UNTIL:
        with contextlib.suppress(ValueError):
            return datetime.now(UTC).date() < date.fromisoformat(ATTRIBUTION_GRACE_UNTIL)
    return False


def _spend_key(tenant_id: str, month: str, scope: str) -> str:
    # Same layout as the control plane's app.spend module.
    return f"spend:{tenant_id}:{month}:{scope}"


async def current_spend(cred: dict[str, Any], scopes: list[str]) -> dict[str, float] | None:
    """Month-to-date spend per scope from Valkey (cached briefly), or None if Valkey
    is not configured or unreachable."""
    client = spend_client()
    if client is None or not scopes:
        return None
    month = datetime.now(UTC).strftime("%Y-%m")
    cache_key = (cred["tenant_id"], tuple(sorted(scopes)))
    hit = _spend_cache.get(cache_key)
    now = time.monotonic()
    if hit and now - hit[0] < SPEND_CACHE_SECONDS:
        return hit[1]
    if len(_spend_cache) >= SPEND_CACHE_MAX_ENTRIES:
        # Entries are useful for SPEND_CACHE_SECONDS only: drop the stale ones, and
        # everything if a burst of distinct scopes filled the cache with fresh entries.
        for key in [k for k, (at, _) in _spend_cache.items() if now - at >= SPEND_CACHE_SECONDS]:
            del _spend_cache[key]
        if len(_spend_cache) >= SPEND_CACHE_MAX_ENTRIES:
            _spend_cache.clear()
    try:
        values = await client.mget([_spend_key(cred["tenant_id"], month, s) for s in scopes])
    except Exception:  # noqa: BLE001 - a counter outage must not take the gateway down
        log.warning("Spend counters unavailable; budgets not enforced for this call", exc_info=True)
        return None
    spend = {s: float(v) if v is not None else 0.0 for s, v in zip(scopes, values, strict=True)}
    _spend_cache[cache_key] = (now, spend)
    return spend


async def rate_limit_check(cred: dict[str, Any]) -> None:
    """Enforce the credential's requests-per-minute limit (fixed one-minute windows).
    Counted in Valkey when available, so every edge guard replica shares the count;
    otherwise per process. Raises 429 with Retry-After when the limit is reached."""
    rpm = cred.get("rate_limit_rpm")
    if not rpm:
        return
    now = time.time()
    minute = int(now // 60)
    count: int | None = None
    client = spend_client()
    if client is not None:
        key = f"rpm:{cred['tenant_id']}:{cred['credential_id']}:{minute}"
        try:
            count = int(await client.incr(key))
            if count == 1:
                await client.expire(key, 120)
        except Exception:  # noqa: BLE001 - fall back to a local count
            count = None
    if count is None:
        local_key = (str(cred["tenant_id"]), str(cred["credential_id"]), minute)
        if local_key not in _local_rpm:
            for stale in [k for k in _local_rpm if k[2] < minute]:
                del _local_rpm[stale]
        count = _local_rpm[local_key] = _local_rpm.get(local_key, 0) + 1
    if count > int(rpm):
        raise HTTPException(
            status_code=429,
            detail=f"Rate limit of {rpm} requests per minute reached for this credential",
            headers={"Retry-After": str(max(1, 60 - int(now) % 60))},
        )


async def budget_check(cred: dict[str, Any], use_case_id: str | None = None) -> str:
    """Return allow | warn | throttle, or raise 429 when a budget blocks the call.

    - A budget in ``block`` mode rejects every call once spent.
    - A budget in ``throttle`` mode rejects calls from dev/test credentials once
      spent and lets production through flagged ``throttle``.
    - The credential's spend limit behaves like ``throttle``. It is set in USD and
      compared in the reporting currency (``spend_limit.amount`` from the feed).
    - Anything at 80% or more of its limit is flagged ``warn``.
    - A use-case budget applies to the use case the call names, from any credential.
    """
    own_scope = f"use_case:{use_case_id}" if use_case_id else None
    limits: list[tuple[str, float, str]] = [
        (b["scope"], float(b["amount"]), b["mode"])
        for b in cred.get("budgets", [])
        if not b["scope"].startswith("use_case:") or b["scope"] == own_scope
    ]
    uc_budget = TENANT_USE_CASE_BUDGETS.get(cred["tenant_id"], {}).get(use_case_id or "")
    if uc_budget is not None and all(scope != uc_budget["scope"] for scope, _, _ in limits):
        limits.append((uc_budget["scope"], float(uc_budget["amount"]), uc_budget["mode"]))
    own = f"credential:{cred['credential_id']}"
    converted = cred.get("spend_limit")
    if isinstance(converted, dict):
        # From the control plane: the USD limit converted to the reporting currency of the
        # spend counters. Without an FX rate it cannot be checked, so it counts as reached.
        amount = converted.get("amount")
        limits.append((own, float(amount) if amount is not None else 0.0, "throttle"))
    elif cred.get("spend_limit_usd") is not None:  # file mode: counters assumed to be in USD
        limits.append((own, float(cred["spend_limit_usd"]), "throttle"))
    if not limits:
        return "allow"
    spend = await current_spend(cred, [scope for scope, _, _ in limits])
    if spend is None and spend_client() is not None:
        # Valkey is configured but unreachable: budgets cannot be checked.
        BUDGET_STATE["unenforced_calls"] += 1
        enforced = [scope for scope, _, mode in limits if mode == "block" or scope == own]
        if BUDGET_FAIL_MODE == "closed" and enforced:
            raise HTTPException(
                status_code=503,
                detail=f"Spend counters unavailable; {enforced[0]} cannot be checked (BUDGET_FAIL_MODE=closed)",
                headers={"Retry-After": "5"},
            )
        return "allow"
    if spend is None:  # file mode: a static figure for the credential's own limit
        spend = {f"credential:{cred['credential_id']}": float(cred.get("current_spend_usd", 0.0))}
    decision = "allow"
    for scope, amount, mode in limits:
        used = spend.get(scope, 0.0)
        if used >= amount:
            if mode == "block" or cred["environment"] in ("dev", "test"):
                raise HTTPException(status_code=429, detail=f"Budget exhausted for {scope}")
            decision = "throttle"
        elif used >= amount * 0.8 and decision == "allow":
            decision = "warn"
    return decision


def _salted_hash(value: str | None, tenant_id: str) -> str | None:
    if not value:
        return None
    salt = TENANT_SALTS.get(tenant_id, TENANT_HASH_SALT)
    digest = hashlib.sha256(f"{salt}:{tenant_id}:{value}".encode()).hexdigest()
    return f"h:{digest[:32]}"


def _prefix_hash(body: dict[str, Any], tenant_id: str) -> str | None:
    messages = body.get("messages") or []
    tools = body.get("tools") or []
    system_msgs = [m for m in messages if isinstance(m, dict) and m.get("role") == "system"]
    if not system_msgs and not tools:
        return None
    canonical = json.dumps({"system": system_msgs, "tools": tools}, sort_keys=True)
    return _salted_hash(canonical, tenant_id)


def _request_hash(body: dict[str, Any], tenant_id: str) -> str:
    canonical = json.dumps(body, sort_keys=True)
    return _salted_hash(canonical, tenant_id) or ""


# ----------------------------------------------------------------------------- shipping


async def _spool_event(event: dict[str, Any]) -> None:
    """Keep an undelivered event on disk for replay, within SPOOL_MAX_BYTES."""
    global DROPPED_EVENTS  # noqa: PLW0603 - process-wide counter
    line = json.dumps(event) + "\n"
    async with _spool_lock:
        BUFFER_DIR.mkdir(parents=True, exist_ok=True)
        size = SPOOL_FILE.stat().st_size if SPOOL_FILE.exists() else 0
        if size + len(line.encode("utf-8")) > SPOOL_MAX_BYTES:
            DROPPED_EVENTS += 1
            log.error("Spool full (%s bytes); dropped usage event %s", size, event.get("event_id"))
            return
        with SPOOL_FILE.open("a", encoding="utf-8") as fh:
            fh.write(line)


def _permanent_rejection(status: int) -> bool:
    """A malformed event will never be accepted; anything else (outage, overload,
    wrong or revoked gateway key) is worth retrying."""
    return status in (400, 413, 422)


def _event_age_seconds(event: dict[str, Any]) -> float:
    with contextlib.suppress(KeyError, TypeError, ValueError):
        ended = datetime.fromisoformat(str(event.get("ts_end") or event["ts_start"]))
        if ended.tzinfo is None:
            ended = ended.replace(tzinfo=UTC)
        return (datetime.now(UTC) - ended).total_seconds()
    return 0.0


def _gives_up(status: int, event: dict[str, Any]) -> bool:
    """Refused for good: 403 (tenant suspended or offboarded, event for another tenant),
    or 401 (key revoked or being rotated) for longer than UNAUTHORIZED_RETRY_SECONDS."""
    return status == 403 or (status == 401 and _event_age_seconds(event) > UNAUTHORIZED_RETRY_SECONDS)


def _refused_file(tenant_id: str | None) -> Path:
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in str(tenant_id or "unknown"))[:64]
    return BUFFER_DIR / f"refused-events.{safe}.jsonl"


async def _refuse_events(events: list[dict[str, Any]], status: int) -> None:
    """Move events the control plane will not take to the tenant's refused-events file
    (bounded by REFUSED_MAX_BYTES) for an operator to inspect, and count them."""
    global REFUSED_EVENTS, DROPPED_EVENTS  # noqa: PLW0603 - process-wide counters
    if not events:
        return
    path = _refused_file(events[0].get("tenant_id"))
    log.error("Control plane refused %s event(s) with HTTP %s; moved to %s", len(events), status, path.name)
    async with _spool_lock:
        BUFFER_DIR.mkdir(parents=True, exist_ok=True)
        size = path.stat().st_size if path.exists() else 0
        with path.open("a", encoding="utf-8") as fh:
            for event in events:
                line = json.dumps({**event, "_refused_status": status}) + "\n"
                if size + len(line.encode("utf-8")) > REFUSED_MAX_BYTES:
                    DROPPED_EVENTS += 1
                    continue
                fh.write(line)
                size += len(line.encode("utf-8"))
                REFUSED_EVENTS += 1


async def _post_event(event: dict[str, Any]) -> bool:
    """True when the event no longer needs to be kept (stored, duplicate, or malformed)."""
    try:
        resp = await control_plane_client().post(
            f"{CONTROL_PLANE_URL}/v1/events/ingest", json=event, headers=_ingest_headers(event.get("tenant_id"))
        )
    except httpx.HTTPError:
        return False
    if resp.is_success:
        return True
    if _permanent_rejection(resp.status_code):
        log.error("Control plane rejected event %s: %s", event.get("event_id"), resp.status_code)
        return True
    if _gives_up(resp.status_code, event):
        await _refuse_events([event], resp.status_code)
        return True
    return False


async def _post_batch(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Send events, one call per tenant (each with its own ingest key); return the ones
    that still need to be kept."""
    by_tenant: dict[str | None, list[dict[str, Any]]] = {}
    for event in events:
        by_tenant.setdefault(event.get("tenant_id"), []).append(event)
    kept: list[dict[str, Any]] = []
    for tenant_id, group in by_tenant.items():
        kept.extend(await _post_tenant_batch(tenant_id, group))
    return kept


async def _post_tenant_batch(tenant_id: str | None, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    try:
        resp = await control_plane_client().post(
            f"{CONTROL_PLANE_URL}/v1/events/ingest-batch", json=events, headers=_ingest_headers(tenant_id)
        )
    except httpx.HTTPError:
        return events
    if resp.status_code in (401, 403):
        refused = [e for e in events if _gives_up(resp.status_code, e)]
        await _refuse_events(refused, resp.status_code)
        return [e for e in events if not _gives_up(resp.status_code, e)]
    if not resp.is_success:
        return events
    results = resp.json().get("results", [])
    if len(results) != len(events):
        return events
    for event, result in zip(events, results, strict=True):
        if result.get("status") != "accepted":
            log.error("Control plane rejected event %s: %s", event.get("event_id"), result.get("error"))
    return []  # accepted, duplicate or permanently rejected: none needs keeping


async def _ship_event(event: dict[str, Any]) -> None:
    """Never blocks or fails the caller's LLM request."""
    if not await _post_event(event):
        await _spool_event(event)


def _ship_in_background(event: dict[str, Any]) -> None:
    task = asyncio.create_task(_ship_event(event))
    _background_tasks.add(task)  # keep a reference so the task is not garbage-collected
    task.add_done_callback(_background_tasks.discard)


async def replay_spool_once() -> int:
    """Re-send spooled events in batches; keep the ones not acknowledged. Returns the
    number no longer kept."""
    replaying = SPOOL_FILE.with_suffix(".replaying")
    async with _spool_lock:
        # Take the spool over, so new events can be spooled while it is replayed. A file
        # left by a replay that was interrupted (crash, restart) is finished first.
        if not replaying.exists():
            if not SPOOL_FILE.exists():
                return 0
            SPOOL_FILE.replace(replaying)
    done = 0
    kept: list[dict[str, Any]] = []
    batch: list[dict[str, Any]] = []
    with replaying.open(encoding="utf-8") as fh:  # streamed: never the whole spool in memory
        for number, line in enumerate(fh, start=1):
            if not line.strip():
                continue
            try:
                batch.append(json.loads(line))
            except ValueError:
                _quarantine(line, number)
                continue
            if len(batch) >= REPLAY_BATCH_SIZE:
                still = await _post_batch(batch)
                kept.extend(still)
                done += len(batch) - len(still)
                batch = []
    if batch:
        still = await _post_batch(batch)
        kept.extend(still)
        done += len(batch) - len(still)
    replaying.unlink()
    for event in kept:
        await _spool_event(event)
    return done


def _quarantine(line: str, number: int) -> None:
    """Move an unreadable spool line aside instead of blocking every event after it."""
    log.error("Unreadable spool line %s moved to %s", number, SPOOL_QUARANTINE.name)
    with contextlib.suppress(OSError), SPOOL_QUARANTINE.open("a", encoding="utf-8") as fh:
        fh.write(line if line.endswith("\n") else line + "\n")


async def _every(seconds: float, job: Any, name: str) -> None:
    while True:
        await asyncio.sleep(seconds)
        try:
            await job()
        except Exception:  # keep the worker alive whatever happens
            log.exception("%s failed", name)


@contextlib.asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    workers = [asyncio.create_task(_every(REPLAY_INTERVAL_SECONDS, replay_spool_once, "Spool replay"))]
    if CREDENTIALS_SOURCE == "control_plane":
        with contextlib.suppress(Exception):
            await refresh_credentials_once()
        workers.append(
            asyncio.create_task(_every(CREDENTIALS_REFRESH_SECONDS, refresh_credentials_once, "Credential refresh"))
        )
    try:
        yield
    finally:
        for worker in workers:
            worker.cancel()
        if _background_tasks:
            await asyncio.gather(*_background_tasks, return_exceptions=True)


# The product version, shared by every component (see tests/test_deployment_config.py).
VERSION = "1.0.0.dev0"
app = FastAPI(title="LLM FinOps Gateway Edge Guard", version=VERSION, lifespan=lifespan)


@app.get("/health")
async def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "component": "gateway-edge-guard",
        "version": VERSION,
        "dropped_events": DROPPED_EVENTS,
        "refused_events": REFUSED_EVENTS,
        "budgets": {
            "fail_mode": BUDGET_FAIL_MODE,
            "counters": "none" if spend_client() is None else "valkey",
            **BUDGET_STATE,
        },
        "residency": {
            "provider_regions": sorted(PROVIDER_REGIONS),
            "trust_client_region": TRUST_CLIENT_REGION,
            "fallback_violations": RESIDENCY_VIOLATIONS,
        },
        "credentials": {
            "source": CREDENTIALS_SOURCE,
            "count": len(VIRTUAL_KEY_CACHE),
            "tenants": len({c.get("tenant_id") for c in VIRTUAL_KEY_CACHE.values()}),
            **CREDENTIALS_STATE,
        },
    }


# ----------------------------------------------------------------------------- proxy


async def _wait_for_disconnect(request: Request) -> None:
    while not await request.is_disconnected():
        await asyncio.sleep(DISCONNECT_POLL_SECONDS)


async def _next_line(lines: AsyncIterator[str]) -> str | None:
    try:
        return await lines.__anext__()
    except StopAsyncIteration:
        return None


def tokens_after_disconnect(usage: dict[str, Any], delivered_chars: int) -> int | None:
    """Output tokens the provider reported beyond what reached the client (estimated at
    four characters a token), or None when the provider reported no usage: then the
    whole output is the upper bound."""
    output = usage.get("completion_tokens", usage.get("output_tokens"))
    if not isinstance(output, int):
        return None
    delivered = -(-delivered_chars // 4)
    return max(0, output - delivered)


def _base_event(
    *,
    request_id: str,
    cred: dict[str, Any],
    use_case_id: str,
    headers: dict[str, str | None],
    attempt: int,
    region: str,
    provider: str,
    platform: str,
    model_req: str,
    prefix_h: str | None,
    req_h: str,
    budget_decision: str,
) -> dict[str, Any]:
    tenant_id = cred["tenant_id"]
    traceparent = headers.get("traceparent")
    return {
        "event_id": request_id,
        "schema_version": "1.2",
        "tenant_id": tenant_id,
        "credential_id": cred["credential_id"],
        "app_id": cred["app_id"],
        "environment": cred["environment"],
        "use_case_id": use_case_id,
        "project_id": headers.get("project") or cred.get("default_project_id"),
        "workflow_id": headers.get("workflow_id"),
        "step_id": headers.get("step"),
        "attempt": attempt,
        "retry_of": headers.get("retry_of"),
        "session_id_hash": _salted_hash(headers.get("session_id"), tenant_id),
        "end_user_id_hash": _salted_hash(headers.get("end_user"), tenant_id),
        "trace_id": traceparent.split("-")[1] if traceparent and traceparent.count("-") >= 3 else None,
        "provider": provider,
        "platform": platform,
        "region": region,
        "model_requested": model_req,
        "prefix_hash": prefix_h,
        "request_hash": req_h,
        "prompt_id": headers.get("prompt_id"),
        "prompt_version": headers.get("prompt_version"),
        "budget_decision": budget_decision,
        "content_captured": False,
    }


def _served_by(resp_json: dict[str, Any], event: dict[str, Any], cred: dict[str, Any]) -> None:
    """If Bifrost reports which provider served the call (after a fallback, say),
    record that provider and its region instead of the requested one."""
    extra = resp_json.get("extra_fields")
    served = extra.get("provider") if isinstance(extra, dict) else None
    if isinstance(served, str) and served and served.lower() != event["provider"]:
        global RESIDENCY_VIOLATIONS  # noqa: PLW0603 - process-wide counter
        provider = served.lower()
        platform = PROVIDER_PLATFORMS.get(provider, f"{provider}_direct")
        region = processing_region(provider, platform, cred, None)
        event.update(provider=provider, platform=platform, region=region or "unknown", routed_by_fallback=True)
        # The call has already been served: a fallback outside policy cannot be refused,
        # so it is flagged on the event, counted on /health and logged as an error.
        allowed = cred.get("allowed_regions") or []
        if allowed and region not in allowed:
            RESIDENCY_VIOLATIONS += 1
            event["residency_violation"] = True
            log.error(
                "Residency: credential %s was served by fallback provider %s in region %s (allowed: %s)",
                cred.get("credential_id"),
                provider,
                region or "unknown",
                ", ".join(allowed),
            )


async def _read_json_body(request: Request) -> Any:
    """The request body as JSON, refusing (413) one larger than MAX_REQUEST_BYTES before
    reading it whole: by Content-Length, and while streaming when it is absent or wrong."""
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > MAX_REQUEST_BYTES:
        raise HTTPException(status_code=413, detail=f"Request body larger than {MAX_REQUEST_BYTES} bytes")
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_REQUEST_BYTES:
            raise HTTPException(status_code=413, detail=f"Request body larger than {MAX_REQUEST_BYTES} bytes")
        chunks.append(chunk)
    try:
        return json.loads(b"".join(chunks))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Request body must be JSON") from exc


@app.api_route("/v1/{path:path}", methods=["POST"])
async def proxy_llm(
    path: str,
    request: Request,
    authorization: str | None = Header(default=None),
    x_llm_use_case: str | None = Header(default=None),
    x_llm_project: str | None = Header(default=None),
    x_llm_workflow_id: str | None = Header(default=None),
    x_llm_step: str | None = Header(default=None),
    x_llm_session_id: str | None = Header(default=None),
    x_llm_end_user: str | None = Header(default=None),
    x_llm_prompt_id: str | None = Header(default=None),
    x_llm_prompt_version: str | None = Header(default=None),
    x_llm_attempt: int = Header(default=1),
    x_llm_retry_of: str | None = Header(default=None),
    x_llm_region: str | None = Header(default=None),
    traceparent: str | None = Header(default=None),
) -> Response:
    t0 = time.perf_counter()
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing virtual key in Authorization header")

    raw_vk = authorization.removeprefix("Bearer ").strip()
    cred = VIRTUAL_KEY_CACHE.get(hashlib.sha256(raw_vk.encode("utf-8")).hexdigest())
    if cred is None or cred.get("status", "active") != "active":
        raise HTTPException(status_code=403, detail="Invalid or revoked virtual key")

    body = await _read_json_body(request)
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Request body must be a JSON object")
    model_req = str(body.get("model", ""))
    tenant_id = cred["tenant_id"]
    provider, platform, bare_model = resolve_provider(model_req, body)

    use_case_id = x_llm_use_case or (cred.get("default_use_case_id") if _grace_active(cred) else None)
    if not use_case_id:
        raise HTTPException(status_code=400, detail="x-llm-use-case header is mandatory after grace period")

    allowed_models = cred.get("allowed_models") or []
    if allowed_models and model_req not in allowed_models and bare_model not in allowed_models:
        raise HTTPException(
            status_code=403,
            detail=f"Model '{model_req}' is not allowed in environment '{cred['environment']}'",
        )

    allowed_regions = cred.get("allowed_regions") or []
    found_region = processing_region(provider, platform, cred, x_llm_region)
    if allowed_regions and found_region is None:
        raise HTTPException(
            status_code=403,
            detail=f"Processing region unknown for {platform}; configure PROVIDER_REGIONS (residency fails closed)",
        )
    if allowed_regions and found_region not in allowed_regions:
        raise HTTPException(status_code=403, detail=f"Region '{found_region}' violates tenant residency policy")
    region = found_region or "unknown"

    await rate_limit_check(cred)
    budget_decision = await budget_check(cred, use_case_id)

    is_stream = bool(body.get("stream", False))
    if is_stream and "stream_options" not in body:
        body["stream_options"] = {"include_usage": True}

    request_id = str(uuid.uuid4())
    ts_start = datetime.now(UTC)
    base = _base_event(
        request_id=request_id,
        cred=cred,
        use_case_id=use_case_id,
        headers={
            "project": x_llm_project,
            "workflow_id": x_llm_workflow_id,
            "step": x_llm_step,
            "session_id": x_llm_session_id,
            "end_user": x_llm_end_user,
            "prompt_id": x_llm_prompt_id,
            "prompt_version": x_llm_prompt_version,
            "traceparent": traceparent,
            "retry_of": x_llm_retry_of[:100] if x_llm_retry_of else None,
        },
        attempt=max(1, x_llm_attempt),
        region=region,
        provider=provider,
        platform=platform,
        model_req=model_req,
        prefix_h=_prefix_hash(body, tenant_id),
        req_h=_request_hash(body, tenant_id),
        budget_decision=budget_decision,
    )
    overhead_ms = round((time.perf_counter() - t0) * 1000, 3)

    upstream_url = f"{UPSTREAM_GATEWAY_URL}/v1/{path}"
    headers_out = {"Content-Type": "application/json", "X-Request-Id": request_id}
    response_headers = {
        "X-Gateway-Overhead-Ms": f"{overhead_ms:.3f}",
        "X-Request-Id": request_id,
        "X-Budget-Status": budget_decision,
    }

    def finish(event_fields: dict[str, Any], ts_end: datetime, ttft_ms: int | None) -> dict[str, Any]:
        return {
            **base,
            **event_fields,
            "latency_ms": {
                "total": int((ts_end - ts_start).total_seconds() * 1000),
                "ttft": ttft_ms,
                "gateway_overhead": overhead_ms,
            },
            "ts_start": ts_start.isoformat(),
            "ts_end": ts_end.isoformat(),
        }

    def upstream_unavailable(exc: httpx.HTTPError) -> JSONResponse:
        """The gateway behind us failed: meter the failed call and answer 502."""
        log.warning("Upstream call failed: %s", type(exc).__name__)
        _ship_in_background(
            finish(
                {
                    "model_served": bare_model,
                    "service_tier": body.get("service_tier", "standard"),
                    "api_mode": "sync",
                    "stream": is_stream,
                    "raw_usage": {},
                    "usage_source": "gateway_estimated",
                    "status": 502,
                    "error_category": "upstream_unavailable",
                    "finish_reason": None,
                },
                datetime.now(UTC),
                None,
            )
        )
        return JSONResponse(
            {"error": {"type": "upstream_unavailable", "message": "The model gateway did not respond"}},
            status_code=502,
            headers=response_headers,
        )

    if not is_stream:
        try:
            resp = await upstream_client().post(upstream_url, json=body, headers=headers_out)
        except httpx.HTTPError as exc:
            return upstream_unavailable(exc)
        ts_end = datetime.now(UTC)
        resp_json: dict[str, Any] = {}
        if resp.headers.get("content-type", "").startswith("application/json"):
            with contextlib.suppress(ValueError):
                parsed = resp.json()
                resp_json = parsed if isinstance(parsed, dict) else {}
        usage_block = resp_json.get("usage") or {}
        event = finish(
            {
                "model_served": resp_json.get("model", bare_model),
                "service_tier": resp_json.get("service_tier", body.get("service_tier", "standard")),
                "api_mode": "sync",
                "stream": False,
                "raw_usage": usage_block,
                "usage_source": "provider_reported" if usage_block else "gateway_estimated",
                "status": resp.status_code,
                "finish_reason": ((resp_json.get("choices") or [{}])[0] or {}).get("finish_reason"),
            },
            ts_end,
            None,
        )
        _served_by(resp_json, event, cred)
        _ship_in_background(event)
        if resp_json or not resp.content:
            return JSONResponse(content=resp_json, status_code=resp.status_code, headers=response_headers)
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            media_type=resp.headers.get("content-type"),
            headers=response_headers,
        )

    # Streaming: open the upstream response first so its status reaches the client.
    upstream_req = upstream_client().build_request("POST", upstream_url, json=body, headers=headers_out)
    try:
        upstream_resp = await upstream_client().send(upstream_req, stream=True)
    except httpx.HTTPError as exc:
        return upstream_unavailable(exc)
    if upstream_resp.status_code >= 400:
        content = await upstream_resp.aread()
        await upstream_resp.aclose()
        event = finish(
            {
                "model_served": bare_model,
                "service_tier": body.get("service_tier", "standard"),
                "api_mode": "sync",
                "stream": True,
                "raw_usage": {},
                "usage_source": "gateway_estimated",
                "status": upstream_resp.status_code,
                "finish_reason": None,
            },
            datetime.now(UTC),
            None,
        )
        _ship_in_background(event)
        return Response(
            content=content,
            status_code=upstream_resp.status_code,
            media_type=upstream_resp.headers.get("content-type", "application/json"),
            headers=response_headers,
        )

    async def stream_generator() -> AsyncIterator[bytes]:
        completed = False
        client_disconnected = False
        final_usage: dict[str, Any] = {}
        model_served = bare_model
        finish_reason: str | None = None
        ttft_ms: int | None = None
        delivered_chars = 0  # streamed answer text, to estimate the tokens the client got
        lines = upstream_resp.aiter_lines()
        # Watch for the client leaving while we wait on the model, not only between chunks.
        watcher = asyncio.create_task(_wait_for_disconnect(request))
        try:
            while True:
                pending = asyncio.ensure_future(_next_line(lines))
                done, _ = await asyncio.wait({pending, watcher}, return_when=asyncio.FIRST_COMPLETED)
                if pending not in done:
                    pending.cancel()
                    with contextlib.suppress(asyncio.CancelledError, StopAsyncIteration, httpx.HTTPError):
                        await pending
                    client_disconnected = True
                    break
                line = pending.result()
                if line is None:
                    break
                if ttft_ms is None:
                    ttft_ms = int((datetime.now(UTC) - ts_start).total_seconds() * 1000)
                if line.startswith("data: ") and line != "data: [DONE]":
                    try:
                        chunk = json.loads(line[6:])
                        model_served = chunk.get("model", model_served)
                        if chunk.get("usage"):
                            final_usage = chunk["usage"]
                        for choice in chunk.get("choices") or []:
                            if isinstance(choice, dict):
                                if choice.get("finish_reason"):
                                    finish_reason = choice["finish_reason"]
                                delta = choice.get("delta")
                                if isinstance(delta, dict) and isinstance(delta.get("content"), str):
                                    delivered_chars += len(delta["content"])
                    except (ValueError, AttributeError):
                        pass
                yield (line + "\n").encode("utf-8")
            completed = not client_disconnected
        finally:
            watcher.cancel()
            # Closing the upstream response cancels generation the client no longer wants.
            await upstream_resp.aclose()
            disconnected = client_disconnected or not completed
            fields: dict[str, Any] = {
                "model_served": model_served,
                "service_tier": body.get("service_tier", "standard"),
                "api_mode": "sync",
                "stream": True,
                "raw_usage": final_usage,
                "usage_source": "provider_reported" if final_usage else "gateway_estimated",
                "status": 499 if disconnected else upstream_resp.status_code,
                "client_disconnected": disconnected,
                "finish_reason": finish_reason,
            }
            if disconnected:
                fields["tokens_after_disconnect"] = tokens_after_disconnect(final_usage, delivered_chars)
            _ship_in_background(finish(fields, datetime.now(UTC), ttft_ms))

    return StreamingResponse(
        stream_generator(),
        status_code=upstream_resp.status_code,
        media_type="text/event-stream",
        headers=response_headers,
    )
