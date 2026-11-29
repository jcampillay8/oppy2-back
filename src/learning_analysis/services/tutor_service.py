import json
import random
import re
from pathlib import Path
from typing import List, Optional
from fastapi import HTTPException
import json_repair
from sqlalchemy.ext.asyncio import AsyncSession
from src.ai_management.services import ask_oppy_ai
from src.utils import highlight_differences
from src.learning_analysis.schemas import (
    TranslationChallengeResponse,
    TranslationEvaluationRequest,
    TranslationEvaluationResponse,
    ErrorFound,
    TextDifference
)
from src.learning_analysis.services.persistence import get_active_focus_by_user
from sqlalchemy import update
from src.learning_analysis.models import LearningFocus

# Load Prompts
PROMPTS_DIR = Path(__file__).parent.parent / "prompts"

def load_prompt(filename: str) -> str:
    path = PROMPTS_DIR / filename
    return path.read_text(encoding="utf-8") if path.exists() else ""

def parse_llm_json(raw_response: str) -> dict:
    """Parsea JSON devuelto por el LLM de forma tolerante usando json_repair como fallback."""
    cleaned = (raw_response or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        parsed = json_repair.loads(cleaned)
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object from LLM, got {type(parsed).__name__}")
    return parsed

async def generate_translation_challenge(db: AsyncSession, user_id: int) -> TranslationChallengeResponse:
    # 1. Tournament Selection
    active_focus = await get_active_focus_by_user(db, user_id)
    
    target_category = "VerbTenseError" # Fallback
    
    if active_focus:
        if len(active_focus) >= 2:
            # Seleccionar 2 al azar
            candidates = random.sample(active_focus, 2)
            # Elegir el de mayor puntaje
            winner = max(candidates, key=lambda f: f.priority_score)
            target_category = winner.category.name if winner.category else "VerbTenseError"
        else:
            target_category = active_focus[0].category.name if active_focus[0].category else "VerbTenseError"

    # 2. Call LLM
    system_prompt = load_prompt("translation_generator.md")
    
    # Lista de temas variados para evitar que el LLM repita las mismas oraciones
    topics = [
        "Tecnología e Inteligencia Artificial",
        "Cocina y recetas gourmet",
        "Viajes y culturas exóticas",
        "Deportes extremos",
        "Música y conciertos",
        "Arte y museos",
        "Historia antigua",
        "Ciencia ficción y el espacio",
        "Rutina de oficina y negocios",
        "Misterio y detectives",
        "Naturaleza y medio ambiente",
        "Fantasía épica",
        "Medicina y salud",
        "Psicología",
        "Videojuegos"
    ]
    random_topic = random.choice(topics)
    
    # Asumimos que el usuario tiene nivel, si no, usamos B1
    user_prompt = f"Target Category: {target_category}\nCEFR Level: B1\nTopic: {random_topic}"
    
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt}
    ]
    
    raw_response = await ask_oppy_ai(
        db=db,
        messages=messages,
        user_id=user_id,
        caller="translation_challenge_generator",
        expect_json=True
    )
    
    # parse JSON safely
    data = parse_llm_json(raw_response)
    return TranslationChallengeResponse(**data)

async def evaluate_translation(db: AsyncSession, user_id: int, request: TranslationEvaluationRequest) -> TranslationEvaluationResponse:
    system_prompt = load_prompt("evaluator.md")
    
    user_prompt = f"Student Profile: Weakness in {request.grammar_target}\nStudent Text: {request.user_translation}"
    if request.cefr_level:
        user_prompt += f"\nCEFR Level: {request.cefr_level}"
    if request.unit_title:
        user_prompt += f"\nIELTS Lesson Focus: {request.unit_title}"
    if request.spanish_sentence:
        user_prompt += f"\nOriginal Spanish Sentence: {request.spanish_sentence}"
    
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt}
    ]
    
    raw_response = await ask_oppy_ai(
        db=db,
        messages=messages,
        user_id=user_id,
        caller="translation_challenge_evaluator",
        expect_json=True,
        temperature=0.2
    )
    
    data = parse_llm_json(raw_response)
    errors = data.get("errors_found", [])
    corrected_text = data.get("corrected_text", request.user_translation)
    
    # Programmatic Equivalence for Relative Pronouns (that/which/who/whom) and Singular Their (their vs his or her):
    # If the ONLY difference between user_translation and corrected_text is relative pronoun usage/omission
    # or using 'their' vs 'his or her', treat user_translation as 100% PERFECT (zero red diffs, clear all false errors).
    user_norm = re.sub(r'\b(that|which|who|whom|his or her|his/her|their)\b', '', request.user_translation, flags=re.IGNORECASE)
    user_norm = re.sub(r'\s+', ' ', user_norm).strip().rstrip('.!').lower()
    
    corr_norm = re.sub(r'\b(that|which|who|whom|his or her|his/her|their)\b', '', corrected_text, flags=re.IGNORECASE)
    corr_norm = re.sub(r'\s+', ' ', corr_norm).strip().rstrip('.!').lower()
    
    if user_norm == corr_norm:
        corrected_text = request.user_translation
        errors = []

    # 3. Update DB (Spaced Repetition +1 / -1)
    # Buscamos si el usuario cometió el error específico que estábamos probando
    failed_target = any(e.get("category") == request.grammar_target for e in errors)
    
    # Update logic
    active_focus = await get_active_focus_by_user(db, user_id)
    focus_to_update = next((f for f in active_focus if f.category and f.category.name == request.grammar_target), None)
    
    if focus_to_update:
        if failed_target:
            focus_to_update.priority_score += 1
            focus_to_update.total_count += 1
        else:
            focus_to_update.priority_score = max(0, focus_to_update.priority_score - 1)
        
        await db.commit()

    from src.learning_analysis.services.persistence import increment_user_daily_activity
    await increment_user_daily_activity(db, user_id, course_type="ielts")

    # 4. Highlight differences
    diffs_raw = highlight_differences(request.user_translation, corrected_text)
    differences = [TextDifference(**d) for d in diffs_raw]
    
    return TranslationEvaluationResponse(
        corrected_text=corrected_text,
        feedback_text=data.get("feedback_text", ""),
        errors_found=[ErrorFound(**e) for e in errors],
        differences=differences
    )

async def generate_guided_practice_challenge(
    db: AsyncSession, 
    user_id: int, 
    current_topic: str, 
    cefr_level: str, 
    past_topics: list[str]
) -> TranslationChallengeResponse:
    # 1. 80/20 Rule for Topic Selection
    use_past_topic = False
    if past_topics and random.random() < 0.2:
        target_topic = random.choice(past_topics)
        use_past_topic = True
    else:
        target_topic = current_topic

    # 2. Tournament Selection for Grammar Target (same as normal practice)
    active_focus = await get_active_focus_by_user(db, user_id)
    target_category = "VerbTenseError" # Fallback
    
    if active_focus:
        if len(active_focus) >= 2:
            candidates = random.sample(active_focus, 2)
            winner = max(candidates, key=lambda f: f.priority_score)
            target_category = winner.category.name if winner.category else "VerbTenseError"
        else:
            target_category = active_focus[0].category.name if active_focus[0].category else "VerbTenseError"

    # 3. Inject a random scenario to avoid repetitive sentences for the same topic
    scenarios = [
        "En una cafetería", "En la oficina", "Durante una entrevista de trabajo",
        "Chateando con un amigo", "En el aeropuerto", "En un restaurante",
        "En el médico", "Pidiendo indicaciones en la calle", "Comprando ropa",
        "En una fiesta", "En clases", "Escribiendo un correo",
        "En una llamada telefónica", "En la recepción del hotel", "En un taxi",
        "Hablando con un extraño", "Discutiendo con un compañero de cuarto",
        "Planeando un viaje", "Hablando de hobbies", "Haciendo un reclamo",
        "En el supermercado", "En el gimnasio", "Paseando al perro",
        "Conociendo a los suegros", "En una primera cita"
    ]
    random_scenario = random.choice(scenarios)

    # 4. Call LLM
    system_prompt = load_prompt("guided_practice_generator.md")
    
    user_prompt = (
        f"Target Category: {target_category}\n"
        f"CEFR Level: {cefr_level}\n"
        f"Topic: {target_topic}\n"
        f"Specific Scenario: {random_scenario}"
    )
    if use_past_topic:
        user_prompt += "\n(Note: This is a review topic from a past unit)"
    
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt}
    ]
    
    raw_response = await ask_oppy_ai(
        db=db,
        messages=messages,
        user_id=user_id,
        caller="guided_practice_challenge_generator",
        expect_json=True
    )
    
    data = parse_llm_json(raw_response)
    return TranslationChallengeResponse(**data)

from src.learning_analysis.services.ielts_syllabus import (
    get_ielts_unit_info,
    get_ielts_unit_markdown,
    LEVEL_TITLES,
)

IELTS_TOPICS: List[str] = [
    "Gastronomía, cocina casera y restaurantes",
    "Deportes, entrenamiento físico y vida saludable",
    "Cine, series y literatura contemporánea",
    "Viajes, turismo cultural y aventuras al aire libre",
    "Mascotas, fauna silvestre y conservación natural",
    "Psicología cotidiana, hábitos y bienestar mental",
    "Ciencia, astronomía y exploración espacial",
    "Música, conciertos e instrumentos",
    "Arquitectura, diseño urbano y vida en la ciudad",
    "Historia, arqueología y patrimonio cultural",
    "Tecnología móvil, privacidad digital y redes sociales",
    "Finanzas personales, ahorro y consumo responsable",
    "Educación, idiomas y aprendizaje autodidacta",
    "Salud, sueño, nutrición y medicina preventiva",
    "Transporte, movilidad eléctrica y tráfico urbano",
    "Clima, energías renovables y reciclaje",
    "Trabajo remoto, productividad y emprendimiento",
    "Amistad, familia y convivencia diaria",
    "Arte, fotografía y museos",
    "Videojuegos, hobbies creativos y tiempo libre",
    "Moda sostenible, compras y diseño",
    "Agricultura urbana, jardinería y alimentación orgánica",
    "Voluntariado, comunidad local y eventos sociales",
    "Ciberseguridad, inteligencia artificial y automatización",
    "Periodismo, noticias y pensamiento crítico",
    "Océanos, geografía y fenómenos naturales",
    "Innovación médica y biotecnología",
    "Costumbres internacionales y choque cultural",
    "Gestión del tiempo y equilibrio vida-trabajo",
    "Artesanía, bricolaje y proyectos personales",
]

IELTS_SCENARIOS: List[str] = [
    "Conversando de forma natural con un amigo",
    "En una respuesta de IELTS Speaking Part 2",
    "En un ensayo académico de IELTS Writing Task 2",
    "Contando una anécdota personal en una cena",
    "En una entrevista o charla informativa",
    "Escribiendo una reseña o recomendación",
    "En un debate amistoso sobre tendencias actuales",
    "Explicando una situación cotidiana en una cafetería",
    "En un correo formal o mensaje profesional",
    "En una presentación breve frente a un grupo",
    "Resolviendo un imprevisto durante un viaje",
    "En una conversación en un ambiente universitario",
    "Compartiendo una opinión en un podcast o foro",
    "Planificando una actividad de fin de semana",
    "Describiendo un cambio reciente en tu rutina",
    "Dando un consejo práctico a un colega o conocido",
]


def _get_difficulty_instruction(exercise_index: int) -> tuple[str, str]:
    if exercise_index <= 3:
        return (
            "Calentamiento",
            "Warm-up difficulty (exercise 1-3): keep the Spanish sentence concise (8-12 words) "
            "and directly focused on the core grammar rule without extra subordinate clutter.",
        )
    if exercise_index <= 7:
        return (
            "Intermedio",
            "Intermediate difficulty (exercise 4-7): create a natural, vivid sentence (12-18 words) "
            "with realistic context and everyday or semi-formal vocabulary.",
        )
    return (
        "Desafío Band 7+",
        "IELTS Band 7-8 challenge (exercise 8-10): create a nuanced or compound/complex sentence "
        "(15-24 words) using natural connectors, precise vocabulary, and elevated phrasing.",
    )


async def generate_ielts_practice_challenge(
    db: AsyncSession,
    user_id: int,
    level: int,
    unit: int,
    previous_sentences: Optional[List[str]] = None,
    previous_topics: Optional[List[str]] = None,
    exercise_index: int = 1
) -> TranslationChallengeResponse:
    unit_info = get_ielts_unit_info(level, unit)
    unit_title = unit_info["title"] if unit_info else f"Level {level} Unit {unit}"
    cefr_level = LEVEL_TITLES.get(level, {}).get("cefr", "B1-B2")
    markdown_content = get_ielts_unit_markdown(level, unit) or ""
    
    # Slice first 1800 chars of markdown content for context if long
    context_snippet = markdown_content[:1800] if len(markdown_content) > 1800 else markdown_content

    # Select diverse topic avoiding previously used topics in this session
    used_topics_set = {t.strip().lower() for t in (previous_topics or []) if t and t.strip()}
    available_topics = [t for t in IELTS_TOPICS if t.lower() not in used_topics_set]
    selected_topic = random.choice(available_topics or IELTS_TOPICS)
    random_scenario = random.choice(IELTS_SCENARIOS)
    difficulty_tier, difficulty_instruction = _get_difficulty_instruction(exercise_index)

    # 80/20 LearningFocus injection on exercises 5 and 9 to reinforce personal weaknesses
    secondary_focus_block = ""
    if exercise_index in (5, 9):
        active_focus = await get_active_focus_by_user(db, user_id)
        if active_focus:
            top_focus = max(active_focus, key=lambda f: f.priority_score)
            focus_name = top_focus.category.name if top_focus.category else None
            if focus_name:
                secondary_focus_block = (
                    f"Personal Weakness Reinforcement (Secondary): Also subtly incorporate a test of "
                    f"'{focus_name}' while still primarily testing the Unit Title grammar rule.\n"
                )

    system_prompt = load_prompt("guided_practice_generator.md")
    
    avoid_block = ""
    if previous_sentences:
        recent = [s.strip() for s in previous_sentences[-10:] if s and s.strip()]
        if recent:
            bullet_list = "\n".join(f"- {s}" for s in recent)
            avoid_block = (
                "\nPreviously used sentences in this session (DO NOT repeat, reuse the same core vocabulary, "
                f"or closely paraphrase any of these):\n{bullet_list}\n"
            )

    user_prompt = (
        f"Target Category: {unit_title}\n"
        f"CEFR Level: {cefr_level}\n"
        f"Topic: {selected_topic}\n"
        f"Specific Scenario: {random_scenario}\n"
        f"Difficulty Progression: {difficulty_instruction}\n"
        f"{secondary_focus_block}"
        f"Unit Title: {unit_title}\n"
        f"Grammar Lesson Context Snippet:\n{context_snippet}\n\n"
        f"{avoid_block}"
        f"CRITICAL ANTI-PRIMING RULE: Use the Grammar Lesson Context Snippet ONLY as a reference for the "
        f"grammar rule. DO NOT copy, reuse, or paraphrase any example sentences, nouns, or themes from the "
        f"snippet. You MUST invent a 100% original Spanish sentence centered specifically on the Topic "
        f"'{selected_topic}' inside the scenario '{random_scenario}'."
    )
    
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt}
    ]
    
    raw_response = await ask_oppy_ai(
        db=db,
        messages=messages,
        user_id=user_id,
        caller="ielts_practice_challenge_generator",
        expect_json=True,
        temperature=0.9
    )
    
    data = parse_llm_json(raw_response)
    if data.get("error") == "service_unavailable":
        raise HTTPException(
            status_code=503,
            detail=data.get("message", "El servicio de IA no está disponible temporalmente.")
        )
    if not data.get("grammar_target") or data.get("grammar_target") == "IELTS Grammar Target":
        data["grammar_target"] = unit_title
    data["topic"] = selected_topic
    data["difficulty_tier"] = difficulty_tier
    return TranslationChallengeResponse(**data)


