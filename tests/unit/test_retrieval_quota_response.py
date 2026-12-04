"""The native response must agree with the retriever's canonical quota mode."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request

from api.db.models import QuotaMode
from api.routers import memories
from api.schemas.requests import MemoryRetrieveRequest
from api.services.context_builder import ContextBuilder


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected_passthrough"),
    [
        (QuotaMode.full, False),
        (QuotaMode.passthrough, True),
        (QuotaMode.degraded_retrieve, False),
        (QuotaMode.blocked, False),
    ],
)
async def test_native_retrieval_serializes_consistent_quota_flags(
    monkeypatch, mode, expected_passthrough
):
    monkeypatch.setattr(memories, "_tenant_domain_schema", AsyncMock(return_value=None))
    monkeypatch.setattr(memories, "_pop_next_clarification", AsyncMock(return_value=None))
    monkeypatch.setattr(memories, "list_source_reviews", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        memories,
        "RetrievalFeedbackService",
        lambda **_: SimpleNamespace(
            log_retrieval=AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4()))
        ),
    )
    retriever = SimpleNamespace(
        retrieve=AsyncMock(return_value=[]),
        last_cache_hit=False,
        last_quota_mode=mode.value,
        last_is_degraded=mode is QuotaMode.degraded_retrieve,
    )
    response = await memories.retrieve_memories(
        request=Request({"type": "http", "method": "POST", "headers": []}),
        payload=MemoryRetrieveRequest(external_user_id="synthetic", query="current?"),
        retriever_service=retriever,
        proxy_user_service=SimpleNamespace(
            resolve=AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4()))
        ),
        context_builder=ContextBuilder(),
        cache_service=AsyncMock(),
        session=SimpleNamespace(run_sync=AsyncMock(return_value=[])),
        tenant_id=str(uuid.uuid4()),
    )

    wire = response.model_dump(mode="json")
    assert wire["quota_mode"] == mode.value
    assert wire["is_passthrough"] is expected_passthrough
    assert wire["is_degraded"] is (mode is QuotaMode.degraded_retrieve)
    retriever.retrieve.assert_awaited_once()
