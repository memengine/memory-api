from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
import traceback
import uuid
from copy import deepcopy
from datetime import UTC
from datetime import datetime
from difflib import SequenceMatcher
from datetime import timedelta
from typing import Any
import logging

import redis
import sentry_sdk
from celery import shared_task
from celery.signals import task_postrun
from celery.signals import worker_process_shutdown
from sqlalchemy import func, or_
from sqlalchemy import select
from sqlalchemy import update
from sqlalchemy.orm import Session
from sqlalchemy.orm import sessionmaker

from api.db.cache import HOT_MEMORIES_SUFFIX
from api.db.database import build_sync_session_factory
from api.db.models import Conversation
from api.db.models import ConversationProcessingStatus
from api.db.models import DeadLetterJob
from api.db.models import ExtractionJob
from api.infra.protected_storage import encrypt_json_for_dual_write
from api.db.models import ExtractionJobStatus
from api.db.models import Memory
from api.db.models import MemoryProposal
from api.db.models import MemorySourceEvent
from api.db.models import PendingExtractionCandidate
from api.db.models import ProxyUser
from api.db.models import User
from api.db.models import VectorSyncOutbox, VectorSyncOperation, VectorSyncStatus
from api.db.vector_store import QdrantService
from api.schemas.extraction_schemas import PendingExtractedMemory
from api.schemas.memory_schemas import ExtractedMemory
from api.infra.circuit_breaker_registry import CircuitBreakerRegistry
from api.infra.fallbacks import on_redis_open
from api.services.conflict_resolver import ConflictResolver, SourceMemoryContext
from api.services.domain_schemas.registry import get_domain_schema
from api.services.embedding_service import EmbeddingService
from api.services.extraction_service import ExtractionError
from api.services.extraction_service import ExtractionService
from api.services.importance_scorer import ImportanceScorer
from api.services.provenance_service import build_provenance_snapshot
from api.tasks.queue_router import release_extraction_slot_sync
from api.settings import get_settings


EXTRACTION_TASK_NAME = "api.tasks.extraction_tasks.process_extraction_job"
JOB_TTL_SECONDS = 3600
JOB_STALE_TIMEOUT = timedelta(minutes=10)
LOGGER = logging.getLogger("memoryos.extraction_jobs")
_EXTRACTION_SESSION_FACTORY: sessionmaker[Session] | None = None
_EXTRACTION_SESSION_FACTORY_PID: int | None = None


def retry_countdown_seconds(*, job_id: str, attempts: int) -> int:
    """Bound retries and deterministically spread jobs that fail together."""

    base_seconds = 60 * max(1, attempts)
    jitter_ceiling = max(1, min(30, base_seconds // 5))
    digest = hashlib.sha256(f"{job_id}:{attempts}".encode("utf-8")).digest()
    jitter_seconds = int.from_bytes(digest[:2], "big") % (jitter_ceiling + 1)
    return base_seconds + jitter_seconds

def queue_wait_ms(job_payload: dict[str, Any], *, started_at: datetime | None = None) -> int:
    """Measure queueing from the persisted enqueue timestamp, never client time."""

    queued_at = job_payload.get("queued_at")
    if isinstance(queued_at, str):
        try:
            queued_at = datetime.fromisoformat(queued_at.replace("Z", "+00:00"))
        except ValueError:
            queued_at = None
    if not isinstance(queued_at, datetime):
        return 0
    if queued_at.tzinfo is None:
        queued_at = queued_at.replace(tzinfo=UTC)
    now = started_at or datetime.now(UTC)
    return max(0, int((now - queued_at).total_seconds() * 1000))

class ExtractionPipelineError(RuntimeError):
    """Safe extraction failure context for logs and durable job diagnostics."""

    def __init__(self, *, stage: str, cause: Exception) -> None:
        self.stage = stage
        self.cause = cause
        self.cause_type = type(cause).__name__
        super().__init__(f"extraction_pipeline_failed stage={stage} cause={self.cause_type}")


def _job_status_key(job_id: str) -> str:
    return f"job:{job_id}:status"


def _hot_memories_key(proxy_user_id: str) -> str:
    return f"user:{proxy_user_id}:{HOT_MEMORIES_SUFFIX}"


def _redis_client() -> redis.Redis:
    return redis.Redis.from_url(
        os.getenv("REDIS_URL") or get_settings().redis_url or (_raise_missing_redis_url()),
        encoding="utf-8",
        decode_responses=True,
    )


def _wait_for_development_crash_barrier(*, job_id: str, job_payload: dict[str, Any]) -> bool:
    metadata = dict(job_payload.get("metadata") or {})
    if metadata.get("_internal_celery_crash_barrier") is not True:
        return False
    if get_settings().app_env.strip().lower() in {"production", "prod"}:
        LOGGER.warning("development_crash_barrier_disabled_in_production job_id=%s", job_id)
        return False

    client = _redis_client()
    barrier_key = f"internal-benchmark:celery-crash-barrier:{job_id}"
    release_key = f"{barrier_key}:release"
    if not client.set(barrier_key, "armed", nx=True, ex=300):
        LOGGER.warning("development_crash_barrier_already_consumed job_id=%s", job_id)
        return False

    LOGGER.warning("development_crash_barrier_armed job_id=%s", job_id)
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        if client.get(release_key):
            client.delete(barrier_key, release_key)
            return True
        time.sleep(0.05)
    client.delete(barrier_key, release_key)
    return True


def _raise_missing_redis_url() -> str:
    raise RuntimeError("REDIS_URL is required.")


def _job_status_snapshot(payload: dict[str, Any]) -> dict[str, Any]:
    fields = (
        "tenant_id", "proxy_user_id", "external_user_id", "job_id", "status",
        "memories_created", "pending_candidates_buffered", "pending_candidates_promoted",
        "attempts", "max_attempts", "queue_name", "plan_tier", "error", "error_type",
        "queued_at", "created_at", "processing_started_at", "started_at", "completed_at",
        "dead_lettered_at", "extraction_metadata", "operational_metrics", "proposal_ids",
    )
    snapshot = {field: payload[field] for field in fields if field in payload}
    stored_memories = list(payload.get("stored_memories") or [])
    if stored_memories:
        snapshot["result_memory_ids"] = [
            str(memory["id"])
            for memory in stored_memories
            if isinstance(memory, dict) and memory.get("id")
        ]
    return snapshot


def _set_job_status(job_id: str, payload: dict[str, Any]) -> None:
    snapshot = _job_status_snapshot(payload)
    client = _redis_client()
    breaker = CircuitBreakerRegistry.get_instance().redis_cb
    breaker.call_sync(
        client.set,
        _job_status_key(job_id),
        json.dumps(snapshot, default=str),
        ex=JOB_TTL_SECONDS,
        fallback=lambda: on_redis_open(None),
    )


def _invalidate_proxy_user_cache(proxy_user_id: str) -> None:
    client = _redis_client()
    breaker = CircuitBreakerRegistry.get_instance().redis_cb
    breaker.call_sync(
        client.delete,
        _hot_memories_key(proxy_user_id),
        fallback=lambda: on_redis_open(None),
    )


def classify_error(exc: Exception | str) -> str:
    root_cause = exc.cause if isinstance(exc, ExtractionPipelineError) else exc
    diagnostic = getattr(root_cause, "orig", None)
    if (getattr(diagnostic, "sqlstate", None) or getattr(diagnostic, "pgcode", None)) == "40001":
        return "database_serialization_retry"
    message = str(root_cause or "")
    normalized = message.lower()
    if "503" in message or "Service Unavailable" in message:
        return "llm_provider_unavailable_503"
    if "429" in message or "rate limit" in normalized or "quota" in normalized:
        return "llm_rate_limited_429"
    if "401" in message or "403" in message or "invalid api key" in normalized:
        return "llm_auth_failed"
    if "timeout" in normalized or isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return "timeout"
    if "connection" in normalized:
        return "connection_error"
    if (
        "json" in normalized
        or isinstance(root_cause, (json.JSONDecodeError, ExtractionError))
    ):
        return "llm_invalid_response"
    if "extraction_spec" in normalized:
        return "missing_extraction_spec"
    return "unknown_error"


def _safe_failure_detail(exc: Exception) -> str:
    """Return durable diagnostic context without persisting tracebacks or customer data."""
    if isinstance(exc, ExtractionPipelineError):
        detail = f"extraction_pipeline_failed stage={exc.stage} cause={exc.cause_type}"
        diagnostic = getattr(exc.cause, "orig", None)
        sqlstate = getattr(diagnostic, "sqlstate", None) or getattr(diagnostic, "pgcode", None)
        constraint = getattr(getattr(diagnostic, "diag", None), "constraint_name", None)
        if sqlstate:
            detail += f" sqlstate={sqlstate}"
        if constraint:
            detail += f" constraint={constraint}"
        return detail
    _error_type, sanitized_error = _sanitize_job_error(exc)
    return sanitized_error


def _sanitize_job_error(exc: Exception | str) -> tuple[str, str]:
    if isinstance(exc, Exception):
        error_type = type(exc).__name__
        message = str(exc)
    else:
        error_type = "Error"
        message = str(exc)
    normalized = message.strip().lower()
    if "proxy user" in normalized and "not found" in normalized:
        return error_type, "proxy_user_not_found"
    if "dispatch" in normalized and "failed" in normalized:
        return error_type, "dispatch_failed"
    if "timed out" in normalized or "timeout" in normalized:
        return error_type, "dependency_timeout"
    return error_type, error_type.lower()


def _capture_error_detail() -> str:
    error_detail = traceback.format_exc()
    if len(error_detail) > 3000:
        error_detail = error_detail[-2000:]
    return error_detail


def _normalize_stored_error(error: str) -> str:
    if "Traceback (most recent call last):" in error:
        return error
    if error.startswith("extraction_pipeline_failed stage="):
        return error
    _error_type, sanitized_error = _sanitize_job_error(error)
    return sanitized_error


def _upsert_dead_letter_job(session: Session, *, job: ExtractionJob, error: str, error_type: str | None) -> None:
    dead_letter = session.query(DeadLetterJob).filter(DeadLetterJob.job_id == job.id).one_or_none()
    if dead_letter is None:
        dead_letter = DeadLetterJob(
            job_id=job.id,
            tenant_id=job.tenant_id,
            proxy_user_id=job.proxy_user_id,
        )
    dead_letter.celery_task_id = job.celery_task_id
    dead_letter.attempts = int(job.attempts or 0)
    dead_letter.payload = dict(job.payload or {})
    dead_letter.error = error
    dead_letter.error_type = error_type
    session.add(dead_letter)


def _load_referenced_job_payload(job_id: str) -> dict[str, Any]:
    """Load the authoritative tenant job after a compact broker dispatch."""

    session_factory = build_extraction_session_factory()
    session = session_factory()
    try:
        job = session.get(ExtractionJob, uuid.UUID(job_id))
        if job is None:
            raise ExtractionPipelineError(
                stage="load_referenced_payload",
                cause=LookupError("extraction_job_not_found"),
            )
        payload = dict(job.payload or {})
        if not payload:
            raise ExtractionPipelineError(
                stage="load_referenced_payload",
                cause=ValueError("extraction_job_payload_missing"),
            )
        payload["job_id"] = str(job.id)
        return payload
    finally:
        session.close()


def _compact_task_payload(job_payload: dict[str, Any]) -> dict[str, Any]:
    if job_payload.get("tenant_id") and job_payload.get("proxy_user_id"):
        return {
            "job_id": str(job_payload["job_id"]),
            "tenant_id": str(job_payload["tenant_id"]),
            "queue_name": job_payload.get("queue_name"),
            "_payload_reference": "extraction_job",
        }
    return job_payload


def _set_db_job_processing(*, job_id: str, celery_task_id: str | None) -> int | None:
    session_factory = build_extraction_session_factory()
    session = session_factory()
    try:
        job = session.execute(
            select(ExtractionJob)
            .where(ExtractionJob.id == uuid.UUID(job_id))
            .with_for_update()
        ).scalar_one_or_none()
        if job is None:
            return None
        stored_task_id = str(job.celery_task_id or "").strip()
        incoming_task_id = str(celery_task_id or "").strip()
        if job.status not in {ExtractionJobStatus.queued, ExtractionJobStatus.failed}:
            session.rollback()
            return None
        if stored_task_id and stored_task_id != incoming_task_id:
            session.rollback()
            return None
        job.status = ExtractionJobStatus.processing
        job.celery_task_id = celery_task_id
        started_at = datetime.now(UTC)
        job.processing_started_at = started_at
        job.started_at = started_at
        job.stale_after = started_at + JOB_STALE_TIMEOUT
        job.completed_at = None
        job.updated_at = datetime.now(UTC)
        job.error = None
        job.error_type = None
        session.add(job)
        session.commit()
        return int(job.attempts or 0)
    finally:
        session.close()


def _set_db_job_completed(*, job_id: str, payload: dict[str, Any]) -> None:
    session_factory = build_extraction_session_factory()
    session = session_factory()
    try:
        job = session.get(ExtractionJob, uuid.UUID(job_id))
        if job is None:
            return
        job.status = ExtractionJobStatus.completed
        job.memories_created = int(payload.get("memories_created", 0) or 0)
        job.result = payload
        job.result_envelope = encrypt_json_for_dual_write(
            tenant_id=str(job.tenant_id),
            record_type="extraction-job-result",
            record_id=str(job.id),
            value=payload,
        )
        job.completed_at = datetime.now(UTC)
        job.stale_after = None
        job.updated_at = datetime.now(UTC)
        job.error = None
        job.error_type = None
        session.add(job)
        session.commit()
    finally:
        session.close()


def _set_db_job_failure(*, job_id: str, error: str, error_type: str | None = None) -> tuple[ExtractionJobStatus, int, int]:
    session_factory = build_extraction_session_factory()
    session = session_factory()
    try:
        job = session.get(ExtractionJob, uuid.UUID(job_id))
        if job is None:
            return ExtractionJobStatus.failed, 1, 3
        max_attempts = int(job.max_attempts or 3)
        next_attempts = int(job.attempts or 0) + 1
        next_status = ExtractionJobStatus.dead if next_attempts >= max_attempts else ExtractionJobStatus.failed
        stored_error_type = error_type or classify_error(error)
        stored_error = _normalize_stored_error(error)
        job.status = next_status
        job.attempts = next_attempts
        job.error = stored_error
        job.error_type = stored_error_type
        job.stale_after = None
        job.celery_task_id = None
        job.updated_at = datetime.now(UTC)
        if next_status == ExtractionJobStatus.dead:
            finished_at = datetime.now(UTC)
            job.completed_at = finished_at
            job.dead_lettered_at = finished_at
            _upsert_dead_letter_job(session, job=job, error=stored_error, error_type=stored_error_type)
            sentry_sdk.capture_message(
                f"Extraction job dead-lettered job_id={job_id} tenant_id={job.tenant_id} error_type={stored_error_type}",
                level="error",
            )
        session.add(job)
        session.commit()
        return next_status, next_attempts, max_attempts
    finally:
        session.close()


def _force_dead_letter_job(*, job_id: str, error: str, error_type: str | None = None) -> ExtractionJobStatus:
    session_factory = build_extraction_session_factory()
    session = session_factory()
    try:
        job = session.get(ExtractionJob, uuid.UUID(job_id))
        if job is None:
            return ExtractionJobStatus.dead
        stored_error_type = error_type or classify_error(error)
        stored_error = _normalize_stored_error(error)
        job.status = ExtractionJobStatus.dead
        job.error = stored_error
        job.error_type = stored_error_type
        job.stale_after = None
        job.celery_task_id = None
        finished_at = datetime.now(UTC)
        job.completed_at = finished_at
        job.dead_lettered_at = finished_at
        job.updated_at = finished_at
        _upsert_dead_letter_job(session, job=job, error=stored_error, error_type=stored_error_type)
        session.add(job)
        session.commit()
        sentry_sdk.capture_message(
            f"Extraction job dead-lettered job_id={job_id} tenant_id={job.tenant_id} error_type={stored_error_type}",
            level="error",
        )
        return ExtractionJobStatus.dead
    finally:
        session.close()


def build_extraction_session_factory() -> sessionmaker[Session]:
    global _EXTRACTION_SESSION_FACTORY
    global _EXTRACTION_SESSION_FACTORY_PID

    process_id = os.getpid()
    if (
        _EXTRACTION_SESSION_FACTORY is None
        or _EXTRACTION_SESSION_FACTORY_PID != process_id
    ):
        dispose_extraction_session_factory()
        _EXTRACTION_SESSION_FACTORY = build_sync_session_factory()
        _EXTRACTION_SESSION_FACTORY_PID = process_id
    return _EXTRACTION_SESSION_FACTORY


@worker_process_shutdown.connect
def dispose_extraction_session_factory(**_extra: Any) -> None:
    """Dispose the process-local extraction engine when a Celery child exits."""
    global _EXTRACTION_SESSION_FACTORY
    global _EXTRACTION_SESSION_FACTORY_PID

    factory = _EXTRACTION_SESSION_FACTORY
    _EXTRACTION_SESSION_FACTORY = None
    _EXTRACTION_SESSION_FACTORY_PID = None
    if factory is None:
        return
    engine = factory.kw.get("bind")
    if engine is not None:
        engine.dispose()


def _ensure_proxy_backing_user(session: Session, proxy_user_id: str) -> User:
    external_id = f"proxy::{proxy_user_id}"
    user = session.execute(select(User).where(User.external_id == external_id)).scalar_one_or_none()
    if user is not None:
        return user

    user = User(
        id=uuid.uuid4(),
        external_id=external_id,
        email=f"proxy+{proxy_user_id}@memoryos.internal",
        settings={},
        memory_count=0,
        is_active=True,
    )
    session.add(user)
    session.flush()
    return user


def _parse_optional_uuid(value: str | None) -> uuid.UUID | None:
    if not value:
        return None
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


def _create_source_conversation(
    session: Session,
    *,
    user_id: uuid.UUID,
    agent_id: str | None,
    message_count: int,
) -> Conversation:
    conversation = Conversation(
        id=uuid.uuid4(),
        user_id=user_id,
        agent_id=_parse_optional_uuid(agent_id),
        message_count=message_count,
        processing_status=ConversationProcessingStatus.processing,
    )
    session.add(conversation)
    session.flush()
    return conversation


def _refresh_proxy_user_memory_count(session: Session, proxy_user_id: uuid.UUID) -> None:
    proxy_user = session.get(ProxyUser, proxy_user_id)
    if proxy_user is None:
        return

    memory_count = session.execute(
        select(func.count(Memory.id)).where(Memory.proxy_user_id == proxy_user_id)
    ).scalar_one()
    proxy_user.memory_count = int(memory_count or 0)
    proxy_user.last_active_at = datetime.now(UTC)
    session.add(proxy_user)


def _serialize_stored_memories(stored_memories: list[Any]) -> list[dict[str, Any]]:
    serialized: list[dict[str, Any]] = []
    for memory in stored_memories:
        serialized.append(
            {
                "id": memory.id,
                "user_id": memory.user_id,
                "proxy_user_id": memory.proxy_user_id,
                "content": memory.content,
                "category": memory.category,
                "importance_score": memory.importance_score,
                "confidence_score": memory.confidence_score,
                "previous_version_id": memory.previous_version_id,
                "resolution": memory.resolution,
            }
        )
    return serialized


def _normalize_candidate_text(value: str) -> str:
    return " ".join(value.strip().lower().rstrip(".?!").split())


def _candidate_fingerprint(candidate: PendingExtractedMemory, *, review_generation: str | None = None) -> str:
    from api.services.preference_choice_service import CHOICE_OPERATION_MARKER
    from api.services.preference_claim_service import PREFERENCE_MARKER
    marker = CHOICE_OPERATION_MARKER if CHOICE_OPERATION_MARKER in candidate.validated_evidence else PREFERENCE_MARKER
    if marker in candidate.validated_evidence:
        fields = {
            "policy": marker,
            "declaration": candidate.validated_evidence[marker],
            "source_review": candidate.validated_evidence.get("source_review"),
        }
        if review_generation is not None:
            fields["review_generation"] = review_generation
        return hashlib.sha256(json.dumps(fields, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    fields = {
        "category": str(candidate.category).lower(),
        "content": _normalize_candidate_text(candidate.content),
    }
    if (binding := candidate.validated_evidence.get("pending_source_binding_v1")) is not None:
        fields["source_binding"] = binding
    if (review := candidate.validated_evidence.get("source_review")) is not None:
        fields["source_review"] = review
        if review_generation is not None:
            fields["review_generation"] = review_generation
    canonical = repr(fields)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


_NEGATION_TOKENS = {
    "avoid",
    "dislike",
    "dislikes",
    "don't",
    "dont",
    "doesn't",
    "doesnt",
    "hate",
    "hates",
    "never",
    "no",
    "not",
    "prefer not",
    "stopped",
    "without",
}
_PENDING_SIMILARITY_THRESHOLD = 0.82


def _candidate_similarity(left: str, right: str) -> float:
    normalized_left = _normalize_candidate_text(left)
    normalized_right = _normalize_candidate_text(right)
    if not normalized_left or not normalized_right:
        return 0.0
    if normalized_left == normalized_right:
        return 1.0
    left_tokens = set(normalized_left.split())
    right_tokens = set(normalized_right.split())
    token_overlap = len(left_tokens & right_tokens) / max(1, len(left_tokens | right_tokens))
    sequence_ratio = SequenceMatcher(None, normalized_left, normalized_right).ratio()
    return max(token_overlap, sequence_ratio)


def _candidate_polarity(value: str) -> str:
    normalized = f" {_normalize_candidate_text(value)} "
    for token in _NEGATION_TOKENS:
        if f" {token} " in normalized:
            return "negative"
    return "positive"


def _can_reinforce_candidate(existing: Any, candidate: PendingExtractedMemory) -> bool:
    incoming_binding = (candidate.validated_evidence or {}).get("pending_source_binding_v1")
    stored_binding = ((getattr(existing, "metadata_json", None) or {}).get("extraction_evidence") or {}).get("pending_source_binding_v1")
    if json.dumps(incoming_binding, sort_keys=True) != json.dumps(stored_binding, sort_keys=True):
        return False
    from api.services.preference_claim_service import PREFERENCE_MARKER
    incoming_declaration = (candidate.validated_evidence or {}).get(PREFERENCE_MARKER)
    existing_declaration = ((getattr(existing, "metadata_json", None) or {}).get("extraction_evidence") or {}).get(PREFERENCE_MARKER)
    if incoming_declaration != existing_declaration:
        return False
    incoming_review = (candidate.validated_evidence or {}).get("source_review")
    existing_review = ((getattr(existing, "metadata_json", None) or {}).get("extraction_evidence") or {}).get("source_review")
    # Reviews for different targets/snapshots cannot reinforce or overwrite one
    # another merely because their prose is similar.
    if incoming_review != existing_review:
        return False
    return (
        _candidate_similarity(str(getattr(existing, "content", "") or ""), candidate.content)
        >= _PENDING_SIMILARITY_THRESHOLD
        and _candidate_polarity(str(getattr(existing, "content", "") or ""))
        == _candidate_polarity(candidate.content)
    )


def _memory_category_value(value: Any) -> str:
    return str(getattr(value, "value", value)).lower()


def _find_matching_pending_candidate(
    session: Session,
    *,
    tenant_id: uuid.UUID,
    proxy_user_id: uuid.UUID,
    candidate: PendingExtractedMemory,
    fingerprint: str,
    review_generation: uuid.UUID | None = None,
    review_created_at: datetime | None = None,
) -> tuple[PendingExtractionCandidate | None, bool]:
    from api.services.preference_choice_service import CHOICE_OPERATION_MARKER
    from api.services.preference_claim_service import PREFERENCE_MARKER
    from api.services.source_review_service import is_source_review, reserve_review_capacity
    if is_source_review(candidate):
        row = reserve_review_capacity(
            session, tenant_id=tenant_id, proxy_user_id=proxy_user_id, fingerprint=fingerprint,
            legacy_fingerprint=_candidate_fingerprint(candidate), generation=review_generation,
            generation_created_at=review_created_at,
        )
        return row, False
    if PREFERENCE_MARKER in candidate.validated_evidence:
        from sqlalchemy.dialects.postgresql import insert
        # Exact declaration identity only: no fuzzy full-category scan and no
        # concurrent duplicate insert. Pending rows never become active here.
        session.execute(insert(PendingExtractionCandidate).values(
            id=uuid.uuid4(), tenant_id=tenant_id, proxy_user_id=proxy_user_id,
            candidate_fingerprint=fingerprint, content=candidate.content,
            category=candidate.category, importance_score=candidate.importance_score,
            confidence_score=candidate.confidence, reasoning=candidate.reasoning,
            candidate_reason=candidate.candidate_reason, status="pending", reinforcement_count=0,
            metadata_json={"extraction_evidence": dict(candidate.validated_evidence)},
            last_seen_at=datetime.now(UTC),
        ).on_conflict_do_nothing(constraint="uq_pending_extraction_candidates_fingerprint"))
        row = session.execute(select(PendingExtractionCandidate).where(
            PendingExtractionCandidate.tenant_id == tenant_id,
            PendingExtractionCandidate.proxy_user_id == proxy_user_id,
            PendingExtractionCandidate.candidate_fingerprint == fingerprint,
        ).with_for_update().execution_options(populate_existing=True)).scalar_one()
        return row, False
    exact = session.execute(
        select(PendingExtractionCandidate).where(
            PendingExtractionCandidate.tenant_id == tenant_id,
            PendingExtractionCandidate.proxy_user_id == proxy_user_id,
            PendingExtractionCandidate.candidate_fingerprint == fingerprint,
        )
    ).scalar_one_or_none()
    if exact is not None:
        if _can_reinforce_candidate(exact, candidate):
            return exact, False
        return None, True

    pending_for_category = session.execute(
        select(PendingExtractionCandidate).where(
            PendingExtractionCandidate.tenant_id == tenant_id,
            PendingExtractionCandidate.proxy_user_id == proxy_user_id,
            PendingExtractionCandidate.category == candidate.category,
            PendingExtractionCandidate.status == "pending",
            PendingExtractionCandidate.metadata_json["extraction_evidence"][PREFERENCE_MARKER].astext.is_(None),
            PendingExtractionCandidate.metadata_json["extraction_evidence"][CHOICE_OPERATION_MARKER].astext.is_(None),
        )
    ).scalars().all()
    for existing in pending_for_category:
        if _can_reinforce_candidate(existing, candidate):
            return existing, False
    return None, False


def _route_uncertain_changes(
    candidates: list[PendingExtractedMemory],
) -> tuple[list[PendingExtractedMemory], list[ExtractedMemory]]:
    regular: list[PendingExtractedMemory] = []
    routed: list[ExtractedMemory] = []
    for candidate in candidates:
        if candidate.candidate_reason != "uncertain_change":
            regular.append(candidate)
            continue
        routed.append(
            ExtractedMemory(
                content=candidate.content,
                category=_memory_category_value(candidate.category),  # type: ignore[arg-type]
                importance_score=candidate.importance_score,
                confidence=candidate.confidence,
                expiry="permanent",
                reasoning=candidate.reasoning,
                validated_evidence={
                    **candidate.validated_evidence,
                    "governance_directive": "clarify_if_conflict",
                },
            )
        )
    return regular, routed


def _persist_pending_extraction_candidates(
    session: Session,
    *,
    candidates: list[PendingExtractedMemory],
    tenant_id: str,
    proxy_user_id: str,
    extraction_job_id: str | None,
    source_event_id: str | None,
    diagnostics: dict[str, Any] | None = None,
    source_provenance: dict[str, Any] | None = None,
) -> int:
    if not candidates:
        return 0

    tenant_uuid = uuid.UUID(str(tenant_id))
    proxy_user_uuid = uuid.UUID(str(proxy_user_id))
    job_uuid = uuid.UUID(str(extraction_job_id)) if extraction_job_id else None
    event_uuid = uuid.UUID(str(source_event_id)) if source_event_id else None
    now = datetime.now(UTC)
    buffered = 0
    review_created_at = now
    from api.services.source_review_service import REVIEW_TTL, ReviewCapacityExceeded, is_source_review
    if job_uuid and any(is_source_review(c) for c in candidates):
        job = session.get(ExtractionJob, job_uuid)
        if job is None or job.tenant_id != tenant_uuid or job.proxy_user_id != proxy_user_uuid:
            raise ValueError("source_review_generation_unavailable")
        review_created_at = job.created_at
        if review_created_at.tzinfo is None:
            review_created_at = review_created_at.replace(tzinfo=UTC)

    for candidate in candidates:
        # Construct only from worker-owned source provenance, never model or
        # caller evidence. Keep event ownership even for identical wording.
        candidate = deepcopy(candidate)
        candidate.validated_evidence.pop("pending_source_binding_v1", None)
        from api.services.preference_claim_service import PREFERENCE_MARKER
        if (event_uuid is not None and (source_provenance or {}).get("writer_id")
            and candidate.validated_evidence.get("grounding_mode") != "verified_source_spans"
            and PREFERENCE_MARKER not in candidate.validated_evidence):
            candidate.validated_evidence["pending_source_binding_v1"] = {
                "writer_id": str(source_provenance["writer_id"]),
                "source_event_id": str(event_uuid),
                "scope": dict(source_provenance.get("scope") or {}),
            }
        review = is_source_review(candidate)
        if review and review_created_at + REVIEW_TTL <= now:
            if diagnostics is not None:
                diagnostics["source_reviews_closed_replays"] = diagnostics.get("source_reviews_closed_replays", 0) + 1
            continue
        fingerprint = _candidate_fingerprint(candidate, review_generation=str(job_uuid) if review and job_uuid else None)
        try:
            existing, conflict_candidate = _find_matching_pending_candidate(
                session, tenant_id=tenant_uuid, proxy_user_id=proxy_user_uuid,
                candidate=candidate, fingerprint=fingerprint,
                review_generation=job_uuid if review else None,
                review_created_at=review_created_at if review else None,
            )
        except ReviewCapacityExceeded:
            if diagnostics is None:
                raise
            diagnostics["source_reviews_capacity_rejected"] = diagnostics.get("source_reviews_capacity_rejected", 0) + 1
            LOGGER.warning("source_review_capacity_exceeded", extra={"tenant_id": tenant_id, "proxy_user_id": proxy_user_id})
            continue
        if review and existing is not None:
            created_at = existing.created_at
            if created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=UTC)
            if existing.status != "pending" or created_at + REVIEW_TTL <= now or review_created_at < created_at:
                if existing.status == "pending" and created_at + REVIEW_TTL <= now:
                    existing.status, existing.updated_at = "expired", now
                if diagnostics is not None:
                    diagnostics["source_reviews_closed_replays"] = diagnostics.get("source_reviews_closed_replays", 0) + 1
                continue

        if existing is None:
            if conflict_candidate:
                conflict_fingerprint_base = f"{fingerprint}:conflict:{_normalize_candidate_text(candidate.content)}"
                fingerprint = hashlib.sha256(conflict_fingerprint_base.encode("utf-8")).hexdigest()
            existing = PendingExtractionCandidate(
                tenant_id=tenant_uuid,
                proxy_user_id=proxy_user_uuid,
                extraction_job_id=job_uuid,
                source_event_id=event_uuid,
                content=candidate.content,
                category=candidate.category,
                importance_score=candidate.importance_score,
                confidence_score=candidate.confidence,
                reasoning=candidate.reasoning,
                candidate_reason=candidate.candidate_reason,
                candidate_fingerprint=fingerprint,
                status="pending",
                reinforcement_count=1,
                metadata_json={"conflict_candidate": True} if conflict_candidate else {},
                last_seen_at=now,
                created_at=review_created_at if review else now,
            )
        else:
            existing.extraction_job_id = job_uuid or existing.extraction_job_id
            existing.source_event_id = event_uuid or existing.source_event_id
            existing.content = candidate.content
            existing.importance_score = max(float(existing.importance_score or 0.0), candidate.importance_score)
            existing.confidence_score = max(float(existing.confidence_score or 0.0), candidate.confidence)
            existing.reasoning = candidate.reasoning
            existing.candidate_reason = candidate.candidate_reason
            existing.reinforcement_count = int(existing.reinforcement_count or 0) + 1
            existing.last_seen_at = now
            existing.updated_at = now
            if existing.status != "pending":
                existing.status = "pending"

        session.add(existing)
        if review:
            existing.metadata_json = {**dict(existing.metadata_json or {}), "review_base_fingerprint": _candidate_fingerprint(candidate)}
        if candidate.validated_evidence:
            existing.metadata_json = {
                **dict(existing.metadata_json or {}),
                "extraction_evidence": dict(candidate.validated_evidence),
            }
        buffered += 1

    return buffered

def _claim_confirmed_proposals(
    session: Session,
    *,
    memories: list[Any],
    tenant_id: str,
    proxy_user_id: str,
    conversation_scope_id: str,
) -> tuple[list[Any], int]:
    # Claim each verified proposal in the same transaction as memory storage.
    proposal_groups: dict[uuid.UUID, list[Any]] = {}
    passthrough: list[Any] = []
    for memory in memories:
        evidence = dict(getattr(memory, "validated_evidence", None) or {})
        if evidence.get("relation") != "user_confirmed_assistant_proposal":
            passthrough.append(memory)
            continue
        proposal_id = str((evidence.get("proposal") or {}).get("id") or "")
        try:
            proposal_uuid = uuid.UUID(proposal_id)
        except (TypeError, ValueError):
            continue
        proposal_groups.setdefault(proposal_uuid, []).append(memory)

    accepted: list[Any] = list(passthrough)
    now = datetime.now(UTC)
    tenant_uuid = uuid.UUID(tenant_id)
    proxy_uuid = uuid.UUID(proxy_user_id)
    for proposal_id, proposal_memories in proposal_groups.items():
        proposal = session.execute(
            select(MemoryProposal).where(
                MemoryProposal.id == proposal_id,
                MemoryProposal.tenant_id == tenant_uuid,
                MemoryProposal.proxy_user_id == proxy_uuid,
                MemoryProposal.conversation_scope_id == conversation_scope_id,
                MemoryProposal.status == "active",
                MemoryProposal.expires_at > now,
            )
        ).scalar_one_or_none()
        if proposal is None:
            continue
        claimed = session.execute(
            update(MemoryProposal)
            .where(
                MemoryProposal.id == proposal.id,
                MemoryProposal.status == "active",
                MemoryProposal.expires_at > now,
            )
            .values(status="accepted", resolved_at=now)
        )
        if claimed.rowcount != 1:
            continue
        session.execute(
            update(MemoryProposal)
            .where(
                MemoryProposal.tenant_id == tenant_uuid,
                MemoryProposal.proxy_user_id == proxy_uuid,
                MemoryProposal.conversation_scope_id == conversation_scope_id,
                MemoryProposal.proposal_group_id == proposal.proposal_group_id,
                MemoryProposal.id != proposal.id,
                MemoryProposal.status == "active",
            )
            .values(status="cancelled", resolved_at=now)
        )
        accepted.extend(proposal_memories)
    return accepted, len(memories) - len(accepted)


def _scope_extraction_context(memories, source_provenance):
    """Other declared applicability cannot justify a source-event no-op."""
    if source_provenance is None:
        return list(memories)
    scope = json.dumps(source_provenance.get("scope") or {}, sort_keys=True)
    return [row for row in memories if json.dumps(
        ((row.metadata_json or {}).get("provenance") or {}).get("scope") or {}, sort_keys=True,
    ) == scope]


def _load_existing_memories_for_context(session: Session, proxy_user_id: str) -> SourceMemoryContext:
    proxy_user_uuid = uuid.UUID(str(proxy_user_id))
    if not hasattr(session, "execute"):
        # Legacy injected sessions have no SQL context; do not claim it is empty.
        return SourceMemoryContext((), available=False)
    now = datetime.now(UTC)
    conditions = (
        Memory.proxy_user_id == proxy_user_uuid,
        Memory.is_archived.is_(False),
        or_(Memory.effective_from.is_(None), Memory.effective_from <= now),
        or_(Memory.effective_until.is_(None), Memory.effective_until > now),
        or_(Memory.expires_at.is_(None), Memory.expires_at > now),
    )
    # Look ahead one row in the existing bounded query. SQL failure propagates
    # to the worker's normal failed/retry path, never to a false empty profile.
    rows = list(session.scalars(select(Memory).where(*conditions)
        .order_by(Memory.importance_score.desc(), Memory.id).limit(51)).all())
    complete = len(rows) <= 50
    rows = rows[:50]
    gaps_complete = True
    if not complete:
        # Only large profiles need a second, indexed, bounded sync-gap lookup.
        # A low-importance recent write must not disappear behind top-50 context.
        unsynced = select(VectorSyncOutbox.id).where(
            VectorSyncOutbox.memory_id == Memory.id,
            VectorSyncOutbox.operation == VectorSyncOperation.upsert,
            VectorSyncOutbox.status != VectorSyncStatus.done,
        ).exists()
        seen = {row.id for row in rows}
        gaps = list(session.scalars(select(Memory).where(
            *conditions, unsynced, Memory.id.not_in(seen))
            .order_by(Memory.created_at.desc(), Memory.id).limit(21)).all())
        gaps_complete = len(gaps) <= 20
        rows.extend(gaps[:20])
    return SourceMemoryContext(tuple(rows), complete=complete, index_gaps_complete=gaps_complete)


def _tenant_domain_schema(session: Session, tenant_id: str) -> str | None:
    try:
        from api.db.models import Tenant

        tenant = session.get(Tenant, uuid.UUID(str(tenant_id)))
    except Exception:
        return None
    if tenant is None:
        return None
    metadata = getattr(tenant, "metadata_json", None) or {}
    return metadata.get("domain_schema") or metadata.get("memory_domain")


def _run_domain_schema_overlay(
    session: Session,
    *,
    messages: list[dict[str, Any]],
    proxy_user_id: str,
    tenant_id: str,
    job_id: str,
    agent_id: str | None,
    client: Any | None,
) -> dict[str, Any] | None:
    domain_schema = _tenant_domain_schema(session, tenant_id)
    if domain_schema is None:
        return None
    schema = get_domain_schema(domain_schema)
    if schema is None:
        return None
    try:
        result = schema.extract_overlay_sync(
            session=session,
            messages=messages,
            proxy_user_id=proxy_user_id,
            tenant_id=tenant_id,
            job_id=job_id,
            agent_id=agent_id,
            client=client,
        )
        session.commit()
        return result
    except Exception as exc:
        session.rollback()
        LOGGER.warning(
            "domain_schema_extraction_failed",
            extra={
                "event": "domain_schema_extraction_failed",
                "domain_schema": domain_schema,
                "tenant_id": tenant_id,
                "proxy_user_id": proxy_user_id,
                "job_id": job_id,
                "error": str(exc),
            },
        )
        return {"domain_schema_error": str(exc), "domain_schema": domain_schema}


def _active_proposal_context(
    session: Session,
    *,
    job_payload: dict[str, Any],
    messages: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    # Bind the latest active proposal group to immutable transcript turns.
    tenant_id = str(job_payload.get("tenant_id") or "").strip()
    proxy_user_id = str(job_payload.get("proxy_user_id") or "").strip()
    job_id = str(job_payload.get("job_id") or "").strip()
    if not tenant_id or not proxy_user_id or not job_id:
        return []
    external_conversation_id = str(
        job_payload.get("external_conversation_id") or ""
    ).strip()
    scope_id = (
        f"external:{external_conversation_id}"
        if external_conversation_id
        else f"job:{job_id}"
    )
    now = datetime.now(UTC)
    proposals = list(
        session.execute(
            select(MemoryProposal)
            .where(
                MemoryProposal.tenant_id == uuid.UUID(tenant_id),
                MemoryProposal.proxy_user_id == uuid.UUID(proxy_user_id),
                MemoryProposal.conversation_scope_id == scope_id,
                MemoryProposal.status == "active",
                MemoryProposal.expires_at > now,
            )
            .order_by(
                MemoryProposal.created_at.desc(),
                MemoryProposal.proposal_ordinal.asc(),
            )
        ).scalars().all()
    )
    if not proposals:
        return []
    latest_group_id = proposals[0].proposal_group_id
    active_group = [
        proposal
        for proposal in proposals
        if proposal.proposal_group_id == latest_group_id
    ]

    message_locations: dict[str, tuple[int, dict[str, Any]]] = {}
    duplicate_turn_ids: set[str] = set()
    for index, message in enumerate(messages):
        turn_id = str(message.get("turn_id") or "").strip()
        if not turn_id:
            continue
        if turn_id in message_locations:
            duplicate_turn_ids.add(turn_id)
            continue
        message_locations[turn_id] = (index, message)

    context: list[dict[str, Any]] = []
    for proposal in active_group:
        turn_index = -1
        located = message_locations.get(proposal.assistant_turn_id)
        if located is not None and proposal.assistant_turn_id not in duplicate_turn_ids:
            index, message = located
            if (
                str(message.get("role") or "").lower() == "assistant"
                and str(message.get("source_kind") or "").lower() == "assistant_output"
                and str(message.get("turn_content_sha256") or "")
                == proposal.assistant_content_sha256
            ):
                turn_index = index
                message["_registered_memory_proposal"] = True
        context.append(
            {
                "id": str(proposal.id),
                "group_id": proposal.proposal_group_id,
                "ordinal": proposal.proposal_ordinal,
                "turn_index": turn_index,
                "turn_id": proposal.assistant_turn_id,
                "content_sha256": proposal.assistant_content_sha256,
                "memory_content": proposal.proposed_memory_content,
                "memory_category": proposal.proposed_memory_category,
                "expires_at": proposal.expires_at.isoformat(),
            }
        )
    return context


def _build_phase3a_shadow_extractor(client: Any | None) -> ExtractionService:
    """Build an isolated evaluator whose output has no write-path reference."""

    return ExtractionService(
        client=client,
        proposal_confirmation_enabled=True,
    )


def _has_post_proposal_user_turn(
    *,
    messages: list[dict[str, Any]],
    proposal_context: list[dict[str, Any]],
) -> bool:
    """Return whether verified user evidence follows a located active proposal."""

    proposal_indexes = {
        int(proposal.get("turn_index", -1))
        for proposal in proposal_context
        if int(proposal.get("turn_index", -1)) >= 0
    }
    if not proposal_indexes:
        return False
    earliest_proposal_index = min(proposal_indexes)

    for index, message in enumerate(messages):
        if str(message.get("role") or "").strip().lower() != "user":
            continue
        source_kind = (
            str(message.get("source_kind") or "direct_user_input").strip().lower()
        )
        if source_kind not in {"direct_user_input", "client_assertion"}:
            continue
        if earliest_proposal_index < index:
            return True
    return False


def _phase3a_shadow_observation(
    shadow_extractor: Any,
    *,
    messages: list[dict[str, Any]],
    proxy_user_id: str,
    tenant_id: str,
    job_id: str,
    existing_memories: list[Memory],
    source_context: dict[str, Any] | None,
    proposal_context: list[dict[str, Any]],
) -> dict[str, Any]:
    """Evaluate proposal confirmation without returning any writable candidate."""

    started = time.perf_counter()
    try:
        result = shadow_extractor.extract_sync(
            messages=messages,
            proxy_user_id=proxy_user_id,
            tenant_id=tenant_id,
            job_id=job_id,
            existing_memories=existing_memories,
            source_context=source_context,
            proposal_context=proposal_context,
        )
    except Exception as exc:
        LOGGER.warning(
            "phase3a_confirmation_shadow_failed",
            extra={
                "event": "phase3a_confirmation_shadow_failed",
                "tenant_id": tenant_id,
                "proxy_user_id": proxy_user_id,
                "job_id": job_id,
                "error_type": exc.__class__.__name__,
            },
        )
        return {
            "enabled": True,
            "eligible": True,
            "attempted": True,
            "write_blocked": True,
            "active_proposal_count": len(proposal_context),
            "status": "error",
            "error_type": exc.__class__.__name__,
            "latency_ms": int((time.perf_counter() - started) * 1000),
        }

    confirmation_meta = dict(
        (result.extraction_metadata or {}).get("proposal_confirmation") or {}
    )
    accepted = max(0, int(confirmation_meta.get("accepted", 0) or 0))
    pending = max(0, int(confirmation_meta.get("pending", 0) or 0))
    raw_rejected_reasons = dict(confirmation_meta.get("rejected_reasons") or {})
    proposal_rejections = [
        (reason, count)
        for reason, count in raw_rejected_reasons.items()
        if str(reason).startswith("proposal_")
    ]
    rejected_reasons = {
        str(reason)[:64]: max(0, int(count or 0))
        for reason, count in sorted(proposal_rejections)[:12]
    }
    rejected = sum(rejected_reasons.values())
    if accepted:
        outcome = "accepted"
    elif pending:
        outcome = "pending"
    elif rejected or result.nothing_to_extract:
        outcome = "rejected"
    else:
        outcome = "no_confirmation_candidate"
    observation = {
        "enabled": True,
        "eligible": True,
        "attempted": True,
        "write_blocked": True,
        "active_proposal_count": len(proposal_context),
        "status": "completed",
        "outcome": outcome,
        "accepted_candidate_count": accepted,
        "pending_candidate_count": pending,
        "rejected_candidate_count": rejected,
        "rejected_reasons": rejected_reasons,
        "model_marked_nothing_to_extract": bool(result.nothing_to_extract),
        "tokens_used": max(0, int(result.tokens_used or 0)),
        "provider_used": str(result.provider_used or "unknown")[:64],
        "latency_ms": int((time.perf_counter() - started) * 1000),
        **(
            {"decision_contract": str(confirmation_meta["decision_contract"])[:32]}
            if confirmation_meta.get("decision_contract")
            else {}
        ),
        **(
            {"selection_gate": str(confirmation_meta["selection_gate"])[:64]}
            if confirmation_meta.get("selection_gate")
            else {}
        ),
    }
    LOGGER.info(
        "phase3a_confirmation_shadow_completed",
        extra={
            "event": "phase3a_confirmation_shadow_completed",
            "tenant_id": tenant_id,
            "proxy_user_id": proxy_user_id,
            "job_id": job_id,
            **observation,
        },
    )
    return observation


def _run_phase3a_shadow_observation(
    session: Session,
    *,
    job_payload: dict[str, Any],
    messages: list[dict[str, Any]],
    proxy_user_id: str,
    tenant_id: str,
    existing_memories: list[Memory],
    source_context: dict[str, Any] | None,
    client: Any | None,
) -> dict[str, Any]:
    """Apply the cheap proposal gate before any shadow provider call."""

    try:
        shadow_messages = [dict(message) for message in messages]
        proposal_context = _active_proposal_context(
            session,
            job_payload=job_payload,
            messages=shadow_messages,
        )
        if not proposal_context:
            return {
                "enabled": True,
                "eligible": False,
                "attempted": False,
                "write_blocked": True,
                "active_proposal_count": 0,
                "status": "not_eligible",
            }
        if not _has_post_proposal_user_turn(
            messages=shadow_messages,
            proposal_context=proposal_context,
        ):
            return {
                "enabled": True,
                "eligible": False,
                "attempted": False,
                "write_blocked": True,
                "active_proposal_count": len(proposal_context),
                "status": "not_eligible",
                "gate_reason": "no_post_proposal_user_turn",
            }

        return _phase3a_shadow_observation(
            _build_phase3a_shadow_extractor(client),
            messages=shadow_messages,
            proxy_user_id=proxy_user_id,
            tenant_id=tenant_id,
            job_id=str(job_payload.get("job_id") or ""),
            existing_memories=existing_memories,
            source_context=source_context,
            proposal_context=proposal_context,
        )
    except Exception as exc:
        observation = {
            "enabled": True,
            "eligible": False,
            "attempted": False,
            "write_blocked": True,
            "active_proposal_count": 0,
            "status": "error",
            "error_type": exc.__class__.__name__,
        }
        LOGGER.warning(
            "phase3a_confirmation_shadow_gate_failed",
            extra={
                "event": "phase3a_confirmation_shadow_gate_failed",
                "tenant_id": tenant_id,
                "proxy_user_id": proxy_user_id,
                "job_id": str(job_payload.get("job_id") or ""),
                **observation,
            },
        )
        return observation


def _extract_memories_for_pipeline(
    extractor: Any,
    *,
    messages: list[dict[str, Any]],
    proxy_user_id: str,
    tenant_id: str,
    job_id: str | None,
    existing_memories: list[Memory],
    source_context: dict[str, Any] | None = None,
    proposal_context: list[dict[str, Any]] | None = None,
) -> tuple[list[Any], dict[str, Any], bool]:
    """Run either the new spec-driven extractor or a legacy test double.

    Returns: extracted memories, metadata, whether the pipeline should apply the
    legacy ImportanceScorer pass.
    """
    if isinstance(extractor, ExtractionService):
        result = extractor.extract_sync(
            messages=messages,
            proxy_user_id=proxy_user_id,
            tenant_id=tenant_id,
            job_id=job_id,
            existing_memories=existing_memories,
            source_context=source_context,
            proposal_context=proposal_context,
        )
        return (
            list(result.memories_to_store),
            {
                "memories_filtered": result.memories_filtered,
                "pending_candidates_count": result.pending_candidates_count,
                "pending_candidates": list(result.pending_candidates),
                "nothing_to_extract": result.nothing_to_extract,
                "tokens_used": result.tokens_used,
                "provider_used": result.provider_used,
                "clarification_request": (
                    {
                        "memory_ids": list(result.clarification_request.memory_ids),
                    }
                    if result.clarification_request is not None
                    else None
                ),
                "extraction_metadata": dict(result.extraction_metadata or {}),
            },
            False,
        )

    extracted = extractor.extract(
        messages=messages,
        user_id=proxy_user_id,
    )
    return list(extracted), {}, True


def run_extraction_pipeline(
    job_payload: dict[str, Any],
    *,
    session_factory: sessionmaker[Session] | None = None,
    extractor: ExtractionService | None = None,
    scorer: ImportanceScorer | None = None,
    qdrant_service: QdrantService | None = None,
    conflict_resolver: ConflictResolver | None = None,
    client: Any | None = None,
) -> dict[str, Any]:
    tenant_id = str(job_payload.get("tenant_id") or "").strip()
    proxy_user_id = str(job_payload.get("proxy_user_id") or "").strip()
    agent_id = job_payload.get("agent_id")
    source_event_id = job_payload.get("source_event_id")
    messages = list(job_payload.get("messages", []))

    if not tenant_id or not proxy_user_id:
        raise ValueError("Extraction job requires tenant_id and proxy_user_id.")

    session_factory = session_factory or build_extraction_session_factory()
    settings = get_settings()
    explicit_preferences = job_payload.get("preference_claims") is not None
    if explicit_preferences and (
        not settings.explicit_preference_claims_enabled
        or dict(job_payload.get("source") or {}).get("explicit") is True
        or agent_id is not None
    ):
        raise ValueError("explicit preferences unavailable for this job")
    configured_live_confirmation = bool(
        getattr(settings, "phase3a_confirmation_enabled", False)
    )
    # Typed declarations bypass linguistic extraction and proposal interpretation.
    # Do not require an unused provider credential before reaching that branch.
    if not explicit_preferences:
        extractor = extractor or ExtractionService(
            client=client,
            proposal_confirmation_enabled=configured_live_confirmation,
        )
    live_confirmation_enabled = not explicit_preferences and bool(
        getattr(
            extractor,
            "proposal_confirmation_enabled",
            configured_live_confirmation,
        )
    )
    shadow_confirmation_enabled = bool(
        getattr(settings, "phase3a_confirmation_shadow_enabled", False)
        and not live_confirmation_enabled
    )
    scorer = scorer or ImportanceScorer()
    qdrant_service = qdrant_service or QdrantService()

    session = session_factory()
    conversation: Conversation | None = None
    stage = "load_proxy_user"

    try:
        proxy_user = session.get(ProxyUser, uuid.UUID(proxy_user_id))
        if proxy_user is None:
            raise ValueError(f"Proxy user {proxy_user_id} not found.")
        if str(proxy_user.tenant_id) != tenant_id:
            raise ValueError("Extraction job tenant does not own the proxy user.")

        stage = "create_conversation"
        backing_user = _ensure_proxy_backing_user(session, proxy_user_id)
        conversation = _create_source_conversation(
            session,
            user_id=backing_user.id,
            agent_id=str(agent_id) if agent_id else None,
            message_count=len(messages),
        )
        session.commit()

        stage = "load_context"
        source_memory_context = (
            SourceMemoryContext(memories=[], complete=True, available=True, index_gaps_complete=True)
            if explicit_preferences else _load_existing_memories_for_context(session, proxy_user_id)
        )
        existing_memories = list(source_memory_context.memories)
        domain_schema_name = _tenant_domain_schema(session, tenant_id)
        source_event = (
            session.get(MemorySourceEvent, uuid.UUID(str(source_event_id)))
            if source_event_id
            else None
        )
        source_payload = dict(job_payload.get("source") or {})
        source_context = (
            build_provenance_snapshot(source_event)
            if source_event is not None and source_payload.get("explicit") is True
            else None
        )
        existing_memories = _scope_extraction_context(existing_memories, source_context)
        stage = "extract_memories"
        proposal_context = (
            _active_proposal_context(
                session,
                job_payload=job_payload,
                messages=messages,
            )
            if live_confirmation_enabled
            else []
        )
        try:
            if explicit_preferences:
                from api.services.preference_claim_service import declared_preferences
                extracted_memories = declared_preferences(job_payload["preference_claims"], messages)
                extraction_meta = {
                    "tokens_used": 0, "provider_used": None,
                    "extraction_metadata": {"path": "explicit_preference_v1", "semantic_attestation": False},
                }
                should_apply_scorer = False
            else:
                extracted_memories, extraction_meta, should_apply_scorer = _extract_memories_for_pipeline(
                    extractor,
                    messages=messages,
                    proxy_user_id=proxy_user_id,
                    tenant_id=tenant_id,
                    job_id=str(job_payload.get("job_id") or ""),
                    existing_memories=existing_memories,
                    source_context=source_context,
                    proposal_context=(proposal_context if live_confirmation_enabled else []),
                )
        except Exception as exc:
            if explicit_preferences or not domain_schema_name:
                raise
            LOGGER.warning(
                "general_extraction_failed_domain_overlay_continuing",
                extra={
                    "event": "general_extraction_failed_domain_overlay_continuing",
                    "domain_schema": domain_schema_name,
                    "tenant_id": tenant_id,
                    "proxy_user_id": proxy_user_id,
                    "job_id": str(job_payload.get("job_id") or ""),
                    "error": str(exc),
                },
            )
            extracted_memories = []
            extraction_meta = {
                "memories_filtered": 0,
                "nothing_to_extract": True,
                "tokens_used": 0,
                "provider_used": None,
                "general_extraction_error": str(exc),
            }
            should_apply_scorer = False

        if shadow_confirmation_enabled and not explicit_preferences:
            shadow_observation = _run_phase3a_shadow_observation(
                session,
                job_payload=job_payload,
                messages=messages,
                proxy_user_id=proxy_user_id,
                tenant_id=tenant_id,
                existing_memories=existing_memories,
                source_context=source_context,
                client=client,
            )
            metadata = dict(extraction_meta.get("extraction_metadata") or {})
            metadata["phase3a_confirmation_shadow"] = shadow_observation
            extraction_meta["extraction_metadata"] = metadata
            extraction_meta["phase3a_shadow_tokens_used"] = int(
                shadow_observation.get("tokens_used", 0) or 0
            )

        stage = "persist_pending_candidates"
        pending_candidates = list(extraction_meta.get("pending_candidates", []) or [])
        regular_pending, uncertain_changes = _route_uncertain_changes(
            pending_candidates
        )
        pending_candidates_buffered = _persist_pending_extraction_candidates(
            session,
            candidates=regular_pending,
            tenant_id=tenant_id,
            proxy_user_id=proxy_user_id,
            extraction_job_id=str(job_payload.get("job_id") or "") or None,
            source_event_id=str(source_event.id) if source_event is not None else None,
            diagnostics=extraction_meta.setdefault("extraction_metadata", {}),
            source_provenance=source_context,
        )
        extraction_meta["pending_candidates_buffered"] = pending_candidates_buffered
        extraction_meta["uncertain_changes_routed"] = len(uncertain_changes)
        extracted_memories.extend(uncertain_changes)

        if should_apply_scorer:
            for memory in extracted_memories:
                memory.importance_score = scorer.score(
                    memory,
                    {"similar_access_count": int(proxy_user.memory_count or 0)},
                )

        if source_event is not None:
            source_event.processing_metadata = {
                **dict(source_event.processing_metadata or {}),
                "provider_used": extraction_meta.get("provider_used"),
                "domain_schema": domain_schema_name or "general",
                "extraction_metadata": extraction_meta.get("extraction_metadata") or {},
            }

        stage = "store_memories"
        external_conversation_id = str(
            job_payload.get("external_conversation_id") or ""
        ).strip()
        conversation_scope_id = (
            f"external:{external_conversation_id}"
            if external_conversation_id
            else f"job:{job_payload.get('job_id')}"
        )
        extracted_memories, stale_confirmation_count = _claim_confirmed_proposals(
            session,
            memories=extracted_memories,
            tenant_id=tenant_id,
            proxy_user_id=proxy_user_id,
            conversation_scope_id=conversation_scope_id,
        )
        if stale_confirmation_count:
            extraction_meta["stale_confirmations_rejected"] = stale_confirmation_count

        # Keep the caller's stable conversation reference alongside the internal
        # conversation UUID. The UUID remains the relational source key; the
        # external identifier is immutable provenance that survives extraction,
        # conflict resolution, and list/retrieve serialization.
        queued_evidence_policy = dict(job_payload.get("evidence_policy") or {})
        if source_event is not None:
            # A registered source event remains the authority basis. Preserve
            # caller policy as separate audit context, never as an override.
            provenance_snapshot = build_provenance_snapshot(source_event)
            if queued_evidence_policy:
                provenance_snapshot = {
                    **provenance_snapshot,
                    "submission_evidence_policy": queued_evidence_policy,
                }
        else:
            provenance_snapshot = queued_evidence_policy
        if external_conversation_id:
            provenance_snapshot = {
                **provenance_snapshot,
                "external_conversation_id": external_conversation_id,
            }

        embedding_service = EmbeddingService(sync_session=session, gemini_client=client)
        resolver = conflict_resolver or ConflictResolver(
            session=session,
            qdrant_service=qdrant_service,
            embedder=embedding_service.embed_sync,
            client=client,
            default_source_conversation_id=conversation.id,
            default_source_event_id=source_event.id if source_event is not None else None,
            provenance_snapshot=provenance_snapshot or None,
            domain_schema=domain_schema_name,
            source_messages=messages,
        )
        structured_clarification = dict(
            extraction_meta.get("clarification_request") or {}
        )
        stored_memories = resolver.check_and_store(
            extracted_memories,
            user_id=str(backing_user.id),
            tenant_id=tenant_id,
            proxy_user_id=proxy_user_id,
            source_conversation_id=str(conversation.id),
            agent_id=str(agent_id) if agent_id else None,
            auto_commit=False,
            clarification_requested=False,
            source_context=source_memory_context,
        )
        source_pending = list(getattr(resolver, "last_pending_candidates", []) or [])
        if source_pending:
            extraction_meta["pending_candidates_buffered"] += _persist_pending_extraction_candidates(
                session, candidates=source_pending, tenant_id=tenant_id,
                proxy_user_id=proxy_user_id,
                extraction_job_id=str(job_payload.get("job_id") or "") or None,
                source_event_id=str(source_event.id) if source_event is not None else None,
                diagnostics=extraction_meta.setdefault("extraction_metadata", {}),
                source_provenance=provenance_snapshot,
            )
        source_tokens = int(getattr(resolver, "last_source_decision_tokens_used", 0) or 0)
        extraction_meta["tokens_used"] = int(extraction_meta.get("tokens_used", 0) or 0) + source_tokens
        metadata = dict(extraction_meta.get("extraction_metadata") or {})
        if explicit_preferences:
            metadata["preference_choices"] = {
                "withheld": int(getattr(resolver, "last_preference_choices_withheld", 0) or 0),
                "reaffirmed": int(getattr(resolver, "last_preference_choices_reaffirmed", 0) or 0),
                "rejected": dict(getattr(resolver, "last_preference_choices_rejected", {}) or {}),
            }
        metadata["source_decision"] = {
            "pending_count": len(source_pending), "tokens_used": source_tokens,
            "complete_calls": int(getattr(resolver, "last_source_decision_calls", 0) or 0),
            "wall_latency_ms": int(getattr(resolver, "last_source_decision_wall_latency_ms", 0) or 0),
            "context": dict(getattr(resolver, "last_source_context_metrics", {}) or {}),
        }
        extraction_meta["extraction_metadata"] = metadata
        clarification_queued = bool(getattr(resolver, "last_user_clarifications_queued", 0))
        selected_memory_ids = list(
            structured_clarification.get("memory_ids") or []
        )
        if selected_memory_ids:
            existing_clarification_queued = resolver.queue_existing_memory_clarification(
                memory_ids=selected_memory_ids,
                tenant_id=tenant_id,
                proxy_user_id=proxy_user_id,
            )
            clarification_queued = clarification_queued or existing_clarification_queued
            clarification_metadata = dict(
                (extraction_meta.get("extraction_metadata") or {}).get(
                    "memory_clarification"
                )
                or {}
            )
            clarification_metadata["queued"] = clarification_queued
            extraction_metadata = dict(
                extraction_meta.get("extraction_metadata") or {}
            )
            extraction_metadata["memory_clarification"] = clarification_metadata
            extraction_meta["extraction_metadata"] = extraction_metadata

        conversation.processing_status = ConversationProcessingStatus.done
        session.add(conversation)
        if source_event is not None:
            source_event.processing_metadata = {
                **dict(source_event.processing_metadata or {}),
                "provider_used": extraction_meta.get("provider_used"),
                "domain_schema": domain_schema_name or "general",
                "extraction_metadata": extraction_meta.get("extraction_metadata") or {},
                "completed_at": datetime.now(UTC).isoformat(),
            }
            session.add(source_event)
        _refresh_proxy_user_memory_count(session, proxy_user.id)
        session.commit()

        stage = "run_domain_overlay"
        domain_schema_meta = _run_domain_schema_overlay(
            session,
            messages=messages,
            proxy_user_id=proxy_user_id,
            tenant_id=tenant_id,
            job_id=str(job_payload.get("job_id") or ""),
            agent_id=str(agent_id) if agent_id else None,
            client=client,
        ) or {} if not explicit_preferences else {}

        stage = "invalidate_cache"
        _invalidate_proxy_user_cache(proxy_user_id)

        conflicts_resolved = sum(
            1
            for memory in stored_memories
            if getattr(memory, "resolution", None) in {"UPDATE", "MERGE"}
        )
        return {
            **job_payload,
            "status": "processed",
            "memories_created": len(stored_memories),
            "stored_memories": _serialize_stored_memories(stored_memories),
            "memories_filtered": int(extraction_meta.get("memories_filtered", 0) or 0),
            "pending_candidates_buffered": int(extraction_meta.get("pending_candidates_buffered", 0) or 0),
            "pending_candidates_promoted": int(extraction_meta.get("pending_candidates_promoted", 0) or 0),
            "nothing_to_extract": bool(extraction_meta.get("nothing_to_extract", False)),
            "conflicts_resolved": conflicts_resolved,
            "clarification_queued": clarification_queued,
            "cross_user_conflicts_flagged": int(getattr(resolver, "last_cross_user_conflicts_flagged", 0) or 0),
            "detection_strategies_used": list(getattr(resolver, "last_detection_strategies_used", []) or []),
            "conflict_types_found": list(getattr(resolver, "last_conflict_types_found", []) or []),
            "tokens_used": int(extraction_meta.get("tokens_used", 0) or 0),
            "phase3a_shadow_tokens_used": int(
                extraction_meta.get("phase3a_shadow_tokens_used", 0) or 0
            ),
            "provider_used": extraction_meta.get("provider_used"),
            "general_extraction_error": extraction_meta.get("general_extraction_error"),
            "extraction_metadata": extraction_meta.get("extraction_metadata") or {},
            **domain_schema_meta,
        }
    except Exception as exc:
        session.rollback()
        if conversation is not None:
            try:
                conversation.processing_status = ConversationProcessingStatus.failed
                session.add(conversation)
                session.commit()
            except Exception:
                session.rollback()
        raise ExtractionPipelineError(stage=stage, cause=exc) from exc
    finally:
        session.close()


def _run_runtime_preference_job(job_id: str) -> dict[str, Any] | None:
    from api.services.runtime_preference_worker import RuntimePreferenceWorker

    try:
        return RuntimePreferenceWorker(build_extraction_session_factory()).process(job_id)
    except Exception as exc:
        raise ExtractionPipelineError(stage="runtime_preference", cause=exc) from exc


def _process_extraction_job(
    job_payload: dict[str, Any],
    *,
    celery_task_id: str | None,
) -> dict[str, Any]:
    dispatched_payload = dict(job_payload)
    job_id = str(dispatched_payload.get("job_id"))
    attempts = _set_db_job_processing(job_id=job_id, celery_task_id=celery_task_id)
    if attempts is None:
        return {
            "job_id": job_id,
            "status": "duplicate_ignored",
            "memories_created": 0,
        }
    try:
        if dispatched_payload.get("_payload_reference") == "extraction_job":
            job_payload = _load_referenced_job_payload(job_id)
            if dispatched_payload.get("queue_name"):
                job_payload["queue_name"] = dispatched_payload["queue_name"]
        _wait_for_development_crash_barrier(job_id=job_id, job_payload=job_payload)
        operational_metrics = dict(job_payload.get("operational_metrics") or {})
        operational_metrics["queue_wait_ms"] = queue_wait_ms(job_payload)
        job_payload = {**job_payload, "operational_metrics": operational_metrics}
        _set_job_status(job_id, {**job_payload, "status": "processing"})
        completed_payload = _run_runtime_preference_job(job_id)
        if completed_payload is None:
            completed_payload = run_extraction_pipeline(job_payload)
        else:
            completed_payload["operational_metrics"] = operational_metrics
            if job_payload.get("queue_name"):
                completed_payload["queue_name"] = job_payload["queue_name"]
        _set_db_job_completed(job_id=job_id, payload=completed_payload)
        _set_job_status(job_id, completed_payload)
        return completed_payload
    except Exception as exc:
        error_type = classify_error(exc)
        error_detail = _safe_failure_detail(exc)
        LOGGER.error(
            "extraction_job_failed",
            extra={
                "event": "extraction_job_failed",
                "job_id": job_id,
                "tenant_id": str(job_payload.get("tenant_id") or ""),
                "queue_name": str(job_payload.get("queue_name") or ""),
                "error_type": error_type,
                "error_detail": error_detail,
            },
        )
        next_status, attempts, _max_attempts = _set_db_job_failure(
            job_id=job_id,
            error=error_detail,
            error_type=error_type,
        )
        failed_payload = {
            **job_payload,
            "status": next_status.value,
            "attempts": attempts,
            "error": error_detail,
            "error_type": error_type,
            "memories_created": 0,
        }
        _set_job_status(job_id, failed_payload)
        if next_status == ExtractionJobStatus.dead:
            return failed_payload

        retry_payload = {
            **job_payload,
            "_retain_queue_slot": True,
        }
        countdown = retry_countdown_seconds(job_id=job_id, attempts=attempts)
        try:
            process_extraction_job.apply_async(
                args=[_compact_task_payload(retry_payload)],
                queue=job_payload.get("queue_name"),
                countdown=countdown,
            )
        except Exception as retry_exc:
            retry_error_detail = _capture_error_detail()
            retry_error_type = classify_error(retry_exc)
            forced_status = _force_dead_letter_job(
                job_id=job_id,
                error=retry_error_detail,
                error_type=retry_error_type,
            )
            dead_payload = {
                **job_payload,
                "status": forced_status.value,
                "attempts": attempts,
                "error": retry_error_detail,
                "error_type": retry_error_type,
                "memories_created": 0,
            }
            _set_job_status(job_id, dead_payload)
            return dead_payload

        LOGGER.warning(
            "extraction_job_retry_scheduled job_id=%s tenant_id=%s attempts=%s error_type=%s countdown_seconds=%s",
            job_id,
            job_payload.get("tenant_id"),
            attempts,
            type(exc).__name__,
            countdown,
        )
        failed_payload["_retain_queue_slot"] = True
        return failed_payload



@shared_task(bind=True, name=EXTRACTION_TASK_NAME, max_retries=3, default_retry_delay=2)
def process_extraction_job(self, job_payload: dict[str, Any]) -> dict[str, Any]:
    return _process_extraction_job(job_payload, celery_task_id=self.request.id)


@task_postrun.connect
def release_queue_slot_after_extraction(
    sender=None,
    task_id=None,
    task=None,
    args=None,
    kwargs=None,
    retval=None,
    state=None,
    **_extra,
) -> None:
    if getattr(sender, "name", None) != EXTRACTION_TASK_NAME:
        return
    if state == "RETRY":
        return
    if not args:
        return
    payload = args[0] if isinstance(args[0], dict) else None
    if payload is None:
        return
    if isinstance(retval, dict) and retval.get("_retain_queue_slot"):
        return
    result_payload = retval if isinstance(retval, dict) else {}
    release_extraction_slot_sync(
        # Completed legacy compact tasks do not carry tenant_id in their
        # original Celery args. Their result does, after loading the durable
        # extraction-job payload, so use it as a backward-compatible fallback.
        tenant_id=payload.get("tenant_id") or result_payload.get("tenant_id"),
        queue_name=payload.get("queue_name") or result_payload.get("queue_name"),
        job_id=payload.get("job_id") or result_payload.get("job_id"),
    )
