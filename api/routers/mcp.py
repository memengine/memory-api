from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from api.db.cache import CacheService
from api.db.models import (
    ClarificationQueue,
    ClarificationQueueStatus,
    CrossUserConflict,
    CrossUserConflictStatus,
    Memory,
)
from api.dependencies import (
    DbSession,
    get_cache_service,
    get_context_builder,
    get_memory_service,
    get_proxy_user_service,
    get_quality_gate_service,
    get_retriever_service,
    require_memory_passport_enabled,
)
from api.errors import APIError
from api.routers.common import get_request_id, utc_now
from api.routers.memories import (
    _memory_to_data,
    add_memories,
    answer_source_review,
    retrieve_memories,
)
from api.schemas.requests import (
    ConversationMessageRequest,
    MemoryAddRequest,
    MemoryRetrieveRequest,
    MemorySourceReviewAnswerRequest,
    MemorySourceReviewDecision,
)
from api.schemas.preferences import PreferenceClaimRequest, PreferenceReadContext
from api.schemas.responses import (
    MemoryAddResponse,
    MemoryDeleteData,
    MemoryDeleteResponse,
    MemoryMutationResponse,
    MemoryRetrieveResponse,
    MemorySourceReviewAnswerResponse,
)
from api.services.conflict_resolution_service import apply_conflict_selection
from api.services.context_builder import ContextBuilder
from api.services.global_agent_service import GlobalAgentService
from api.services.mcp_universal_capability_service import issue_universal_mcp_capability
from api.services.memory_service import MemoryService
from api.services.proxy_user_service import ProxyUserService
from api.services.quality_gate import QualityGateService
from api.services.retriever import RetrieverService
from api.services.uui_service import UUIService

router = APIRouter(prefix="/v1/mcp", tags=["mcp"])

_MCP_MEMORY_LIST_MAX_ITEMS = 10
_MCP_MEMORY_PREVIEW_MAX_CHARS = 240
_MCP_MEMORY_EXPLANATION_MAX_CHARS = 2_000
_MCP_MEMORY_LIST_MAX_BYTES = 7_000
_MCP_PROVENANCE_STRING_MAX_CHARS = 160


class TenantMCPRememberRequest(BaseModel):
    """Conversation content to remember for the authenticated MCP caller."""

    model_config = ConfigDict(extra="forbid")

    messages: list[ConversationMessageRequest] = Field(min_length=1, max_length=64)
    conversation_id: str | None = Field(default=None, min_length=1, max_length=255)
    preference_claims: list[PreferenceClaimRequest] | None = Field(default=None, min_length=1, max_length=16)

    @model_validator(mode="after")
    def validate_declarations(self):
        if self.preference_claims is not None:
            MemoryAddRequest(external_user_id="validated-mcp-caller", messages=self.messages,
                preference_claims=self.preference_claims)
        return self


class TenantMCPContextRequest(BaseModel):
    """A contextual query for the authenticated MCP caller."""

    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1)
    limit: int = Field(default=10, ge=1, le=50)
    categories: list[str] = Field(default_factory=list)
    format: str = "bullets"
    context_max_tokens: int = Field(default=500, ge=50, le=4000)
    preference_context: PreferenceReadContext | None = None


class TenantMCPSourceReviewAnswerRequest(MemorySourceReviewDecision):
    """A decision on a versioned review belonging to the authenticated caller."""

    model_config = ConfigDict(extra="forbid")


class TenantMCPSessionContextRequest(BaseModel):
    """Compact bootstrap context for an authenticated MCP chat session."""

    context_max_tokens: int = Field(default=180, ge=50, le=400)


class TenantMCPCorrectMemoryRequest(BaseModel):
    content: str = Field(min_length=1, max_length=4000)


class TenantMCPClarificationAnswerRequest(BaseModel):
    answer: str = Field(pattern="^(A|B|both|neither)$")
    reason: str | None = Field(default=None, max_length=1000)


class TenantMCPClarificationItem(BaseModel):
    id: UUID
    question_context: str
    value_a: str
    value_b: str
    entity_type: str
    created_at: datetime | None = None
    expires_at: datetime | None = None
    status: str


class TenantMCPClarificationListData(BaseModel):
    clarifications: list[TenantMCPClarificationItem]


class TenantMCPClarificationListResponse(BaseModel):
    data: TenantMCPClarificationListData
    request_id: str
    timestamp: datetime


class TenantMCPClarificationAnswerData(BaseModel):
    resolved: bool
    clarification_id: UUID


class TenantMCPClarificationAnswerResponse(BaseModel):
    data: TenantMCPClarificationAnswerData
    request_id: str
    timestamp: datetime


class McpProvenanceSummary(BaseModel):
    """Bounded provenance facts safe to present in an MCP tool result."""

    attestation: str | None = None
    authority_priority: int | None = None
    external_conversation_id: str | None = None
    source_event_id: str | None = None
    service: str | None = None
    writer_id: str | None = None
    observed_at: str | None = None
    received_at: str | None = None


class McpMemorySummary(BaseModel):
    id: str
    category: str
    created_at: datetime | None = None
    updated_at: datetime | None = None
    is_archived: bool = False
    content_preview: str
    content_truncated: bool = False
    provenance_summary: McpProvenanceSummary | None = None


class McpMemoryPagination(BaseModel):
    next_cursor: str | None = None
    limit: int
    total: int


class McpMemorySummaryListResponse(BaseModel):
    data: list[McpMemorySummary]
    pagination: McpMemoryPagination
    request_id: str
    timestamp: datetime


class McpMemoryExplanation(BaseModel):
    id: str
    category: str
    content: str
    content_truncated: bool = False
    importance_score: float
    confidence_score: float
    created_at: datetime | None = None
    updated_at: datetime | None = None
    is_archived: bool = False
    provenance_summary: McpProvenanceSummary | None = None


class McpMemoryExplanationResponse(BaseModel):
    data: McpMemoryExplanation
    request_id: str
    timestamp: datetime


class McpMemoryJobStatusData(BaseModel):
    job_id: str
    status: str
    memories_created: int = 0
    result_memory_ids: list[str] = Field(default_factory=list, max_length=_MCP_MEMORY_LIST_MAX_ITEMS)
    result_memory_ids_truncated: bool = False
    pending_candidates_buffered: int = 0
    pending_candidates_promoted: int = 0
    attempts: int = 0
    created_at: datetime | None = None
    processing_started_at: datetime | None = None
    queued_at: datetime | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    error: str | None = None
    error_summary: str | None = None


class McpMemoryJobStatusResponse(BaseModel):
    data: McpMemoryJobStatusData
    request_id: str
    timestamp: datetime


_SESSION_CONTEXT_QUERY = (
    "Stable user preferences, long-lived working style, active goals, important decisions, "
    "and unresolved clarifications relevant across an assistant chat session."
)
_SESSION_CONTEXT_LIMIT = 6


def _bounded_text(value: object, *, max_chars: int) -> tuple[str, bool]:
    text = str(value or "")
    if len(text) <= max_chars:
        return text, False
    return f"{text[:max_chars]}…", True


def _bounded_provenance_summary(memory: Memory) -> McpProvenanceSummary | None:
    provenance = dict((memory.metadata_json or {}).get("provenance") or {})
    if not provenance:
        return None

    def text_value(name: str) -> str | None:
        value = provenance.get(name)
        if value is None:
            return None
        return _bounded_text(value, max_chars=_MCP_PROVENANCE_STRING_MAX_CHARS)[0]

    authority_priority = provenance.get("authority_priority")
    return McpProvenanceSummary(
        attestation=text_value("attestation"),
        authority_priority=(
            int(authority_priority)
            if isinstance(authority_priority, int | float | str)
            and str(authority_priority).lstrip("-").isdigit()
            else None
        ),
        external_conversation_id=text_value("external_conversation_id"),
        source_event_id=text_value("source_event_id"),
        service=text_value("service"),
        writer_id=text_value("writer_id"),
        observed_at=text_value("observed_at"),
        received_at=text_value("received_at"),
    )


def _mcp_memory_summary(memory: Memory) -> McpMemorySummary:
    preview, truncated = _bounded_text(memory.content, max_chars=_MCP_MEMORY_PREVIEW_MAX_CHARS)
    return McpMemorySummary(
        id=str(memory.id),
        category=memory.category.value,
        created_at=memory.created_at,
        updated_at=memory.updated_at,
        is_archived=bool(memory.is_archived),
        content_preview=preview,
        content_truncated=truncated,
        provenance_summary=_bounded_provenance_summary(memory),
    )


def _mcp_memory_explanation(memory: Memory) -> McpMemoryExplanation:
    content, truncated = _bounded_text(memory.content, max_chars=_MCP_MEMORY_EXPLANATION_MAX_CHARS)
    return McpMemoryExplanation(
        id=str(memory.id),
        category=memory.category.value,
        content=content,
        content_truncated=truncated,
        importance_score=float(memory.importance_score),
        confidence_score=float(memory.confidence_score),
        created_at=memory.created_at,
        updated_at=memory.updated_at,
        is_archived=bool(memory.is_archived),
        source_conversation_id=str(memory.source_conversation_id) if memory.source_conversation_id else None,
        source_event_id=str(memory.source_event_id) if memory.source_event_id else None,
        provenance_summary=_bounded_provenance_summary(memory),
    )


def _public_tenant_mcp_external_user_id(request: Request) -> str:
    """Return a stable self-only profile identity for a verified public MCP caller.

    The identity is derived server-side from the authenticated Clerk subject and
    tenant.  Public MCP callers must never supply an external user ID, which
    prevents one organisation member from selecting another member's profile.
    """
    if request.headers.get("x-memoryos-mcp-client", "").strip().lower() != "public-v1":
        raise APIError(status_code=403, code="MCP_403", error="public_mcp_marker_required")
    tenant_id = str(getattr(request.state, "tenant_id", "") or "").strip()
    clerk_subject = str(getattr(request.state, "user_id", "") or "").strip()
    if not tenant_id or not clerk_subject:
        raise APIError(status_code=401, code="AUTH_001", error="unauthorized")
    digest = hashlib.sha256(f"memoryos-mcp-profile:v1:{tenant_id}:{clerk_subject}".encode()).hexdigest()
    return f"mcp:{digest}"


def _is_self_scoped_public_clarification(
    clarification: ClarificationQueue,
    *,
    proxy_user_id: object,
) -> bool:
    """Allow public resolution only for a contradiction inside one profile.

    ``user_session`` is a routing hint, not sufficient authorization: an
    incorrectly routed cross-profile conflict must never disclose its values
    through the public MCP.  Both source memories must belong to the resolved
    public profile before a question or its A/B values are returned.
    """
    conflict = clarification.conflict
    if (
        conflict is None
        or conflict.resolution_path != "user_session"
        or conflict.user_a_memory is None
        or conflict.user_b_memory is None
    ):
        return False
    expected_proxy_id = str(proxy_user_id)
    return (
        str(clarification.proxy_user_id) == expected_proxy_id
        and str(conflict.user_a_memory.proxy_user_id) == expected_proxy_id
        and str(conflict.user_b_memory.proxy_user_id) == expected_proxy_id
    )


async def _public_tenant_mcp_proxy_user(
    *,
    request: Request,
    proxy_user_service: ProxyUserService,
):
    return await proxy_user_service.resolve(
        tenant_id=str(request.state.tenant_id),
        external_user_id=_public_tenant_mcp_external_user_id(request),
    )


@router.post("/tenant/remember", response_model=MemoryAddResponse)
async def remember_for_public_tenant_mcp(
    request: Request,
    response: Response,
    payload: TenantMCPRememberRequest,
    memory_service: Annotated[MemoryService, Depends(get_memory_service)],
    proxy_user_service: Annotated[ProxyUserService, Depends(get_proxy_user_service)],
    quality_gate_service: Annotated[QualityGateService, Depends(get_quality_gate_service)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> MemoryAddResponse:
    """Queue remembering for only the authenticated public MCP caller."""
    external_user_id = _public_tenant_mcp_external_user_id(request)
    return await add_memories(
        request=request,
        response=response,
        payload=MemoryAddRequest(
            external_user_id=external_user_id,
            messages=payload.messages,
            metadata={},
            agent_id=None,
            evidence_mode="client_assertion",
            conversation_id=payload.conversation_id,
            preference_claims=payload.preference_claims,
        ),
        memory_service=memory_service,
        proxy_user_service=proxy_user_service,
        quality_gate_service=quality_gate_service,
        tenant_id=str(request.state.tenant_id),
        idempotency_key=idempotency_key,
        trusted_submission_kind="mcp_client_assertion",
    )


@router.post("/tenant/context", response_model=MemoryRetrieveResponse)
async def context_for_public_tenant_mcp(
    request: Request,
    payload: TenantMCPContextRequest,
    retriever_service: Annotated[RetrieverService, Depends(get_retriever_service)],
    proxy_user_service: Annotated[ProxyUserService, Depends(get_proxy_user_service)],
    context_builder: Annotated[ContextBuilder, Depends(get_context_builder)],
    cache_service: Annotated[CacheService, Depends(get_cache_service)],
    session: DbSession,
) -> MemoryRetrieveResponse:
    """Retrieve prompt-ready context for only the authenticated MCP caller."""
    external_user_id = _public_tenant_mcp_external_user_id(request)
    return await retrieve_memories(
        request=request,
        payload=MemoryRetrieveRequest(
            external_user_id=external_user_id,
            query=payload.query,
            limit=payload.limit,
            categories=payload.categories,
            format=payload.format,
            context_max_tokens=payload.context_max_tokens,
            preference_context=payload.preference_context,
        ),
        retriever_service=retriever_service,
        proxy_user_service=proxy_user_service,
        context_builder=context_builder,
        cache_service=cache_service,
        session=session,
        tenant_id=str(request.state.tenant_id),
    )


@router.post("/tenant/source-reviews/{review_id}/answer", response_model=MemorySourceReviewAnswerResponse)
async def answer_source_review_for_public_tenant_mcp(
    request: Request,
    review_id: str,
    payload: TenantMCPSourceReviewAnswerRequest,
    session: DbSession,
    proxy_user_service: Annotated[ProxyUserService, Depends(get_proxy_user_service)],
) -> MemorySourceReviewAnswerResponse:
    if getattr(request.state, "auth_scheme", None) != "bearer":
        raise APIError(status_code=401, code="AUTH_001", error="unauthorized")
    external_user_id = _public_tenant_mcp_external_user_id(request)
    return await answer_source_review(
        request=request,
        review_id=review_id,
        payload=MemorySourceReviewAnswerRequest(
            external_user_id=external_user_id, version=payload.version, action=payload.action,
        ),
        proxy_user_service=proxy_user_service,
        session=session,
        tenant_id=str(request.state.tenant_id),
    )


@router.post("/tenant/session-context", response_model=MemoryRetrieveResponse)
async def session_context_for_public_tenant_mcp(
    request: Request,
    payload: TenantMCPSessionContextRequest,
    retriever_service: Annotated[RetrieverService, Depends(get_retriever_service)],
    proxy_user_service: Annotated[ProxyUserService, Depends(get_proxy_user_service)],
    context_builder: Annotated[ContextBuilder, Depends(get_context_builder)],
    cache_service: Annotated[CacheService, Depends(get_cache_service)],
    session: DbSession,
) -> MemoryRetrieveResponse:
    """Build a compact, self-scoped memory capsule at the start of a chat.

    The caller supplies neither an identity nor a query.  A fixed bootstrap
    query avoids leaking caller-selected profile scope while keeping ordinary
    conversation turns free of retrieval round trips.
    """
    external_user_id = _public_tenant_mcp_external_user_id(request)
    return await retrieve_memories(
        request=request,
        payload=MemoryRetrieveRequest(
            external_user_id=external_user_id,
            query=_SESSION_CONTEXT_QUERY,
            limit=_SESSION_CONTEXT_LIMIT,
            format="bullets",
            context_max_tokens=payload.context_max_tokens,
        ),
        retriever_service=retriever_service,
        proxy_user_service=proxy_user_service,
        context_builder=context_builder,
        cache_service=cache_service,
        session=session,
        tenant_id=str(request.state.tenant_id),
    )


@router.get(
    "/tenant/memories",
    response_model=McpMemorySummaryListResponse,
    response_model_exclude_none=True,
)
async def memories_for_public_tenant_mcp(
    request: Request,
    memory_service: Annotated[MemoryService, Depends(get_memory_service)],
    cursor: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=_MCP_MEMORY_LIST_MAX_ITEMS)] = 10,
    categories: Annotated[list[str] | None, Query()] = None,
) -> McpMemorySummaryListResponse:
    """Return a bounded browse index for only the authenticated MCP caller."""
    memories, next_cursor, total = await memory_service.list_memories(
        requested_user_id=None,
        authenticated_user_id=None,
        tenant_id=str(request.state.tenant_id),
        cursor=cursor,
        limit=limit,
        categories=categories or [],
        agent_id=None,
        external_user_id=_public_tenant_mcp_external_user_id(request),
    )
    summaries: list[McpMemorySummary] = []
    used_bytes = 0
    for memory in memories:
        summary = _mcp_memory_summary(memory)
        summary_bytes = len(json.dumps(summary.model_dump(mode="json"), ensure_ascii=False).encode("utf-8"))
        if summaries and used_bytes + summary_bytes > _MCP_MEMORY_LIST_MAX_BYTES:
            next_cursor = str(summaries[-1].id)
            break
        summaries.append(summary)
        used_bytes += summary_bytes

    effective_next_cursor = next_cursor
    if len(summaries) < len(memories) and summaries:
        # The backend budget stopped this page early. Continue from the last
        # delivered item so a caller cannot skip records while paging.
        effective_next_cursor = summaries[-1].id

    return McpMemorySummaryListResponse(
        data=summaries,
        pagination=McpMemoryPagination(next_cursor=effective_next_cursor, limit=limit, total=total),
        request_id=get_request_id(request),
        timestamp=utc_now(),
    )


@router.get(
    "/tenant/jobs/{job_id}",
    response_model=McpMemoryJobStatusResponse,
    response_model_exclude_none=True,
)
async def job_status_for_public_tenant_mcp(
    request: Request,
    job_id: UUID,
    memory_service: Annotated[MemoryService, Depends(get_memory_service)],
    proxy_user_service: Annotated[ProxyUserService, Depends(get_proxy_user_service)],
) -> McpMemoryJobStatusResponse:
    """Return status only for an extraction job owned by this MCP profile."""
    proxy_user = await _public_tenant_mcp_proxy_user(
        request=request,
        proxy_user_service=proxy_user_service,
    )
    job = await memory_service.get_job_status(job_id=str(job_id))
    if (
        str(job.get("tenant_id") or "") != str(request.state.tenant_id)
        or str(job.get("proxy_user_id") or "") != str(proxy_user.id)
    ):
        raise APIError(status_code=404, code="JOB_404", error="job_not_found")
    result_memory_ids = [str(memory_id) for memory_id in list(job.get("result_memory_ids") or [])]
    has_failure_detail = bool(job.get("error") or job.get("error_summary"))
    return McpMemoryJobStatusResponse(
        data=McpMemoryJobStatusData(
            job_id=str(job["job_id"]),
            status=str(job["status"]),
            memories_created=int(job.get("memories_created", 0)),
            result_memory_ids=result_memory_ids[:_MCP_MEMORY_LIST_MAX_ITEMS],
            result_memory_ids_truncated=len(result_memory_ids) > _MCP_MEMORY_LIST_MAX_ITEMS,
            pending_candidates_buffered=int(job.get("pending_candidates_buffered", 0) or 0),
            pending_candidates_promoted=int(job.get("pending_candidates_promoted", 0) or 0),
            attempts=int(job.get("attempts", 0)),
            created_at=datetime.fromisoformat(job["created_at"]) if job.get("created_at") else None,
            processing_started_at=datetime.fromisoformat(job["processing_started_at"])
            if job.get("processing_started_at")
            else None,
            # Extraction diagnostics can contain database/provider internals.
            # MCP clients only need a safe retry signal; detailed diagnostics
            # remain in server observability and the standard API contract.
            error="memory_processing_failed" if has_failure_detail else None,
            error_summary=(
                "Memory processing did not complete. Try again later."
                if has_failure_detail
                else None
            ),
            queued_at=datetime.fromisoformat(job["queued_at"]) if job.get("queued_at") else None,
            started_at=datetime.fromisoformat(job["started_at"]) if job.get("started_at") else None,
            completed_at=datetime.fromisoformat(job["completed_at"]) if job.get("completed_at") else None,
        ),
        request_id=get_request_id(request),
        timestamp=utc_now(),
    )


@router.get(
    "/tenant/memories/{memory_id}/why",
    response_model=McpMemoryExplanationResponse,
    response_model_exclude_none=True,
)
async def explain_memory_for_public_tenant_mcp(
    request: Request,
    memory_id: str,
    memory_service: Annotated[MemoryService, Depends(get_memory_service)],
) -> McpMemoryExplanationResponse:
    """Return self-owned memory provenance for an in-chat explanation."""
    external_user_id = _public_tenant_mcp_external_user_id(request)
    memory = await memory_service.get_memory(
        authenticated_user_id=None,
        memory_id=memory_id,
        tenant_id=str(request.state.tenant_id),
        external_user_id=external_user_id,
    )
    return McpMemoryExplanationResponse(
        data=_mcp_memory_explanation(memory),
        request_id=get_request_id(request),
        timestamp=utc_now(),
    )


@router.post("/tenant/memories/{memory_id}/correct", response_model=MemoryMutationResponse)
async def correct_memory_for_public_tenant_mcp(
    request: Request,
    memory_id: str,
    payload: TenantMCPCorrectMemoryRequest,
    memory_service: Annotated[MemoryService, Depends(get_memory_service)],
) -> MemoryMutationResponse:
    """Correct only a memory owned by the authenticated public MCP caller."""
    external_user_id = _public_tenant_mcp_external_user_id(request)
    memory = await memory_service.update_memory(
        authenticated_user_id=None,
        memory_id=memory_id,
        content=payload.content,
        importance_score=None,
        is_archived=None,
        tenant_id=str(request.state.tenant_id),
        external_user_id=external_user_id,
    )
    return MemoryMutationResponse(data=_memory_to_data(memory), request_id=get_request_id(request), timestamp=utc_now())


@router.delete("/tenant/memories/{memory_id}", response_model=MemoryDeleteResponse)
async def forget_memory_for_public_tenant_mcp(
    request: Request,
    memory_id: str,
    memory_service: Annotated[MemoryService, Depends(get_memory_service)],
) -> MemoryDeleteResponse:
    """Recoverably archive only a memory owned by the authenticated MCP caller."""
    deleted = await memory_service.delete_memory(
        authenticated_user_id=None,
        memory_id=memory_id,
        hard_delete=False,
        tenant_id=str(request.state.tenant_id),
        external_user_id=_public_tenant_mcp_external_user_id(request),
    )
    return MemoryDeleteResponse(data=MemoryDeleteData(deleted=deleted), request_id=get_request_id(request), timestamp=utc_now())


@router.get("/tenant/clarifications", response_model=TenantMCPClarificationListResponse)
async def clarifications_for_public_tenant_mcp(
    request: Request,
    session: DbSession,
    proxy_user_service: Annotated[ProxyUserService, Depends(get_proxy_user_service)],
) -> TenantMCPClarificationListResponse:
    """List unresolved, self-owned conflict choices for the signed-in caller.

    This deliberately excludes generic queue questions and every conflict whose
    two source memories are not both owned by this exact public-MCP profile.
    """
    proxy_user = await _public_tenant_mcp_proxy_user(
        request=request,
        proxy_user_service=proxy_user_service,
    )
    clarifications = (
        await session.execute(
            select(ClarificationQueue)
            .options(
                selectinload(ClarificationQueue.conflict).selectinload(CrossUserConflict.user_a_memory),
                selectinload(ClarificationQueue.conflict).selectinload(CrossUserConflict.user_b_memory),
            )
            .where(
                ClarificationQueue.tenant_id == request.state.tenant_id,
                ClarificationQueue.proxy_user_id == proxy_user.id,
                ClarificationQueue.status.in_(
                    [ClarificationQueueStatus.pending, ClarificationQueueStatus.triggered]
                ),
                ClarificationQueue.expires_at > utc_now(),
            )
            .order_by(ClarificationQueue.created_at.asc(), ClarificationQueue.id.asc())
        )
    ).scalars().all()
    items = [
        TenantMCPClarificationItem(
            id=item.id,
            question_context=item.question_context,
            value_a=item.conflict.entity_value_a,
            value_b=item.conflict.entity_value_b,
            entity_type=(
                item.conflict.entity_type.value
                if hasattr(item.conflict.entity_type, "value")
                else str(item.conflict.entity_type)
            ),
            created_at=item.created_at,
            expires_at=item.expires_at,
            status=item.status.value if hasattr(item.status, "value") else str(item.status),
        )
        for item in clarifications
        if _is_self_scoped_public_clarification(item, proxy_user_id=proxy_user.id)
    ]
    return TenantMCPClarificationListResponse(
        data=TenantMCPClarificationListData(clarifications=items),
        request_id=get_request_id(request),
        timestamp=utc_now(),
    )


@router.post(
    "/tenant/clarifications/{clarification_id}/answer",
    response_model=TenantMCPClarificationAnswerResponse,
)
async def answer_clarification_for_public_tenant_mcp(
    request: Request,
    clarification_id: str,
    payload: TenantMCPClarificationAnswerRequest,
    session: DbSession,
    proxy_user_service: Annotated[ProxyUserService, Depends(get_proxy_user_service)],
) -> TenantMCPClarificationAnswerResponse:
    """Resolve one self-owned clarification after the user explicitly chooses."""
    try:
        parsed_id = UUID(clarification_id)
    except ValueError as exc:
        raise APIError(status_code=404, code="CLR_404", error="clarification_not_found") from exc

    proxy_user = await _public_tenant_mcp_proxy_user(
        request=request,
        proxy_user_service=proxy_user_service,
    )
    clarification = (
        await session.execute(
            select(ClarificationQueue)
            .options(
                selectinload(ClarificationQueue.conflict).selectinload(CrossUserConflict.user_a_memory),
                selectinload(ClarificationQueue.conflict).selectinload(CrossUserConflict.user_b_memory),
            )
            .where(
                ClarificationQueue.id == parsed_id,
                ClarificationQueue.tenant_id == request.state.tenant_id,
                ClarificationQueue.proxy_user_id == proxy_user.id,
                ClarificationQueue.status.in_(
                    [ClarificationQueueStatus.pending, ClarificationQueueStatus.triggered]
                ),
                ClarificationQueue.expires_at > utc_now(),
            )
        )
    ).scalar_one_or_none()
    if clarification is None or not _is_self_scoped_public_clarification(
        clarification,
        proxy_user_id=proxy_user.id,
    ):
        raise APIError(status_code=404, code="CLR_404", error="clarification_not_found")

    conflict = clarification.conflict
    if conflict.status in {CrossUserConflictStatus.resolved, CrossUserConflictStatus.ignored}:
        raise APIError(status_code=409, code="CLR_409", error="clarification_already_resolved")

    default_reasons = {
        "A": "User confirmed memory A.",
        "B": "User confirmed memory B.",
        "both": "User said both versions are correct.",
        "neither": "User said neither version is correct.",
    }
    reason = payload.reason or default_reasons[payload.answer]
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
    return TenantMCPClarificationAnswerResponse(
        data=TenantMCPClarificationAnswerData(resolved=True, clarification_id=clarification.id),
        request_id=get_request_id(request),
        timestamp=utc_now(),
    )


@router.post("/universal/capability", include_in_schema=False)
async def issue_universal_capability(
    request: Request,
    session: DbSession,
    cache_service: Annotated[CacheService, Depends(get_cache_service)],
    _memory_passport_enabled: None = Depends(require_memory_passport_enabled),
    x_memoryos_mcp_universal_agent_key: Annotated[
        str | None, Header(alias="X-MemoryOS-MCP-Universal-Agent-Key")
    ] = None,
) -> dict[str, object]:
    """Exchange a verified public-MCP Clerk session for a scoped Universal capability."""
    if request.headers.get("x-memoryos-mcp-client", "").strip().lower() != "public-v1":
        raise APIError(status_code=403, code="MCP_403", error="public_mcp_marker_required")
    email = str(getattr(request.state, "auth_email", "") or "").strip().lower()
    if not email or not bool(getattr(request.state, "auth_email_verified", False)):
        raise APIError(status_code=403, code="MCP_403", error="verified_email_required")
    agent = await GlobalAgentService(session=session, cache_service=cache_service).resolve_from_api_key(
        str(x_memoryos_mcp_universal_agent_key or "").strip()
    )
    if agent is None:
        raise APIError(status_code=403, code="MCP_403", error="mcp_agent_auth_failed")
    uui_service = UUIService(session=session, cache_service=cache_service)
    universal_user = await uui_service.resolve_by_email(email)
    if universal_user is None:
        raise APIError(status_code=403, code="MCP_403", error="universal_profile_required")
    grants = await uui_service.get_grants(str(universal_user.id))
    grant = next((item for item in grants if str(item.agent_id) == str(agent.id)), None)
    if grant is None:
        raise APIError(status_code=403, code="MCP_403", error="universal_consent_required")
    try:
        capability = issue_universal_mcp_capability(
            user_uui_id=str(universal_user.id), agent_id=str(agent.id), grant_id=str(grant.id)
        )
    except ValueError as exc:
        raise APIError(status_code=503, code="MCP_503", error="universal_capability_unavailable") from exc
    return {
        "data": {
            "capability": capability,
            "expires_in": 300,
            "access_type": grant.access_type,
            "categories_allowed": list(grant.categories_allowed or []),
        }
    }
