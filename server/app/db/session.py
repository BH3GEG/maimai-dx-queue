import hashlib
from typing import Any

from sqlalchemy import inspect, select, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.config import Settings
from app.db.models import Arcade, Base


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def create_engine_and_sessionmaker(
    database_url: str,
) -> tuple[AsyncEngine, async_sessionmaker[AsyncSession]]:
    kwargs: dict[str, Any] = {"future": True}
    if database_url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
    engine = create_async_engine(database_url, **kwargs)
    session_factory = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    return engine, session_factory


def _ensure_migrations(sync_conn: Any) -> None:
    inspector = inspect(sync_conn)
    if "arcades" in inspector.get_table_names():
        columns = {col["name"] for col in inspector.get_columns("arcades")}
        if "short_name" not in columns:
            sync_conn.execute(
                text(
                    "ALTER TABLE arcades ADD COLUMN short_name VARCHAR(32) NOT NULL DEFAULT ''"
                )
            )


async def init_db(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_ensure_migrations)


async def seed_default_arcade(
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
) -> Arcade | None:
    if not settings.default_device_token:
        return None
    async with session_factory() as session:
        existing = await session.scalar(select(Arcade).limit(1))
        if existing is not None:
            return existing
        arcade = Arcade(
            name=settings.default_arcade_name,
            short_name=settings.default_arcade_short_name,
            qq_group_id=settings.default_arcade_qq_group_id,
            bot_self_id=settings.default_arcade_bot_self_id,
            device_token_hash=hash_token(settings.default_device_token),
            status="OFFLINE",
        )
        session.add(arcade)
        await session.commit()
        await session.refresh(arcade)
        return arcade
