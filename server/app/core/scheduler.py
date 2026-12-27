import asyncio
import logging
import time
from collections.abc import Callable

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.core.events import DomainEvent, EventBus, EventType
from app.core.queue_service import QueueService, state_key
from app.db.models import Arcade

logger = logging.getLogger(__name__)


class QueueScheduler:
    """Periodic 5-second patrol for calling timeouts and Raspberry Pi offline alerts."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        redis: Redis,
        queue_service: QueueService,
        event_bus: EventBus,
        settings: Settings,
        clock: Callable[[], int] | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._redis = redis
        self._queue_service = queue_service
        self._event_bus = event_bus
        self._settings = settings
        self._clock = clock or (lambda: int(time.time()))
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    async def run_once(self) -> None:
        now = int(self._clock())
        async with self._session_factory() as session:
            arcades = list((await session.scalars(select(Arcade))).all())

        for arcade in arcades:
            try:
                await self._queue_service.skip_expired_calling(arcade.id, now=now)
            except Exception:
                logger.exception("Error checking calling timeout for arcade_id=%s", arcade.id)

            if arcade.status == "ONLINE":
                last_seen_raw = await self._redis.hget(state_key(arcade.id), "pi_last_seen")
                last_seen = int(last_seen_raw) if last_seen_raw else 0
                if last_seen > 0 and now - last_seen > self._settings.offline_timeout_sec:
                    async with self._session_factory() as session:
                        db_arcade = await session.get(Arcade, arcade.id)
                        if db_arcade is not None and db_arcade.status == "ONLINE":
                            db_arcade.status = "OFFLINE"
                            await session.commit()
                    await self._event_bus.publish(
                        DomainEvent(
                            type=EventType.TERMINAL_OFFLINE,
                            arcade_id=arcade.id,
                            payload={
                                "arcade_name": arcade.name,
                                "qq_group_id": arcade.qq_group_id,
                                "bot_self_id": arcade.bot_self_id,
                                "last_seen": last_seen,
                                "offline_seconds": now - last_seen,
                            },
                        )
                    )

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.run_once()
            except Exception:
                logger.exception("Scheduler iteration failed")
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=self._settings.scheduler_interval_sec,
                )
            except TimeoutError:
                pass

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._loop(), name="queue-scheduler")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
