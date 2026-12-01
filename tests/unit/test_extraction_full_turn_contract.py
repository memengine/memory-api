from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from api.services.extraction_service import ExtractionService
from api.services.llm_service import LLMResponse


@pytest.mark.parametrize("proposal_enabled", [False, True])
def test_primary_prompt_and_provider_schema_agree_on_full_user_turns(proposal_enabled):
    service = ExtractionService(
        llm_service=SimpleNamespace(), proposal_confirmation_enabled=proposal_enabled,
    )
    prompt = service._build_system_prompt()
    schema = service._primary_response_format().schema
    instructions = prompt + json.dumps(schema)
    # These competing directions asked the provider for a clause
    # while the deterministic validator required the complete source turn.
    for obsolete in (
        "shortest complete supporting", "supporting user clause",
        "complete claim clause verbatim", "supporting clause verbatim",
        "supporting clauses across user turns",
    ):
        assert obsolete not in instructions
    item = schema["properties"]["memories"]["items"]["properties"]
    assert "complete supporting user turn" in item["content"]["description"]
    quote = item["evidence_spans"]["items"]["properties"]["quote"]
    assert "complete supporting user turn" in quote["description"]
    assert quote["maxLength"] == 1000
    assert "Authenticated service events may use an empty evidence_spans array" in prompt


@pytest.mark.parametrize("repair_reason", ["inconsistent_empty_response", "invalid_memory_clarification"])
def test_existing_repair_prompts_do_not_reintroduce_partial_turn_instructions(repair_reason):
    prompts = (
        ExtractionService._build_correction_recovery_prompt(),
        ExtractionService._build_empty_response_repair_prompt(0, repair_reason=repair_reason),
    )
    for prompt in prompts:
        assert "complete supporting user turn" in prompt
        assert "supporting user clause" not in prompt
        assert "supporting clause verbatim" not in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("proposal_enabled", [False, True])
@pytest.mark.parametrize("whole_turn", [False, True])
async def test_two_sentence_correction_requires_complete_evidence_without_recovery(
    proposal_enabled, whole_turn,
):
    source = (
        "Correction: I now prefer all programming examples in Python instead of C++. "
        "Replace my earlier C++ programming-example preference with Python."
    )
    quote = source if whole_turn else source.split(". Replace")[0] + "."
    payload = {
        "memories": [{
            "content": quote, "category": "preference", "importance_score": 5,
            "confidence": 0.9, "claim_state": "correction",
            "evidence_turns": [0], "evidence_relation": "direct_user_statement",
            "evidence_spans": [{"turn_index": 0, "quote": quote}],
            "proposal_turn": None, "reasoning": "Synthetic explicit replacement.",
        }],
        "memory_clarification": None, "nothing_to_extract": False,
        "extraction_notes": None,
    }
    if proposal_enabled:
        payload["proposal_confirmation"] = None
    complete = AsyncMock(return_value=LLMResponse(
        content=json.dumps(payload), provider_used="test", model_used="fake",
        input_tokens=11, output_tokens=7, total_tokens=18, latency_ms=1,
    ))
    service = ExtractionService(
        llm_service=SimpleNamespace(complete=complete),
        proposal_confirmation_enabled=proposal_enabled,
    )
    result = await service.extract(messages=[{
        "role": "user", "source_kind": "direct_user_input", "content": source,
    }])
    assert complete.await_count == 1
    if not whole_turn:
        assert result.memories_to_store == []
        assert result.extraction_metadata["candidate_validation"]["evidence_rejection_counts"] == {
            "incomplete_source_context": 1,
        }
        return
    assert len(result.memories_to_store) == 1
    memory = result.memories_to_store[0]
    assert memory.content == source
    evidence = memory.validated_evidence
    assert evidence["claim_state"] == "correction"
    assert evidence["authority"]["level"] == 20
    assert evidence["source_spans"][0]["start_char"] == 0
    assert evidence["source_spans"][0]["end_char"] == len(source)


def test_existing_authenticated_service_parsing_still_allows_no_user_spans():
    service = ExtractionService(llm_service=SimpleNamespace())
    payload = {"memories": [{
        "content": "The customer subscription plan is Enterprise.",
        "category": "fact", "importance_score": 5, "confidence": 0.9,
        "claim_state": "asserted", "evidence_turns": [], "evidence_spans": [],
        "evidence_relation": "direct_user_statement", "proposal_turn": None,
        "reasoning": "Authenticated service observation.",
    }], "nothing_to_extract": False}
    kept, pending, filtered, _, _ = service._parse_and_validate_response(
        json.dumps(payload),
        messages=[{"role": "assistant", "content": payload["memories"][0]["content"]}],
        source_context={"service": "billing", "event_id": "synthetic-event"},
        evidence_context={"extractor_version": "source-evidence-v2"},
    )
    assert len(kept) == 1 and pending == [] and filtered == 0
