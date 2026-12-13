"""Shared test fixtures.

``postgres_app_dsn``: a migrated PostgreSQL database and a DSN for the non-superuser
application role. Uses TEST_DATABASE_ADMIN_URL if set (CI), else an embedded server
from the ``pgserver`` package; skips the requesting test if neither is available.
"""

from __future__ import annotations

import os
import secrets
import tempfile
from collections.abc import Iterator
from urllib.parse import urlsplit, urlunsplit

import pytest


def _with_credentials(url: str, user: str, password: str) -> str:
    parts = urlsplit(url)
    host = parts.hostname or "localhost"
    netloc = f"{user}:{password}@{host}" + (f":{parts.port}" if parts.port else "")
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


@pytest.fixture(scope="session")
def postgres_admin_url() -> Iterator[str]:
    url = os.getenv("TEST_DATABASE_ADMIN_URL")
    if url:
        yield url
        return
    try:
        import pgserver
    except ImportError:
        pytest.skip("no PostgreSQL: set TEST_DATABASE_ADMIN_URL or pip install pgserver")
    server = pgserver.get_server(tempfile.mkdtemp(prefix="llm-finops-pg-"), cleanup_mode="stop")
    yield server.get_uri()


@pytest.fixture(scope="session")
def postgres_app_dsn(postgres_admin_url: str) -> str:
    from app.db import migrate

    migrate.upgrade(postgres_admin_url)
    password = secrets.token_urlsafe(16)
    migrate.ensure_app_role(postgres_admin_url, "finops_app_test", password)
    return _with_credentials(postgres_admin_url, "finops_app_test", password)
