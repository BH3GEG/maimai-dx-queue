import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from redis.asyncio import Redis

from app.config import Settings
from app.core.events import DomainEvent, EventType
from app.onebot.manager import OneBotManager

logger = logging.getLogger(__name__)


def broadcast_cd_key(arcade_id: int) -> str:
    return f"mq:bot:broadcast_cd:{arcade_id}"


@dataclass
class OutboundMessage:
    self_id: int
    group_id: int
    segments: list[dict[str, Any]]
    event_type: str


class OneBotNotifier:
    """Rate-limited OneBot outbound event queue with failure circuit breaker."""

    def __init__(
        self,
        manager: OneBotManager,
        redis: Redis,
        settings: Settings,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._manager = manager
        self._redis = redis
        self._settings = settings
        self._clock = clock or time.monotonic
        self._queue: asyncio.Queue[OutboundMessage] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._circuit_open_until: float = 0.0
        self._last_sent_at: float = 0.0

    def is_circuit_open(self) -> bool:
        return self._clock() < self._circuit_open_until

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._consumer(), name="onebot-notifier")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def enqueue(self, msg: OutboundMessage) -> None:
        if self.is_circuit_open():
            logger.warning(
                "OneBot proactive broadcast circuit open; dropping event=%s group=%s",
                msg.event_type,
                msg.group_id,
            )
            return
        await self._queue.put(msg)

    async def send_one(self, msg: OutboundMessage) -> bool:
        """Send a single queued message enforcing rate spacing and circuit breaker."""
        if self.is_circuit_open():
            return False

        interval = self._settings.bot_send_interval_sec
        if self._last_sent_at > 0 and interval > 0:
            elapsed = self._clock() - self._last_sent_at
            if elapsed < interval:
                await asyncio.sleep(interval - elapsed)

        try:
            resp = await self._manager.send_group_msg(
                self_id=msg.self_id,
                group_id=msg.group_id,
                segments=msg.segments,
            )
            self._last_sent_at = self._clock()
            retcode = resp.get("retcode", -1)
            if retcode != 0:
                logger.error(
                    "OneBot send_group_msg returned retcode=%s event=%s resp=%s; opening circuit for %ss",
                    retcode,
                    msg.event_type,
                    resp,
                    self._settings.bot_circuit_breaker_sec,
                )
                self._circuit_open_until = self._clock() + self._settings.bot_circuit_breaker_sec
                return False
            return True
        except Exception:
            self._last_sent_at = self._clock()
            self._circuit_open_until = self._clock() + self._settings.bot_circuit_breaker_sec
            logger.exception(
                "OneBot send_group_msg failed event=%s; opening circuit for %ss",
                msg.event_type,
                self._settings.bot_circuit_breaker_sec,
            )
            return False

    async def _consumer(self) -> None:
        while not self._stop_event.is_set():
            try:
                msg = await asyncio.wait_for(self._queue.get(), timeout=0.5)
            except TimeoutError:
                continue
            try:
                await self.send_one(msg)
            finally:
                self._queue.task_done()

    async def handle_event(self, event: DomainEvent) -> None:
        payload = event.payload
        group_id = int(payload.get("qq_group_id") or 0)
        self_id = int(payload.get("bot_self_id") or 0)
        arcade_name = str(payload.get("arcade_name") or f"机台#{event.arcade_id}")
        if group_id <= 0 or self_id <= 0:
            return

        if event.type == EventType.PLAYER_CALLED:
            timeout_sec = int(payload.get("call_timeout_sec") or 120)
            players_raw = payload.get("players")
            if isinstance(players_raw, list) and players_raw:
                called_list = players_raw
            else:
                called_list = [
                    {
                        "nickname": str(payload.get("nickname") or "玩家"),
                        "qq_id": payload.get("qq_id"),
                    }
                ]

            segments: list[dict[str, Any]] = []
            unbound_names: list[str] = []
            has_at = False
            for p in called_list:
                qq_id = p.get("qq_id")
                nick = str(p.get("nickname") or "玩家")
                if qq_id:
                    if has_at:
                        segments.append({"type": "text", "data": {"text": " "}})
                    segments.append({"type": "at", "data": {"qq": str(qq_id)}})
                    has_at = True
                else:
                    unbound_names.append(nick)

            if len(called_list) > 1:
                if has_at and unbound_names:
                    text = (
                        f" 及 {'、'.join(unbound_names)} "
                        f"【{arcade_name}】轮到你们上机啦！请在 {timeout_sec} 秒内到机台刷卡或扫码确认。"
                    )
                elif has_at:
                    text = (
                        f" 【{arcade_name}】轮到你们上机啦！请在 {timeout_sec} 秒内到机台刷卡或扫码确认。"
                    )
                else:
                    text = (
                        f"【{arcade_name}】请 {'、'.join(unbound_names)} "
                        f"在 {timeout_sec} 秒内到机台刷卡或扫码确认上机。"
                    )
            else:
                if has_at:
                    text = (
                        f" 【{arcade_name}】轮到你啦！请在 {timeout_sec} 秒内到机台刷卡或扫码确认上机。"
                    )
                else:
                    text = (
                        f"【{arcade_name}】请 {unbound_names[0]} "
                        f"在 {timeout_sec} 秒内到机台刷卡或扫码确认上机。"
                    )
            segments.append({"type": "text", "data": {"text": text}})
            await self.enqueue(
                OutboundMessage(
                    self_id=self_id,
                    group_id=group_id,
                    segments=segments,
                    event_type=event.type.value,
                )
            )

        elif event.type == EventType.ARCADE_IDLE:
            allowed = await self._redis.set(
                broadcast_cd_key(event.arcade_id),
                "1",
                nx=True,
                ex=self._settings.bot_broadcast_cd_sec,
            )
            if not allowed:
                return
            await self.enqueue(
                OutboundMessage(
                    self_id=self_id,
                    group_id=group_id,
                    segments=[
                        {
                            "type": "text",
                            "data": {"text": f"【{arcade_name}】当前已空闲（0 卡），欢迎出勤！"},
                        }
                    ],
                    event_type=event.type.value,
                )
            )

        elif event.type == EventType.TERMINAL_OFFLINE:
            offline_seconds = int(payload.get("offline_seconds") or 0)
            await self.enqueue(
                OutboundMessage(
                    self_id=self_id,
                    group_id=group_id,
                    segments=[
                        {
                            "type": "text",
                            "data": {
                                "text": f"【告警】{arcade_name} 终端已离线（超过 {offline_seconds} 秒无心跳），请检查网络或电源。"
                            },
                        }
                    ],
                    event_type=event.type.value,
                )
            )
