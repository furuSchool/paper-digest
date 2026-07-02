from urllib.parse import parse_qs, urlencode, urlparse, urlunparse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.pool import NullPool, StaticPool
import os
from dotenv import load_dotenv

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite+aiosqlite:///./app.db")
_connect_args: dict = {}

# sqlite:/// → sqlite+aiosqlite:///
if DATABASE_URL.startswith("sqlite:///") and not DATABASE_URL.startswith(
    "sqlite+aiosqlite:///"
):
    DATABASE_URL = DATABASE_URL.replace("sqlite:///", "sqlite+aiosqlite:///", 1)
# postgresql:// → postgresql+asyncpg://
elif DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+asyncpg://", 1)
# postgres:// (Neon/Render/Heroku 互換) → postgresql+asyncpg://
elif DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql+asyncpg://", 1)

if DATABASE_URL.startswith("postgresql+asyncpg://"):
    parsed = urlparse(DATABASE_URL)
    params = parse_qs(parsed.query, keep_blank_values=True)
    ssl_mode = params.pop("sslmode", [None])[0]
    params.pop(
        "channel_binding", None
    )  # asyncpg は channel_binding パラメータを受け付けない
    new_query = urlencode({k: v[0] for k, v in params.items()})
    DATABASE_URL = urlunparse(parsed._replace(query=new_query))
    if ssl_mode in ("require", "verify-ca", "verify-full"):
        _connect_args["ssl"] = True

_IS_SQLITE = DATABASE_URL.startswith("sqlite")

if _IS_SQLITE:
    engine = create_async_engine(
        DATABASE_URL,
        echo=False,
        connect_args=_connect_args,
        poolclass=StaticPool,
    )
else:
    engine = create_async_engine(
        DATABASE_URL,
        echo=False,
        connect_args=_connect_args,
        poolclass=NullPool,
    )
AsyncSessionLocal = async_sessionmaker(
    engine, class_=AsyncSession, expire_on_commit=False
)


class Base(DeclarativeBase):
    pass


async def get_db() -> AsyncSession:
    async with AsyncSessionLocal() as session:
        yield session


async def run_migrations() -> None:
    """既存テーブルへの新カラム追加マイグレーション。カラムが既存の場合は無視する。
    create_all() は新規テーブル作成のみで既存テーブルへのカラム追加は行わないため、
    SQLite・PostgreSQL 両方でこの関数が必要。
    """
    migrations = [
        "ALTER TABLE sources ADD COLUMN dedup_enabled BOOLEAN NOT NULL DEFAULT TRUE",
        "ALTER TABLE sources ADD COLUMN citation_filter_enabled BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE sources ADD COLUMN citation_top_multiplier INTEGER NOT NULL DEFAULT 5",
        "ALTER TABLE sources ADD COLUMN llm_prompt TEXT",
        "ALTER TABLE sources ADD COLUMN last_triggered_at TIMESTAMPTZ",
        "ALTER TABLE sources ADD COLUMN conference_name TEXT",
    ]
    # PostgreSQL では1つの文が失敗するとトランザクション全体がアボートされるため、
    # 各マイグレーションを独立したトランザクションで実行する。
    for sql in migrations:
        try:
            async with engine.begin() as conn:
                await conn.execute(text(sql))
        except Exception:
            pass  # カラムが既に存在する場合は無視


async def init_db() -> None:
    import models  # noqa: F401

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await run_migrations()
