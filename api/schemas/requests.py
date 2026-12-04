from __future__ import annotations

import re
import unicodedata
import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from api.schemas.preferences import PreferenceClaimRequest, PreferenceReadContext

MemoryCategory = Literal[
    "preference",
    "fact",
    "goal",
    "procedure",
    "relationship",
    "expertise",
]

MemoryFormat = Literal["bullets", "json", "xml"]
MemoryScope = Literal["private", "shared"]
ProcessingStatus = Literal["normal", "delayed"]


class ProposedMemoryRequest(BaseModel):
    content: str = Field(min_length=10, max_length=500)
    category: MemoryCategory

    @field_validator("content")
    @classmethod
    def strip_content(cls, value: str) -> str:
        return value.strip()


def _visible_text(value: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", value).casefold()).strip()


class ConversationMessageRequest(BaseModel):
    role: Literal["user", "assistant", "system"] = "user"
    content: str = Field(min_length=1, max_length=16_000)
    external_turn_id: str | None = Field(default=None, min_length=1, max_length=255)
    source_kind: Literal[
        "direct_user_input",
        "assistant_output",
        "tool_output",
        "fetched_document",
        "system_instruction",
        "client_assertion",
    ] | None = None
    occurred_at: datetime | None = None
    is_memory_proposal: bool = False
    proposed_memory: ProposedMemoryRequest | None = None

    @field_validator("content")
    @classmethod
    def strip_content(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("Message content must not be empty.")
        return stripped

    @model_validator(mode="after")
    def validate_memory_proposal(self) -> ConversationMessageRequest:
        if self.proposed_memory is not None and not self.is_memory_proposal:
            raise ValueError("proposed_memory requires is_memory_proposal=true.")
        if self.is_memory_proposal and (
            self.role != "assistant" or self.source_kind != "assistant_output"
        ):
            raise ValueError(
                "is_memory_proposal requires an assistant message with source_kind='assistant_output'."
            )
        if self.proposed_memory is not None and _visible_text(
            self.proposed_memory.content
        ) not in _visible_text(self.content):
            raise ValueError(
                "proposed_memory.content must appear verbatim in the user-visible assistant message."
            )
        return self


class EvidenceReferenceRequest(BaseModel):
    source_type: str = Field(min_length=1, max_length=50)
    reference: str = Field(min_length=1, max_length=500)
    content_hash: str | None = Field(default=None, min_length=64, max_length=64)


class MemorySourceRequest(BaseModel):
    event_id: str = Field(min_length=1, max_length=255)
    service: str = Field(min_length=1, max_length=100, pattern=r"^[a-z0-9][a-z0-9._-]*$")
    observed_at: datetime
    scope: dict[str, Any] = Field(default_factory=dict)
    evidence: list[EvidenceReferenceRequest] = Field(default_factory=list, max_length=20)


class MemoryAddRequest(BaseModel):
    external_user_id: str = Field(min_length=1)
    agent_id: str | None = None
    messages: list[ConversationMessageRequest] = Field(
        min_length=1,
        max_length=64,
    )
    metadata: dict[str, Any] = Field(default_factory=dict)
    source: MemorySourceRequest | None = None
    evidence_mode: Literal["conversation_evidence", "client_assertion"] = "conversation_evidence"
    conversation_id: str | None = Field(default=None, min_length=1, max_length=255)
    preference_claims: list[PreferenceClaimRequest] | None = Field(default=None, min_length=1, max_length=16)

    @model_validator(mode="after")
    def validate_preference_claims(self):
        if self.preference_claims is not None:
            if self.source is not None or self.agent_id is not None:
                raise ValueError("explicit preferences do not accept source events or agent-bound writes in v1")
            from api.services.preference_claim_service import declared_preferences
            declared_preferences(self.preference_claims, [m.model_dump(mode="json") for m in self.messages])
        return self


class MemoryRetrieveRequest(BaseModel):
    external_user_id: str = Field(min_length=1)
    query: str = Field(min_length=1)
    limit: int = Field(default=10, ge=1, le=50)
    categories: list[MemoryCategory] = Field(default_factory=list)
    agent_id: str | None = None
    time_filter_days: int | None = Field(default=None, ge=1, le=3650)
    as_of: datetime | None = None
    format: MemoryFormat = "bullets"
    preference_context: PreferenceReadContext | None = None

    @model_validator(mode="after")
    def validate_preference_history(self):
        if self.preference_context is not None and self.as_of is not None:
            raise ValueError("explicit preference context does not yet support as_of")
        return self

    @field_validator("as_of")
    @classmethod
    def require_as_of_timezone(cls, value: datetime | None) -> datetime | None:
        if value is not None and value.tzinfo is None:
            raise ValueError("as_of must include a timezone")
        return value
    context_max_tokens: int = Field(default=500, ge=50, le=4000)


class MemoryPrepareTurnRequest(MemoryRetrieveRequest):
    """Explicit write-before-read operation, not a historical or agent read."""
    model_config = ConfigDict(extra="forbid")
    conversation_id: str = Field(min_length=1, max_length=255)
    turn_id: str = Field(min_length=1, max_length=255)
    message: str = Field(min_length=1, max_length=16_000)
    preceding_assistant: ConversationMessageRequest | None = None

    @field_validator("message", "conversation_id", "turn_id")
    @classmethod
    def nonempty_turn_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("turn text and identifiers must not be blank")
        return value

    @model_validator(mode="after")
    def current_user_turn(self):
        if self.as_of is not None or self.agent_id is not None:
            raise ValueError("turn preparation requires a current, non-agent tenant read")
        previous = self.preceding_assistant
        if previous is not None and (previous.role != "assistant" or previous.source_kind != "assistant_output"):
            raise ValueError("preceding_assistant must be assistant output, never user/tool evidence")
        return self

    def transcript(self) -> list[dict[str, Any]]:
        previous = [self.preceding_assistant.model_dump(mode="json")] if self.preceding_assistant else []
        return previous + [{"role": "user", "content": self.message.strip(),
            "external_turn_id": self.turn_id, "source_kind": "client_assertion"}]

    def retrieval_request(self) -> MemoryRetrieveRequest:
        return MemoryRetrieveRequest.model_validate(self.model_dump(include=set(MemoryRetrieveRequest.model_fields)))


class MemorySourceReviewDecision(BaseModel):
    version: str = Field(pattern=r"^[a-f0-9]{64}$")
    action: Literal["keep_current", "restate", "dismiss"]


class MemorySourceReviewAnswerRequest(MemorySourceReviewDecision):
    external_user_id: str = Field(min_length=1)


class PreferenceReviewAnswerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    external_user_id: str = Field(min_length=1)
    version: str = Field(pattern=r"^[a-f0-9]{64}$")
    action: Literal["confirm", "keep_current", "dismiss"]


class MemoryClarificationAnswerRequest(BaseModel):
    external_user_id: str = Field(min_length=1)
    answer: Literal["A", "B", "both", "neither"]
    free_text: str | None = Field(default=None, max_length=2000)


RetrievalFeedbackOutcome = Literal[
    "used_successfully",
    "used_partially",
    "ignored",
    "not_useful",
    "user_corrected",
    "clarification_needed",
]


class RetrievalFeedbackRequest(BaseModel):
    retrieval_id: uuid.UUID
    outcome: RetrievalFeedbackOutcome
    used_memory_ids: list[uuid.UUID] = Field(default_factory=list, max_length=50)
    correction: str | None = Field(default=None, min_length=1, max_length=4000)
    agent_confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("correction")
    @classmethod
    def strip_correction(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("Correction must not be empty when provided.")
        return stripped


class MemoryUpdateRequest(BaseModel):
    content: str | None = Field(default=None, min_length=1)
    importance_score: float | None = Field(default=None, ge=1.0, le=10.0)
    is_archived: bool | None = None


class UserSettingsUpdateRequest(BaseModel):
    settings: dict[str, Any] = Field(default_factory=dict)


class ApiKeyCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    permissions: list[Literal["read", "write", "delete", "admin"]] = Field(
        default_factory=lambda: ["read", "write"],
        min_length=1,
    )
    rate_limit_per_minute: int = Field(default=60, ge=1, le=10_000)

    @field_validator("permissions")
    @classmethod
    def unique_permissions(cls, value: list[str]) -> list[str]:
        return list(dict.fromkeys(value))


class AgentCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    description: str | None = None
    memory_scope: MemoryScope = "private"
