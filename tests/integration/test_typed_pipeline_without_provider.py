"""One SQL regression: real typed worker path, no extractor/provider configuration."""
import uuid
from types import SimpleNamespace

from sqlalchemy import select

from api.db.models import ExtractionJob, Memory, MemoryClaim, MemoryClaimRevision
from api.services.llm_service import LLMService
from api.services.source_review_service import target_version
from api.settings import get_settings
from api.tasks import extraction_tasks as tasks
from tests.integration.test_source_decision_postgres import sql_scope  # noqa: F401


def test_typed_save_replace_and_stale_refusal_without_provider(sql_scope, monkeypatch):
    settings = get_settings()
    for name in ("openai_api_key", "gemini_api_key", "anthropic_api_key"):
        monkeypatch.setattr(settings, name, "")
    monkeypatch.setattr(settings, "explicit_preference_claims_enabled", True)
    def forbidden(*_, **__):
        raise AssertionError("A typed operation constructed an extractor or invoked a model")
    monkeypatch.setattr(tasks, "ExtractionService", forbidden)
    monkeypatch.setattr(LLMService, "complete", forbidden)
    monkeypatch.setattr(LLMService, "complete_sync", forbidden)

    def submit(value, target=None, version=None):
        job_id = uuid.uuid4()
        quote = f"response.layout = {value}; applies to project:atlas."
        claim = {"property_key":"response.layout", "value":value,
                 "applicability":{"kind":"context", "namespace":"project", "key":"atlas"},
                 "turn_index":0, "quote":quote, "commitment":"replacement" if target else "asserted"}
        if target:
            claim.update(replaces_memory_id=str(target), replaces_version=version)
        payload = {"job_id":str(job_id), "tenant_id":str(sql_scope.tenant_id),
                   "proxy_user_id":str(sql_scope.proxy_id), "external_user_id":sql_scope.external_id,
                   "external_conversation_id":str(job_id),
                   "messages":[{"role":"user", "source_kind":"direct_user_input", "content":quote}],
                   "preference_claims":[claim]}
        with sql_scope.factory.begin() as session:
            session.add(ExtractionJob(id=job_id,tenant_id=sql_scope.tenant_id,
                proxy_user_id=sql_scope.proxy_id,external_user_id=sql_scope.external_id,payload=payload))
        return tasks.run_extraction_pipeline(payload, session_factory=sql_scope.factory,
                                             qdrant_service=SimpleNamespace())

    initial = submit("bullet points")
    assert initial["memories_created"] == 1 and initial["tokens_used"] == 0
    old_id = uuid.UUID(initial["stored_memories"][0]["id"])
    with sql_scope.factory() as session:
        version = target_version(session.get(Memory, old_id))
    replacement = submit("short paragraph",old_id,version)
    assert replacement["memories_created"] == 1 and replacement["tokens_used"] == 0
    new_id = uuid.UUID(replacement["stored_memories"][0]["id"])
    stale = submit("numbered list",old_id,version)
    assert stale["memories_created"] == stale["pending_candidates_buffered"] == 0
    assert stale["extraction_metadata"]["preference_choices"]["rejected"] == {"preference_target_stale":1}
    with sql_scope.factory() as session:
        old,new = session.get(Memory,old_id),session.get(Memory,new_id)
        assert old.is_archived and not new.is_archived
        assert new.previous_version_id == old.id
        claims = session.scalars(select(MemoryClaim).where(MemoryClaim.proxy_user_id==sql_scope.proxy_id)).all()
        assert len(claims)==1 and claims[0].active_memory_id==new_id
        assert claims[0].active_value=="short paragraph" and claims[0].authority_priority==20
        revisions = session.scalars(select(MemoryClaimRevision).join(MemoryClaim,MemoryClaimRevision.claim_id==MemoryClaim.id).where(MemoryClaim.proxy_user_id==sql_scope.proxy_id)).all()
        assert sorted(r.status for r in revisions)==["activated","superseded"]
