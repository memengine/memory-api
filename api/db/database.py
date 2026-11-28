from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import Request
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

from api.infra.circuit_breaker_registry import CircuitBreakerRegistry
from api.infra.fallbacks import on_postgres_open
from api.infra.postgres_benchmark import (
    instrument_engine,
    postgres_benchmark_enabled,
    session_factory_owner,
)
from api.infra.transport_security import validate_database_transport
from api.settings import get_settings

SESSION_LOGGER = logging.getLogger("memoryos.postgres_session_benchmark")


def get_database_url() -> str:
    database_url = os.getenv("DATABASE_URL") or get_settings().database_url
    if not database_url:
        raise RuntimeError("DATABASE_URL is required.")
    return validate_database_transport(database_url, app_env=get_settings().app_env)


def get_sync_database_url(database_url: str | None = None) -> str:
    url = database_url or get_database_url()
    parsed = urlsplit(url)
    if parsed.scheme not in {"postgres", "postgresql", "postgresql+asyncpg"}:
        return url
    return urlunsplit(
        (
            "postgresql+psycopg2",
            parsed.netloc,
            parsed.path,
            parsed.query,
            parsed.fragment,
        )
    )


def get_async_database_url(database_url: str | None = None) -> str:
    """Return a PostgreSQL URL accepted by SQLAlchemy's asyncpg dialect.

    Managed PostgreSQL providers commonly publish libpq URLs with
    ``sslmode=require``. psycopg accepts that option, but asyncpg receives it
    as an unsupported ``connect()`` keyword. Preserve the TLS requirement by
    translating it to asyncpg's supported ``ssl=require`` form only for the
    async engine.
    """
    url = database_url or get_database_url()
    parsed = urlsplit(url)
    scheme = parsed.scheme
    if scheme in {"postgres", "postgresql", "postgresql+psycopg2"}:
        scheme = "postgresql+asyncpg"

    query_pairs = parse_qsl(parsed.query, keep_blank_values=True)
    has_ssl = any(key.lower() == "ssl" for key, _ in query_pairs)
    async_query_pairs: list[tuple[str, str]] = []
    for key, value in query_pairs:
        if key.lower() == "sslmode":
            if not has_ssl:
                async_query_pairs.append(("ssl", value))
            continue
        async_query_pairs.append((key, value))

    return urlunsplit(
        (
            scheme,
            parsed.netloc,
            parsed.path,
            urlencode(async_query_pairs, doseq=True),
            parsed.fragment,
        )
    )


class CircuitBreakerAsyncSession(AsyncSession):
    async def __aenter__(self):
        if postgres_benchmark_enabled():
            self.info["memoryos_benchmark_session_id"] = uuid.uuid4().hex[:12]
            self.info["memoryos_benchmark_session_owner"] = session_factory_owner()
            self.info["memoryos_benchmark_session_started_at"] = time.perf_counter()
            SESSION_LOGGER.warning(json.dumps({
                "event": "postgres_benchmark_session",
                "action": "enter",
                "session_id": self.info["memoryos_benchmark_session_id"],
                "owner": self.info["memoryos_benchmark_session_owner"],
                "task_id": id(asyncio.current_task()),
            }, sort_keys=True))
        return await super().__aenter__()

    async def __aexit__(self, exc_type, exc_value, traceback):
        session_id = self.info.get("memoryos_benchmark_session_id")
        started_at = self.info.get("memoryos_benchmark_session_started_at")
        if session_id:
            SESSION_LOGGER.warning(json.dumps({
                "event": "postgres_benchmark_session",
                "action": "exit_start",
                "session_id": session_id,
                "owner": self.info.get("memoryos_benchmark_session_owner", "unknown"),
                "task_id": id(asyncio.current_task()),
                "cancelled": bool(exc_type and issubclass(exc_type, asyncio.CancelledError)),
                "in_transaction": bool(self.in_transaction()),
                "age_ms": round((time.perf_counter() - started_at) * 1000, 3) if started_at else None,
            }, sort_keys=True))
        try:
            return await super().__aexit__(exc_type, exc_value, traceback)
        finally:
            if session_id:
                SESSION_LOGGER.warning(json.dumps({
                    "event": "postgres_benchmark_session",
                    "action": "exit_complete",
                    "session_id": session_id,
                    "owner": self.info.get("memoryos_benchmark_session_owner", "unknown"),
                    "task_id": id(asyncio.current_task()),
                    "in_transaction": bool(self.in_transaction()),
                }, sort_keys=True))

    async def execute(self, *args, **kwargs):  # type: ignore[override]
        breaker = CircuitBreakerRegistry.get_instance().postgres_cb
        return await breaker.call(super().execute, *args, fallback=on_postgres_open, **kwargs)

    async def commit(self) -> None:  # type: ignore[override]
        breaker = CircuitBreakerRegistry.get_instance().postgres_cb
        await breaker.call(super().commit, fallback=on_postgres_open)

    async def flush(self, *args, **kwargs) -> None:  # type: ignore[override]
        breaker = CircuitBreakerRegistry.get_instance().postgres_cb
        await breaker.call(super().flush, *args, fallback=on_postgres_open, **kwargs)

    async def get(self, *args, **kwargs):  # type: ignore[override]
        breaker = CircuitBreakerRegistry.get_instance().postgres_cb
        return await breaker.call(super().get, *args, fallback=on_postgres_open, **kwargs)

    async def refresh(self, *args, **kwargs) -> None:  # type: ignore[override]
        breaker = CircuitBreakerRegistry.get_instance().postgres_cb
        await breaker.call(super().refresh, *args, fallback=on_postgres_open, **kwargs)

    async def scalar(self, *args, **kwargs):  # type: ignore[override]
        breaker = CircuitBreakerRegistry.get_instance().postgres_cb
        return await breaker.call(super().scalar, *args, fallback=on_postgres_open, **kwargs)

    async def scalars(self, *args, **kwargs):  # type: ignore[override]
        breaker = CircuitBreakerRegistry.get_instance().postgres_cb
        return await breaker.call(super().scalars, *args, fallback=on_postgres_open, **kwargs)


class CircuitBreakerSyncSession(Session):
    def execute(self, *args, **kwargs):  # type: ignore[override]
        breaker = CircuitBreakerRegistry.get_instance().postgres_cb
        return breaker.call_sync(super().execute, *args, fallback=on_postgres_open, **kwargs)

    def commit(self) -> None:  # type: ignore[override]
        breaker = CircuitBreakerRegistry.get_instance().postgres_cb
        breaker.call_sync(super().commit, fallback=on_postgres_open)

    def flush(self, *args, **kwargs) -> None:  # type: ignore[override]
        breaker = CircuitBreakerRegistry.get_instance().postgres_cb
        breaker.call_sync(super().flush, *args, fallback=on_postgres_open, **kwargs)

    def get(self, *args, **kwargs):  # type: ignore[override]
        breaker = CircuitBreakerRegistry.get_instance().postgres_cb
        return breaker.call_sync(super().get, *args, fallback=on_postgres_open, **kwargs)

    def refresh(self, *args, **kwargs) -> None:  # type: ignore[override]
        breaker = CircuitBreakerRegistry.get_instance().postgres_cb
        breaker.call_sync(super().refresh, *args, fallback=on_postgres_open, **kwargs)


def build_async_engine(database_url: str | None = None):
    resolved_url = (
        validate_database_transport(database_url, app_env=get_settings().app_env)
        if database_url is not None
        else get_database_url()
    )
    async_database_url = get_async_database_url(resolved_url)
    if async_database_url.startswith("sqlite"):
        return create_async_engine(async_database_url, pool_pre_ping=True)
    async_engine = create_async_engine(
        async_database_url,
        pool_size=int(os.getenv("DB_POOL_SIZE", "20")),
        max_overflow=int(os.getenv("DB_MAX_OVERFLOW", "30")),
        pool_timeout=int(os.getenv("DB_POOL_TIMEOUT_SECONDS", "30")),
        pool_recycle=int(os.getenv("DB_POOL_RECYCLE_SECONDS", "900")),
        pool_pre_ping=True,
        # Supabase's transaction pooler (PgBouncer) can route consecutive
        # requests to different PostgreSQL connections. asyncpg's cached
        # prepared statements are connection-specific, so disable that cache
        # to avoid intermittent "prepared statement does not exist" failures.
        connect_args={"statement_cache_size": 0},
    )
    instrument_engine(async_engine.sync_engine, kind="async", owner=session_factory_owner())
    return async_engine


def build_async_session_factory(database_url: str | None = None) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(
        build_async_engine(database_url),
        expire_on_commit=False,
        class_=CircuitBreakerAsyncSession,
    )


SessionLocal = build_async_session_factory()


@asynccontextmanager
async def scoped_async_session_factory(
    database_url: str | None = None,
) -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    """Create async database resources owned by one short-lived event loop.

    Celery's prefork workers execute synchronous task functions, which commonly
    bridge into async code with ``asyncio.run``. An asyncpg pool is bound to the
    event loop that created it, so those tasks must not reuse the API's process
    global ``SessionLocal`` factory across invocations. The caller owns this
    scope and the engine is always disposed before that loop is closed.
    """
    async_engine = build_async_engine(database_url)
    sessions = async_sessionmaker(
        async_engine,
        expire_on_commit=False,
        class_=CircuitBreakerAsyncSession,
    )
    try:
        yield sessions
    finally:
        await async_engine.dispose()


async def probe_async_session_factory(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Verify database transport without applying request circuit policy."""
    async_engine = session_factory.kw.get("bind")
    if async_engine is None:
        raise RuntimeError("Async session factory has no database engine.")
    async with async_engine.connect() as connection:
        await connection.execute(text("SELECT 1"))


async def get_db_session(request: Request) -> AsyncGenerator[AsyncSession, None]:
    app_state = getattr(request.app, "state", None)
    pool = getattr(app_state, "region_pool", None) if app_state is not None else None
    region_id = getattr(request.state, "region_id", None) or "IN1"
    if pool is not None:
        async with pool.get_db(region_id) as session:
            yield session
        return
    async with SessionLocal() as session:
        yield session


def build_sync_session_factory(
    database_url: str | None = None,
    *,
    use_circuit_breaker: bool = True,
) -> sessionmaker[Session]:
    resolved_url = (
        validate_database_transport(database_url, app_env=get_settings().app_env)
        if database_url is not None
        else get_database_url()
    )
    pool_options = {}
    if not resolved_url.startswith("sqlite"):
        pool_mode = os.getenv("DB_SYNC_POOL_MODE", "queue").strip().lower()
        if pool_mode == "null":
            # Session-mode external poolers retain a server slot while a client
            # connection stays open, even between Celery tasks. Return that slot
            # when the SQLAlchemy session closes, including for short-lived factories.
            pool_options = {"poolclass": NullPool}
        elif pool_mode == "queue":
            pool_options = {
                "pool_size": int(os.getenv("DB_POOL_SIZE", "5")),
                "max_overflow": int(os.getenv("DB_MAX_OVERFLOW", "10")),
                "pool_timeout": int(os.getenv("DB_POOL_TIMEOUT_SECONDS", "30")),
            }
        else:
            raise ValueError("DB_SYNC_POOL_MODE must be 'queue' or 'null'")
    sync_engine = create_engine(
        get_sync_database_url(resolved_url),
        pool_pre_ping=True,
        pool_recycle=int(os.getenv("DB_POOL_RECYCLE_SECONDS", "900")),
        **pool_options,
    )
    instrument_engine(sync_engine, kind="sync", owner=session_factory_owner())
    session_class = CircuitBreakerSyncSession if use_circuit_breaker else Session
    return sessionmaker(bind=sync_engine, expire_on_commit=False, class_=session_class)
