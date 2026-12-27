from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.admin.router import router as admin_router
from app.config import Settings, get_settings
from app.core.events import EventBus, EventType
from app.core.queue_service import QueueService
from app.core.redis_client import create_redis_client
from app.core.scheduler import QueueScheduler
from app.db.session import create_engine_and_sessionmaker, init_db, seed_default_arcade
from app.h5.router import router as h5_router
from app.onebot.dispatcher import OneBotDispatcher
from app.onebot.manager import OneBotManager
from app.onebot.notifier import OneBotNotifier
from app.onebot.router import router as onebot_router
from app.terminal.router import router as terminal_router
from app.terminal.ws_manager import TerminalWSManager


def create_app(
    settings: Settings | None = None,
    engine: AsyncEngine | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    redis: Redis | None = None,
    start_background_tasks: bool = True,
) -> FastAPI:
    cfg = settings or get_settings()
    owns_engine = engine is None
    owns_redis = redis is None

    if engine is None or session_factory is None:
        engine, session_factory = create_engine_and_sessionmaker(cfg.database_url)
    redis_client = redis or create_redis_client(cfg.redis_url)

    event_bus = EventBus()
    queue_service = QueueService(session_factory, redis_client, event_bus, cfg)
    terminal_ws_manager = TerminalWSManager()
    onebot_manager = OneBotManager(rpc_timeout_sec=cfg.bot_rpc_timeout_sec)
    onebot_notifier = OneBotNotifier(onebot_manager, redis_client, cfg)
    onebot_dispatcher = OneBotDispatcher(
        session_factory, redis_client, queue_service, onebot_manager, cfg
    )
    scheduler = QueueScheduler(session_factory, redis_client, queue_service, event_bus, cfg)

    event_bus.subscribe(EventType.QUEUE_UPDATED, terminal_ws_manager.on_queue_updated)
    event_bus.subscribe(EventType.PLAYER_CALLED, onebot_notifier.handle_event)
    event_bus.subscribe(EventType.ARCADE_IDLE, onebot_notifier.handle_event)
    event_bus.subscribe(EventType.TERMINAL_OFFLINE, onebot_notifier.handle_event)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await init_db(engine)
        await seed_default_arcade(session_factory, cfg)
        if start_background_tasks:
            onebot_notifier.start()
            scheduler.start()
        try:
            yield
        finally:
            if start_background_tasks:
                await scheduler.stop()
                await onebot_notifier.stop()
            if owns_redis:
                await redis_client.aclose()
            if owns_engine:
                await engine.dispose()

    app = FastAPI(title="maimaiDX Queue Server", version="1.0.0", lifespan=lifespan)
    app.state.settings = cfg
    app.state.engine = engine
    app.state.session_factory = session_factory
    app.state.redis = redis_client
    app.state.event_bus = event_bus
    app.state.queue_service = queue_service
    app.state.terminal_ws_manager = terminal_ws_manager
    app.state.onebot_manager = onebot_manager
    app.state.onebot_notifier = onebot_notifier
    app.state.onebot_dispatcher = onebot_dispatcher
    app.state.scheduler = scheduler

    app.include_router(admin_router)
    app.include_router(terminal_router)
    app.include_router(h5_router)
    app.include_router(onebot_router)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "version": "2.0-dual-seat"}

    return app


app = create_app()
