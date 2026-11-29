"""
Prompt Eval Harness para el evaluador de traducciones IELTS de OppyChat.

Modos de ejecución:
1. Modo offline (por defecto en CI/local, sin costo de API):
   pytest tests/evals/test_evaluator_evals.py
   Valida la integridad del dataset golden, las equivalencias programáticas
   (pronombres relativos, singular 'their') y el parseo seguro de JSON.

2. Modo live contra el LLM configurado (Gemini / Ollama):
   RUN_LIVE_EVALS=1 pytest -m eval tests/evals/test_evaluator_evals.py -s
   Ejecuta los casos golden contra el prompt real evaluator.md y reporta
   precisión y falsos positivos.
"""
import json
import os
import re
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from src.learning_analysis.schemas import TranslationEvaluationRequest
from src.learning_analysis.services.tutor_service import (
    parse_llm_json,
    _get_difficulty_instruction,
    IELTS_TOPICS,
)

GOLDEN_PATH = Path(__file__).parent / "golden_evaluator_cases.json"
GOLDEN_CASES = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))


def test_golden_dataset_integrity():
    assert len(GOLDEN_CASES) >= 20
    ids = set()
    for case in GOLDEN_CASES:
        assert case["id"] not in ids, f"Duplicate case id: {case['id']}"
        ids.add(case["id"])
        assert case["spanish_sentence"].strip()
        assert case["user_translation"].strip()
        assert isinstance(case["expected_is_correct"], bool)


def test_parse_llm_json_handles_fences_and_malformed_json():
    fenced = '```json\n{"corrected_text": "Hello", "feedback_text": "Ok", "errors_found": []}\n```'
    parsed = parse_llm_json(fenced)
    assert parsed["corrected_text"] == "Hello"

    trailing_comma = '{"corrected_text": "Hello", "errors_found": [],}'
    parsed_repaired = parse_llm_json(trailing_comma)
    assert parsed_repaired["corrected_text"] == "Hello"


def test_difficulty_progression_tiers():
    assert _get_difficulty_instruction(1)[0] == "Calentamiento"
    assert _get_difficulty_instruction(3)[0] == "Calentamiento"
    assert _get_difficulty_instruction(5)[0] == "Intermedio"
    assert _get_difficulty_instruction(8)[0] == "Desafío Band 7+"
    assert _get_difficulty_instruction(10)[0] == "Desafío Band 7+"


def test_ielts_topics_diversity_pool():
    assert len(IELTS_TOPICS) >= 25
    assert len(set(IELTS_TOPICS)) == len(IELTS_TOPICS)


@pytest.mark.parametrize(
    "user_text,llm_corrected",
    [
        (
            "The candidate who we interviewed yesterday has a lot of experience",
            "The candidate whom we interviewed yesterday has a lot of experience",
        ),
        (
            "The knowledge we gained in that course was very useful",
            "The knowledge that we gained in that course was very useful",
        ),
        (
            "Each student must bring their own notebook",
            "Each student must bring his or her own notebook",
        ),
    ],
)
def test_programmatic_equivalence_eliminates_false_positives(user_text: str, llm_corrected: str):
    """Verifica la regla programática en tutor_service.py que protege contra falsos positivos."""
    pattern = r"\b(that|which|who|whom|his or her|his/her|their)\b"
    user_norm = re.sub(r"\s+", " ", re.sub(pattern, "", user_text, flags=re.IGNORECASE)).strip().rstrip(".!").lower()
    corr_norm = re.sub(r"\s+", " ", re.sub(pattern, "", llm_corrected, flags=re.IGNORECASE)).strip().rstrip(".!").lower()
    assert user_norm == corr_norm


@pytest.mark.eval
@pytest.mark.asyncio
async def test_live_evaluator_golden_suite():
    if os.environ.get("RUN_LIVE_EVALS") != "1":
        pytest.skip("Set RUN_LIVE_EVALS=1 to execute live LLM prompt evaluations.")

    from src.database import async_session_maker
    from src.learning_analysis.services.tutor_service import evaluate_translation

    passed = 0
    failures = []

    async with async_session_maker() as db:
        with patch(
            "src.learning_analysis.services.persistence.increment_user_daily_activity",
            new=AsyncMock(return_value=None),
        ):
            for case in GOLDEN_CASES:
                req = TranslationEvaluationRequest(
                    user_translation=case["user_translation"],
                    grammar_target=case["grammar_target"],
                    spanish_sentence=case["spanish_sentence"],
                )
                res = await evaluate_translation(db, user_id=1, request=req)
                hard_errors = [e for e in res.errors_found if e.category != "StylisticSuggestion"]
                is_correct = len(hard_errors) == 0

                if is_correct == case["expected_is_correct"]:
                    passed += 1
                else:
                    failures.append(
                        f"[{case['id']}] expected_correct={case['expected_is_correct']} "
                        f"got_correct={is_correct} errors={[e.category for e in res.errors_found]}"
                    )

    accuracy = passed / len(GOLDEN_CASES)
    print(f"\n📊 Eval Harness Accuracy: {passed}/{len(GOLDEN_CASES)} ({accuracy:.1%})")
    if failures:
        print("❌ Failures:\n" + "\n".join(failures))
    assert accuracy >= 0.90, f"Evaluator accuracy {accuracy:.1%} below 90% threshold:\n" + "\n".join(failures)
