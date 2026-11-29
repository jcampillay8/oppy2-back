import logging
from datetime import date
from typing import Literal

from fastapi import Depends, HTTPException, Request, status

from src.config import settings
from src.dependencies import get_current_user
from src.models import User

logger = logging.getLogger(__name__)

# Fallback en memoria si Redis no está disponible en desarrollo/test
_in_memory_counters: dict[str, int] = {}

QuotaResource = Literal["llm", "deepl", "tts"]


def _is_exempt(email: str | None) -> bool:
    if not email or not settings.QUOTA_EXEMPT_EMAILS:
        return False
    exempt = {e.strip().lower() for e in settings.QUOTA_EXEMPT_EMAILS.split(",") if e.strip()}
    return email.strip().lower() in exempt


def _limit_for(resource: QuotaResource) -> int:
    if resource == "llm":
        return settings.DAILY_LLM_QUOTA
    if resource == "deepl":
        return settings.DAILY_DEEPL_QUOTA
    return settings.DAILY_TTS_QUOTA


async def enforce_daily_quota(
    request: Request,
    user: User,
    resource: QuotaResource,
) -> None:
    if settings.ENVIRONMENT == "test" or _is_exempt(user.email):
        return

    limit = _limit_for(resource)
    if limit <= 0:
        return

    today = date.today().isoformat()
    key = f"oppy:quota:{resource}:{user.id}:{today}"

    count: int
    redis_client = getattr(request.app.state, "redis", None)
    if redis_client is not None:
        try:
            count = int(await redis_client.incr(key))
            if count == 1:
                await redis_client.expire(key, 86400)
        except Exception as e:
            logger.warning(f"Redis quota fallback for {key}: {e}")
            count = _in_memory_counters.get(key, 0) + 1
            _in_memory_counters[key] = count
    else:
        count = _in_memory_counters.get(key, 0) + 1
        _in_memory_counters[key] = count

    if count > limit:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=(
                f"Has alcanzado tu límite diario de {limit} solicitudes para {resource.upper()}. "
                "Vuelve a intentarlo mañana."
            ),
        )


async def require_llm_quota(
    request: Request,
    user: User = Depends(get_current_user),
) -> None:
    await enforce_daily_quota(request, user, "llm")


async def require_deepl_quota(
    request: Request,
    user: User = Depends(get_current_user),
) -> None:
    await enforce_daily_quota(request, user, "deepl")


async def require_tts_quota(
    request: Request,
    user: User = Depends(get_current_user),
) -> None:
    await enforce_daily_quota(request, user, "tts")
