"""Outbound URL policy for tenant-supplied identity provider addresses (SSRF)."""

from __future__ import annotations

from typing import Any

import pytest
from app.api.auth import IdpRegistry, _Provider, default_jwks_factory
from app.security.urls import UrlPolicy
from app.store.memory import MemoryStore


def _policy(address: str, private_hosts: tuple[str, ...] = ()) -> UrlPolicy:
    return UrlPolicy(private_hosts, resolver=lambda host: [address])


@pytest.mark.parametrize(
    "address",
    ["127.0.0.1", "10.0.0.8", "172.16.4.1", "192.168.1.1", "169.254.169.254", "::1", "fd00::1", "224.0.0.1", "0.0.0.0"],
)
def test_private_and_special_addresses_are_refused(address: str) -> None:
    with pytest.raises(ValueError, match="non-public"):
        _policy(address).check("https://idp.example.com/realms/x")


def test_public_https_is_allowed_and_other_schemes_refused() -> None:
    policy = _policy("93.184.216.34")
    policy.check("https://idp.example.com/realms/x")
    for url in ("http://idp.example.com", "file:///etc/passwd", "https://user:pw@idp.example.com", "https:///x"):
        with pytest.raises(ValueError):
            policy.check(url)


def test_literal_ip_hosts_are_checked_without_dns() -> None:
    policy = UrlPolicy(resolver=lambda host: pytest.fail("must not resolve an IP literal"))
    with pytest.raises(ValueError):
        policy.check("https://169.254.169.254/latest/meta-data")


def test_operator_can_allow_a_private_identity_provider() -> None:
    _policy("10.0.0.8", private_hosts=("keycloak.corp.internal",)).check("https://keycloak.corp.internal/realms/x")


def test_unresolvable_hosts_are_refused() -> None:
    def fail(host: str) -> list[str]:
        raise OSError("no such host")

    with pytest.raises(ValueError, match="resolve"):
        UrlPolicy(resolver=fail).check("https://nowhere.invalid")


def test_registry_vets_tenant_provider_urls_before_fetching() -> None:
    fetched: list[str] = []

    def factory(issuer: str, jwks_url: str | None) -> Any:
        fetched.append(issuer)
        return object()

    registry = IdpRegistry(MemoryStore(), None, "t1", factory, url_policy=_policy("169.254.169.254"))
    tenant_provider = _Provider("t1", "https://metadata.example", "client", None, "groups", {}, None)
    with pytest.raises(ValueError):
        registry._client(tenant_provider)  # noqa: SLF001 - the fetch path under test
    assert fetched == []
    # The operator's own (deployment) provider is trusted and not vetted.
    registry._client(_Provider(None, "https://idp.internal", "client", None, "groups", {}, None))  # noqa: SLF001
    assert fetched == ["https://idp.internal"]


def test_discovery_must_name_the_same_issuer(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    class Resp:
        def raise_for_status(self) -> None: ...

        def json(self) -> dict[str, str]:
            return {"issuer": "https://evil.example", "jwks_uri": "https://evil.example/keys"}

    monkeypatch.setattr(httpx, "get", lambda *a, **k: Resp())
    with pytest.raises(ValueError, match="different issuer"):
        default_jwks_factory("https://idp.example.com", None)


def test_identity_provider_with_a_private_issuer_is_refused() -> None:
    from app.api.main import create_app
    from app.config import Settings
    from fastapi.testclient import TestClient

    key = "k" * 32
    app = create_app(Settings(bootstrap_admin_key=key), store=MemoryStore(), url_policy=_policy("10.1.2.3"))
    resp = TestClient(app).put(
        "/v1/admin/identity-provider",
        json={"issuer": "https://idp.corp.example", "client_id": "ui"},
        headers={"X-API-Key": key},
    )
    assert resp.status_code == 422
    assert "non-public" in resp.json()["detail"]
