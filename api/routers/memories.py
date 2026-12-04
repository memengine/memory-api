from __future__ import annotations

import logging
import asyncio
import json
import time
import uuid
from datetime import UTC
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter
from fastapi import BackgroundTasks
from fastapi import Depends
from fastapi import Header
from fastapi import Query
from fastapi import Request
from fastapi import Response
from fastapi.responses import JSONResponse
from sqlalchemy import or_
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from api.db.models import AuditAction, AuditLog

from api.dependencies import get_authenticated_user_id
from api.dependencies import get_authenticated_tenant_id
from api.dependencies import get_context_builder
from api.dependencies import get_cache_service
from api.dependencies import get_db_session
from api.dependencies import get_memory_service
from api.dependencies import get_proxy_user_service
from api.dependencies import get_quality_gate_service
from api.dependencies import get_retriever_service
from api.db.models import ClarificationQueue
from api.db.models import ClarificationQueueStatus
from api.db.models import CrossUserConflict
from api.db.models import CrossUserConflictStatus
from api.db.models import EdTechMemory
from api.db.models import Memory
from api.db.models import PendingExtractionCandidate
from api.db.models import QuotaMode
from api.db.models import Tenant
from api.db.cache import CacheService
from api.schemas.requests import MemoryAddRequest
from api.schemas.requests import PreferenceReviewAnswerRequest
from api.schemas.responses import PreferenceReviewAnswerResponse, PreferenceReviewListResponse
from api.schemas.requests import MemoryClarificationAnswerRequest
from api.schemas.requests import MemorySourceReviewAnswerRequest
from api.schemas.requests import MemoryRetrieveRequest
from api.schemas.requests import MemoryPrepareTurnRequest
from api.schemas.requests import MemoryUpdateRequest
from api.schemas.requests import RetrievalFeedbackRequest
from api.schemas.responses import CursorPage
from api.schemas.responses import MemoryAddResponse
from api.schemas.responses import MemoryClarificationAnswerData
from api.schemas.responses import MemoryClarificationAnswerResponse
from api.schemas.responses import MemoryClarificationData
from api.schemas.responses import MemoryClarificationOption
from api.schemas.responses import MemoryData
from api.schemas.responses import MemoryDeleteData
from api.schemas.responses import MemoryDeleteResponse
from api.schemas.responses import MemoryGetResponse
from api.schemas.responses import MemoryJobStatusData
from api.schemas.responses import MemoryJobStatusResponse
from api.schemas.responses import MemoryListResponse
from api.schemas.responses import MemoryMutationResponse
from api.schemas.responses import MemoryRetrieveResponse
from api.schemas.responses import MemoryPrepareTurnResponse, MemoryVisibility, TurnAdmission
from api.schemas.responses import MemorySearchResult
from api.schemas.responses import MemorySourceReviewAnswerData
from api.schemas.responses import MemorySourceReviewAnswerResponse
from api.schemas.responses import RetrievalFeedbackData
from api.schemas.responses import RetrievalFeedbackResponse
from api.schemas.edtech_schemas import EdTechMemoryView
from api.schemas.edtech_schemas import EdTechProfileResponse
from api.errors import APIError
from api.settings import get_settings
from api.services.context_builder import ContextBuilder
from api.services.memory_add_replay import memory_add_replay_binding, durable_add_eligible
from api.services.conflict_resolution_service import apply_conflict_selection
from api.services.domain_schemas.registry import get_domain_schema
from api.services.memory_service import MemoryService
from api.services.runtime_preference_routing import runtime_enabled
from api.services.preference_intent_admission_service import PreferenceAdmissionUnavailable
from api.services.proxy_user_service import ProxyUserService
from api.services.quality_gate import QualityGateService
from api.services.retriever import RetrieverService
from api.services.retrieval_feedback_service import RetrievalFeedbackService
from api.services.version_service import VersionService
from api.services.source_review_service import list_source_reviews, intent_for, view_review
from api.routers.common import get_request_id
from api.routers.common import utc_now
from api.tasks.queue_router import get_processing_eta
from api.infra.postgres_benchmark import postgres_benchmark_enabled


router = APIRouter(prefix="/v1/memories", tags=["memories"])
from api.routers.service_corrections import router as service_corrections_router
router.include_router(service_corrections_router)
logger = logging.getLogger(__name__)


def _log_add_benchmark_phases(**phases_ms: float) -> None:
    if not postgres_benchmark_enabled():
        return
    logger.warning(json.dumps({
        "event": "memory_add_benchmark_phases",
        **{name: round(value, 2) for name, value in phases_ms.items()},
    }, sort_keys=True))


def _memory_to_data(memory) -> MemoryData:
    from api.services.preference_claim_service import preference_provenance
    return MemoryData(
        id=str(memory.id),
        content=memory.content,
        category=memory.category.value,
        importance_score=float(memory.importance_score),
        confidence_score=float(memory.confidence_score),
        created_at=memory.created_at,
        updated_at=memory.updated_at,
        last_accessed_at=memory.last_accessed_at,
        access_count=int(memory.access_count or 0),
        is_archived=bool(memory.is_archived),
        agent_id=str(memory.agent_id) if memory.agent_id else None,
        previous_version_id=str(memory.previous_version_id) if memory.previous_version_id else None,
        source_conversation_id=str(memory.source_conversation_id) if memory.source_conversation_id else None,
        source_event_id=str(getattr(memory, "source_event_id", None)) if getattr(memory, "source_event_id", None) else None,
        provenance=preference_provenance(memory),
        metadata=memory.metadata_json or {},
    )


def _memory_scope(request: Request) -> tuple[str | None, str | None]:
    tenant_id = getattr(request.state, "tenant_id", None)
    authenticated_user_id = getattr(request.state, "user_id", None)
    return (
        str(tenant_id) if tenant_id else None,
        str(authenticated_user_id) if authenticated_user_id else None,
    )


async def _tenant_domain_schema(session: AsyncSession, tenant_id: str) -> str | None:
    tenant = await session.get(Tenant, uuid.UUID(str(tenant_id)))
    if tenant is None:
        return None
    metadata = tenant.metadata_json or {}
    if metadata.get("edtech_schema_enabled") and not metadata.get("domain_schema"):
        return "edtech"
    return metadata.get("domain_schema") or metadata.get("memory_domain")


def _edtech_memory_to_view(memory: EdTechMemory) -> EdTechMemoryView:
    return EdTechMemoryView(
        id=str(memory.id),
        proxy_user_id=str(memory.proxy_user_id),
        tenant_id=str(memory.tenant_id),
        learner_type=memory.learner_type,
        learner_type_confidence=memory.learner_type_confidence or "high",
        primary_goal=memory.primary_goal,
        primary_deadline_event=memory.primary_deadline_event,
        primary_deadline_date=memory.primary_deadline_date,
        grade_level=memory.grade_level,
        board_or_curriculum=memory.board_or_curriculum,
        subjects=list(memory.subjects or []),
        syllabus_stage=dict(memory.syllabus_stage or {}),
        strong_topics=list(memory.strong_topics or []),
        weak_topics=list(memory.weak_topics or []),
        concept_gaps=list(memory.concept_gaps or []),
        misconceptions=list(memory.misconceptions or []),
        explanation_style=memory.explanation_style,
        session_profile=memory.session_profile,
        language_profile=memory.language_profile,
        peak_hours=memory.peak_hours,
        exam_name=memory.exam_name,
        exam_date=memory.exam_date,
        marks_target=memory.marks_target,
        mock_scores=list(memory.mock_scores or []),
        progress_trend=dict(memory.progress_trend or {}),
        competitive_exam_context=dict(memory.competitive_exam_context or {}),
        higher_education_context=dict(memory.higher_education_context or {}),
        professional_cert_context=dict(memory.professional_cert_context or {}),
        skill_learner_context=dict(memory.skill_learner_context or {}),
        medical_context=dict(memory.medical_context or {}),
        forgetting_stages=dict(memory.forgetting_stages or {}),
        improvement_velocity=dict(memory.improvement_velocity or {}),
        streak=memory.streak,
        last_topic_studied=memory.last_topic_studied,
        schema_version=int(memory.schema_version or 1),
        last_extraction_at=memory.last_extraction_at,
        extraction_source_job_ids=[str(item) for item in memory.extraction_source_job_ids or []],
        created_at=memory.created_at,
        updated_at=memory.updated_at,
    )


@router.get("", response_model=MemoryListResponse)
async def list_memories(
    request: Request,
    memory_service: Annotated[MemoryService, Depends(get_memory_service)],
    cursor: str | None = Query(default=None, description="Cursor from the previous page."),
    limit: int = Query(default=10, ge=1, le=50, description="Maximum number of memories to return."),
    categories: list[str] = Query(default_factory=list, description="Optional category filters."),
    agent_id: str | None = Query(default=None, description="Optional agent identifier."),
    external_user_id: str | None = Query(
        default=None,
        description="Optional external user identifier filter for tenant-scoped requests.",
    ),
) -> MemoryListResponse:
    """List memories for the authenticated user.

    Parameters: cursor for pagination, limit up to 50, optional category filters, optional agent filter.
    Responses: paginated memory list wrapped in the standard envelope.
    """
    tenant_id, authenticated_user_id = _memory_scope(request)
    memories, next_cursor, total = await memory_service.list_memories(
        requested_user_id=None,
        authenticated_user_id=authenticated_user_id,
        tenant_id=tenant_id,
        cursor=cursor,
        limit=limit,
        categories=categories,
        agent_id=agent_id,
        external_user_id=external_user_id,
    )
    return MemoryListResponse(
        data=[_memory_to_data(memory) for memory in memories],
        pagination=CursorPage(next_cursor=next_cursor, limit=limit, total=total),
        request_id=get_request_id(request),
        timestamp=utc_now(),
    )


@router.post("/add", response_model=MemoryAddResponse)
async def add_memories(
    request: Request,
    response: Response,
    payload: MemoryAddRequest,
    memory_service: Annotated[MemoryService, Depends(get_memory_service)],
    proxy_user_service: Annotated[ProxyUserService, Depends(get_proxy_user_service)],
    quality_gate_service: Annotated[QualityGateService, Depends(get_quality_gate_service)],
    tenant_id: str = Depends(get_authenticated_tenant_id),
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    trusted_submission_kind: str | None = None,
) -> MemoryAddResponse:
    """Queue conversation ingestion for memory extraction.

    Parameters: external_user_id, optional agent_id, conversation messages, optional metadata, optional Idempotency-Key header.
    Responses: queued job metadata or a blocked response with gate metadata for B2B callers.
    """
    route_started = time.perf_counter()
    if payload.preference_claims is not None and (
        not get_settings().explicit_preference_claims_enabled
        or trusted_submission_kind not in {None, "mcp_client_assertion"}
    ):
        raise APIError(status_code=409, code="PREF_409", error="explicit_preferences_unavailable")
    if idempotency_key:
        cached_job = await memory_service.get_idempotent_memory_add(
            tenant_id=tenant_id,
            idempotency_key=idempotency_key,
            api_key_id=str(getattr(request.state, "api_key_id", "") or "") or None,
            durable=durable_add_eligible(tenant_id=tenant_id, source=payload.source,
                agent_id=payload.agent_id, trusted_submission_kind=trusted_submission_kind),
            replay_binding=memory_add_replay_binding(
                tenant_id=tenant_id, owner_id=payload.external_user_id,
                messages=[message.model_dump(mode="json") for message in payload.messages],
                metadata=payload.metadata, agent_id=payload.agent_id,
                source=payload.source.model_dump(mode="json") if payload.source else None,
                evidence_mode=payload.evidence_mode, conversation_id=payload.conversation_id,
                preference_claims=[c.model_dump(mode="json", exclude_none=True)
                                   for c in payload.preference_claims]
                                  if payload.preference_claims is not None else None,
                api_key_id=str(getattr(request.state, "api_key_id", "") or "") or None,
                trusted_submission_kind=trusted_submission_kind,
            ),
        )
        if cached_job is not None:
            return MemoryAddResponse(
                job_id=cached_job.get("job_id"),
                status=str(cached_job.get("status") or "queued"),
                blocked_reason=cached_job.get("blocked_reason"),
                retry_after_seconds=cached_job.get("retry_after_seconds"),
                budget_remaining_pct=cached_job.get("budget_remaining_pct"),
                processing_eta_seconds=cached_job.get("processing_eta_seconds"),
                processing_status=cached_job.get("processing_status") or "normal",
                proposal_ids=[str(item) for item in cached_job.get("proposal_ids", [])],
                request_id=get_request_id(request),
                timestamp=utc_now(),
            )

    gate_started = time.perf_counter()
    # Use JSON-mode serialization at the request boundary. Conversation
    # messages may contain timezone-aware ``occurred_at`` values; leaving
    # those as Python ``datetime`` objects breaks provenance hashing and the
    # JSON-backed extraction job payload.
    serialized_messages = [
        message.model_dump(mode="json") for message in payload.messages
    ]
    gate_messages = serialized_messages
    if payload.source is not None or payload.preference_claims is not None:
        # Registered backend events use service + event_id + payload_hash as
        # their idempotency boundary. Conversational semantic deduplication
        # would otherwise discard legitimate updates with similar templates.
        gate_result = await quality_gate_service.check(
            gate_messages,
            tenant_id,
            payload.external_user_id,
            semantic_deduplication=False,
        )
    else:
        gate_result = await quality_gate_service.check(
            gate_messages,
            tenant_id,
            payload.external_user_id,
        )
    gate_ms = (time.perf_counter() - gate_started) * 1000
    if not gate_result.passed:
        return JSONResponse(
            status_code=200,
            content={
                "job_id": None,
                "status": gate_result.blocked_layer or "blocked",
                "blocked_reason": gate_result.reason,
                "retry_after_seconds": gate_result.retry_after_seconds,
                "budget_remaining_pct": gate_result.budget_remaining_pct,
                "request_id": get_request_id(request),
                "timestamp": utc_now().isoformat(),
            },
        )

    proxy_started = time.perf_counter()
    proxy_user = await proxy_user_service.resolve(
        tenant_id=tenant_id,
        external_user_id=payload.external_user_id,
        metadata=payload.metadata,
    )
    proxy_ms = (time.perf_counter() - proxy_started) * 1000
    request.state.proxy_user_id = str(proxy_user.id)

    queue_started = time.perf_counter()
    preference_options: dict[str, Any] = (
        {"preference_claims": [c.model_dump(mode="json", exclude_none=True) for c in payload.preference_claims]}
        if payload.preference_claims is not None else {}
    )
    job = await memory_service.queue_memory_add(
        requested_user_id=None,
        authenticated_user_id=None,
        agent_id=payload.agent_id,
        messages=serialized_messages,
        metadata=payload.metadata,
        idempotency_key=idempotency_key,
        tenant_id=tenant_id,
        external_user_id=payload.external_user_id,
        proxy_user_id=str(proxy_user.id),
        api_key_id=str(getattr(request.state, "api_key_id", "") or "") or None,
        source=payload.source.model_dump(mode="json") if payload.source else None,
        evidence_mode=payload.evidence_mode,
        conversation_id=payload.conversation_id,
        trusted_submission_kind=trusted_submission_kind,
        **preference_options,
    )
    queue_ms = (time.perf_counter() - queue_started) * 1000
    if job.get("status") != "queued":
        return JSONResponse(
            status_code=200,
            content={
                "job_id": job.get("job_id"),
                "status": job.get("status"),
                "blocked_reason": job.get("blocked_reason"),
                "retry_after_seconds": None,
                "budget_remaining_pct": job.get(
                    "budget_remaining_pct",
                    gate_result.budget_remaining_pct,
                ),
                "request_id": get_request_id(request),
                "timestamp": utc_now().isoformat(),
            },
        )

    eta_started = time.perf_counter()
    processing_eta_seconds = await asyncio.to_thread(get_processing_eta, tenant_id)
    eta_ms = (time.perf_counter() - eta_started) * 1000
    _log_add_benchmark_phases(
        gate_ms=gate_ms,
        proxy_ms=proxy_ms,
        queue_ms=queue_ms,
        eta_ms=eta_ms,
        route_ms=(time.perf_counter() - route_started) * 1000,
    )
    processing_status = "delayed" if processing_eta_seconds is not None else "normal"
    response.headers["X-MemoryOS-Processing"] = processing_status
    return MemoryAddResponse(
        job_id=job["job_id"],
        status=job["status"],
        blocked_reason=job.get("blocked_reason"),
        retry_after_seconds=None,
        budget_remaining_pct=job.get(
            "budget_remaining_pct",
            gate_result.budget_remaining_pct,
        ),
        processing_eta_seconds=processing_eta_seconds,
        processing_status=processing_status,
        proposal_ids=[str(item) for item in job.get("proposal_ids", [])],
        request_id=get_request_id(request),
        timestamp=utc_now(),
    )


async def _dispatch_turn_usage(gate: QualityGateService, tenant_id: str, estimated_tokens: int) -> None:
    # Background delivery uses no request DB session and never changes admission/authority.
    dispatcher = gate.budget_governor.dispatch_task
    if dispatcher is None:
        return
    from api.services.budget_governor import INCREMENT_BUDGET_TASK_NAME
    try:
        result = await asyncio.to_thread(dispatcher, INCREMENT_BUDGET_TASK_NAME, [tenant_id, estimated_tokens])
        if result is not None and hasattr(result, "__await__"):
            await result
    except Exception:
        logger.exception("prepared_turn_usage_dispatch_unavailable tenant_id=%s", tenant_id)


@router.post("/prepare-turn", response_model=MemoryPrepareTurnResponse)
async def prepare_memory_turn(
    request: Request, payload: MemoryPrepareTurnRequest, background: BackgroundTasks,
    memory_service: Annotated[MemoryService, Depends(get_memory_service)],
    retriever_service: Annotated[RetrieverService, Depends(get_retriever_service)],
    proxy_user_service: Annotated[ProxyUserService, Depends(get_proxy_user_service)],
    quality_gate_service: Annotated[QualityGateService, Depends(get_quality_gate_service)],
    context_builder: Annotated[ContextBuilder, Depends(get_context_builder)],
    cache_service: Annotated[CacheService, Depends(get_cache_service)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    tenant_id: str = Depends(get_authenticated_tenant_id),
) -> MemoryPrepareTurnResponse:
    if not get_settings().runtime_turn_preparation_enabled or not runtime_enabled(tenant_id):
        raise APIError(status_code=409, code="TURN_409", error="turn_preparation_unavailable")

    def withheld(admission: TurnAdmission) -> MemoryPrepareTurnResponse:
        visibility = MemoryVisibility(state="unavailable")
        context = context_builder.build_guarded([], visibility=visibility,
            format=payload.format, max_tokens=payload.context_max_tokens)
        return MemoryPrepareTurnResponse(admission=admission, data=[], cached=False,
            system_prompt_addition=context.system_prompt_addition, context_token_count=context.token_count,
            memory_visibility=visibility, is_degraded=True, request_id=get_request_id(request), timestamp=utc_now())

    proxy = await proxy_user_service.resolve(tenant_id=tenant_id, external_user_id=payload.external_user_id)
    request.state.proxy_user_id = str(proxy.id)
    messages = payload.transcript()
    # No quality/semantic filtering: registration of a turn is not a memory-value decision.
    gate = await quality_gate_service.check(messages, tenant_id, payload.external_user_id,
        semantic_deduplication=False, turn_admission=True)
    if not gate.passed:
        return withheld(TurnAdmission(state="unavailable" if gate.reason == "internal_error" else "rejected",
                                      reason=gate.reason))
    try:
        identity, existing = await memory_service.prepared_turn_identity(tenant_id=tenant_id,
            proxy_user_id=str(proxy.id), conversation_id=payload.conversation_id,
            turn_id=payload.turn_id, messages=messages)
        job = existing or await memory_service.queue_memory_add(requested_user_id=None,
            authenticated_user_id=None, agent_id=None, messages=messages, metadata={}, idempotency_key=None,
            tenant_id=tenant_id, external_user_id=payload.external_user_id, proxy_user_id=str(proxy.id),
            api_key_id=str(getattr(request.state, "api_key_id", "") or "") or None,
            conversation_id=payload.conversation_id, turn_preparation=identity)
    except PreferenceAdmissionUnavailable:
        await session.rollback()
        return withheld(TurnAdmission(state="unavailable", reason="turn_catalog_unavailable"))
    if job.get("job_id") is None:
        await session.rollback()
        return withheld(TurnAdmission(state="rejected", reason=job.get("blocked_reason") or job["status"]))
    replayed = bool(job.get("turn_preparation_replayed"))
    admission = TurnAdmission(state="replayed" if replayed else "accepted", job_id=job["job_id"])
    if not replayed:
        background.add_task(memory_service.dispatch_prepared_turn, job)
        background.add_task(_dispatch_turn_usage, quality_gate_service, tenant_id, gate.estimated_tokens)
    # This is the existing read/formatter, after admission's commit. No worker/provider wait.
    try:
        result = await retrieve_memories(request, payload.retrieval_request(), retriever_service,
            proxy_user_service, context_builder, cache_service, session, tenant_id)
    except Exception:
        await session.rollback()
        logger.exception("prepared_turn_context_unavailable tenant_id=%s job_id=%s", tenant_id, job["job_id"])
        return withheld(admission)
    return MemoryPrepareTurnResponse(**result.model_dump(), admission=admission)


@router.get("/preference-reviews", response_model=PreferenceReviewListResponse)
async def get_preference_reviews(
    request: Request, external_user_id: str,
    proxy_user_service: Annotated[ProxyUserService, Depends(get_proxy_user_service)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    tenant_id: str = Depends(get_authenticated_tenant_id),
):
    from api.services.preference_confirmation_service import list_reviews
    proxy = await proxy_user_service.find_existing(tenant_id=tenant_id, external_user_id=external_user_id)
    if proxy is not None and proxy.is_blocked:
        raise APIError(status_code=404, code="PCR_404", error="preference_review_not_found")
    data = [] if proxy is None else await session.run_sync(lambda s: list_reviews(s,
        tenant_id=tenant_id, proxy_user_id=str(proxy.id)))
    return PreferenceReviewListResponse(data=data, request_id=get_request_id(request), timestamp=utc_now())


@router.post("/preference-reviews/{review_id}/answer", response_model=PreferenceReviewAnswerResponse)
async def answer_preference_review(
    request: Request, review_id: str, payload: PreferenceReviewAnswerRequest, background: BackgroundTasks,
    proxy_user_service: Annotated[ProxyUserService, Depends(get_proxy_user_service)],
    memory_service: Annotated[MemoryService, Depends(get_memory_service)],
    quality_gate_service: Annotated[QualityGateService, Depends(get_quality_gate_service)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    tenant_id: str = Depends(get_authenticated_tenant_id),
):
    from sqlalchemy.exc import DBAPIError
    from api.services.preference_confirmation_service import answer, confirmation_content
    try:
        uuid.UUID(review_id)
    except ValueError as exc:
        raise APIError(status_code=404, code="PCR_404", error="preference_review_not_found") from exc
    proxy = await proxy_user_service.find_existing(tenant_id=tenant_id, external_user_id=payload.external_user_id)
    if proxy is None or proxy.is_blocked:
        raise APIError(status_code=404, code="PCR_404", error="preference_review_not_found")
    owner = str(proxy.id)
    estimated_tokens = 0
    try:
        embedding = None
        if payload.action == "confirm":
            from api.services.runtime_preference_routing import runtime_enabled
            if not runtime_enabled(tenant_id):
                raise APIError(status_code=409, code="PCR_409", error="preference_confirmation_disabled")
            content = await session.run_sync(lambda s: confirmation_content(s, tenant_id=tenant_id,
                proxy_user_id=owner, review_id=review_id, version=payload.version))
            if content is not None:
                gate = await quality_gate_service.check([{"role":"user", "content":content, "source_kind":"client_assertion"}],
                    tenant_id, payload.external_user_id, semantic_deduplication=False, turn_admission=True)
                if not gate.passed:
                    raise APIError(status_code=409, code="PCR_409", error="preference_confirmation_admission_rejected")
                estimated_tokens = gate.estimated_tokens
                envelope = await memory_service.quota_manager.get_quota_envelope(tenant_id)
                if envelope.mode.value in {"BLOCKED", "PASSTHROUGH"}:
                    raise APIError(status_code=409, code="PCR_409", error="preference_confirmation_budget_unavailable")
                model = await memory_service.embedding_service.get_active_model()
                await session.rollback()  # Detached configuration; no lock/connection across provider I/O.
                embedding = await memory_service.embedding_service.embed(content, tenant_id=tenant_id, model_record=model)
        result = await session.run_sync(lambda s: answer(s, tenant_id=tenant_id, proxy_user_id=owner,
            review_id=review_id, version=payload.version, action=payload.action, embedding=embedding,
            api_key_id=getattr(request.state, "api_key_id", None)))
        await session.commit()
        if not result.replayed:
            RetrieverService.invalidate_local_user_cache(owner)
            background.add_task(_invalidate_preference_review_cache, memory_service, owner)
            if result.action == "confirm":
                background.add_task(_dispatch_turn_usage, quality_gate_service, tenant_id, estimated_tokens)
    except DBAPIError as exc:
        await session.rollback()
        if (getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)) in {"55P03", "40001", "40P01"}:
            raise APIError(status_code=409, code="PCR_409", error="preference_review_busy_retry") from exc
        raise
    except (ValueError, APIError) as exc:
        await session.rollback()
        if isinstance(exc, APIError):
            raise
        raise APIError(status_code=409, code="PCR_409", error="preference_review_source_or_target_changed") from exc
    return PreferenceReviewAnswerResponse(data=result, request_id=get_request_id(request), timestamp=utc_now())


async def _invalidate_preference_review_cache(service, owner):
    try:
        await service._invalidate_retrieval_caches(owner)
    except Exception:
        logger.warning("preference_confirmation_cache_delivery_unavailable owner=%s", owner)


@router.post("/retrieve", response_model=MemoryRetrieveResponse)
async def retrieve_memories(
    request: Request,
    payload: MemoryRetrieveRequest,
    retriever_service: Annotated[RetrieverService, Depends(get_retriever_service)],
    proxy_user_service: Annotated[ProxyUserService, Depends(get_proxy_user_service)],
    context_builder: Annotated[ContextBuilder, Depends(get_context_builder)],
    cache_service: Annotated[CacheService, Depends(get_cache_service)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    tenant_id: str = Depends(get_authenticated_tenant_id),
) -> MemoryRetrieveResponse:
    """Retrieve semantically relevant memories for a query.

    Parameters: external_user_id, natural language query, optional limit, category filters, agent filter, and context format.
    Responses: ranked memory results, cache flag, and a prompt-ready memory context section.
    """
    route_started = time.perf_counter()
    proxy_started = time.perf_counter()
    if payload.preference_context is not None and not get_settings().explicit_preference_claims_enabled:
        raise APIError(status_code=409, code="PREF_409", error="explicit_preferences_unavailable")
    proxy_user = await proxy_user_service.resolve(
        tenant_id=tenant_id,
        external_user_id=payload.external_user_id,
    )
    proxy_ms = (time.perf_counter() - proxy_started) * 1000
    request.state.proxy_user_id = str(proxy_user.id)
    retrieval_started = time.perf_counter()
    results = await retriever_service.retrieve(
        query=payload.query,
        external_user_id=payload.external_user_id,
        proxy_user_id=str(proxy_user.id),
        limit=payload.limit,
        categories=list(payload.categories),
        agent_id=payload.agent_id,
        tenant_id=tenant_id,
        time_filter_days=payload.time_filter_days,
        as_of=payload.as_of,
        quota_mode=getattr(getattr(request.state, "quota_envelope", None), "mode", None)
        or getattr(request.state, "quota_mode", None),
        **({"preference_context": payload.preference_context} if payload.preference_context is not None else {}),
    )
    retrieval_ms = (time.perf_counter() - retrieval_started) * 1000
    benchmark_cpu_timing = postgres_benchmark_enabled()
    context_started = time.perf_counter()
    context_process_cpu_started = time.process_time() if benchmark_cpu_timing else 0.0
    context_thread_cpu_started = time.thread_time() if benchmark_cpu_timing else 0.0
    data = [
        MemorySearchResult(
            id=result.id,
            content=result.content,
            category=result.category,
            importance_score=result.importance_score,
            last_accessed=datetime.fromisoformat(result.last_accessed_at) if result.last_accessed_at else None,
            relevance_score=result.final_score,
            context_snippet=context_builder.build_context([result], format=payload.format, max_tokens=120),
            source_event_id=result.source_event_id,
            provenance=result.provenance,
        )
        for result in results
    ]
    memory_visibility = getattr(retriever_service, "last_memory_visibility", None)
    scope_request = getattr(retriever_service, "last_preference_scope_request", None)
    read_context = payload.preference_context or getattr(retriever_service, "last_discovered_preference_context", None)
    preference_decisions = (list(getattr(retriever_service, "last_preference_decisions", []) or [])
                           if read_context is not None else [])
    context = (context_builder.build_guarded(results, visibility=memory_visibility,
        format=payload.format, max_tokens=payload.context_max_tokens) if memory_visibility is not None
        else context_builder.build_scope_required(results, request=scope_request,
            format=payload.format, max_tokens=payload.context_max_tokens) if scope_request is not None
        else context_builder.build_choice_unresolved(results, decisions=preference_decisions,
            format=payload.format, max_tokens=payload.context_max_tokens) if preference_decisions
        else context_builder.build(results, format=payload.format, max_tokens=payload.context_max_tokens))
    system_prompt_addition = context.system_prompt_addition
    context_token_count = context.token_count
    context_ms = (time.perf_counter() - context_started) * 1000
    context_process_cpu_ms = (
        (time.process_time() - context_process_cpu_started) * 1000 if benchmark_cpu_timing else 0.0
    )
    context_thread_cpu_ms = (
        (time.thread_time() - context_thread_cpu_started) * 1000 if benchmark_cpu_timing else 0.0
    )
    domain_started = time.perf_counter()
    domain_schema_name = await _tenant_domain_schema(session, tenant_id)
    domain_schema = get_domain_schema(domain_schema_name)
    if domain_schema is not None and read_context is None and scope_request is None and memory_visibility is None:
        domain_prompt, domain_token_count = await domain_schema.build_retrieve_context(
            session=session,
            cache_service=cache_service,
            proxy_user_id=str(proxy_user.id),
            tenant_id=tenant_id,
            query=payload.query,
            max_tokens=min(600, payload.context_max_tokens),
        )
        if domain_prompt:
            system_prompt_addition = (
                domain_prompt
                + ("\n\n" + system_prompt_addition if system_prompt_addition else "")
            )
            context_token_count += domain_token_count
    domain_ms = (time.perf_counter() - domain_started) * 1000
    clarification_started = time.perf_counter()
    clarification = await _pop_next_clarification(
        session=session,
        proxy_user_id=str(proxy_user.id),
    ) if read_context is None and scope_request is None and memory_visibility is None else None
    clarification_question = clarification.question if clarification is not None else None
    if preference_decisions:
        clarification_question = "A current preference choice is unresolved. Please state which value should be current and where it applies."
    if scope_request is not None:
        clarification_question = "Which application/project scope applies to these preferences? Please choose a supplied scope; no default has been selected."
    clarification_ms = (time.perf_counter() - clarification_started) * 1000
    # A partial unavailable hold must not hide its existing recovery path.
    # Reviews remain separately owner/version-checked response cards; they are
    # never appended to the guarded model context or treated as current facts.
    discover_source_reviews = memory_visibility is None or (
        memory_visibility.state == "unavailable" and memory_visibility.scope == "affected_context"
    )
    source_reviews = await list_source_reviews(
        session, tenant_id=tenant_id, proxy_user_id=str(proxy_user.id),
        **({"preference_context": read_context,
            **({"include_unscoped": True} if payload.preference_context is None else {})}
           if read_context is not None else {}),
    ) if payload.as_of is None and discover_source_reviews else []
    retrieval_id = None
    preference_reviews = []
    if payload.as_of is None:
        from api.services.preference_confirmation_service import list_reviews
        preference_reviews = await session.run_sync(lambda s: list_reviews(s, tenant_id=tenant_id,
            proxy_user_id=str(proxy_user.id), context=read_context))
        if preference_reviews:
            clarification_question = preference_reviews[0].question
    feedback_started = time.perf_counter()
    try:
        retrieval_event = await RetrievalFeedbackService(session=session).log_retrieval(
            tenant_id=tenant_id,
            proxy_user_id=str(proxy_user.id),
            external_user_id=payload.external_user_id,
            query=payload.query,
            categories=[str(category.value if hasattr(category, "value") else category) for category in payload.categories],
            agent_id=payload.agent_id,
            retrieved_memory_ids=[result.id for result in results],
            result_count=len(results),
            top_relevance_score=float(results[0].final_score) if results else None,
            included_in_prompt=bool(system_prompt_addition),
            cache_hit=bool(retriever_service.last_cache_hit),
            quota_mode=getattr(retriever_service, "last_quota_mode", None),
            is_degraded=bool(getattr(retriever_service, "last_is_degraded", False)),
            metadata={"request_id": get_request_id(request)},
        )
        retrieval_id = str(retrieval_event.id)
    except Exception as exc:
        logger.warning("retrieval feedback logging failed: %s", exc)
    feedback_ms = (time.perf_counter() - feedback_started) * 1000

    if postgres_benchmark_enabled():
        logger.warning(json.dumps({
            "event": "memory_retrieve_benchmark_phases",
            "historical": payload.as_of is not None,
            "proxy_ms": round(proxy_ms, 2),
            "retrieval_ms": round(retrieval_ms, 2),
            "context_ms": round(context_ms, 2),
            "context_process_cpu_ms": round(context_process_cpu_ms, 2),
            "context_thread_cpu_ms": round(context_thread_cpu_ms, 2),
            "domain_ms": round(domain_ms, 2),
            "clarification_ms": round(clarification_ms, 2),
            "feedback_ms": round(feedback_ms, 2),
            "route_ms": round((time.perf_counter() - route_started) * 1000, 2),
        }, sort_keys=True))

    return MemoryRetrieveResponse(
        retrieval_id=retrieval_id,
        data=data,
        cached=bool(retriever_service.last_cache_hit),
        system_prompt_addition=system_prompt_addition,
        context_token_count=context_token_count,
        clarification_question=clarification_question,
        clarification=clarification,
        source_reviews=source_reviews,
        preference_reviews=preference_reviews,
        preference_decisions=preference_decisions,
        memory_visibility=memory_visibility,
        preference_scope_request=scope_request,
        quota_mode=getattr(retriever_service, "last_quota_mode", None),
        is_degraded=bool(getattr(retriever_service, "last_is_degraded", False)),
        is_passthrough=getattr(retriever_service, "last_quota_mode", None) == QuotaMode.passthrough.value,
        request_id=get_request_id(request),
        timestamp=utc_now(),
    )


@router.post("/source-reviews/{review_id}/answer", response_model=MemorySourceReviewAnswerResponse)
async def answer_source_review(
    request: Request,
    review_id: str,
    payload: MemorySourceReviewAnswerRequest,
    proxy_user_service: Annotated[ProxyUserService, Depends(get_proxy_user_service)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    tenant_id: str = Depends(get_authenticated_tenant_id),
) -> MemorySourceReviewAnswerResponse:
    """Close a review, or request normal ingestion; never activate source text."""
    try:
        parsed_id = uuid.UUID(review_id)
    except ValueError as exc:
        raise APIError(status_code=404, code="REV_404", error="source_review_not_found") from exc
    proxy = await proxy_user_service.find_existing(
        tenant_id=tenant_id, external_user_id=payload.external_user_id,
    )
    if proxy is None or getattr(proxy, "is_blocked", False) is True:
        raise APIError(status_code=404, code="REV_404", error="source_review_not_found")
    candidate = (await session.execute(select(PendingExtractionCandidate).where(
        PendingExtractionCandidate.id == parsed_id,
        PendingExtractionCandidate.tenant_id == uuid.UUID(tenant_id),
        PendingExtractionCandidate.proxy_user_id == proxy.id,
    ).with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
    intent = intent_for(candidate) if candidate is not None else None
    if intent is None:
        raise APIError(status_code=404, code="REV_404", error="source_review_not_found")
    target = None
    choice_claim = None
    if intent.get("target_memory_id"):
        from sqlalchemy.exc import DBAPIError
        try:
            from api.services.preference_claim_service import preference_review_claim
            choice_claim = await preference_review_claim(session, candidate)
            if choice_claim is not None and not get_settings().explicit_preference_claims_enabled:
                raise APIError(status_code=409, code="PREF_409", error="explicit_preferences_unavailable")
            # Workers lock target then candidate. Do not wait in the reverse
            # order while answering a review; fail with a retryable conflict.
            target = (await session.execute(select(Memory).where(
                Memory.id == uuid.UUID(intent["target_memory_id"]),
                Memory.proxy_user_id == proxy.id,
            ).with_for_update(nowait=True).execution_options(populate_existing=True))).scalar_one_or_none()
        except DBAPIError as exc:
            if (getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)) == "55P03":
                raise APIError(status_code=409, code="REV_409", error="source_review_target_busy_retry") from exc
            raise
    view = view_review(candidate, target, now=utc_now())
    if view is None or view.version != payload.version:
        raise APIError(status_code=409, code="REV_409", error="source_review_stale_or_closed")
    if payload.action not in view.actions:
        raise APIError(status_code=422, code="REV_422", error="source_review_action_unavailable")
    resolved = payload.action != "restate"
    if resolved:
        if payload.action == "keep_current" and choice_claim is not None:
            from api.services.preference_claim_service import reaffirm_review_choice
            if not reaffirm_review_choice(candidate, target, choice_claim):
                raise APIError(status_code=409, code="REV_409", error="source_review_stale_or_closed")
            session.add(AuditLog(
                id=uuid.uuid4(), user_id=target.user_id, proxy_user_id=proxy.id,
                action=AuditAction.updated, memory_id=target.id,
                old_value={"preference_choice": "unresolved"},
                new_value={"preference_choice": "current", "review_id": review_id},
            ))
        # Dismiss a pending interpretation, not a stored memory. Keep-current
        # does not increase authority or reactivate any previously archived row.
        candidate.status = "dismissed"
        candidate.updated_at = utc_now()
        candidate.metadata_json = {
            **dict(candidate.metadata_json or {}),
            "source_review_resolution": {
                "action": payload.action, "version": payload.version,
                "resolved_at": utc_now().isoformat(),
            },
        }
        await session.commit()
    return MemorySourceReviewAnswerResponse(
        data=MemorySourceReviewAnswerData(
            review_id=review_id, resolved=resolved, action=payload.action,
            next_step="add_memory" if not resolved else None,
        ), request_id=get_request_id(request), timestamp=utc_now(),
    )


@router.post("/retrieval-feedback", response_model=RetrievalFeedbackResponse)
async def record_retrieval_feedback(
    request: Request,
    payload: RetrievalFeedbackRequest,
    memory_service: Annotated[MemoryService, Depends(get_memory_service)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    tenant_id: str = Depends(get_authenticated_tenant_id),
) -> RetrievalFeedbackResponse:
    """Record whether a retrieved memory helped, was ignored, or was corrected by the user."""
    if payload.outcome == "user_corrected" and not payload.correction:
        raise APIError(
            status_code=422,
            code="REQ_422",
            error="correction_required_for_user_corrected",
        )

    feedback = await RetrievalFeedbackService(session=session).record_feedback(
        tenant_id=tenant_id,
        retrieval_id=str(payload.retrieval_id),
        outcome=payload.outcome,
        used_memory_ids=[str(memory_id) for memory_id in payload.used_memory_ids],
        correction=payload.correction,
        agent_confidence=payload.agent_confidence,
        metadata=payload.metadata,
        memory_service=memory_service,
        api_key_id=str(getattr(request.state, "api_key_id", "") or "") or None,
    )
    return RetrievalFeedbackResponse(
        data=RetrievalFeedbackData(
            feedback_id=str(feedback.id),
            retrieval_id=str(feedback.retrieval_event_id),
            outcome=feedback.outcome,
            correction_job_id=str(feedback.correction_job_id) if feedback.correction_job_id else None,
        ),
        request_id=get_request_id(request),
        timestamp=utc_now(),
    )


@router.post(
    "/clarifications/{clarification_id}/answer",
    response_model=MemoryClarificationAnswerResponse,
)
async def answer_memory_clarification(
    request: Request,
    clarification_id: str,
    payload: MemoryClarificationAnswerRequest,
    proxy_user_service: Annotated[ProxyUserService, Depends(get_proxy_user_service)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    tenant_id: str = Depends(get_authenticated_tenant_id),
) -> MemoryClarificationAnswerResponse:
    """Resolve a user-session conflict from the customer's existing chat flow."""
    try:
        parsed_id = uuid.UUID(clarification_id)
    except ValueError as exc:
        raise APIError(status_code=404, code="CLR_404", error="clarification_not_found") from exc

    proxy_user = await proxy_user_service.find_existing(
        tenant_id=tenant_id,
        external_user_id=payload.external_user_id,
    )
    if proxy_user is None:
        raise APIError(status_code=404, code="CLR_404", error="clarification_not_found")
    clarification = (
        await session.execute(
            select(ClarificationQueue)
            .where(
                ClarificationQueue.id == parsed_id,
                ClarificationQueue.tenant_id == uuid.UUID(str(tenant_id)),
                ClarificationQueue.proxy_user_id == proxy_user.id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if clarification is None:
        raise APIError(status_code=404, code="CLR_404", error="clarification_not_found")
    if clarification.expires_at <= utc_now():
        clarification.status = ClarificationQueueStatus.expired
        await session.commit()
        raise APIError(status_code=409, code="CLR_409", error="clarification_expired")
    if clarification.status == ClarificationQueueStatus.resolved:
        raise APIError(status_code=409, code="CLR_409", error="clarification_already_resolved")
    if clarification.status == ClarificationQueueStatus.expired:
        raise APIError(status_code=409, code="CLR_409", error="clarification_expired")

    conflict: CrossUserConflict | None = None
    if clarification.conflict_id is not None:
        conflict = (
            await session.execute(
                select(CrossUserConflict)
                .options(
                    selectinload(CrossUserConflict.user_a_memory),
                    selectinload(CrossUserConflict.user_b_memory),
                )
                .where(
                    CrossUserConflict.id == clarification.conflict_id,
                    CrossUserConflict.tenant_id == uuid.UUID(str(tenant_id)),
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if conflict is None:
            raise APIError(status_code=404, code="CLR_404", error="clarification_not_found")
        if conflict.status in {
            CrossUserConflictStatus.resolved,
            CrossUserConflictStatus.ignored,
        }:
            raise APIError(status_code=409, code="CLR_409", error="clarification_already_resolved")
        if conflict.resolution_path != "user_session":
            raise APIError(status_code=400, code="CLR_400", error="conflict_not_user_session")

        reason = payload.free_text or {
            "A": "User confirmed memory A in the customer chat.",
            "B": "User confirmed memory B in the customer chat.",
            "both": "User confirmed both memories in the customer chat.",
            "neither": "User rejected both memories in the customer chat.",
        }[payload.answer]
        try:
            await apply_conflict_selection(
                session,
                conflict=conflict,
                selection=payload.answer,
                changed_by="user",
                reason=reason,
            )
        except ValueError as exc:
            raise APIError(status_code=400, code="CLR_400", error=str(exc)) from exc
        conflict.status = (
            CrossUserConflictStatus.ignored
            if payload.answer == "neither"
            else CrossUserConflictStatus.resolved
        )
        conflict.resolved_at = datetime.now(UTC)
        conflict.resolved_by = "user_session"
        conflict.resolution = "both_valid" if payload.answer == "both" else payload.answer
        conflict.resolution_reason = reason
        conflict.requires_attention = False

    clarification.status = ClarificationQueueStatus.resolved
    await session.commit()
    return MemoryClarificationAnswerResponse(
        data=MemoryClarificationAnswerData(
            resolved=True,
            clarification_id=str(clarification.id),
            conflict_id=str(conflict.id) if conflict is not None else None,
            resolution=payload.answer,
        ),
        request_id=get_request_id(request),
        timestamp=utc_now(),
    )


@router.get("/edtech-profile", response_model=EdTechProfileResponse)
async def get_edtech_profile(
    request: Request,
    proxy_user_service: Annotated[ProxyUserService, Depends(get_proxy_user_service)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    tenant_id: str = Depends(get_authenticated_tenant_id),
    external_user_id: str = Query(min_length=1),
) -> EdTechProfileResponse:
    proxy_user = await proxy_user_service.resolve(
        tenant_id=tenant_id,
        external_user_id=external_user_id,
    )
    memory = (
        await session.execute(
            select(EdTechMemory).where(
                EdTechMemory.proxy_user_id == proxy_user.id,
                EdTechMemory.tenant_id == uuid.UUID(str(tenant_id)),
            )
        )
    ).scalar_one_or_none()
    return EdTechProfileResponse(
        data=_edtech_memory_to_view(memory) if memory is not None else None,
        request_id=get_request_id(request),
        timestamp=utc_now(),
    )


async def _pop_next_clarification(
    *,
    session: AsyncSession,
    proxy_user_id: str,
) -> MemoryClarificationData | None:
    result = await session.execute(
        select(ClarificationQueue)
        .options(
            selectinload(ClarificationQueue.conflict).selectinload(
                CrossUserConflict.user_a_memory
            ),
            selectinload(ClarificationQueue.conflict).selectinload(
                CrossUserConflict.user_b_memory
            ),
        )
        .outerjoin(
            CrossUserConflict,
            ClarificationQueue.conflict_id == CrossUserConflict.id,
        )
        .where(
            ClarificationQueue.proxy_user_id == proxy_user_id,
            or_(
                ClarificationQueue.conflict_id.is_(None),
                CrossUserConflict.resolution_path == "user_session",
            ),
            ClarificationQueue.status == ClarificationQueueStatus.pending,
            ClarificationQueue.trigger_on == "next_session",
            ClarificationQueue.expires_at > utc_now(),
        )
        .order_by(ClarificationQueue.created_at.asc())
        .limit(1)
    )
    scalar_one_or_none = getattr(result, "scalar_one_or_none", None)
    if not callable(scalar_one_or_none):
        return None
    clarification = scalar_one_or_none()
    if clarification is None:
        return None

    clarification.status = ClarificationQueueStatus.triggered
    await session.commit()
    conflict = clarification.conflict
    options: list[MemoryClarificationOption] = []
    if conflict is not None:
        options.extend(
            [
                MemoryClarificationOption(
                    answer="A",
                    label=conflict.entity_value_a,
                    memory_id=str(conflict.user_a_memory_id)
                    if conflict.user_a_memory_id
                    else None,
                ),
                MemoryClarificationOption(
                    answer="B",
                    label=conflict.entity_value_b,
                    memory_id=str(conflict.user_b_memory_id)
                    if conflict.user_b_memory_id
                    else None,
                ),
                MemoryClarificationOption(answer="both", label="Both are still correct"),
                MemoryClarificationOption(answer="neither", label="Neither is correct"),
            ]
        )
    question = f"Quick check: {clarification.question_context}. Has anything changed?"
    return MemoryClarificationData(
        id=str(clarification.id),
        conflict_id=str(clarification.conflict_id) if clarification.conflict_id else None,
        question=question,
        options=options,
        expires_at=clarification.expires_at,
    )


async def _pop_next_clarification_question(
    *,
    session: AsyncSession,
    proxy_user_id: str,
) -> str | None:
    """Backward-compatible helper for callers that only need display text."""
    clarification = await _pop_next_clarification(
        session=session,
        proxy_user_id=proxy_user_id,
    )
    return clarification.question if clarification is not None else None


@router.get("/{memory_id}/history")
async def get_memory_history(
    request: Request,
    memory_id: str,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    tenant_id: str = Depends(get_authenticated_tenant_id),
) -> dict[str, object]:
    """Fetch append-only version history for a tenant-owned memory."""
    try:
        versions = await VersionService(session).get_history(memory_id=memory_id, tenant_id=tenant_id)
    except PermissionError as exc:
        raise APIError(
            status_code=404,
            code="MEM_404",
            error="memory_not_found",
            details={"memory_id": memory_id},
        ) from exc

    return {
        "data": [
            {
                "version_number": version.version_number,
                "content": version.content,
                "change_type": version.change_type,
                "change_reason": version.change_reason,
                "created_at": version.created_at,
            }
            for version in versions
        ],
        "request_id": get_request_id(request),
        "timestamp": utc_now(),
    }


@router.get("/{memory_id}", response_model=MemoryGetResponse)
async def get_memory(
    request: Request,
    memory_id: str,
    memory_service: Annotated[MemoryService, Depends(get_memory_service)],
) -> MemoryGetResponse:
    """Fetch a single memory by id.

    Parameters: memory id from the path.
    Responses: a single memory record with metadata and history pointers.
    """
    tenant_id, authenticated_user_id = _memory_scope(request)
    memory = await memory_service.get_memory(
        authenticated_user_id=authenticated_user_id,
        memory_id=memory_id,
        tenant_id=tenant_id,
    )
    return MemoryGetResponse(
        data=_memory_to_data(memory),
        request_id=get_request_id(request),
        timestamp=utc_now(),
    )


@router.patch("/{memory_id}", response_model=MemoryMutationResponse)
async def update_memory(
    request: Request,
    memory_id: str,
    payload: MemoryUpdateRequest,
    memory_service: Annotated[MemoryService, Depends(get_memory_service)],
) -> MemoryMutationResponse:
    """Update memory content or importance.

    Parameters: memory id and optional content, importance_score, or archive state updates.
    Responses: the updated memory envelope.
    """
    tenant_id, authenticated_user_id = _memory_scope(request)
    memory = await memory_service.update_memory(
        authenticated_user_id=authenticated_user_id,
        memory_id=memory_id,
        content=payload.content,
        importance_score=payload.importance_score,
        is_archived=payload.is_archived,
        tenant_id=tenant_id,
    )
    return MemoryMutationResponse(
        data=_memory_to_data(memory),
        request_id=get_request_id(request),
        timestamp=utc_now(),
    )


@router.delete("/{memory_id}", response_model=MemoryDeleteResponse)
async def delete_memory(
    request: Request,
    memory_id: str,
    memory_service: Annotated[MemoryService, Depends(get_memory_service)],
    hard_delete: bool = Query(default=False, description="Permanently delete instead of archiving."),
) -> MemoryDeleteResponse:
    """Delete or archive a memory.

    Parameters: memory id and optional hard_delete query flag.
    Responses: deletion status wrapped in the standard envelope.
    """
    tenant_id, authenticated_user_id = _memory_scope(request)
    deleted = await memory_service.delete_memory(
        authenticated_user_id=authenticated_user_id,
        memory_id=memory_id,
        hard_delete=hard_delete,
        tenant_id=tenant_id,
    )
    return MemoryDeleteResponse(
        data=MemoryDeleteData(deleted=deleted),
        request_id=get_request_id(request),
        timestamp=utc_now(),
    )


@router.get("/jobs/{job_id}", response_model=MemoryJobStatusResponse)
async def get_memory_job_status(
    request: Request,
    job_id: uuid.UUID,
    memory_service: Annotated[MemoryService, Depends(get_memory_service)],
) -> MemoryJobStatusResponse:
    """Fetch the status of an extraction job.

    Parameters: job id from the path.
    Responses: job id, current status, and number of memories created so far.
    """
    authenticated_user_id = getattr(request.state, "user_id", None)
    tenant_id = getattr(request.state, "tenant_id", None)
    if not authenticated_user_id and not tenant_id:
        authenticated_user_id = get_authenticated_user_id(request)
    job = await memory_service.get_job_status(job_id=str(job_id))
    # A tenant-scoped caller may learn a job only when the authoritative job
    # record explicitly names that same tenant. Treat missing ownership (for
    # example, a legacy or malformed cache entry) as not found.
    if tenant_id and str(job.get("tenant_id") or "") != str(tenant_id):
        raise APIError(status_code=404, code="JOB_404", error="job_not_found")
    await memory_service.check_job_owner_access(job)
    return MemoryJobStatusResponse(
        data=MemoryJobStatusData(
            job_id=job["job_id"],
            status=job["status"],
            memories_created=int(job.get("memories_created", 0)),
            pending_candidates_buffered=int(job.get("pending_candidates_buffered", 0) or 0),
            pending_candidates_promoted=int(job.get("pending_candidates_promoted", 0) or 0),
            attempts=int(job.get("attempts", 0)),
            created_at=datetime.fromisoformat(job["created_at"]) if job.get("created_at") else None,
            processing_started_at=datetime.fromisoformat(job["processing_started_at"])
            if job.get("processing_started_at")
            else None,
            queue_name=job.get("queue_name"),
            error=job.get("error"),
            error_summary=job.get("error_summary"),
            queued_at=datetime.fromisoformat(job["queued_at"]) if job.get("queued_at") else None,
            started_at=datetime.fromisoformat(job["started_at"]) if job.get("started_at") else None,
            completed_at=datetime.fromisoformat(job["completed_at"]) if job.get("completed_at") else None,
            dead_lettered_at=datetime.fromisoformat(job["dead_lettered_at"]) if job.get("dead_lettered_at") else None,
            extraction_metadata=job.get("extraction_metadata") or {},
            proposal_ids=[str(item) for item in job.get("proposal_ids", [])],
            created_memory_ids=[str(item) for item in job.get("result_memory_ids", [])],
            operational_metrics={
                str(key): int(value)
                for key, value in (job.get("operational_metrics") or {}).items()
                if isinstance(value, int | float)
            },
        ),
        request_id=get_request_id(request),
        timestamp=utc_now(),
    )
