"""Per-tenant encryption keys (envelope encryption).

Each tenant gets its own data key (DEK). Tenant secrets (the gateway hashing salt,
cost-connector admin keys) are encrypted with AES-256-GCM under that DEK, with the
tenant and secret name as associated data, so a ciphertext cannot be moved to
another tenant or name. The DEK is stored only wrapped by a key-encryption key (KEK)
held in a key service:

- ``local``: one KEK from ``LOCAL_MASTER_KEY`` (32 bytes, base64). For single-server
  installs; keep the variable out of backups.
- ``vault``: HashiCorp Vault Transit, one Transit key per tenant
  (``<prefix><tenant_id>``).
- ``aws-kms``: AWS KMS, one customer managed key per tenant (needs boto3).

Offboarding a tenant destroys its keys ("crypto-shredding"): with Vault or KMS the
tenant's KEK is deleted (KMS after its waiting period), so copies of the wrapped DEK
in old backups cannot be opened either. With ``local`` only the wrapped DEK is
deleted; old backups still hold it, so purge or expire backups as your policy says.
"""

from __future__ import annotations

import base64
import os
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


@dataclass(frozen=True)
class TenantKey:
    tenant_id: str
    key_version: int
    provider: str
    key_ref: str  # the KEK's identifier in the key service
    wrapped_dek: bytes | None  # None once destroyed
    status: str = "active"  # active | destroyed
    created_at: datetime | None = None


@dataclass(frozen=True)
class TenantSecret:
    tenant_id: str
    name: str
    ciphertext: bytes  # nonce (12 bytes) || AES-GCM ciphertext and tag
    key_version: int
    updated_by: str
    updated_at: datetime | None = None


class KeyService(Protocol):
    name: str

    def create_kek(self, tenant_id: str) -> str:
        """Create (or find) the tenant's KEK; return its reference."""
        ...

    def wrap(self, key_ref: str, tenant_id: str, dek: bytes) -> bytes: ...
    def unwrap(self, key_ref: str, tenant_id: str, wrapped: bytes) -> bytes: ...
    def destroy_kek(self, key_ref: str) -> None: ...


class LocalKeyService:
    """One master key from the environment wraps every tenant's DEK."""

    name = "local"

    def __init__(self, master_key: bytes) -> None:
        if len(master_key) != 32:
            raise ValueError("LOCAL_MASTER_KEY must decode to 32 bytes (openssl rand -base64 32)")
        self._aead = AESGCM(master_key)

    @classmethod
    def from_env(cls) -> LocalKeyService:
        raw = os.environ.get("LOCAL_MASTER_KEY", "")
        try:
            return cls(base64.b64decode(raw, validate=True))
        except ValueError as exc:
            raise ValueError("LOCAL_MASTER_KEY must be 32 bytes, base64-encoded") from exc

    def create_kek(self, tenant_id: str) -> str:
        return "local:master"

    def wrap(self, key_ref: str, tenant_id: str, dek: bytes) -> bytes:
        nonce = secrets.token_bytes(12)
        return nonce + self._aead.encrypt(nonce, dek, f"dek:{tenant_id}".encode())

    def unwrap(self, key_ref: str, tenant_id: str, wrapped: bytes) -> bytes:
        return self._aead.decrypt(wrapped[:12], wrapped[12:], f"dek:{tenant_id}".encode())

    def destroy_kek(self, key_ref: str) -> None:
        """The master key is shared; destroying a tenant deletes its wrapped DEK only."""


class VaultTransitKeyService:
    """HashiCorp Vault Transit. The token needs create, encrypt, decrypt, config and
    delete on ``transit/keys/<prefix>*``."""

    name = "vault"

    def __init__(
        self,
        address: str,
        token: str,
        mount: str = "transit",
        key_prefix: str = "llm-finops-",
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.mount = mount.strip("/")
        self.prefix = key_prefix
        self.http = httpx.Client(
            base_url=address.rstrip("/"), headers={"X-Vault-Token": token}, timeout=10, transport=transport
        )

    @classmethod
    def from_env(cls) -> VaultTransitKeyService:
        return cls(
            os.environ["VAULT_ADDR"],
            os.environ["VAULT_TOKEN"],
            os.getenv("VAULT_TRANSIT_MOUNT", "transit"),
            os.getenv("VAULT_KEY_PREFIX", "llm-finops-"),
        )

    def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        resp = self.http.post(f"/v1/{self.mount}/{path}", json=body)
        resp.raise_for_status()
        return resp.json() if resp.content else {}

    def create_kek(self, tenant_id: str) -> str:
        key = f"{self.prefix}{tenant_id}"
        self._post(f"keys/{key}", {"type": "aes256-gcm96"})
        return key

    def wrap(self, key_ref: str, tenant_id: str, dek: bytes) -> bytes:
        out = self._post(f"encrypt/{key_ref}", {"plaintext": base64.b64encode(dek).decode()})
        return str(out["data"]["ciphertext"]).encode()

    def unwrap(self, key_ref: str, tenant_id: str, wrapped: bytes) -> bytes:
        out = self._post(f"decrypt/{key_ref}", {"ciphertext": wrapped.decode()})
        return base64.b64decode(out["data"]["plaintext"])

    def destroy_kek(self, key_ref: str) -> None:
        self._post(f"keys/{key_ref}/config", {"deletion_allowed": True})
        resp = self.http.delete(f"/v1/{self.mount}/keys/{key_ref}")
        resp.raise_for_status()


class AwsKmsKeyService:
    """AWS KMS, one symmetric customer managed key per tenant. The role needs
    kms:CreateKey, kms:TagResource, kms:Encrypt, kms:Decrypt and
    kms:ScheduleKeyDeletion."""

    name = "aws-kms"

    def __init__(self, client: Any, pending_window_days: int = 7) -> None:
        self.kms = client
        self.pending_window_days = pending_window_days

    @classmethod
    def from_env(cls) -> AwsKmsKeyService:
        import boto3  # type: ignore[import-not-found,unused-ignore]  # noqa: PLC0415 - optional dependency

        return cls(boto3.client("kms"), int(os.getenv("KMS_DELETION_WINDOW_DAYS", "7")))

    def create_kek(self, tenant_id: str) -> str:
        out = self.kms.create_key(
            Description=f"llm-finops tenant {tenant_id}",
            KeyUsage="ENCRYPT_DECRYPT",
            Tags=[{"TagKey": "llm-finops-tenant", "TagValue": tenant_id}],
        )
        return str(out["KeyMetadata"]["Arn"])

    def wrap(self, key_ref: str, tenant_id: str, dek: bytes) -> bytes:
        out = self.kms.encrypt(KeyId=key_ref, Plaintext=dek, EncryptionContext={"tenant": tenant_id})
        return bytes(out["CiphertextBlob"])

    def unwrap(self, key_ref: str, tenant_id: str, wrapped: bytes) -> bytes:
        out = self.kms.decrypt(KeyId=key_ref, CiphertextBlob=wrapped, EncryptionContext={"tenant": tenant_id})
        return bytes(out["Plaintext"])

    def destroy_kek(self, key_ref: str) -> None:
        self.kms.schedule_key_deletion(KeyId=key_ref, PendingWindowInDays=self.pending_window_days)


def key_service_from_env() -> KeyService | None:
    provider = os.getenv("TENANT_KEY_PROVIDER", "").strip().lower()
    if not provider:
        return LocalKeyService.from_env() if os.getenv("LOCAL_MASTER_KEY") else None
    if provider == "local":
        return LocalKeyService.from_env()
    if provider == "vault":
        return VaultTransitKeyService.from_env()
    if provider == "aws-kms":
        return AwsKmsKeyService.from_env()
    raise ValueError(f"Unknown TENANT_KEY_PROVIDER {provider!r}; use local, vault or aws-kms")


class KeyStore(Protocol):
    def active_tenant_key(self, tenant_id: str) -> TenantKey | None: ...
    def save_tenant_key(self, key: TenantKey) -> None: ...
    def tenant_keys(self, tenant_id: str) -> list[TenantKey]: ...
    def destroy_tenant_keys(self, tenant_id: str) -> int: ...
    def put_tenant_secret(self, secret: TenantSecret) -> None: ...
    def get_tenant_secret(self, tenant_id: str, name: str) -> TenantSecret | None: ...
    def list_tenant_secrets(self, tenant_id: str) -> list[TenantSecret]: ...


class KeyringUnavailableError(RuntimeError):
    pass


class Keyring:
    """Encrypts and decrypts tenant secrets. DEKs are cached in memory briefly."""

    def __init__(self, store: KeyStore, service: KeyService | None) -> None:
        self.store = store
        self.service = service
        self._deks: dict[tuple[str, int], bytes] = {}

    @property
    def available(self) -> bool:
        return self.service is not None

    def _require(self) -> KeyService:
        if self.service is None:
            raise KeyringUnavailableError(
                "No tenant key service is configured: set TENANT_KEY_PROVIDER (local, vault or aws-kms)."
            )
        return self.service

    def provision(self, tenant_id: str) -> TenantKey:
        """Create the tenant's KEK and first DEK (idempotent)."""
        existing = self.store.active_tenant_key(tenant_id)
        if existing is not None:
            return existing
        service = self._require()
        key_ref = service.create_kek(tenant_id)
        dek = AESGCM.generate_key(bit_length=256)
        key = TenantKey(tenant_id, 1, service.name, key_ref, service.wrap(key_ref, tenant_id, dek), "active")
        self.store.save_tenant_key(key)
        self._deks[(tenant_id, 1)] = dek
        return key

    def _dek(self, tenant_id: str, version: int | None = None) -> tuple[int, bytes]:
        service = self._require()
        keys = [k for k in self.store.tenant_keys(tenant_id) if k.status == "active" and k.wrapped_dek]
        if version is not None:
            keys = [k for k in keys if k.key_version == version]
        if not keys:
            raise KeyringUnavailableError(f"Tenant {tenant_id} has no active data key")
        key = max(keys, key=lambda k: k.key_version)
        cached = self._deks.get((tenant_id, key.key_version))
        if cached is None:
            assert key.wrapped_dek is not None
            cached = service.unwrap(key.key_ref, tenant_id, key.wrapped_dek)
            self._deks[(tenant_id, key.key_version)] = cached
        return key.key_version, cached

    def put_secret(self, tenant_id: str, name: str, value: str, actor: str) -> None:
        version, dek = self._dek(tenant_id)
        nonce = secrets.token_bytes(12)
        blob = nonce + AESGCM(dek).encrypt(nonce, value.encode("utf-8"), f"{tenant_id}:{name}".encode())
        self.store.put_tenant_secret(TenantSecret(tenant_id, name, blob, version, actor, datetime.now(UTC)))

    def get_secret(self, tenant_id: str, name: str) -> str | None:
        secret = self.store.get_tenant_secret(tenant_id, name)
        if secret is None:
            return None
        _, dek = self._dek(tenant_id, secret.key_version)
        blob = secret.ciphertext
        return AESGCM(dek).decrypt(blob[:12], blob[12:], f"{tenant_id}:{name}".encode()).decode("utf-8")

    def destroy(self, tenant_id: str) -> int:
        """Crypto-shred: destroy the tenant's KEKs and wrapped DEKs."""
        service = self.service
        for key in self.store.tenant_keys(tenant_id):
            if key.status == "active" and service is not None and key.provider == service.name:
                service.destroy_kek(key.key_ref)
        for k in list(self._deks):
            if k[0] == tenant_id:
                del self._deks[k]
        return self.store.destroy_tenant_keys(tenant_id)
