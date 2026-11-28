from sqlalchemy import create_engine, event, text
from sqlalchemy.pool import NullPool, QueuePool
import pytest

from api.db import database


def _capture_engines(monkeypatch):
    engines = []

    def build(_url, **kwargs):
        kwargs.setdefault("poolclass", QueuePool)
        engine = create_engine("sqlite://", **kwargs)
        engines.append(engine)
        return engine

    monkeypatch.setattr(database, "create_engine", build)
    monkeypatch.setattr(database, "instrument_engine", lambda *a, **k: None)
    monkeypatch.setenv("APP_ENV", "development")
    return engines


def test_null_pool_releases_connections_across_repeated_worker_factories(monkeypatch):
    engines = _capture_engines(monkeypatch)
    monkeypatch.setenv("DB_SYNC_POOL_MODE", "null")
    counts = {"opened": 0, "closed": 0}
    for _ in range(20):
        factory = database.build_sync_session_factory(
            "postgresql://synthetic:synthetic@localhost/test", use_circuit_breaker=False
        )
        engine = engines[-1]
        assert isinstance(engine.pool, NullPool)
        event.listen(engine, "connect", lambda *_: counts.__setitem__("opened", counts["opened"] + 1))
        event.listen(engine, "close", lambda *_: counts.__setitem__("closed", counts["closed"] + 1))
        with factory() as session:
            assert session.scalar(text("SELECT 1")) == 1
        assert counts["opened"] == counts["closed"]
    assert counts == {"opened": 20, "closed": 20}


def test_queue_pool_obeys_configured_size_and_overflow(monkeypatch):
    engines = _capture_engines(monkeypatch)
    monkeypatch.setenv("DB_SYNC_POOL_MODE", "queue")
    monkeypatch.setenv("DB_POOL_SIZE", "2")
    monkeypatch.setenv("DB_MAX_OVERFLOW", "0")
    factory = database.build_sync_session_factory(
        "postgresql://synthetic:synthetic@localhost/test", use_circuit_breaker=False
    )
    pool = engines[-1].pool
    assert pool.size() == 2
    first, second = pool.connect(), pool.connect()
    try:
        assert pool.checkedout() == 2
        assert pool.overflow() == 0
    finally:
        first.close()
        second.close()
        factory.kw["bind"].dispose()


def test_unknown_sync_pool_mode_fails_before_engine_creation(monkeypatch):
    engines = _capture_engines(monkeypatch)
    monkeypatch.setenv("DB_SYNC_POOL_MODE", "typo")
    with pytest.raises(ValueError, match="DB_SYNC_POOL_MODE"):
        database.build_sync_session_factory("postgresql://synthetic:synthetic@localhost/test")
    assert engines == []
