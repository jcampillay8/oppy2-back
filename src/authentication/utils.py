# src/authentication/utils.py

from datetime import datetime, timedelta, timezone
from typing import Any
from jose import jwt
from src.config import settings


def create_access_token(subject: str | Any, expires_delta: timedelta = None) -> str:
    # Usar datetime aware (con zona horaria)
    if expires_delta:
        expire = datetime.now(timezone.utc) + expires_delta
    else:
        expire = datetime.now(timezone.utc) + timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)

    to_encode = {"exp": expire, "sub": str(subject)}
    return jwt.encode(to_encode, settings.JWT_ACCESS_SECRET_KEY, settings.ENCRYPTION_ALGORITHM)


def create_refresh_token(subject: str | Any, expires_delta: timedelta = None) -> str:
    # Cambiar int por timedelta en el type hint y usar timezone.utc
    expire = datetime.now(timezone.utc) + (expires_delta or timedelta(minutes=settings.REFRESH_TOKEN_EXPIRE_MINUTES))
    
    to_encode = {"exp": expire, "sub": str(subject)}
    return jwt.encode(to_encode, settings.JWT_REFRESH_SECRET_KEY, settings.ENCRYPTION_ALGORITHM)

def create_admin_access_token(subject: str | Any, expires_delta: timedelta = None) -> str:
    # Consistencia total con timezone.utc
    expire = datetime.now(timezone.utc) + (expires_delta or timedelta(hours=24))
    
    to_encode = {"exp": expire, "sub": str(subject)}
    return jwt.encode(to_encode, settings.ADMIN_SECRET_KEY, settings.ENCRYPTION_ALGORITHM)


def is_email_allowed(email: str | None) -> bool:
    """Verifica si el correo está autorizado. Si ALLOWED_USER_EMAIL está vacío, permite acceso abierto.
    Soporta uno o varios correos separados por coma."""
    if not settings.ALLOWED_USER_EMAIL or not settings.ALLOWED_USER_EMAIL.strip():
        return True
    if not email:
        return False
    allowed = {e.strip().lower() for e in settings.ALLOWED_USER_EMAIL.split(",") if e.strip()}
    if not allowed:
        return True
    return email.strip().lower() in allowed