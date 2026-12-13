"""Tenant envelope encryption with each key service: local master key, Vault Transit
(against a fake Transit API) and AWS KMS (against a fake client)."""

from __future__ import annotations

import base64
import json
import secrets
from typing import Any

import httpx
import pytest
from app.keyring import (
    AwsKmsKeyService,
    Keyring,
    KeyringUnavailableError,
    KeyService,
    LocalKeyService,
    VaultTransitKeyService,
    key_service_from_env,
)
from app.store.base import Tenant
from app.store.memory import MemoryStore
from cryptography.exceptions import InvalidTag


class FakeTransit:
    """Enough of Vault Transit: keys, encrypt, decrypt, config, delete."""

    def __init__(self) -> None:
        self.keys: dict[str, dict[str, Any]] = {}
        self.calls: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["X-Vault-Token"] == "vault-token"
        path = request.url.path
        self.calls.append(f"{request.method} {path}")
        _, _, mount, op, name, *rest = path.split("/")
        assert mount == "transit"
        body = json.loads(request.content) if request.content else {}
        if request.method == "DELETE":
            if not self.keys[name]["deletion_allowed"]:
                return httpx.Response(400, json={"errors": ["deletion is not allowed for this key"]})
            del self.keys[name]
            return httpx.Response(204)
        if op == "keys" and rest == ["config"]:
            self.keys[name]["deletion_allowed"] = body["deletion_allowed"]
            return httpx.Response(204)
        if op == "keys":
            self.keys.setdefault(name, {"secret": secrets.token_bytes(8), "deletion_allowed": False})
            return httpx.Response(204)
        if name not in self.keys:
            return httpx.Response(400, json={"errors": ["encryption key not found"]})
        secret = self.keys[name]["secret"]
        if op == "encrypt":
            raw = secret + base64.b64decode(body["plaintext"])
            return httpx.Response(200, json={"data": {"ciphertext": "vault:v1:" + base64.b64encode(raw).decode()}})
        raw = base64.b64decode(body["ciphertext"].removeprefix("vault:v1:"))
        assert raw[:8] == secret
        return httpx.Response(200, json={"data": {"plaintext": base64.b64encode(raw[8:]).decode()}})


class FakeKms:
    def __init__(self) -> None:
        self.keys: dict[str, str] = {}  # arn -> state
        self.tags: dict[str, str] = {}

    def create_key(self, **kw: Any) -> dict[str, Any]:
        arn = f"arn:aws:kms:ap-south-1:111122223333:key/{len(self.keys) + 1}"
        self.keys[arn] = "Enabled"
        self.tags[arn] = kw["Tags"][0]["TagValue"]
        return {"KeyMetadata": {"Arn": arn}}

    def encrypt(self, KeyId: str, Plaintext: bytes, EncryptionContext: dict[str, str]) -> dict[str, Any]:  # noqa: N803
        assert self.keys[KeyId] == "Enabled"
        return {"CiphertextBlob": json.dumps([KeyId, EncryptionContext, Plaintext.hex()]).encode()}

    def decrypt(self, KeyId: str, CiphertextBlob: bytes, EncryptionContext: dict[str, str]) -> dict[str, Any]:  # noqa: N803
        key, ctx, hexed = json.loads(CiphertextBlob)
        if self.keys.get(KeyId) != "Enabled" or key != KeyId or ctx != EncryptionContext:
            raise PermissionError("AccessDeniedException")
        return {"Plaintext": bytes.fromhex(hexed)}

    def schedule_key_deletion(self, KeyId: str, PendingWindowInDays: int) -> None:  # noqa: N803
        assert 7 <= PendingWindowInDays <= 30
        self.keys[KeyId] = "PendingDeletion"


def _services() -> list[tuple[str, KeyService, Any]]:
    transit = FakeTransit()
    kms = FakeKms()
    return [
        ("local", LocalKeyService(secrets.token_bytes(32)), None),
        (
            "vault",
            VaultTransitKeyService(
                "https://vault.internal:8200", "vault-token", transport=httpx.MockTransport(transit)
            ),
            transit,
        ),
        ("aws-kms", AwsKmsKeyService(kms), kms),
    ]


@pytest.mark.parametrize(("name", "service", "backend"), _services(), ids=["local", "vault", "aws-kms"])
def test_secrets_round_trip_and_are_shredded(name: str, service: KeyService, backend: Any) -> None:
    store = MemoryStore()
    for t in ("bank-a", "bank-b"):
        store.ensure_tenant(Tenant(t, t))
    ring = Keyring(store, service)
    key_a = ring.provision("bank-a")
    assert ring.provision("bank-a").key_ref == key_a.key_ref  # idempotent
    ring.provision("bank-b")
    assert key_a.provider == name and key_a.wrapped_dek
    ring.put_secret("bank-a", "hash_salt", "salt-a", "platform:test")
    ring.put_secret("bank-b", "hash_salt", "salt-b", "platform:test")

    fresh = Keyring(store, service)  # no cached DEKs: unwraps through the service
    assert fresh.get_secret("bank-a", "hash_salt") == "salt-a"
    assert fresh.get_secret("bank-a", "missing") is None
    # A ciphertext moved to another tenant or name does not decrypt.
    stolen = store.get_tenant_secret("bank-a", "hash_salt")
    assert stolen is not None
    from dataclasses import replace

    store.put_tenant_secret(replace(stolen, tenant_id="bank-b", name="hash_salt"))
    with pytest.raises(InvalidTag):
        fresh.get_secret("bank-b", "hash_salt")

    assert ring.destroy("bank-a") == 1
    with pytest.raises(KeyringUnavailableError):
        Keyring(store, service).get_secret("bank-a", "hash_salt")
    if name == "vault":
        assert key_a.key_ref not in backend.keys
    if name == "aws-kms":
        assert backend.keys[key_a.key_ref] == "PendingDeletion" and backend.tags[key_a.key_ref] == "bank-a"


def test_without_a_key_service_secrets_are_refused() -> None:
    ring = Keyring(MemoryStore(), None)
    assert not ring.available
    with pytest.raises(KeyringUnavailableError):
        ring.provision("bank-a")


def test_key_service_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("TENANT_KEY_PROVIDER", "LOCAL_MASTER_KEY"):
        monkeypatch.delenv(var, raising=False)
    assert key_service_from_env() is None
    monkeypatch.setenv("LOCAL_MASTER_KEY", base64.b64encode(b"x" * 32).decode())
    assert isinstance(key_service_from_env(), LocalKeyService)
    monkeypatch.setenv("TENANT_KEY_PROVIDER", "vault")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.internal:8200")
    monkeypatch.setenv("VAULT_TOKEN", "t")
    assert isinstance(key_service_from_env(), VaultTransitKeyService)
    monkeypatch.setenv("TENANT_KEY_PROVIDER", "hsm")
    with pytest.raises(ValueError, match="Unknown TENANT_KEY_PROVIDER"):
        key_service_from_env()
    monkeypatch.setenv("TENANT_KEY_PROVIDER", "local")
    monkeypatch.setenv("LOCAL_MASTER_KEY", base64.b64encode(b"short").decode())
    with pytest.raises(ValueError, match="32 bytes"):
        key_service_from_env()
