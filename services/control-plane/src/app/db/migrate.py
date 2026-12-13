"""Database migrations and application-role setup.

    python -m app.db.migrate            # upgrade to the latest schema
    python -m app.db.migrate --current  # print the applied revision

Connects with DATABASE_ADMIN_URL (an owner or superuser account). After upgrading it
creates or updates the login role named by APP_DB_USER / APP_DB_PASSWORD as a member
of finops_app_rw, so the application itself never connects with owner rights.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import psycopg
from alembic import command
from alembic.config import Config
from psycopg import sql

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


def _sqlalchemy_url(url: str) -> str:
    for prefix in ("postgresql://", "postgres://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix) :]
    return url


def alembic_config(admin_url: str) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    # ConfigParser interpolation: escape any % in passwords.
    cfg.set_main_option("sqlalchemy.url", _sqlalchemy_url(admin_url).replace("%", "%%"))
    return cfg


def upgrade(admin_url: str, revision: str = "head") -> None:
    command.upgrade(alembic_config(admin_url), revision)


def ensure_app_role(admin_url: str, user: str, password: str) -> None:
    """Create or update the application's login role. It is never a superuser and never
    has BYPASSRLS, so row-level security applies to every query it runs."""
    with psycopg.connect(admin_url, autocommit=True) as conn:
        exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (user,)).fetchone()
        verb = sql.SQL("ALTER ROLE") if exists else sql.SQL("CREATE ROLE")
        conn.execute(
            sql.SQL("{} {} LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEROLE NOCREATEDB PASSWORD {}").format(
                verb, sql.Identifier(user), sql.Literal(password)
            )
        )
        conn.execute(sql.SQL("GRANT finops_app_rw TO {}").format(sql.Identifier(user)))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--current", action="store_true", help="print the applied revision and exit")
    args = parser.parse_args(argv)

    admin_url = os.environ.get("DATABASE_ADMIN_URL")
    if not admin_url:
        print("DATABASE_ADMIN_URL is not set", file=sys.stderr)
        return 2
    if args.current:
        command.current(alembic_config(admin_url))
        return 0
    upgrade(admin_url)
    user, password = os.environ.get("APP_DB_USER"), os.environ.get("APP_DB_PASSWORD")
    if user and password:
        ensure_app_role(admin_url, user, password)
        print(f"Application role {user!r} is ready.")
    else:
        print("APP_DB_USER / APP_DB_PASSWORD not set: application role not created.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
