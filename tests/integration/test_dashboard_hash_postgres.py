"""Run only against a disposable database explicitly supplied for this regression."""
import hashlib
import os
import time
import uuid

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from api.routers.tenant import _quality_log_external_user_hash


@pytest.fixture
def connection():
    url = os.getenv("DASHBOARD_REGRESSION_DATABASE_URL")
    if not url:
        pytest.skip("Dedicated dashboard regression PostgreSQL required")
    parsed = make_url(url)
    assert parsed.host == "127.0.0.1"
    assert parsed.database == "memoryos_dashboard_regression"
    engine = create_engine(url, poolclass=NullPool)
    with engine.connect() as conn, conn.begin():
        conn.execute(text("SET LOCAL search_path TO pg_catalog, public"))
        conn.execute(text("CREATE TABLE public.call_quality_log (tenant_id uuid, external_user_id varchar)"))
        yield conn
        # Roll back the temporary table and inserted synthetic row.
        conn.rollback()
    engine.dispose()


@pytest.mark.parametrize("owner", ["synthetic", "हिन्दी", "Hinglish résumé", "😀", "", None])
def test_quality_identity_hash_matches_utf8_without_pgcrypto(connection, owner):
    tenant = uuid.UUID("e63059bd-ef00-45f0-913b-1b9357c81854")
    connection.execute(text("INSERT INTO public.call_quality_log VALUES (:tenant, :owner)"),
                       {"tenant": tenant, "owner": owner})
    actual = connection.scalar(select(_quality_log_external_user_hash()))
    expected = hashlib.sha256(f"{tenant}:{owner or ''}".encode("utf-8")).hexdigest()
    assert actual == expected
    assert connection.scalar(text("SELECT count(*) FROM pg_extension WHERE extname='pgcrypto'")) == 0


def test_null_pool_releases_repeated_real_postgres_sessions(connection):
    from api.db.database import build_sync_session_factory

    url = os.environ["DASHBOARD_REGRESSION_DATABASE_URL"]
    old_mode = os.environ.get("DB_SYNC_POOL_MODE")
    os.environ["DB_SYNC_POOL_MODE"] = "null"
    count_query = text(
        "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid()"
    )
    connection.execute(text("SELECT pg_stat_clear_snapshot()"))
    baseline = connection.scalar(count_query)
    try:
        for _ in range(20):
            factory = build_sync_session_factory(url, use_circuit_breaker=False)
            with factory() as session:
                assert session.scalar(text("SELECT 1")) == 1
            assert isinstance(factory.kw["bind"].pool, NullPool)
        deadline = time.monotonic() + 2
        while True:
            connection.execute(text("SELECT pg_stat_clear_snapshot()"))
            count = connection.scalar(count_query)
            if count <= baseline or time.monotonic() >= deadline:
                break
            time.sleep(0.02)
        assert count <= baseline
    finally:
        if old_mode is None:
            os.environ.pop("DB_SYNC_POOL_MODE", None)
        else:
            os.environ["DB_SYNC_POOL_MODE"] = old_mode
