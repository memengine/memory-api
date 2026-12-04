"""Real SQL lifecycle checks; model responses and vector nominations are controlled.

These are not model-quality or deployed HTTP tests. They exercise the production
parser, worker, resolver, tenant selection endpoint, claim ledger and retriever.
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine, delete, func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import sessionmaker
from starlette.requests import Request

from api.db.database import get_sync_database_url
from api.db.models import (
    ClarificationQueue,
    ClarificationQueueStatus,
    CrossUserConflict,
    ExtractionJob,
    Memory,
    MemoryClaim,
    MemoryClaimRevision,
    MemoryVersion,
    PendingExtractionCandidate,
    PlanTier,
    ProxyUser,
    Tenant,
    User,
    VectorSyncOutbox,
    VectorSyncOperation,
    VectorSyncStatus,
)
from api.errors import APIError
from api.routers.memories import answer_memory_clarification, answer_source_review, get_memory_job_status
from api.schemas.requests import MemoryClarificationAnswerRequest, MemorySourceReviewAnswerRequest
from api.services.source_review_service import list_source_reviews, review_intent, view_review
from api.services.source_review_service import target_version
from api.services.conflict_resolver import ConflictResolver
from api.services.embedding_service import DEFAULT_ACTIVE_MODEL_ID, EmbeddingModelRecord, EmbeddingResult
from api.services.extraction_service import ExtractionService
from api.services.llm_service import LLMResponse
from api.services.memory_service import MemoryService
from api.services.proxy_user_service import ProxyUserService
from api.services.retriever import RetrieverService
from api.tasks import extraction_tasks


def _embedding(_text, **_kwargs):
    return EmbeddingResult([0.01] * 1536, DEFAULT_ACTIVE_MODEL_ID, 1536, "memories")


class _Embedding:
    def __init__(self, **_kwargs):
        pass

    async def get_model(self, model_id):
        # Retrieval resolves a detached model before releasing its SQL transaction.
        assert model_id == DEFAULT_ACTIVE_MODEL_ID
        return EmbeddingModelRecord(
            id=model_id, provider="openai", model_name="text-embedding-3-small",
            dimensions=1536, qdrant_collection="memories", is_active=True,
            deprecated_at=None, created_at="2026-10-06T00:00:00+00:00",
        )

    embed_sync = staticmethod(_embedding)
    embed = AsyncMock(side_effect=_embedding)


class _Model:
    def __init__(self, content, decision, before_decision=None, *, claim_state="asserted"):
        self.content = content
        self.decision = decision
        self.before_decision = before_decision
        self.source_prompts = []
        self.primary_formats = []
        self.claim_state = claim_state

    async def complete(self, **kwargs):
        assert kwargs["response_format"].name == "memory_extraction_v2"
        self.primary_formats.append(kwargs["response_format"])
        return self._response(
            {
                "memories": [
                    {
                        "content": self.content,
                        "category": "preference",
                        "importance_score": 6,
                        "confidence": 0.95,
                        "claim_state": self.claim_state,
                        "reasoning": "Controlled model response for SQL contract test.",
                        "evidence_turns": [0],
                        "evidence_relation": "direct_user_statement",
                        "evidence_spans": [{"turn_index": 0, "quote": self.content}],
                        "proposal_turn": None,
                    }
                ],
                "nothing_to_extract": False,
            }
        )

    def complete_sync(self, **kwargs):
        assert kwargs["response_format"].name == "memory_source_relation_v2"
        self.source_prompts.append(json.loads(kwargs["user_message"]))
        if self.before_decision:
            self.before_decision()
        return self._response(self.decision)

    @staticmethod
    def _response(payload):
        return LLMResponse(
            json.dumps(payload), "controlled", "sql-test", 10, 10, 20, 0, True
        )


def _decision(target=None, *, state="committed_current", relation="novel", option=None):
    return {
        "selected_memory_id": str(target) if target else None,
        "relation": relation,
        "commitment_status": state,
        "candidate_representation": (
            {"status": "grounded", **option, "evidence_turn_index": 0}
            if option is not None else {"status": "unavailable", "reason": "no_new_value"}
        ),
        "merged_memory": None,
        "reasoning": "Controlled full-source decision.",
    }


@pytest.fixture
def sql_scope(monkeypatch):
    engine = create_engine(get_sync_database_url())
    factory = sessionmaker(engine, expire_on_commit=False)
    tenant_id, proxy_id = uuid.uuid4(), uuid.uuid4()
    external_id = f"source-sql-{proxy_id}"
    with factory.begin() as session:
        session.add(
            Tenant(
                id=tenant_id,
                company_name="Source SQL test",
                region_id="IN1",
                plan_tier=PlanTier.starter,
                metadata_json={},
            )
        )
        session.flush()
        session.add(
            ProxyUser(
                id=proxy_id,
                tenant_id=tenant_id,
                external_user_id=external_id,
                external_user_id_hash=ProxyUserService.hash_external_user_id(
                    str(tenant_id), external_id
                ),
                metadata_json={},
            )
        )
    monkeypatch.setattr(extraction_tasks, "EmbeddingService", _Embedding)
    monkeypatch.setattr(
        "api.services.conflict_resolution_service.EmbeddingService", _Embedding
    )
    # Isolate side-effect delivery, not SQL persistence or governance decisions.
    monkeypatch.setattr(
        extraction_tasks, "_invalidate_proxy_user_cache", lambda _: None
    )
    scope = SimpleNamespace(
        factory=factory,
        tenant_id=tenant_id,
        proxy_id=proxy_id,
        external_id=external_id,
        proxy_ids=[proxy_id],
        tenant_ids=[tenant_id],
    )
    try:
        yield scope
    finally:
        with factory.begin() as session:
            session.execute(delete(VectorSyncOutbox).where(VectorSyncOutbox.memory_id.in_(
                select(Memory.id).where(Memory.proxy_user_id.in_(scope.proxy_ids))
            )))
            session.execute(delete(Tenant).where(Tenant.id.in_(scope.tenant_ids)))
            session.execute(
                delete(User).where(
                    User.external_id.in_([f"proxy::{item}" for item in scope.proxy_ids])
                )
            )
        for item in scope.proxy_ids:
            RetrieverService.invalidate_local_user_cache(str(item))
        engine.dispose()


def _run(scope, monkeypatch, content, decision, *, points=None, before_decision=None,
         claim_state="asserted", extracted_content=None, search_error=None, preference_claims=None):
    model = _Model(extracted_content or content, decision, before_decision, claim_state=claim_state)
    cache = AsyncMock()
    extractor = ExtractionService(
        llm_service=model,
        cache_service=cache,
        proposal_confirmation_enabled=False,
        importance_shadow_enabled=False,
        app_env="test",
    )

    class Search:
        def search_memories(self, **kwargs):
            if search_error is not None:
                raise search_error
            if points is not None:
                return points
            with scope.factory() as session:
                rows = session.scalars(
                    select(Memory).where(
                        Memory.proxy_user_id == scope.proxy_id,
                        Memory.is_archived.is_(False),
                    )
                ).all()
                # Deliberately below the old similarity conflict trigger.
                return [
                    SimpleNamespace(
                        id=str(row.id), score=0.7, payload={"memory_id": str(row.id)}
                    )
                    for row in rows
                ]

    def resolver_factory(**kwargs):
        return ConflictResolver(**kwargs, llm_service=model)

    monkeypatch.setattr(extraction_tasks, "ConflictResolver", resolver_factory)
    job_id = uuid.uuid4()
    payload = {
        "job_id": str(job_id),
        "tenant_id": str(scope.tenant_id),
        "proxy_user_id": str(scope.proxy_id),
        "external_user_id": scope.external_id,
        "external_conversation_id": "source-sql-chat",
        "messages": [{"role": "user", "content": content, "turn_id": str(job_id)}],
    }
    if preference_claims is not None:
        payload["preference_claims"] = preference_claims
    with scope.factory.begin() as session:
        session.add(
            ExtractionJob(
                id=job_id,
                tenant_id=scope.tenant_id,
                proxy_user_id=scope.proxy_id,
                external_user_id=scope.external_id,
                payload=payload,
            )
        )
    result = extraction_tasks.run_extraction_pipeline(
        payload,
        session_factory=scope.factory,
        extractor=extractor,
        qdrant_service=Search(),
    )
    return result, model, job_id


def _preference(value="C++", *, scope=None, commitment="asserted", **kwargs):
    quote = f"My examples should use {value}."
    return {
        "property_key": "examples.language", "value": value, "quote": quote,
        "turn_index": 0, "applicability": scope or {"kind": "global"},
        "commitment": commitment, **kwargs,
    }


def _declare(scope, monkeypatch, declaration):
    from api.settings import get_settings
    monkeypatch.setattr(get_settings(), "explicit_preference_claims_enabled", True)
    result, model, job_id = _run(scope, monkeypatch, declaration["quote"], _decision(), preference_claims=[declaration])
    assert model.primary_formats == [] and model.source_prompts == []
    assert result["tokens_used"] == 0
    return result, job_id


def _read_preferences(scope, monkeypatch, applicability, *, properties=None, tenant_id=None, categories=None):
    from api.schemas.preferences import PreferenceReadContext
    async def exercise():
        engine = create_async_engine(os.environ["DATABASE_URL"])
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as session:
                retriever = RetrieverService(
                    session=session, qdrant_service=SimpleNamespace(), cache_service=AsyncMock(),
                    quota_manager=AsyncMock(), proxy_user_service=SimpleNamespace(),
                    embedding_service=_Embedding(),
                )
                monkeypatch.setattr(retriever, "_queue_access_update", lambda _: None)
                rows = await retriever.retrieve(
                    query="example language?", external_user_id=scope.external_id,
                    proxy_user_id=str(scope.proxy_id), tenant_id=str(tenant_id or scope.tenant_id),
                    categories=categories or ["preference"], quota_mode="DEGRADED",
                    preference_context=PreferenceReadContext(
                        applicability=applicability, property_keys=properties or ["examples.language"],
                    ),
                )
                assert retriever.last_cache_hit is False
                return rows
        finally:
            await engine.dispose()
    return asyncio.run(exercise())


def test_explicit_preferences_coexist_override_and_versioned_replace(sql_scope, monkeypatch):
    from api.services.source_review_service import target_version
    global_result, _ = _declare(sql_scope, monkeypatch, _preference())
    project_scope = {"kind": "context", "namespace": "project", "key": "Release Check"}
    project, _ = _declare(sql_scope, monkeypatch, _preference(scope=project_scope))
    global_id = uuid.UUID(global_result["stored_memories"][0]["id"])
    project_id = uuid.UUID(project["stored_memories"][0]["id"])
    with sql_scope.factory() as session:
        rows = session.scalars(select(Memory).where(Memory.proxy_user_id == sql_scope.proxy_id)).all()
        assert len(rows) == 2 and all(not row.is_archived for row in rows)
        claims = session.scalars(select(MemoryClaim).where(MemoryClaim.proxy_user_id == sql_scope.proxy_id)).all()
        assert len(claims) == 2 and len({c.claim_fingerprint for c in claims}) == 2
        assert all(c.authority_priority == 20 for c in claims)
        version = target_version(session.get(Memory, project_id))
    assert [r.id for r in _read_preferences(sql_scope, monkeypatch, {"kind": "global"})] == [str(global_id)]
    assert [r.id for r in _read_preferences(sql_scope, monkeypatch, project_scope)] == [str(project_id)]
    assert [r.id for r in _read_preferences(sql_scope, monkeypatch, {**project_scope, "key": "Other"})] == [str(global_id)]
    assert _read_preferences(sql_scope, monkeypatch, project_scope, tenant_id=uuid.uuid4()) == []
    changed = _preference("Python", scope=project_scope, commitment="replacement", replaces_memory_id=str(project_id), replaces_version=version)
    replacement, _ = _declare(sql_scope, monkeypatch, changed)
    replacement_id = replacement["stored_memories"][0]["id"]
    read = _read_preferences(sql_scope, monkeypatch, project_scope)
    assert [r.id for r in read] == [replacement_id]
    assert "Python" in read[0].content and len(read[0].provenance["preference_version"]) == 64
    assert [r.id for r in _read_preferences(sql_scope, monkeypatch, {"kind": "global"})] == [str(global_id)]
    stale, _ = _declare(sql_scope, monkeypatch, changed)
    assert stale["memories_created"] == stale["pending_candidates_buffered"] == 0
    assert stale["extraction_metadata"]["preference_choices"]["rejected"] == {"preference_target_stale": 1}
    with sql_scope.factory() as session:
        assert session.get(Memory, project_id).is_archived
        assert not session.get(Memory, global_id).is_archived
        revisions = session.scalars(select(MemoryClaimRevision).join(MemoryClaim, MemoryClaimRevision.claim_id == MemoryClaim.id).where(MemoryClaim.proxy_user_id == sql_scope.proxy_id)).all()
        assert sorted(r.status for r in revisions) == ["activated", "activated", "superseded"]


@pytest.mark.parametrize("kind", ["uncertain", "unresolved", "different_value", "wrong_target", "wrong_version", "higher_authority"])
def test_explicit_preference_failures_preserve_current(sql_scope, monkeypatch, kind):
    setup, _ = _declare(sql_scope, monkeypatch, _preference())
    target_id = setup["stored_memories"][0]["id"]
    incoming = _preference("Python")
    if kind == "uncertain":
        incoming["commitment"] = "uncertain"
    if kind == "unresolved":
        incoming["applicability"] = {"kind": "unresolved"}
    if kind in {"wrong_target", "wrong_version", "higher_authority"}:
        with sql_scope.factory.begin() as session:
            version = target_version(session.get(Memory, uuid.UUID(target_id)))
            if kind == "higher_authority":
                session.execute(update(MemoryClaim).where(MemoryClaim.proxy_user_id == sql_scope.proxy_id).values(authority_priority=90))
        incoming.update(commitment="replacement", replaces_memory_id=str(uuid.uuid4()) if kind == "wrong_target" else target_id, replaces_version="0" * 64 if kind == "wrong_version" else version)
    result, _ = _declare(sql_scope, monkeypatch, incoming)
    assert result["memories_created"] == 0
    if kind in {"wrong_target", "wrong_version"}:
        assert result["pending_candidates_buffered"] == 0
        assert result["extraction_metadata"]["preference_choices"]["rejected"] == {"preference_target_stale": 1}
    else:
        assert result["pending_candidates_buffered"] == 1
    with sql_scope.factory() as session:
        rows = session.scalars(select(Memory).where(Memory.proxy_user_id == sql_scope.proxy_id)).all()
        assert len(rows) == 1 and not rows[0].is_archived
        assert str(rows[0].id) == target_id


def test_explicit_preference_dedup_and_ledger_failure_roll_back(sql_scope, monkeypatch):
    from api.services.claim_ledger_service import ClaimLedgerService
    setup, _ = _declare(sql_scope, monkeypatch, _preference())
    target_id = uuid.UUID(setup["stored_memories"][0]["id"])
    duplicate, _ = _declare(sql_scope, monkeypatch, _preference())
    assert duplicate["memories_created"] == duplicate["pending_candidates_buffered"] == 0
    with sql_scope.factory() as session:
        version = target_version(session.get(Memory, target_id))
        previous_outbox = session.scalar(select(func.count(VectorSyncOutbox.id)).where(VectorSyncOutbox.memory_id == target_id))
    def failure(*args, **kwargs):
        raise RuntimeError("controlled ledger failure")
    monkeypatch.setattr(ClaimLedgerService, "record_memory", failure)
    with pytest.raises(RuntimeError, match="extraction_pipeline_failed stage=store_memories"):
        _declare(sql_scope, monkeypatch, _preference("Python", commitment="replacement", replaces_memory_id=str(target_id), replaces_version=version))
    with sql_scope.factory() as session:
        rows = session.scalars(select(Memory).where(Memory.proxy_user_id == sql_scope.proxy_id)).all()
        assert len(rows) == 1 and not rows[0].is_archived
        assert target_version(rows[0]) == version
        assert session.scalar(select(func.count(VectorSyncOutbox.id)).where(VectorSyncOutbox.memory_id == target_id)) == previous_outbox


@pytest.mark.parametrize("replacement", [False, True])
def test_explicit_preference_concurrent_first_writers_and_replacements(sql_scope, monkeypatch, replacement):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from api.services.preference_claim_service import declared_preferences
    setup, _ = _declare(sql_scope, monkeypatch, _preference())
    target_id = uuid.UUID(setup["stored_memories"][0]["id"])
    with sql_scope.factory() as session:
        target = session.get(Memory, target_id)
        user_id, conversation_id, version = str(target.user_id), str(target.source_conversation_id), target_version(target)
    barrier = Barrier(2)
    def write(value):
        declaration = _preference(value)
        if replacement:
            declaration.update(commitment="replacement", replaces_memory_id=str(target_id), replaces_version=version)
        else:
            declaration["property_key"] = "other.examples.language"
        messages = [{"role": "user", "content": declaration["quote"]}]
        def embed(text):
            barrier.wait(timeout=10)
            return _embedding(text)
        with sql_scope.factory.begin() as session:
            resolver = ConflictResolver(
                session=session, qdrant_service=SimpleNamespace(), embedder=embed,
                llm_service=SimpleNamespace(), source_messages=messages,
            )
            stored = resolver.check_and_store(
                declared_preferences([declaration], messages), user_id=user_id,
                tenant_id=str(sql_scope.tenant_id), proxy_user_id=str(sql_scope.proxy_id),
                source_conversation_id=conversation_id, auto_commit=False,
            )
            return len(stored), len(resolver.last_pending_candidates), dict(resolver.last_preference_choices_rejected)
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(write, ["Rust", "Go"]))
    assert sorted((n, pending) for n, pending, _ in results) == ([(0, 0), (1, 0)] if replacement else [(0, 1), (1, 0)])
    assert [rejected for n, _, rejected in results if not n] == ([{"preference_target_stale": 1}] if replacement else [{}])
    with sql_scope.factory() as session:
        current = session.scalars(select(Memory).where(Memory.proxy_user_id == sql_scope.proxy_id, Memory.is_archived.is_(False))).all()
        assert len(current) == (1 if replacement else 2)
        claims = session.scalars(select(MemoryClaim).where(MemoryClaim.proxy_user_id == sql_scope.proxy_id)).all()
        assert len(claims) == (1 if replacement else 2)
        assert all(c.active_memory_id in {r.id for r in current} for c in claims)


def test_explicit_preferences_are_not_legacy_candidates_and_review_delivery_is_scoped(sql_scope, monkeypatch):
    setup, _ = _declare(sql_scope, monkeypatch, _preference())
    target_id = uuid.UUID(setup["stored_memories"][0]["id"])
    # Legacy LLM extraction cannot nominate/overwrite a typed property.
    _run(sql_scope, monkeypatch, "I like Python too.", _decision(target_id, relation="contradicts"))
    with sql_scope.factory() as session:
        assert not session.get(Memory, target_id).is_archived
    project_scope = {"kind": "context", "namespace": "project", "key": "Release Check"}
    _declare(sql_scope, monkeypatch, _preference(scope=project_scope))
    pending, _ = _declare(sql_scope, monkeypatch, _preference("Python", scope=project_scope))
    assert pending["pending_candidates_buffered"] == 1
    _declare(sql_scope, monkeypatch, _preference("Python"))
    async def exercise():
        from api.schemas.preferences import PreferenceReadContext
        engine = create_async_engine(os.environ["DATABASE_URL"])
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as session:
                args = {"tenant_id": str(sql_scope.tenant_id), "proxy_user_id": str(sql_scope.proxy_id)}
                assert await list_source_reviews(session, **args) == []
                global_context = PreferenceReadContext(applicability={"kind": "global"}, property_keys=["examples.language"])
                assert len(await list_source_reviews(session, preference_context=global_context, **args)) == 1
                project_context = PreferenceReadContext(applicability=project_scope, property_keys=["examples.language"])
                assert len(await list_source_reviews(session, preference_context=project_context, **args)) == 1
                retriever = RetrieverService(
                    session=session, qdrant_service=SimpleNamespace(), cache_service=AsyncMock(),
                    quota_manager=AsyncMock(), proxy_user_service=SimpleNamespace(), embedding_service=_Embedding(),
                )
                # All legacy read candidate sources exclude declared preferences,
                # including current/historical SQL and cached-result hydration.
                args = dict(proxy_user_id=str(sql_scope.proxy_id), categories=[], agent_id=None)
                assert str(target_id) not in await retriever._fetch_memories_by_ids(memory_ids=[str(target_id)], **args)
                with sql_scope.factory() as sync:
                    cached = retriever._memory_to_result(sync.get(Memory, target_id), semantic_score=1.0)
                assert await retriever._hydrate_current_results(
                    [cached], user_id=None, tenant_id=str(sql_scope.tenant_id), created_after=None, **args,
                ) == []
                assert target_id not in {row.id for row in await retriever._fetch_cold_start_memories(**args)}
                fallback = await retriever._retrieve_postgres_fallback(user_id=None, limit=10, created_after=None, **args)
                assert str(target_id) not in {row.id for row in fallback}
                historical = await retriever._fetch_historical_memories_by_ids(memory_ids=[str(target_id)], user_id=None, as_of=datetime.now(UTC), created_after=None, **args)
                assert str(target_id) not in historical
        finally:
            await engine.dispose()
    asyncio.run(exercise())


def test_explicit_pending_identical_quotes_never_reinforce_another_scope(sql_scope, monkeypatch):
    contexts = [{"kind": "context", "namespace": "project", "key": key} for key in ["A", "B"]]
    for context in contexts:
        result, _ = _declare(sql_scope, monkeypatch, _preference("Python", scope=context, commitment="uncertain"))
        assert result["memories_created"] == 0 and result["pending_candidates_buffered"] == 1
    _declare(sql_scope, monkeypatch, _preference("Python", scope=contexts[0], commitment="uncertain"))
    with sql_scope.factory() as session:
        rows = session.scalars(select(PendingExtractionCandidate).where(PendingExtractionCandidate.proxy_user_id == sql_scope.proxy_id)).all()
        assert len(rows) == 2
        assert sorted(row.reinforcement_count for row in rows) == [1, 2]
        assert {row.metadata_json["extraction_evidence"]["explicit_preference_v1"]["applicability"]["key"] for row in rows} == {"A", "B"}
        assert not session.scalars(select(Memory).where(Memory.proxy_user_id == sql_scope.proxy_id)).all()


def test_evidence_rejection_diagnostics_survive_sql_completion_and_job_response(sql_scope, monkeypatch):
    original = "My default example language is C++."
    setup, _model, _job = _run(sql_scope, monkeypatch, original, _decision())
    original_id = uuid.UUID(setup["stored_memories"][0]["id"])
    source = "For the Release Check project only, my default example language is C++."
    result, model, job_id = _run(
        sql_scope, monkeypatch, source, _decision(original_id, relation="mergeable"),
        extracted_content="User prefers C++ for Release Check examples.",
    )
    validation = result["extraction_metadata"]["candidate_validation"]
    assert validation["rejection_counts"] == {"evidence_validation": 1}
    assert validation["evidence_rejection_counts"] == {"quote_not_found": 1}
    assert result["memories_created"] == result["pending_candidates_buffered"] == 0
    assert model.source_prompts == []
    assert result["extraction_metadata"]["source_decision"]["complete_calls"] == 0

    monkeypatch.setattr(extraction_tasks, "build_extraction_session_factory", lambda: sql_scope.factory)
    extraction_tasks._set_db_job_completed(job_id=str(job_id), payload=result)
    with sql_scope.factory() as session:
        job = session.get(ExtractionJob, job_id)
        assert job.result["extraction_metadata"]["candidate_validation"] == validation
        memories = session.scalars(select(Memory).where(Memory.proxy_user_id == sql_scope.proxy_id)).all()
        assert len(memories) == 1 and memories[0].id == original_id
        assert memories[0].content == original and not memories[0].is_archived
        assert not session.scalars(select(PendingExtractionCandidate).where(
            PendingExtractionCandidate.extraction_job_id == job_id,
        )).all()

    async def exercise():
        engine = create_async_engine(os.environ["DATABASE_URL"])
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as session:
                service = MemoryService.__new__(MemoryService)
                service.session = session
                request = SimpleNamespace(state=SimpleNamespace(
                    tenant_id=str(sql_scope.tenant_id), user_id=None, request_id="diagnostics-test",
                ), headers={})
                response = await get_memory_job_status(request, job_id, service)
                assert response.data.extraction_metadata["candidate_validation"] == validation
                assert response.data.created_memory_ids == [] and response.data.status == "completed"
                request.state.tenant_id = str(uuid.uuid4())
                with pytest.raises(APIError) as foreign:
                    await get_memory_job_status(request, job_id, service)
                assert foreign.value.status_code == 404
        finally:
            await engine.dispose()

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "decision", [_decision(state="tentative", relation="ambiguous"), {}]
)
def test_pending_decision_survives_worker_processing_without_active_memory(
    sql_scope, monkeypatch, decision
):
    content = "Python might be my default, but I have not decided."
    result, model, job_id = _run(sql_scope, monkeypatch, content, decision)
    assert result["memories_created"] == 0
    assert result["pending_candidates_buffered"] == 1
    assert result["tokens_used"] == 40
    with sql_scope.factory() as session:
        pending = session.scalars(
            select(PendingExtractionCandidate).where(
                PendingExtractionCandidate.proxy_user_id == sql_scope.proxy_id
            )
        ).one()
        assert pending.extraction_job_id == job_id
        assert pending.status == "pending"
        assert pending.candidate_reason == "source_decision_pending"
        assert pending.metadata_json["extraction_evidence"]["source_spans"][0][
            "turn_id"
        ] == str(job_id)
        assert not session.scalars(
            select(Memory).where(Memory.proxy_user_id == sql_scope.proxy_id)
        ).all()
    assert model.source_prompts[0]["supporting_user_turns"][0]["content"] == content


@pytest.mark.parametrize("action", ["keep_current", "dismiss", "restate"])
def test_missing_option_review_survives_worker_and_owned_answer(sql_scope, monkeypatch, action):
    """Actual SQL worker -> public review -> locked answer; no model-quality claim."""
    initial, _, _ = _run(sql_scope, monkeypatch, "My default code language is C++.", _decision())
    old_id = uuid.UUID(initial["stored_memories"][0]["id"])
    result, _, _ = _run(sql_scope, monkeypatch,
        "Python could replace C++, but I have not decided.",
        _decision(old_id, state="tentative", relation="ambiguous"), claim_state="uncertain_change")
    assert result["memories_created"] == 0 and result["pending_candidates_buffered"] == 1

    async def exercise():
        engine = create_async_engine(os.environ["DATABASE_URL"])
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with sessions() as session:
                kwargs = {"tenant_id": str(sql_scope.tenant_id), "proxy_user_id": str(sql_scope.proxy_id)}
                reviews = await list_source_reviews(session, **kwargs)
                assert len(reviews) == 1 and reviews[0].target_memory_id == str(old_id)
                assert reviews == await list_source_reviews(session, **kwargs)
                assert await list_source_reviews(session, tenant_id=str(uuid.uuid4()), proxy_user_id=str(sql_scope.proxy_id)) == []
                request = Request({"type": "http", "method": "POST", "path": "/", "headers": []})
                request.state.request_id = "source-review-sql"
                cache = AsyncMock()
                cache.client.get.return_value = None
                proxy_service = ProxyUserService(session=session, cache_service=cache)
                with pytest.raises(APIError) as foreign:
                    await answer_source_review(request, reviews[0].id, MemorySourceReviewAnswerRequest(
                        external_user_id="foreign-user", version=reviews[0].version, action=action,
                    ), proxy_service, session, str(sql_scope.tenant_id))
                assert foreign.value.status_code == 404
                with pytest.raises(APIError) as wrong_tenant:
                    await answer_source_review(request, reviews[0].id, MemorySourceReviewAnswerRequest(
                        external_user_id=sql_scope.external_id, version=reviews[0].version, action=action,
                    ), proxy_service, session, str(uuid.uuid4()))
                assert wrong_tenant.value.status_code == 404
                answer = await answer_source_review(request, reviews[0].id, MemorySourceReviewAnswerRequest(
                    external_user_id=sql_scope.external_id, version=reviews[0].version, action=action,
                ), proxy_service, session, str(sql_scope.tenant_id))
                assert answer.data.resolved is (action != "restate")
                assert answer.data.next_step == ("add_memory" if action == "restate" else None)
                if action != "restate":
                    assert await list_source_reviews(session, **kwargs) == []
                    with pytest.raises(APIError) as replay:
                        await answer_source_review(request, reviews[0].id, MemorySourceReviewAnswerRequest(
                            external_user_id=sql_scope.external_id, version=reviews[0].version, action=action,
                        ), proxy_service, session, str(sql_scope.tenant_id))
                    assert replay.value.status_code == 409
                else:
                    assert len(await list_source_reviews(session, **kwargs)) == 1
        finally:
            await engine.dispose()
    asyncio.run(exercise())
    with sql_scope.factory() as session:
        memories = session.scalars(select(Memory).where(Memory.proxy_user_id == sql_scope.proxy_id)).all()
        assert len(memories) == 1 and memories[0].id == old_id and not memories[0].is_archived
        pending = session.scalars(select(PendingExtractionCandidate).where(
            PendingExtractionCandidate.proxy_user_id == sql_scope.proxy_id,
        )).one()
        assert pending.status == ("pending" if action == "restate" else "dismissed")


@pytest.mark.parametrize("action", ["restate", "keep_current", "dismiss"])
def test_contained_merge_persists_without_memory_churn_or_reinforcement_activation(
    sql_scope, monkeypatch, action,
):
    """Real SQL persistence/answer lifecycle; classifier output is controlled."""
    general = "My default language for every programming example is C++."
    project = "For the Release Check project only, my default language for examples is C++."
    initial, _, _ = _run(sql_scope, monkeypatch, general, _decision())
    old_id = uuid.UUID(initial["stored_memories"][0]["id"])
    decision = _decision(old_id, relation="mergeable")
    decision["merged_memory"] = {
        "content": general, "category": "preference", "importance_score": 8,
        "confidence": 0.99, "expiry": "permanent", "reasoning": "Controlled scope-erasing merge.",
    }
    with sql_scope.factory() as session:
        original_metadata = dict(session.get(Memory, old_id).metadata_json)
        original_versions = session.scalars(select(MemoryVersion).where(MemoryVersion.memory_id == old_id)).all()
        original_outbox = session.scalars(select(VectorSyncOutbox).where(VectorSyncOutbox.memory_id == old_id)).all()
        version_ids, outbox_ids = {row.id for row in original_versions}, {row.id for row in original_outbox}
        claim_state = {(row.id, row.active_memory_id, row.winning_revision_id) for row in session.scalars(
            select(MemoryClaim).where(MemoryClaim.proxy_user_id == sql_scope.proxy_id)
        )}
        assert claim_state and {item[1] for item in claim_state} == {old_id}
        revision_state = {(row.id, row.status) for row in session.scalars(
            select(MemoryClaimRevision).where(MemoryClaimRevision.memory_id == old_id)
        )}
        assert revision_state
    for repetition in range(2):
        result, model, job_id = _run(sql_scope, monkeypatch, project, decision)
        assert result["memories_created"] == 0 and result["stored_memories"] == []
        assert result["pending_candidates_buffered"] == 1
        assert result.get("pending_candidates_promoted", 0) == 0
        assert len(model.source_prompts) == 1
        with sql_scope.factory() as session:
            memory, = session.scalars(select(Memory).where(Memory.proxy_user_id == sql_scope.proxy_id)).all()
            assert memory.id == old_id and memory.content == general and not memory.is_archived
            assert memory.metadata_json == original_metadata and memory.previous_version_id is None
            assert {row.id for row in session.scalars(select(MemoryVersion).where(MemoryVersion.memory_id == old_id))} == version_ids
            assert {row.id for row in session.scalars(select(VectorSyncOutbox).where(VectorSyncOutbox.memory_id == old_id))} == outbox_ids
            assert {(row.id, row.active_memory_id, row.winning_revision_id) for row in session.scalars(
                select(MemoryClaim).where(MemoryClaim.proxy_user_id == sql_scope.proxy_id)
            )} == claim_state
            assert {(row.id, row.status) for row in session.scalars(
                select(MemoryClaimRevision).where(MemoryClaimRevision.memory_id == old_id)
            )} == revision_state
            pending, = session.scalars(select(PendingExtractionCandidate).where(PendingExtractionCandidate.proxy_user_id == sql_scope.proxy_id)).all()
            assert pending.content == project and pending.status == "pending"
            assert pending.reinforcement_count == repetition + 1 and pending.extraction_job_id == job_id
            evidence = pending.metadata_json["extraction_evidence"]
            assert evidence["source_spans"][0]["turn_id"] == str(job_id)
            assert "source_merge_containment" in evidence["source_decision"]["reason_codes"]
            assert evidence["source_review"] == review_intent(memory)

    async def answer_and_verify():
        engine = create_async_engine(os.environ["DATABASE_URL"])
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with sessions() as session:
                scope = {"tenant_id": str(sql_scope.tenant_id), "proxy_user_id": str(sql_scope.proxy_id)}
                reviews = await list_source_reviews(session, **scope)
                assert len(reviews) == 1 and reviews[0].target_memory_id == str(old_id)
                assert reviews == await list_source_reviews(session, **scope)
                assert await list_source_reviews(session, tenant_id=str(uuid.uuid4()), proxy_user_id=str(sql_scope.proxy_id)) == []
                request = Request({"type": "http", "method": "POST", "path": "/", "headers": []})
                request.state.request_id = "contained-merge-sql"
                cache = AsyncMock()
                cache.client.get.return_value = None
                service = ProxyUserService(session=session, cache_service=cache)
                response = await answer_source_review(request, reviews[0].id, MemorySourceReviewAnswerRequest(
                    external_user_id=sql_scope.external_id, version=reviews[0].version, action=action,
                ), service, session, str(sql_scope.tenant_id))
                assert response.data.resolved is (action != "restate")
                assert response.data.next_step == ("add_memory" if action == "restate" else None)
        finally:
            await engine.dispose()
    asyncio.run(answer_and_verify())
    with sql_scope.factory() as session:
        memory, = session.scalars(select(Memory).where(Memory.proxy_user_id == sql_scope.proxy_id)).all()
        assert memory.id == old_id and not memory.is_archived and memory.content == general
        assert memory.metadata_json == original_metadata
        assert {(row.id, row.active_memory_id, row.winning_revision_id) for row in session.scalars(
            select(MemoryClaim).where(MemoryClaim.proxy_user_id == sql_scope.proxy_id)
        )} == claim_state
        pending = session.scalars(select(PendingExtractionCandidate).where(PendingExtractionCandidate.proxy_user_id == sql_scope.proxy_id)).one()
        assert pending.status == ("pending" if action == "restate" else "dismissed")


def test_source_review_target_change_does_not_authorize_old_answer(sql_scope, monkeypatch):
    initial, _, _ = _run(sql_scope, monkeypatch, "My default language is C++.", _decision())
    old_id = uuid.UUID(initial["stored_memories"][0]["id"])
    _run(sql_scope, monkeypatch, "Python might replace C++, but I have not chosen.",
        _decision(old_id, state="tentative", relation="ambiguous"), claim_state="uncertain_change")
    async def exercise():
        engine = create_async_engine(os.environ["DATABASE_URL"])
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with sessions() as session:
                kwargs = {"tenant_id": str(sql_scope.tenant_id), "proxy_user_id": str(sql_scope.proxy_id)}
                review = (await list_source_reviews(session, **kwargs))[0]
                # End the read transaction; a separate writer changes the target.
                await session.rollback()
                with sql_scope.factory.begin() as writer:
                    writer.get(Memory, old_id).content = "A changed current preference"
                request = Request({"type": "http", "method": "POST", "path": "/", "headers": []})
                request.state.request_id = "stale-source-review"
                cache = AsyncMock()
                cache.client.get.return_value = None
                with pytest.raises(APIError) as stale:
                    await answer_source_review(request, review.id, MemorySourceReviewAnswerRequest(
                        external_user_id=sql_scope.external_id, version=review.version, action="keep_current",
                    ), ProxyUserService(session=session, cache_service=cache), session, str(sql_scope.tenant_id))
                assert stale.value.status_code == 409
                await session.rollback()
                assert await list_source_reviews(session, **kwargs) == []
        finally:
            await engine.dispose()
    asyncio.run(exercise())


def test_stale_review_cleanup_does_not_overwrite_concurrent_refresh(sql_scope, monkeypatch):
    initial, _, _ = _run(sql_scope, monkeypatch, "My default language is C++.", _decision())
    old_id = uuid.UUID(initial["stored_memories"][0]["id"])
    _run(sql_scope, monkeypatch, "Python could replace C++, but I have not decided.",
        _decision(old_id, state="tentative", relation="ambiguous"), claim_state="uncertain_change")
    with sql_scope.factory.begin() as writer:
        writer.get(Memory, old_id).content = "A changed current preference"
    refreshed = False
    def refresh_between_read_and_expire(candidate, target, *, now):
        nonlocal refreshed
        view = view_review(candidate, target, now=now)
        if not refreshed:
            refreshed = True
            with sql_scope.factory.begin() as writer:
                live = writer.get(PendingExtractionCandidate, candidate.id)
                evidence = dict(live.metadata_json["extraction_evidence"])
                evidence["source_review"] = review_intent(writer.get(Memory, old_id))
                live.metadata_json = {"extraction_evidence": evidence}
        return view
    monkeypatch.setattr("api.services.source_review_service.view_review", refresh_between_read_and_expire)
    async def exercise():
        engine = create_async_engine(os.environ["DATABASE_URL"])
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with sessions() as session:
                kwargs = {"tenant_id": str(sql_scope.tenant_id), "proxy_user_id": str(sql_scope.proxy_id)}
                assert await list_source_reviews(session, **kwargs) == []
                await session.rollback()
                # Refresh remains pending and becomes visible on the next read.
                assert len(await list_source_reviews(session, **kwargs)) == 1
        finally:
            await engine.dispose()
    asyncio.run(exercise())
    with sql_scope.factory() as session:
        candidate = session.scalars(select(PendingExtractionCandidate).where(
            PendingExtractionCandidate.proxy_user_id == sql_scope.proxy_id,
        )).one()
        assert candidate.status == "pending"


def _seed_context(scope, monkeypatch, *, additional=0, gaps=0):
    initial, _, _ = _run(scope, monkeypatch, "My default programming language is C++.", _decision())
    base_id = uuid.UUID(initial["stored_memories"][0]["id"])
    row_ids = []
    with scope.factory.begin() as session:
        base = session.get(Memory, base_id)
        session.execute(update(VectorSyncOutbox).where(VectorSyncOutbox.memory_id == base_id)
            .values(status=VectorSyncStatus.done))
        for index in range(additional):
            row_id = uuid.uuid4()
            session.add(Memory(id=row_id, user_id=base.user_id, proxy_user_id=base.proxy_user_id,
                content=f"Independent preference {index}", category=base.category,
                importance_score=1, confidence_score=0.9, embedding_id=str(row_id),
                embedding_model_id=base.embedding_model_id,
                source_conversation_id=base.source_conversation_id))
            row_ids.append(row_id)
        session.flush()
        for row_id in row_ids[-gaps:] if gaps else []:
            session.get(Memory, row_id).importance_score = 0
            session.add(VectorSyncOutbox(memory_id=row_id, operation=VectorSyncOperation.upsert,
                status=VectorSyncStatus.pending, payload={}))
    return base_id, row_ids


@pytest.mark.parametrize("gaps", [0, 1, 20, 21])
def test_large_sql_context_includes_bounded_index_gaps(sql_scope, monkeypatch, gaps):
    base_id, row_ids = _seed_context(sql_scope, monkeypatch, additional=70, gaps=gaps)
    with sql_scope.factory() as session:
        context = extraction_tasks._load_existing_memories_for_context(session, str(sql_scope.proxy_id))
        assert context.available and not context.complete
        assert context.index_gaps_complete is (gaps <= 20)
        ids = {row.id for row in context.memories}
        assert base_id in ids and len(ids) <= 70
        if 0 < gaps <= 20:
            assert set(row_ids[-gaps:]).issubset(ids)
    if gaps == 21:
        result, model, _ = _run(sql_scope, monkeypatch, "My default is now Python.", _decision(), points=[])
        assert result["pending_candidates_buffered"] == 1 and not result["memories_created"]
        assert not model.source_prompts
        assert not result["extraction_metadata"]["source_decision"]["context"]["index_gaps_complete"]


@pytest.mark.parametrize("field", ["expires_at", "effective_until", "effective_from", "is_archived"])
def test_sql_context_filters_noncurrent_memory(sql_scope, monkeypatch, field):
    base_id, _ = _seed_context(sql_scope, monkeypatch)
    now = datetime.now(UTC)
    value = True if field == "is_archived" else now + timedelta(days=1 if field == "effective_from" else -1)
    with sql_scope.factory.begin() as session:
        setattr(session.get(Memory, base_id), field, value)
    with sql_scope.factory() as session:
        context = extraction_tasks._load_existing_memories_for_context(session, str(sql_scope.proxy_id))
        assert context.available and context.complete and not context.memories


def test_sync_gaps_already_in_sql_context_do_not_consume_extra_gap_budget(sql_scope, monkeypatch):
    _seed_context(sql_scope, monkeypatch, additional=51)
    with sql_scope.factory.begin() as session:
        rows = session.scalars(select(Memory).where(Memory.proxy_user_id == sql_scope.proxy_id)
            .order_by(Memory.importance_score.desc(), Memory.id).limit(50)).all()
        for row in rows:
            session.add(VectorSyncOutbox(memory_id=row.id, operation=VectorSyncOperation.upsert,
                status=VectorSyncStatus.pending, payload={}))
    with sql_scope.factory() as session:
        context = extraction_tasks._load_existing_memories_for_context(session, str(sql_scope.proxy_id))
        assert not context.complete and context.index_gaps_complete
        assert len(context.memories) == 50


def test_large_context_search_failure_preserves_current_memory(sql_scope, monkeypatch):
    from api.db.vector_store import VectorSearchUnavailable

    base_id, _ = _seed_context(sql_scope, monkeypatch, additional=51)

    result, model, _ = _run(sql_scope, monkeypatch, "My default is now Python.",
        _decision(), search_error=VectorSearchUnavailable("Controlled index outage"))
    assert result["pending_candidates_buffered"] == 1 and not result["memories_created"]
    assert not model.source_prompts
    with sql_scope.factory() as session:
        assert not session.get(Memory, base_id).is_archived


@pytest.mark.parametrize("kind", ["unavailable", "forged_index", "old_contract"])
def test_source_v2_failure_is_persisted_without_activating_an_option(sql_scope, monkeypatch, kind):
    initial, _, _ = _run(sql_scope, monkeypatch, "My default code language is Go.", _decision())
    old_id = uuid.UUID(initial["stored_memories"][0]["id"])
    decision = _decision(old_id, relation="supersedes", option={
        "attribute": "default code language", "value": "Ruby", "category": "preference",
    })
    expected_reason = "source_option_invalid"
    if kind == "unavailable":
        decision["candidate_representation"] = {"status": "unavailable", "reason": "unsupported_value"}
        expected_reason = "source_representation_unavailable"
    elif kind == "forged_index":
        decision["candidate_representation"]["evidence_turn_index"] = 7
    else:
        decision["requires_user_choice"] = False
        expected_reason = "source_response_invalid"
    result, model, job_id = _run(
        sql_scope, monkeypatch, "Ruby might replace Go, but I have not chosen yet.",
        decision, claim_state="uncertain_change",
    )
    assert result["memories_created"] == 0 and result["pending_candidates_buffered"] == 1
    assert not result["clarification_queued"]
    assert len(model.primary_formats) == len(model.source_prompts) == 1
    assert model.primary_formats[0].schema["properties"]["memory_clarification"] == {"type": "null"}
    assert result["extraction_metadata"]["source_decision"]["complete_calls"] == 1
    with sql_scope.factory() as session:
        memories = session.scalars(select(Memory).where(Memory.proxy_user_id == sql_scope.proxy_id)).all()
        assert [row.id for row in memories] == [old_id] and not memories[0].is_archived
        candidate = session.scalars(select(PendingExtractionCandidate).where(
            PendingExtractionCandidate.extraction_job_id == job_id,
        )).one()
        audit = candidate.metadata_json["extraction_evidence"]["source_decision"]
        assert expected_reason in audit["reason_codes"]
        assert not session.scalars(select(ClarificationQueue).where(
            ClarificationQueue.proxy_user_id == sql_scope.proxy_id,
        )).all()


@pytest.mark.parametrize("state", ["tentative", "committed_current"])
@pytest.mark.parametrize("update_text", [
    "Python could be my default, but I have not decided whether to replace C++.",
    "Python might be my default, but I have not decided between C++ and Python.",
    "Ab Python bhi default rakhne ka soch raha hoon, lekin abhi decide nahi kiya ki C++ ya Python mein se kaunsa current rahe.",
    "मेरी डिफ़ॉल्ट भाषा Python हो सकती है, लेकिन C++ और Python में अभी निर्णय नहीं लिया है।",
])
def test_chat_choice_persists_provenance_ledger_and_retrieves_only_winner(
    sql_scope, monkeypatch, update_text, state
):
    initial, _, _ = _run(
        sql_scope, monkeypatch, "My default programming language is C++.", _decision()
    )
    old_id = uuid.UUID(initial["stored_memories"][0]["id"])
    result, model, _ = _run(
        sql_scope,
        monkeypatch,
        update_text,
        _decision(
            old_id,
            state=state,
            relation="supersedes" if state == "committed_current" else "ambiguous",
            option={
                "attribute": "default programming language",
                "value": "Python",
                "category": "preference",
            },
        ),
        claim_state="uncertain_change",
        points=[],  # The earlier write is still in the asynchronous vector outbox.
    )
    assert result["clarification_queued"] is True
    assert len(model.primary_formats) == 1
    assert model.primary_formats[0].schema["properties"]["memory_clarification"] == {"type": "null"}
    source_metrics = result["extraction_metadata"]["source_decision"]
    assert source_metrics["context"]["sql_complete"] is True
    assert source_metrics["context"]["vector_calls"] == 0
    assert source_metrics["complete_calls"] == 1 and source_metrics["tokens_used"] == 20
    assert source_metrics["wall_latency_ms"] >= 0
    assert model.source_prompts[0]["admission_policy"]["requires_user_selection"] is True
    new_id = uuid.UUID(result["stored_memories"][0]["id"])
    with sql_scope.factory() as session:
        assert not session.get(Memory, old_id).is_archived
        pending_memory = session.get(Memory, new_id)
        assert pending_memory.is_archived
        audit = pending_memory.metadata_json["decision_evidence"]
        assert audit["details"]["candidate_count"] == 1
        assert audit["details"]["target_id_present"] is True
        assert audit["details"]["option_supplied"] is True
        assert audit["details"]["backend_requires_user_selection"] is True
        assert audit["details"]["commitment_status"] == state
        assert audit["details"]["requires_user_choice"] is (state == "tentative")
        value_span = pending_memory.metadata_json["provenance"]["extraction_evidence"]["clarification_value_span"]
        assert value_span["start_char"] == update_text.index("Python")
        assert update_text[value_span["start_char"]:value_span["end_char"]] == "Python"
        clarification = session.scalars(
            select(ClarificationQueue).where(
                ClarificationQueue.proxy_user_id == sql_scope.proxy_id
            )
        ).one()
        clarification_id = clarification.id

    async def resolve_and_read():
        engine = create_async_engine(os.environ["DATABASE_URL"])
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        cache = AsyncMock()
        cache.client.get.return_value = None
        cache.get_retrieval_results.return_value = None
        cache.breaker = None
        try:
            async with sessions() as session:
                proxy_service = ProxyUserService(session=session, cache_service=cache)
                request = Request(
                    {"type": "http", "method": "POST", "path": "/", "headers": []}
                )
                request.state.request_id = "source-sql-test"
                with pytest.raises(APIError) as denied:
                    await answer_memory_clarification(
                        request,
                        str(clarification_id),
                        MemoryClarificationAnswerRequest(
                            external_user_id="other-user", answer="B"
                        ),
                        proxy_service,
                        session,
                        str(sql_scope.tenant_id),
                    )
                assert denied.value.status_code == 404
                await session.rollback()
                answer = await answer_memory_clarification(
                    request,
                    str(clarification_id),
                    MemoryClarificationAnswerRequest(
                        external_user_id=sql_scope.external_id, answer="B"
                    ),
                    proxy_service,
                    session,
                    str(sql_scope.tenant_id),
                )
                assert answer.data.resolved
            async with sessions() as session:
                retriever = RetrieverService(
                    session=session,
                    qdrant_service=SimpleNamespace(),
                    cache_service=cache,
                    quota_manager=SimpleNamespace(),
                    proxy_user_service=ProxyUserService(
                        session=session, cache_service=cache
                    ),
                    embedding_service=_Embedding(),
                )
                monkeypatch.setattr(retriever, "_queue_access_update", lambda _: None)
                results = await retriever.retrieve(
                    "Which language is my default?",
                    external_user_id=sql_scope.external_id,
                    proxy_user_id=str(sql_scope.proxy_id),
                    tenant_id=str(sql_scope.tenant_id),
                    quota_mode="full",
                )
                assert [row.id for row in results] == [str(new_id)]
                assert "Python" in results[0].content
                provenance = results[0].provenance
                assert provenance["external_conversation_id"] == "source-sql-chat"
                assert provenance["extraction_evidence"]["clarification_value_span"][
                    "quote_sha256"
                ]
                memories, _, total = await MemoryService(
                    session=session,
                    cache_service=cache,
                    qdrant_service=SimpleNamespace(),
                    quota_manager=SimpleNamespace(),
                    embedding_service=_Embedding(),
                ).list_memories(
                    requested_user_id=None,
                    authenticated_user_id=None,
                    tenant_id=str(sql_scope.tenant_id),
                    external_user_id=sql_scope.external_id,
                    cursor=None,
                    limit=10,
                    categories=[],
                    agent_id=None,
                )
                assert total == 2
                selected = next(row for row in memories if row.id == new_id)
                assert selected.metadata_json["provenance"] == provenance
                await asyncio.sleep(
                    0
                )  # Finish the in-memory cache adapter's scheduled write.
        finally:
            await engine.dispose()

    asyncio.run(resolve_and_read())
    with sql_scope.factory() as session:
        assert session.get(Memory, old_id).is_archived
        assert not session.get(Memory, new_id).is_archived
        assert (
            session.get(ClarificationQueue, clarification_id).status
            == ClarificationQueueStatus.resolved
        )
        conflict = session.get(CrossUserConflict, clarification.conflict_id)
        assert conflict.resolution == "B"
        claims = session.scalars(
            select(MemoryClaim).where(MemoryClaim.proxy_user_id == sql_scope.proxy_id)
        ).all()
        assert claims and {
            row.active_memory_id for row in claims if row.active_memory_id
        } == {new_id}
        for claim in claims:
            if claim.active_memory_id:
                revision = session.get(MemoryClaimRevision, claim.winning_revision_id)
                assert revision.memory_id == new_id and revision.status == "activated"
        assert session.scalars(
            select(MemoryVersion).where(MemoryVersion.memory_id == old_id)
        ).all()
        assert session.scalars(
            select(VectorSyncOutbox).where(VectorSyncOutbox.memory_id == new_id)
        ).all()


@pytest.mark.parametrize("relation", ["supersedes", "mergeable", "coexists", "novel"])
@pytest.mark.parametrize("invalid_option", [False, True])
@pytest.mark.parametrize("review_required", [False, True])
def test_commitment_disagreement_is_persisted_pending_without_changing_current(sql_scope, monkeypatch, relation, invalid_option, review_required):
    initial, _, _ = _run(sql_scope, monkeypatch, "My default programming language is C++.", _decision())
    old_id = uuid.UUID(initial["stored_memories"][0]["id"])
    prefix = "My default language for every programming example is Python."
    full_turn = prefix + " This conflicts with my earlier C++ default, and I have not decided which should remain current."
    decision = _decision(
        None if relation == "novel" else old_id,
        relation=relation,
        state="committed_current" if review_required else "tentative",
        option={"attribute": "default programming language", "value": "Rust", "category": "preference"} if invalid_option else None,
    )
    if relation == "mergeable":
        decision["merged_memory"] = {
            "content": prefix, "category": "preference", "importance_score": 7,
            "confidence": 0.99, "expiry": "permanent", "reasoning": "Controlled committed merge.",
        }
    result, model, job_id = _run(
        sql_scope, monkeypatch, full_turn, decision, claim_state="uncertain_change" if review_required else "asserted",
        extracted_content=full_turn, points=[] if relation == "novel" else None,
    )
    assert result["memories_created"] == 0 and result["pending_candidates_buffered"] == 1
    assert not result["stored_memories"] and result["clarification_queued"] is False
    assert len(model.source_prompts) == 1
    assert model.source_prompts[0]["supporting_user_turns"][0]["content"] == full_turn
    with sql_scope.factory() as session:
        old = session.get(Memory, old_id)
        assert not old.is_archived and old.content.endswith("C++.")
        assert [row.id for row in session.scalars(select(Memory).where(
            Memory.proxy_user_id == sql_scope.proxy_id,
        ))] == [old_id]
        pending = session.scalars(select(PendingExtractionCandidate).where(
            PendingExtractionCandidate.proxy_user_id == sql_scope.proxy_id,
            PendingExtractionCandidate.extraction_job_id == job_id,
        )).one()
        assert pending.status == "pending" and pending.candidate_reason == "source_decision_pending"
        evidence = pending.metadata_json["extraction_evidence"]
        assert evidence["claim_state"] == ("uncertain_change" if review_required else "asserted")
        expected_code = "source_target_missing" if relation == "novel" else (
            "source_option_invalid" if invalid_option else "source_representation_unavailable"
        )
        assert expected_code in evidence["source_decision"]["reason_codes"]
        details = evidence["source_decision"]["details"]
        assert details["target_id_present"] is (relation != "novel")
        assert details["option_supplied"] is invalid_option
        assert details["commitment_status"] == ("committed_current" if review_required else "tentative")
        assert details["requires_user_choice"] is (not review_required and relation != "novel")
        assert details["backend_requires_user_selection"] is review_required
        assert evidence["source_spans"][0]["turn_id"] == str(job_id)
        claims = session.scalars(select(MemoryClaim).where(MemoryClaim.proxy_user_id == sql_scope.proxy_id)).all()
        assert claims and {row.active_memory_id for row in claims} == {old_id}
        revisions = session.scalars(select(MemoryClaimRevision).where(MemoryClaimRevision.memory_id == old_id)).all()
        assert revisions and all(row.status == "activated" for row in revisions)
        assert not session.scalars(select(ClarificationQueue).where(
            ClarificationQueue.proxy_user_id == sql_scope.proxy_id,
        )).all()


def test_explicit_correction_replaces_current_memory_and_preserves_source(
    sql_scope, monkeypatch
):
    initial, _, _ = _run(
        sql_scope, monkeypatch, "My default programming language is C++.", _decision()
    )
    old_id = uuid.UUID(initial["stored_memories"][0]["id"])
    result, _, job_id = _run(
        sql_scope,
        monkeypatch,
        "Correction: my default is Python instead of C++.",
        _decision(old_id, relation="supersedes"),
        claim_state="correction",
        points=[],
    )
    assert result["conflicts_resolved"] == 1
    new_id = uuid.UUID(result["stored_memories"][0]["id"])
    with sql_scope.factory() as session:
        assert session.get(Memory, old_id).is_archived
        current = session.get(Memory, new_id)
        assert not current.is_archived
        assert current.previous_version_id == old_id
        assert current.metadata_json["provenance"]["extraction_evidence"][
            "source_spans"
        ][0]["turn_id"] == str(job_id)
        winners = session.scalars(
            select(MemoryClaim).where(
                MemoryClaim.proxy_user_id == sql_scope.proxy_id,
                MemoryClaim.active_memory_id.is_not(None),
            )
        ).all()
        assert winners and {row.active_memory_id for row in winners} == {new_id}


def test_foreign_vector_target_cannot_be_selected_or_overwritten(
    sql_scope, monkeypatch
):
    initial, _, _ = _run(
        sql_scope, monkeypatch, "My default programming language is C++.", _decision()
    )
    foreign_id = uuid.UUID(initial["stored_memories"][0]["id"])
    other_id = uuid.uuid4()
    other_external = f"other-source-sql-{other_id}"
    with sql_scope.factory.begin() as session:
        session.add(
            ProxyUser(
                id=other_id,
                tenant_id=sql_scope.tenant_id,
                external_user_id=other_external,
                external_user_id_hash=ProxyUserService.hash_external_user_id(
                    str(sql_scope.tenant_id), other_external
                ),
                metadata_json={},
            )
        )
    sql_scope.proxy_ids.append(other_id)
    other_scope = SimpleNamespace(
        **{**vars(sql_scope), "proxy_id": other_id, "external_id": other_external}
    )
    result, model, _ = _run(
        other_scope,
        monkeypatch,
        "Correction: my default is Python instead of C++.",
        _decision(foreign_id, relation="supersedes"),
        points=[
            SimpleNamespace(
                id=str(foreign_id), score=0.99, payload={"memory_id": str(foreign_id)}
            )
        ],
    )
    assert model.source_prompts[0]["existing_candidates"] == []
    assert (
        result["memories_created"] == 0 and result["pending_candidates_buffered"] == 1
    )
    with sql_scope.factory() as session:
        old = session.get(Memory, foreign_id)
        assert old.content.endswith("C++.") and not old.is_archived
        assert not session.scalars(
            select(Memory).where(Memory.proxy_user_id == other_id)
        ).all()


@pytest.mark.parametrize("review_required", [False, True])
@pytest.mark.parametrize("field", ["content", "expires_at", "effective_from", "effective_until"])
def test_source_decision_rechecks_target_changed_by_concurrent_connection(
    sql_scope, monkeypatch, review_required, field
):
    initial, _, _ = _run(
        sql_scope, monkeypatch, "My default programming language is C++.", _decision()
    )
    target_id = uuid.UUID(initial["stored_memories"][0]["id"])
    value = (
        "My default programming language is Rust." if field == "content"
        else datetime.now(UTC) + timedelta(days=1 if field == "effective_from" else -1)
    )

    def concurrent_change():
        with sql_scope.factory.begin() as other_session:
            other_session.execute(
                update(Memory)
                .where(Memory.id == target_id)
                .values(**{field: value})
            )

    result, _, _ = _run(
        sql_scope,
        monkeypatch,
        "Correction: use Python instead of C++.",
        _decision(
            target_id,
            relation="supersedes",
            option={
                "attribute": "default programming language",
                "value": "Python",
                "category": "preference",
            } if review_required else None,
        ),
        before_decision=concurrent_change,
        claim_state="uncertain_change" if review_required else "correction",
    )
    assert result["memories_created"] == 0
    assert result["pending_candidates_buffered"] == 1
    with sql_scope.factory() as session:
        target = session.get(Memory, target_id)
        assert getattr(target, field) == value and not target.is_archived
        pending = session.scalars(select(PendingExtractionCandidate).where(
            PendingExtractionCandidate.proxy_user_id == sql_scope.proxy_id,
        )).one()
        assert "source_target_stale" in pending.metadata_json["extraction_evidence"]["source_decision"]["reason_codes"]
