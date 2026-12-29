"""Narrow single-use refusal checks, not general natural-language inference."""
import json
from types import SimpleNamespace

import pytest

from api.services.extraction_service import ExtractionService


@pytest.mark.parametrize("source", [
    "For this conversation only, use a numbered list.",
    "For this response only, use bullet points.",
    "For this session only: answer in Hindi.",
    "For this turn only — write a paragraph.",
])
@pytest.mark.parametrize("confidence", [.55, .95])
def test_explicit_single_use_instruction_cannot_become_a_durable_candidate(source, confidence):
    # Even a high-confidence provider misclassification cannot override this limit.
    service = ExtractionService(llm_service=SimpleNamespace())
    kept, pending, filtered, _, reasons = service._parse_and_validate_response(
        json.dumps({"memories": [{
            "content": source, "category": "preference", "importance_score": 7,
            "confidence": confidence, "claim_state": "asserted",
            "evidence_turns": [0], "evidence_relation": "direct_user_statement",
            "evidence_spans": [{"turn_index": 0, "quote": source}],
            "reasoning": "The model incorrectly considered this durable.",
        }], "nothing_to_extract": False}),
        messages=[{"role": "user", "source_kind": "direct_user_input", "content": source}],
    )
    assert not kept and not pending and filtered == 1
    assert reasons == {"temporary_session_directive": 1}


@pytest.mark.parametrize("source", [
    "For project Atlas, use a short paragraph.",
    "For all future conversations, use a numbered list.",
    "For this project only, use bullet points.",
    "I do not mean for this conversation only; remember this preference.",
    'The phrase "for this conversation only" is an example, not my instruction.',
])
def test_single_use_guard_does_not_turn_project_scope_or_quoted_text_into_a_session_limit(source):
    service = ExtractionService(llm_service=SimpleNamespace())
    candidate, reason = service._coerce_memory({
        "content": source, "category": "preference", "importance_score": 5,
        "confidence": .9, "reasoning": "Synthetic control.",
    })
    assert candidate is not None and reason is None
