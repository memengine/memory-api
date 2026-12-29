"""Typed jobs must not require an unused extraction-model credential."""
import uuid
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from api.db.models import ProxyUser, User, Conversation, ConversationProcessingStatus
from api.tasks import extraction_tasks as tasks
from tests.unit.test_extraction_tasks import FakeSession, FakeSessionFactory, FakeConflictResolver


@pytest.fixture
def pipeline(monkeypatch):
    from api.settings import get_settings
    settings = get_settings()
    for name in ("openai_api_key", "gemini_api_key", "anthropic_api_key"):
        monkeypatch.setattr(settings, name, "")
    monkeypatch.setattr(settings, "explicit_preference_claims_enabled", True)
    # These flags must never route an explicit declaration through interpretation.
    monkeypatch.setattr(settings, "phase3a_confirmation_enabled", True)
    monkeypatch.setattr(settings, "phase3a_confirmation_shadow_enabled", True)
    proxy = ProxyUser(id=uuid.uuid4(), tenant_id=uuid.uuid4(), external_user_id="synthetic-typed",
                      external_user_id_hash="synthetic", memory_count=0, metadata_json={})
    session = FakeSession(proxy)
    user = User(id=uuid.uuid4(), external_id=f"proxy::{proxy.id}")
    conversation = Conversation(id=uuid.uuid4(), user_id=user.id, processing_status=ConversationProcessingStatus.processing)
    monkeypatch.setattr(tasks, "_ensure_proxy_backing_user", lambda *_: user)
    monkeypatch.setattr(tasks, "_create_source_conversation", lambda *_, **__: conversation)
    monkeypatch.setattr(tasks, "_tenant_domain_schema", lambda *_: None)
    monkeypatch.setattr(tasks, "_refresh_proxy_user_memory_count", lambda *_: None)
    monkeypatch.setattr(tasks, "_invalidate_proxy_user_cache", lambda *_: None)
    monkeypatch.setattr(tasks, "EmbeddingService", lambda **_: SimpleNamespace(embed_sync=lambda _: [0.0]))
    def forbidden(*_, **__):
        raise AssertionError("Typed path invoked ordinary/proposal interpretation")
    for name in ("_active_proposal_context", "_run_phase3a_shadow_observation", "_extract_memories_for_pipeline", "_run_domain_schema_overlay"):
        monkeypatch.setattr(tasks, name, forbidden)
    resolver = FakeConflictResolver()
    source = "response.layout = short paragraph; applies to project:atlas."
    payload = {"job_id":str(uuid.uuid4()), "tenant_id":str(proxy.tenant_id),
               "proxy_user_id":str(proxy.id), "external_user_id":proxy.external_user_id,
               "messages":[{"role":"user", "content":source}],
               "preference_claims":[{"property_key":"response.layout", "value":"short paragraph",
                 "applicability":{"kind":"context", "namespace":"project", "key":"atlas"},
                 "turn_index":0, "quote":source, "commitment":"asserted"}]}
    def run():
        return tasks.run_extraction_pipeline(payload, session_factory=FakeSessionFactory(session),
                                            qdrant_service=SimpleNamespace(), conflict_resolver=resolver)
    return SimpleNamespace(payload=payload, run=run, resolver=resolver, session=session, settings=settings)


@pytest.mark.parametrize("commitment", ["asserted", "replacement"])
def test_no_provider_typed_job_reaches_resolver_without_constructing_extractor(pipeline, monkeypatch, commitment):
    constructor = Mock(side_effect=AssertionError("Unused extractor constructed"))
    monkeypatch.setattr(tasks, "ExtractionService", constructor)
    claim = pipeline.payload["preference_claims"][0]
    claim["commitment"] = commitment
    if commitment == "replacement":
        claim.update(replaces_memory_id=str(uuid.uuid4()), replaces_version="a"*64)
    result = pipeline.run()
    assert result["status"] == "processed"
    assert result["tokens_used"] == 0
    assert result["extraction_metadata"]["path"] == "explicit_preference_v1"
    assert result["extraction_metadata"]["semantic_attestation"] is False
    constructor.assert_not_called()
    memory = pipeline.resolver.calls[0]["memories"][0]
    declaration = memory.validated_evidence["explicit_preference_v1"]
    assert declaration["commitment"] == commitment
    assert declaration["applicability"]["key"] == "atlas"
    assert memory.validated_evidence["authority"]["level"] == 20
    if commitment == "replacement":
        assert declaration["replaces_version"] == "a"*64
    assert pipeline.session.closed


def test_ordinary_job_still_initializes_extractor_and_requires_provider(pipeline):
    pipeline.payload.pop("preference_claims")
    with pytest.raises(RuntimeError, match="No LLM providers configured"):
        pipeline.run()


@pytest.mark.parametrize("invalid", ["disabled", "source", "agent"])
def test_typed_lane_eligibility_guards_precede_model_initialization(pipeline, monkeypatch, invalid):
    if invalid == "disabled":
        monkeypatch.setattr(pipeline.settings, "explicit_preference_claims_enabled", False)
    elif invalid == "source":
        pipeline.payload["source"] = {"explicit":True}
    else:
        pipeline.payload["agent_id"] = str(uuid.uuid4())
    with pytest.raises(ValueError, match="explicit preferences unavailable"):
        pipeline.run()
    assert not pipeline.resolver.calls


@pytest.mark.parametrize("invalid", ["foreign_owner", "bad_quote", "missing_version", "empty_claims"])
def test_typed_ownership_and_declaration_rejections_still_precede_resolver(pipeline, invalid):
    claim = pipeline.payload["preference_claims"][0]
    if invalid == "foreign_owner":
        pipeline.payload["tenant_id"] = str(uuid.uuid4())
    elif invalid == "bad_quote":
        claim["quote"] = "I did not supply this short paragraph claim."
    elif invalid == "missing_version":
        claim["commitment"] = "replacement"
        claim["replaces_memory_id"] = str(uuid.uuid4())
    else:
        pipeline.payload["preference_claims"] = []
    with pytest.raises(tasks.ExtractionPipelineError):
        pipeline.run()
    assert not pipeline.resolver.calls
    assert pipeline.session.rollbacks == 1
    assert pipeline.session.closed
