"""
Guards for tests that use external infrastructure (Postgres, Kafka).

Test Data Isolation (CLAUDE.md, AGENTS.md): automated tests may only use
throwaway test databases.  A test marked ``pg`` gets its DSN from
``AR_TEST_PG_DSN`` and runs only when the DSN points at a local host and a
database whose name ends in ``_test``.  A test marked ``kafka`` runs only when
``AR_TEST_KAFKA_BOOTSTRAP`` names a local broker.  Without these variables
the tests are skipped, so the default suite needs no services.
"""

from __future__ import annotations

import os
from urllib.parse import urlsplit

LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "postgres", "kafka"})
PG_DSN_VAR = "AR_TEST_PG_DSN"
KAFKA_VAR = "AR_TEST_KAFKA_BOOTSTRAP"


class UnsafeTestTarget(RuntimeError):
    """The configured test service is not an isolated, local test target."""


def check_pg_dsn(dsn: str) -> str:
    """Return the DSN if it is a local ``*_test`` database; raise otherwise."""
    parts = urlsplit(dsn)
    if parts.scheme not in {"postgresql", "postgres"}:
        raise UnsafeTestTarget(f"{PG_DSN_VAR} must be a postgresql:// URL.")
    host = (parts.hostname or "").lower()
    if host not in LOCAL_HOSTS:
        raise UnsafeTestTarget(f"{PG_DSN_VAR} must point at a local host, not {host or '(none)'}.")
    database = parts.path.lstrip("/")
    if not database.endswith("_test"):
        raise UnsafeTestTarget(f"{PG_DSN_VAR} must name a database ending in '_test', not {database or '(none)'}.")
    return dsn


def check_kafka_bootstrap(bootstrap: str) -> str:
    """Return the bootstrap list if every broker is local; raise otherwise."""
    hosts = [b.strip() for b in bootstrap.split(",") if b.strip()]
    if not hosts:
        raise UnsafeTestTarget(f"{KAFKA_VAR} is empty.")
    for broker in hosts:
        host = broker.rsplit(":", 1)[0].strip("[]").lower()
        if host not in LOCAL_HOSTS:
            raise UnsafeTestTarget(f"{KAFKA_VAR} must name local brokers only, not {host}.")
    return bootstrap


def pg_dsn() -> str | None:
    value = os.environ.get(PG_DSN_VAR, "").strip()
    return check_pg_dsn(value) if value else None


def kafka_bootstrap() -> str | None:
    value = os.environ.get(KAFKA_VAR, "").strip()
    return check_kafka_bootstrap(value) if value else None
