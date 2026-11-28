import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Annotated

from fastapi import Depends, FastAPI, Request
import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from api.db.database import get_db_session
from api.db.models import QuotaMode
from api.dependencies import DbSession
from api.middleware.quota_envelope import QuotaEnvelopeMiddleware
from api.services.quota_manager import QuotaEnvelope


@pytest.mark.asyncio
@pytest.mark.parametrize("dependency_scope", ["function", "request"])
async def test_request_leases_release_before_quota_response_checkout(dependency_scope):
    slots = asyncio.Semaphore(2)
    first_pair_ready = asyncio.Event()
    entered = 0
    outstanding = 0

    @asynccontextmanager
    async def lease():
        nonlocal outstanding
        await asyncio.wait_for(slots.acquire(), timeout=0.5)
        outstanding += 1
        try:
            yield object()
        finally:
            outstanding -= 1
            slots.release()

    async def dependency():
        async with lease() as session:
            yield session

    async def quota(_tenant):
        return QuotaEnvelope(mode=QuotaMode.full, budget_remaining_pct=0.42, reset_at=None)

    app = FastAPI()
    app.dependency_overrides[get_db_session] = dependency
    app.state.region_pool = SimpleNamespace(
        get_db=lambda _region: lease(), get_cache_service=lambda _region: object()
    )
    app.state.quota_manager_factory = lambda *_: SimpleNamespace(get_quota_envelope=quota)
    app.state.circuit_breakers = SimpleNamespace(overall_status_local=lambda: "HEALTHY")
    app.add_middleware(QuotaEnvelopeMiddleware)

    @app.middleware("http")
    async def authenticated(request: Request, call_next):
        request.state.tenant_id = "synthetic-tenant"
        request.state.region_id = "IN1"
        return await call_next(request)

    session_type = DbSession if dependency_scope == "function" else Annotated[
        AsyncSession, Depends(get_db_session, scope="request")
    ]

    @app.get("/check")
    async def endpoint(session: session_type):
        nonlocal entered
        entered += 1
        if entered >= 2:
            first_pair_ready.set()
        await asyncio.wait_for(first_pair_ready.wait(), timeout=1)
        return {"ok": session is not None}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://synthetic") as client:
        responses = await asyncio.wait_for(
            asyncio.gather(*(client.get("/check") for _ in range(6))), timeout=5
        )
    correct = all(response.status_code == 200 and
                  response.headers.get("X-MemoryOS-Budget-Remaining") == "0.4200"
                  for response in responses)
    assert correct is (dependency_scope == "function")
    assert outstanding == 0
