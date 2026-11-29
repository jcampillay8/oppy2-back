import os
import time
import re
import logging
from typing import Any
import google.generativeai as genai
from google.generativeai.types import HarmCategory, HarmBlockThreshold
from openai import AsyncOpenAI
from src.config import settings
from .schemas import AIResponse

logger = logging.getLogger(__name__)

# Configuración global de la API de Gemini solo si la clave está presente
if settings.GEMINI_API_KEY:
    genai.configure(api_key=settings.GEMINI_API_KEY)

def _get_ollama_base_url() -> str:
    """Resuelve la URL de Ollama adaptándose si corre dentro de Docker o nativo."""
    url = settings.OLLAMA_BASE_URL
    # Si corre dentro de un contenedor Docker y se configuró localhost, mapeamos al host gateway
    if os.path.exists("/.dockerenv") and "localhost" in url:
        return url.replace("localhost", "host.docker.internal").replace("127.0.0.1", "host.docker.internal")
    return url

_ollama_client = None

def get_ollama_client() -> AsyncOpenAI:
    global _ollama_client
    if _ollama_client is None:
        _ollama_client = AsyncOpenAI(
            base_url=_get_ollama_base_url(),
            api_key="ollama"  # Ollama no requiere API Key real, pero AsyncOpenAI exige un string
        )
    return _ollama_client

# Mapa de migración automática para modelos deprecados almacenados en DB
DEPRECATED_GEMINI_MODEL_ALIASES = {
    "gemini-2.5-flash-lite": "gemini-3.5-flash-lite",
}

async def call_gemini_api(
    system_instruction: str,
    user_prompt: str,
    model_cfg: Any, # Viene de la DB (AIModelConfig)
    temperature: float = 0.7,
    expect_json: bool = False 
) -> AIResponse:
    """Llamada directa a la API de Gemini con cálculo de costos dinámico."""
    
    start_time = time.monotonic()
    
    # Usamos el nombre del modelo que viene de la DB (con migración segura si está deprecado)
    resolved_model_name = DEPRECATED_GEMINI_MODEL_ALIASES.get(
        model_cfg.model_name, model_cfg.model_name
    )
    model = genai.GenerativeModel(
        model_name=resolved_model_name,
        system_instruction=system_instruction
    )
    
    generation_config = {"temperature": temperature}
    if expect_json:
        generation_config["response_mime_type"] = "application/json"
        
    safety_settings = {
        HarmCategory.HARM_CATEGORY_HARASSMENT: HarmBlockThreshold.BLOCK_NONE,
        HarmCategory.HARM_CATEGORY_HATE_SPEECH: HarmBlockThreshold.BLOCK_NONE,
        HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT: HarmBlockThreshold.BLOCK_NONE,
        HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT: HarmBlockThreshold.BLOCK_NONE,
    }
    
    # Ejecución única con timeout
    response = await model.generate_content_async(
        user_prompt,
        generation_config=generation_config,
        safety_settings=safety_settings,
        request_options={"timeout": 60.0} 
    )
    
    # Obtenemos la respuesta directamente sin manejo de errores de seguridad local
    content = response.text
    
    # Metadatos de tokens
    usage = response.usage_metadata
    input_tokens = getattr(usage, 'prompt_token_count', 0)
    output_tokens = getattr(usage, 'candidates_token_count', 0)
    
    # CÁLCULO DE COSTO usando los precios de la DB (model_cfg)
    cost = (input_tokens * (model_cfg.input_price_per_million / 1_000_000)) + \
           (output_tokens * (model_cfg.output_price_per_million / 1_000_000))
           
    return AIResponse(
        content=content,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=input_tokens + output_tokens,
        estimated_cost=cost,
        duration_ms=int((time.monotonic() - start_time) * 1000)
    )

async def call_ollama_api(
    system_instruction: str,
    user_prompt: str,
    model_cfg: Any,
    temperature: float = 0.7,
    expect_json: bool = False
) -> AIResponse:
    """Llamada a Ollama local usando el cliente OpenAI compatible."""
    start_time = time.monotonic()
    
    messages = []
    if system_instruction:
        messages.append({"role": "system", "content": system_instruction})
    messages.append({"role": "user", "content": user_prompt})
    
    # Determinar el nombre del modelo
    model_name = settings.OLLAMA_MODEL
    if hasattr(model_cfg, "model_name") and model_cfg.model_name and not model_cfg.model_name.lower().startswith("gemini"):
        model_name = model_cfg.model_name
        
    extra_params = {}
    if expect_json:
        extra_params["response_format"] = {"type": "json_object"}
        
    client = get_ollama_client()
    response = await client.chat.completions.create(
        model=model_name,
        messages=messages,
        temperature=temperature,
        timeout=180.0,
        **extra_params
    )
    
    message = response.choices[0].message
    content = message.content or ""
    
    # En caso de modelos de razonamiento (ej: DeepSeek-R1), limpiar etiquetas <think> si vienen en el contenido
    content = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip()
    
    usage = response.usage
    input_tokens = getattr(usage, "prompt_tokens", 0) if usage else 0
    output_tokens = getattr(usage, "completion_tokens", 0) if usage else 0
    
    # En local Ollama el costo es 0.0
    cost = 0.0
    
    return AIResponse(
        content=content,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=input_tokens + output_tokens,
        estimated_cost=cost,
        duration_ms=int((time.monotonic() - start_time) * 1000)
    )