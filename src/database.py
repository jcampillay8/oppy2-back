# src/database.py
# Manejo de fechas y tipos para sesiones asíncronas
import logging
from datetime import datetime
from typing import AsyncGenerator, Tuple, Dict, Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

# Cliente Redis asincrónico
import redis.asyncio as aioredis

# Componentes principales de SQLAlchemy (asincrónico y ORM)
from sqlalchemy import Boolean, DateTime, MetaData, func
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

# Importamos la configuración central desde src/config.py
from src.config import settings

logger = logging.getLogger(__name__)


def build_async_db_config(raw_url: str | None) -> Tuple[str, Dict[str, Any]]:
    """
    Normaliza cualquier URL de PostgreSQL (incluyendo Neon con sslmode/channel_binding
    y endpoints -pooler) para que funcione correctamente con SQLAlchemy + asyncpg.
    """
    if not raw_url:
        url = (
            f"postgresql+asyncpg://"
            f"{settings.DB_USER}:{settings.DB_PASSWORD}@{settings.DB_HOST}:{settings.DB_PORT}/{settings.DB_NAME}"
        )
        return url, {}

    url = raw_url.strip()
    if url.startswith("postgres://"):
        url = "postgresql+asyncpg://" + url[len("postgres://"):]
    elif url.startswith("postgresql://"):
        url = "postgresql+asyncpg://" + url[len("postgresql://"):]

    parts = urlsplit(url)
    query_params = dict(parse_qsl(parts.query, keep_blank_values=True))
    connect_args: Dict[str, Any] = {}

    sslmode = query_params.pop("sslmode", None)
    query_params.pop("channel_binding", None)  # No soportado como kwarg en asyncpg

    if sslmode and sslmode.lower() not in ("disable", "false", "0"):
        connect_args["ssl"] = True

    # Neon PgBouncer (-pooler) usa transaction pooling: desactivar prepared statement cache
    if parts.hostname and ("-pooler." in parts.hostname or "neon.tech" in parts.hostname):
        connect_args.setdefault("ssl", True)
        connect_args["statement_cache_size"] = 0

    clean_query = urlencode(query_params)
    clean_url = urlunsplit((parts.scheme, parts.netloc, parts.path, clean_query, parts.fragment))
    return clean_url, connect_args


# ---------------------------------------------
# 🔗 Construcción de la URL de conexión a PostgreSQL

DATABASE_URL, DB_CONNECT_ARGS = build_async_db_config(settings.DATABASE_URL)

# ---------------------------------------------
# 🏷️ Metadata con esquema personalizado

# Define el schema a usar por defecto en todas las tablas
metadata = MetaData(schema=settings.DB_SCHEMA)

# ---------------------------------------------
# 🧩 Mixin para quitar campos comunes en casos específicos (como respuestas simplificadas)

class RemoveBaseFieldMixin:
    created_at = None
    updated_at = None
    is_deleted = None

# ---------------------------------------------
# 🧬 Clase base que usarán todos los modelos del proyecto

class BaseModel(DeclarativeBase):
    __abstract__ = True
    metadata = metadata

    # Campos comunes en todos los modelos (auditoría y borrado lógico)
    # NOTA: DateTime(timezone=True) es correcto y fundamental.
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    is_deleted: Mapped[bool] = mapped_column(Boolean, default=False)

    def to_dict(self):
        return {field.name: getattr(self, field.name) for field in self.__table__.c}


# 🚀 Creación del engine asincrónico de SQLAlchemy optimizado (compatible con Neon y local)
_is_neon = "neon.tech" in DATABASE_URL
engine = create_async_engine(
    DATABASE_URL,
    connect_args=DB_CONNECT_ARGS,
    pool_size=10 if _is_neon else 40,
    max_overflow=10 if _is_neon else 20,
    pool_recycle=300 if _is_neon else 3600,
    pool_pre_ping=True,    # Detecta y reconecta sesiones cerradas por scale-to-zero de Neon
    echo=False             # Cámbialo a True solo para debugging de SQL en consola
)

# 🧵 Creador de sesiones asincrónicas
async_session_maker = sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False, # Importante para acceder a atributos tras el commit
    autocommit=False,       # Refuerza que no se haga commit automático
    autoflush=False         # Evita enviar SQL innecesario antes de tiempo
)

# ---------------------------------------------
# 📦 Función que será usada como dependencia en FastAPI

async def get_async_session() -> AsyncGenerator[AsyncSession, None]:
    async with async_session_maker() as session:
        yield session

            
# ---------------------------------------------
# 🧠 Función para crear un pool de conexiones a Redis

def create_redis_pool():
    if settings.REDIS_URL:
        return aioredis.ConnectionPool.from_url(settings.REDIS_URL)
    return aioredis.ConnectionPool(
        host=settings.REDIS_HOST,
        port=settings.REDIS_PORT,
        password=settings.REDIS_PASSWORD,
        db=settings.REDIS_DB,
    )

# Instancia global del pool de Redis para ser reutilizado en toda la app
redis_pool = create_redis_pool()