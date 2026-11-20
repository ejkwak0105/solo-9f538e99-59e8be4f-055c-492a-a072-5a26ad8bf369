"""Helpers for the real-database test suites.

Both suites provision their own role and database from ``TEST_DATABASE_URL``
(the admin connection).  Connection URLs are rebuilt explicitly instead of
string-replacing the database name, so the role/database cannot be mixed up.
"""

from __future__ import annotations

from urllib.parse import urlsplit, urlunsplit

import psycopg


def build_url(
    base_url: str,
    *,
    user: str | None = None,
    password: str | None = None,
    dbname: str | None = None,
) -> str:
    parts = urlsplit(base_url)
    netloc = parts.netloc
    if user is not None:
        credentials = user if password is None else f"{user}:{password}"
        netloc = f"{credentials}@{netloc.rsplit('@', 1)[-1]}"
    path = parts.path if dbname is None else f"/{dbname}"
    return urlunsplit((parts.scheme, netloc, path, parts.query, parts.fragment))


def provision(admin_url: str, role: str, password: str, database: str) -> str:
    """(Re)create role + database and return a URL for the app to use."""
    with psycopg.connect(admin_url, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {database} WITH (FORCE)")
        try:
            conn.execute(f"CREATE ROLE {role} LOGIN PASSWORD '{password}'")
        except psycopg.errors.DuplicateObject:
            pass
        conn.execute(f"CREATE DATABASE {database} OWNER {role}")
    with psycopg.connect(build_url(admin_url, dbname=database), autocommit=True) as conn:
        conn.execute(f"GRANT CREATE, USAGE ON SCHEMA public TO {role}")
    return build_url(admin_url, user=role, password=password, dbname=database)
