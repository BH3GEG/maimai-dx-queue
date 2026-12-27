import json
import secrets
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.core.events import DomainEvent, EventBus, EventType
from app.core.redis_client import DistributedLock
from app.db.models import Arcade, NfcCard, Player, QueueLog
from app.terminal.schemas import (
    ArcadeStatus,
    CallingInfo,
    PlayingInfo,
    QueueEntry,
    QueueSnapshot,
    ToastMessage,
)

SLOT_TTL_SEC = 86400
LOCK_TTL_MS = 3000


class QueueServiceError(Exception):
    """Base exception for queue service domain errors."""


class ArcadeNotFoundError(QueueServiceError):
    """Raised when the referenced arcade does not exist."""


class InvalidQrError(QueueServiceError):
    """Raised when a dynamic QR token is missing, invalid, expired, or mismatched."""


class RateLimitError(QueueServiceError):
    """Raised when H5 guest enqueue exceeds IP rate limiting."""


class InvalidPositionError(QueueServiceError):
    """Raised when a kick position is out of range."""


@dataclass
class QueueActionResult:
    ok: bool
    event: str
    toast: ToastMessage
    snapshot: QueueSnapshot
    player_id: int
    nickname: str
    web_token: str | None = None
    bind_code: str | None = None
    position: int | None = None


def state_key(arcade_id: int) -> str:
    return f"mq:arcade:{arcade_id}:state"


def queue_key(arcade_id: int) -> str:
    return f"mq:arcade:{arcade_id}:queue"


def slot_key(slot_id: str) -> str:
    return f"mq:slot:{slot_id}"


def player_slot_key(arcade_id: int) -> str:
    return f"mq:arcade:{arcade_id}:player_slot"


def bind_key(code4: str) -> str:
    return f"mq:bind:{code4}"


def qr_key(qr_code: str) -> str:
    return f"mq:qr:{qr_code}"


def qr_rl_key(arcade_id: int, client_ip: str) -> str:
    return f"mq:qr_rl:{arcade_id}:{client_ip}"


def lock_key(arcade_id: int) -> str:
    return f"mq:lock:arcade:{arcade_id}"


def _parse_slot_ids(raw_json: str | None, legacy_single: str | None) -> list[str]:
    if raw_json:
        try:
            data = json.loads(raw_json)
            if isinstance(data, list):
                return [str(x) for x in data if x]
        except json.JSONDecodeError:
            pass
    if legacy_single:
        return [legacy_single]
    return []


class QueueService:
    """Single source of truth for dual-seat batch-locked queue mutations."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        redis: Redis,
        event_bus: EventBus,
        settings: Settings,
        clock: Callable[[], int] | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._redis = redis
        self._event_bus = event_bus
        self._settings = settings
        self._clock = clock or (lambda: int(time.time()))

    def now(self) -> int:
        return int(self._clock())

    def _max_players(self) -> int:
        return max(1, int(self._settings.max_players_per_round))

    async def _get_arcade(self, session: AsyncSession, arcade_id: int) -> Arcade:
        arcade = await session.get(Arcade, arcade_id)
        if arcade is None:
            raise ArcadeNotFoundError(f"Arcade {arcade_id} not found")
        return arcade

    async def _generate_bind_code(
        self,
        player_id: int,
        arcade_id: int,
        card_hash: str | None = None,
        web_token: str | None = None,
    ) -> str:
        payload = json.dumps(
            {
                "player_id": player_id,
                "card_hash": card_hash,
                "web_token": web_token,
                "arcade_id": arcade_id,
            },
            ensure_ascii=False,
        )
        for _ in range(20):
            code4 = f"{secrets.randbelow(10000):04d}"
            created = await self._redis.set(
                bind_key(code4),
                payload,
                nx=True,
                ex=self._settings.bind_code_ttl_sec,
            )
            if created:
                return code4
        code4 = f"{secrets.randbelow(10000):04d}"
        await self._redis.set(bind_key(code4), payload, ex=self._settings.bind_code_ttl_sec)
        return code4

    async def _log_action(
        self,
        session: AsyncSession,
        arcade_id: int,
        player_id: int,
        action: str,
        card_hash: str | None = None,
        wait_seconds: int = 0,
    ) -> None:
        session.add(
            QueueLog(
                arcade_id=arcade_id,
                player_id=player_id,
                card_hash=card_hash,
                action=action,
                wait_seconds=max(0, int(wait_seconds)),
            )
        )

    async def _get_state(self, arcade_id: int) -> dict[str, Any]:
        raw = await self._redis.hgetall(state_key(arcade_id))
        playing_ids = _parse_slot_ids(
            raw.get("playing_slot_ids"), raw.get("current_slot_id")
        )
        calling_ids = _parse_slot_ids(
            raw.get("calling_slot_ids"), raw.get("calling_slot_id")
        )
        return {
            "status": raw.get("status") or "IDLE",
            "playing_slot_ids": playing_ids,
            "calling_slot_ids": calling_ids,
            "calling_expire_at": int(raw.get("calling_expire_at") or 0),
            "join_window_until": int(raw.get("join_window_until") or 0),
            "pi_last_seen": int(raw.get("pi_last_seen") or 0),
        }

    async def _save_state(
        self,
        arcade_id: int,
        status: str,
        playing_slot_ids: list[str],
        calling_slot_ids: list[str],
        calling_expire_at: int,
        join_window_until: int,
    ) -> None:
        await self._redis.hset(
            state_key(arcade_id),
            mapping={
                "status": status,
                "playing_slot_ids": json.dumps(playing_slot_ids),
                "calling_slot_ids": json.dumps(calling_slot_ids),
                "current_slot_id": playing_slot_ids[0] if playing_slot_ids else "",
                "calling_slot_id": calling_slot_ids[0] if calling_slot_ids else "",
                "calling_expire_at": str(calling_expire_at),
                "join_window_until": str(join_window_until),
            },
        )

    async def _create_slot(
        self,
        slot_id: str,
        player_id: int,
        nickname: str,
        qq_id: int | None,
        card_hash: str | None,
        status: str,
        joined_at: int,
        started_at: int = 0,
        calling_expire_at: int = 0,
    ) -> None:
        await self._redis.hset(
            slot_key(slot_id),
            mapping={
                "player_id": str(player_id),
                "nickname": nickname,
                "qq_id": str(qq_id) if qq_id is not None else "",
                "card_hash": card_hash or "",
                "status": status,
                "joined_at": str(joined_at),
                "started_at": str(started_at),
                "calling_expire_at": str(calling_expire_at),
            },
        )
        await self._redis.expire(slot_key(slot_id), SLOT_TTL_SEC)

    async def _promote_next_batch_or_idle(
        self,
        arcade: Arcade,
        state: dict[str, Any],
        now: int,
        max_slots: int | None = None,
    ) -> DomainEvent:
        """Pop up to max_slots (default max_players_per_round) into CALLING, or go IDLE."""
        limit = max_slots if max_slots is not None else self._max_players()
        expire_at = now + arcade.call_timeout_sec
        called_slot_ids: list[str] = []
        called_players: list[dict[str, Any]] = []

        while len(called_slot_ids) < limit:
            next_slot_id = await self._redis.lpop(queue_key(arcade.id))
            if not next_slot_id:
                break
            next_slot = await self._redis.hgetall(slot_key(next_slot_id))
            if not next_slot or not next_slot.get("player_id"):
                continue
            await self._redis.hset(
                slot_key(next_slot_id),
                mapping={"status": "CALLING", "calling_expire_at": str(expire_at)},
            )
            await self._redis.expire(slot_key(next_slot_id), SLOT_TTL_SEC)
            qq_raw = next_slot.get("qq_id", "")
            called_slot_ids.append(next_slot_id)
            called_players.append(
                {
                    "player_id": int(next_slot["player_id"]),
                    "nickname": next_slot.get("nickname", ""),
                    "qq_id": int(qq_raw) if qq_raw else None,
                    "expire_at": expire_at,
                }
            )

        is_maint = state.get("status") == "MAINTENANCE"
        if called_slot_ids:
            await self._save_state(
                arcade_id=arcade.id,
                status="MAINTENANCE" if is_maint else "CALLING",
                playing_slot_ids=[],
                calling_slot_ids=called_slot_ids,
                calling_expire_at=expire_at,
                join_window_until=0,
            )
            first = called_players[0]
            return DomainEvent(
                type=EventType.PLAYER_CALLED,
                arcade_id=arcade.id,
                payload={
                    "arcade_name": arcade.name,
                    "qq_group_id": arcade.qq_group_id,
                    "bot_self_id": arcade.bot_self_id,
                    "players": called_players,
                    "player_id": first["player_id"],
                    "nickname": first["nickname"],
                    "qq_id": first["qq_id"],
                    "expire_at": expire_at,
                    "call_timeout_sec": arcade.call_timeout_sec,
                },
            )

        await self._save_state(
            arcade_id=arcade.id,
            status="MAINTENANCE" if is_maint else "IDLE",
            playing_slot_ids=[],
            calling_slot_ids=[],
            calling_expire_at=0,
            join_window_until=0,
        )
        return DomainEvent(
            type=EventType.ARCADE_IDLE,
            arcade_id=arcade.id,
            payload={
                "arcade_name": arcade.name,
                "qq_group_id": arcade.qq_group_id,
                "bot_self_id": arcade.bot_self_id,
            },
        )

    async def _build_snapshot_unlocked(
        self,
        arcade: Arcade,
        toast: ToastMessage | None = None,
    ) -> QueueSnapshot:
        state = await self._get_state(arcade.id)
        now = self.now()

        playing_list: list[PlayingInfo] = []
        for sid in state["playing_slot_ids"]:
            slot = await self._redis.hgetall(slot_key(sid))
            if slot:
                since_raw = slot.get("started_at") or slot.get("joined_at") or str(now)
                playing_list.append(
                    PlayingInfo(
                        nickname=slot.get("nickname", "未知玩家"),
                        since_ts=int(since_raw),
                    )
                )

        calling_list: list[CallingInfo] = []
        for sid in state["calling_slot_ids"]:
            slot = await self._redis.hgetall(slot_key(sid))
            if slot:
                expire_at = int(
                    slot.get("calling_expire_at") or state["calling_expire_at"] or 0
                )
                calling_list.append(
                    CallingInfo(
                        nickname=slot.get("nickname", "未知玩家"),
                        expire_at=expire_at,
                    )
                )

        queue_slot_ids = await self._redis.lrange(queue_key(arcade.id), 0, -1)
        waiting_entries: list[QueueEntry] = []
        pos = 0
        for sid in queue_slot_ids:
            slot = await self._redis.hgetall(slot_key(sid))
            if not slot:
                continue
            pos += 1
            waiting_entries.append(
                QueueEntry(pos=pos, nickname=slot.get("nickname", "未知玩家"))
            )

        total_cards = len(playing_list) + len(calling_list) + len(waiting_entries)
        max_players = self._max_players()
        join_window_until = state["join_window_until"]

        if total_cards == 0:
            est_wait_min = 0
        elif (
            len(playing_list) == 1
            and len(playing_list) < max_players
            and not calling_list
            and not waiting_entries
            and now <= join_window_until
        ):
            est_wait_min = 0
        else:
            active_round = 1 if (playing_list or calling_list) else 0
            batches_ahead = active_round + (len(waiting_entries) // max_players)
            est_wait_min = batches_ahead * arcade.avg_round_minutes

        if state["status"] == "MAINTENANCE":
            status: ArcadeStatus = "MAINTENANCE"
        elif calling_list:
            status = "CALLING"
        elif playing_list:
            status = "PLAYING"
        else:
            status = "IDLE"

        return QueueSnapshot(
            arcade_id=arcade.id,
            arcade_name=arcade.name,
            status=status,
            total_cards=total_cards,
            est_wait_min=est_wait_min,
            playing=playing_list[0] if playing_list else None,
            calling=calling_list[0] if calling_list else None,
            playing_list=playing_list,
            calling_list=calling_list,
            join_window_until=join_window_until,
            queue_top=waiting_entries,
            toast=toast,
            server_ts=now,
        )

    async def build_snapshot(
        self,
        arcade_id: int,
        toast: ToastMessage | None = None,
    ) -> QueueSnapshot:
        async with self._session_factory() as session:
            arcade = await self._get_arcade(session, arcade_id)
        return await self._build_snapshot_unlocked(arcade, toast=toast)

    async def _publish_queue_updated(
        self,
        snapshot: QueueSnapshot,
        follow_up_event: DomainEvent | None = None,
    ) -> None:
        await self._event_bus.publish(
            DomainEvent(
                type=EventType.QUEUE_UPDATED,
                arcade_id=snapshot.arcade_id,
                payload={"snapshot": snapshot.model_dump()},
            )
        )
        if follow_up_event is not None:
            await self._event_bus.publish(follow_up_event)

    async def _execute_player_toggle(
        self,
        session: AsyncSession,
        arcade: Arcade,
        player: Player,
        card_hash: str | None,
        bind_code: str | None,
        broadcast_toast: bool,
    ) -> QueueActionResult:
        now = self.now()
        state = await self._get_state(arcade.id)
        playing_ids = list(state["playing_slot_ids"])
        calling_ids = list(state["calling_slot_ids"])
        join_window_until = state["join_window_until"]
        is_maint = state["status"] == "MAINTENANCE"
        max_players = self._max_players()

        existing_slot_id = await self._redis.hget(player_slot_key(arcade.id), str(player.id))
        follow_up_event: DomainEvent | None = None
        position: int | None = None
        ok = True
        event_name = ""
        toast: ToastMessage
        subtitle = f"群发 /绑定 {bind_code} 关联QQ" if bind_code else ""

        if existing_slot_id:
            slot = await self._redis.hgetall(slot_key(existing_slot_id))
            if not slot:
                await self._redis.hdel(player_slot_key(arcade.id), str(player.id))
                playing_ids = [s for s in playing_ids if s != existing_slot_id]
                calling_ids = [s for s in calling_ids if s != existing_slot_id]
                existing_slot_id = None

        if existing_slot_id:
            slot = await self._redis.hgetall(slot_key(existing_slot_id))
            slot_status = slot.get("status", "WAITING")

            if slot_status == "CALLING" or existing_slot_id in calling_ids:
                # Branch A: CALLING -> PLAYING (seat confirmed)
                joined_at = int(slot.get("joined_at") or now)
                wait_seconds = max(0, now - joined_at)
                calling_ids = [s for s in calling_ids if s != existing_slot_id]
                if existing_slot_id not in playing_ids:
                    playing_ids.append(existing_slot_id)
                seat_label = f"{len(playing_ids)}P"
                await self._redis.hset(
                    slot_key(existing_slot_id),
                    mapping={
                        "status": "PLAYING",
                        "started_at": str(now),
                        "calling_expire_at": "0",
                    },
                )
                await self._redis.expire(slot_key(existing_slot_id), SLOT_TTL_SEC)

                next_expire = 0
                if calling_ids:
                    exp_list = []
                    for sid in calling_ids:
                        sdata = await self._redis.hgetall(slot_key(sid))
                        e = int(sdata.get("calling_expire_at") or state["calling_expire_at"] or 0)
                        if e > 0:
                            exp_list.append(e)
                    next_expire = min(exp_list) if exp_list else 0

                new_status = "MAINTENANCE" if is_maint else ("CALLING" if calling_ids else "PLAYING")
                new_join_until = 0
                if not calling_ids and len(playing_ids) < max_players:
                    queue_len_after = await self._redis.llen(queue_key(arcade.id))
                    if queue_len_after == 0:
                        new_join_until = now + self._settings.join_window_sec
                await self._save_state(
                    arcade_id=arcade.id,
                    status=new_status,
                    playing_slot_ids=playing_ids,
                    calling_slot_ids=calling_ids,
                    calling_expire_at=next_expire,
                    join_window_until=new_join_until,
                )
                await self._log_action(
                    session,
                    arcade.id,
                    player.id,
                    "PLAY",
                    card_hash=card_hash,
                    wait_seconds=wait_seconds,
                )
                event_name = "CONFIRMED"
                toast = ToastMessage(
                    level="info",
                    title="确认上机成功",
                    subtitle=f"{seat_label} · {player.nickname}",
                )

            elif slot_status == "PLAYING" or existing_slot_id in playing_ids:
                # Branch B: PLAYING -> exit own seat only; call next batch only when round is empty
                joined_at = int(slot.get("joined_at") or now)
                started_at = int(slot.get("started_at") or joined_at)
                wait_seconds = max(0, started_at - joined_at)
                playing_ids = [s for s in playing_ids if s != existing_slot_id]
                await self._redis.hdel(player_slot_key(arcade.id), str(player.id))
                await self._redis.delete(slot_key(existing_slot_id))
                await self._log_action(
                    session,
                    arcade.id,
                    player.id,
                    "FINISH",
                    card_hash=card_hash,
                    wait_seconds=wait_seconds,
                )
                event_name = "FINISHED"
                if not playing_ids and not calling_ids:
                    follow_up_event = await self._promote_next_batch_or_idle(
                        arcade, state, now
                    )
                    toast = ToastMessage(
                        level="info",
                        title="本局已结束",
                        subtitle=f"{player.nickname} 祝你出勤愉快",
                    )
                else:
                    # Other player(s) still playing or being called for this round; keep locked.
                    new_status = (
                        "MAINTENANCE"
                        if is_maint
                        else ("CALLING" if calling_ids else "PLAYING")
                    )
                    await self._save_state(
                        arcade_id=arcade.id,
                        status=new_status,
                        playing_slot_ids=playing_ids,
                        calling_slot_ids=calling_ids,
                        calling_expire_at=state["calling_expire_at"] if calling_ids else 0,
                        join_window_until=join_window_until if (len(playing_ids) > 0 and not calling_ids) else 0,
                    )
                    toast = ToastMessage(
                        level="info",
                        title="已结束你的席位",
                        subtitle=f"{player.nickname} · 等待同局玩家结束",
                    )

            else:
                # Branch C: WAITING -> voluntary LEAVE
                joined_at = int(slot.get("joined_at") or now)
                wait_seconds = max(0, now - joined_at)
                await self._redis.lrem(queue_key(arcade.id), 0, existing_slot_id)
                await self._redis.hdel(player_slot_key(arcade.id), str(player.id))
                await self._redis.delete(slot_key(existing_slot_id))
                await self._log_action(
                    session,
                    arcade.id,
                    player.id,
                    "LEAVE",
                    card_hash=card_hash,
                    wait_seconds=wait_seconds,
                )
                event_name = "LEFT"
                toast = ToastMessage(
                    level="warn",
                    title="已退出排队",
                    subtitle=player.nickname,
                )
        else:
            # Branch D: not in queue
            if is_maint:
                ok = False
                event_name = "MAINTENANCE"
                toast = ToastMessage(
                    level="error",
                    title="机台维护中",
                    subtitle="暂不接受排队",
                )
            else:
                queue_len = await self._redis.llen(queue_key(arcade.id))
                slot_id = uuid.uuid4().hex
                is_empty_idle = (
                    not playing_ids and not calling_ids and queue_len == 0
                )
                can_join_active_round = (
                    not calling_ids
                    and queue_len == 0
                    and 0 < len(playing_ids) < max_players
                    and now <= join_window_until
                )

                if is_empty_idle:
                    await self._create_slot(
                        slot_id=slot_id,
                        player_id=player.id,
                        nickname=player.nickname,
                        qq_id=player.qq_id,
                        card_hash=card_hash,
                        status="PLAYING",
                        joined_at=now,
                        started_at=now,
                    )
                    await self._redis.hset(player_slot_key(arcade.id), str(player.id), slot_id)
                    new_join_until = (
                        now + self._settings.join_window_sec
                        if max_players > 1
                        else 0
                    )
                    await self._save_state(
                        arcade_id=arcade.id,
                        status="PLAYING",
                        playing_slot_ids=[slot_id],
                        calling_slot_ids=[],
                        calling_expire_at=0,
                        join_window_until=new_join_until,
                    )
                    await self._log_action(
                        session,
                        arcade.id,
                        player.id,
                        "PLAY",
                        card_hash=card_hash,
                        wait_seconds=0,
                    )
                    position = 0
                    event_name = "STARTED"
                    toast = ToastMessage(
                        level="success",
                        title="当前空闲 · 1P 直接上机",
                        subtitle=subtitle or (
                            f"{self._settings.join_window_sec}s 内可再刷 1 卡拼机"
                            if max_players > 1
                            else ""
                        ),
                    )
                elif can_join_active_round:
                    await self._create_slot(
                        slot_id=slot_id,
                        player_id=player.id,
                        nickname=player.nickname,
                        qq_id=player.qq_id,
                        card_hash=card_hash,
                        status="PLAYING",
                        joined_at=now,
                        started_at=now,
                    )
                    await self._redis.hset(player_slot_key(arcade.id), str(player.id), slot_id)
                    playing_ids.append(slot_id)
                    seat_label = f"{len(playing_ids)}P"
                    new_join_until = (
                        join_window_until if len(playing_ids) < max_players else 0
                    )
                    await self._save_state(
                        arcade_id=arcade.id,
                        status="PLAYING",
                        playing_slot_ids=playing_ids,
                        calling_slot_ids=[],
                        calling_expire_at=0,
                        join_window_until=new_join_until,
                    )
                    await self._log_action(
                        session,
                        arcade.id,
                        player.id,
                        "PLAY",
                        card_hash=card_hash,
                        wait_seconds=0,
                    )
                    position = 0
                    event_name = "STARTED"
                    toast = ToastMessage(
                        level="success",
                        title=f"同局拼机 · {seat_label} 直接上机",
                        subtitle=subtitle,
                    )
                else:
                    await self._create_slot(
                        slot_id=slot_id,
                        player_id=player.id,
                        nickname=player.nickname,
                        qq_id=player.qq_id,
                        card_hash=card_hash,
                        status="WAITING",
                        joined_at=now,
                    )
                    await self._redis.hset(player_slot_key(arcade.id), str(player.id), slot_id)
                    position = int(await self._redis.rpush(queue_key(arcade.id), slot_id))
                    await self._log_action(
                        session,
                        arcade.id,
                        player.id,
                        "ENQUEUE",
                        card_hash=card_hash,
                        wait_seconds=0,
                    )
                    event_name = "ENQUEUED"
                    toast = ToastMessage(
                        level="success",
                        title=f"已入队 · 第 {position} 位",
                        subtitle=subtitle,
                    )

        await session.commit()
        ws_toast = (
            ToastMessage(
                level=toast.level,
                title=f"{player.nickname} {toast.title}" if broadcast_toast and ok else toast.title,
                subtitle=toast.subtitle,
            )
            if broadcast_toast
            else None
        )
        snapshot = await self._build_snapshot_unlocked(arcade, toast=ws_toast)
        if ok:
            await self._publish_queue_updated(snapshot, follow_up_event=follow_up_event)

        return QueueActionResult(
            ok=ok,
            event=event_name,
            toast=toast,
            snapshot=snapshot,
            player_id=player.id,
            nickname=player.nickname,
            web_token=player.web_token,
            bind_code=bind_code,
            position=position,
        )

    async def handle_nfc_swipe(
        self,
        arcade_id: int,
        card_hash: str,
        card_type: str,
        ts: int | None = None,
    ) -> QueueActionResult:
        del ts  # Server clock is authoritative for state transitions.
        card_hash_norm = card_hash.lower()
        async with DistributedLock(self._redis, lock_key(arcade_id), ttl_ms=LOCK_TTL_MS):
            async with self._session_factory() as session:
                arcade = await self._get_arcade(session, arcade_id)
                card = await session.get(NfcCard, card_hash_norm)
                bind_code: str | None = None
                if card is None:
                    nickname = f"玩家#{card_hash_norm[:4].upper()}"
                    player = Player(nickname=nickname)
                    session.add(player)
                    await session.flush()
                    card = NfcCard(
                        card_hash=card_hash_norm,
                        card_type=card_type,
                        player_id=player.id,
                        label="默认卡",
                    )
                    session.add(card)
                    await session.flush()
                else:
                    player = await session.get(Player, card.player_id)
                    if player is None:
                        raise QueueServiceError(f"Player missing for card {card_hash_norm}")

                if player.qq_id is None:
                    bind_code = await self._generate_bind_code(
                        player_id=player.id,
                        arcade_id=arcade_id,
                        card_hash=card_hash_norm,
                        web_token=player.web_token,
                    )

                return await self._execute_player_toggle(
                    session=session,
                    arcade=arcade,
                    player=player,
                    card_hash=card_hash_norm,
                    bind_code=bind_code,
                    broadcast_toast=False,
                )

    async def create_qr_token(self, arcade_id: int) -> tuple[str, int]:
        async with self._session_factory() as session:
            await self._get_arcade(session, arcade_id)
        qr_code = secrets.token_hex(8)
        payload = json.dumps({"arcade_id": arcade_id, "created_at": self.now()})
        await self._redis.set(qr_key(qr_code), payload, ex=self._settings.qr_token_ttl_sec)
        return qr_code, self._settings.qr_token_ttl_sec

    async def validate_qr_token(self, arcade_id: int, qr_code: str) -> bool:
        raw = await self._redis.get(qr_key(qr_code))
        if not raw:
            return False
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return False
        return int(data.get("arcade_id", -1)) == arcade_id

    async def handle_h5_action(
        self,
        arcade_id: int,
        qr_code: str,
        web_token: str | None,
        client_ip: str,
    ) -> QueueActionResult:
        if not await self.validate_qr_token(arcade_id, qr_code):
            raise InvalidQrError("二维码已失效，请在机台屏幕重新扫码")

        async with DistributedLock(self._redis, lock_key(arcade_id), ttl_ms=LOCK_TTL_MS):
            if not await self.validate_qr_token(arcade_id, qr_code):
                raise InvalidQrError("二维码已失效，请在机台屏幕重新扫码")

            async with self._session_factory() as session:
                arcade = await self._get_arcade(session, arcade_id)
                player: Player | None = None
                if web_token:
                    player = await session.scalar(
                        select(Player).where(Player.web_token == web_token)
                    )

                if player is None:
                    state = await self._get_state(arcade_id)
                    if state["status"] == "MAINTENANCE":
                        snapshot = await self._build_snapshot_unlocked(arcade)
                        return QueueActionResult(
                            ok=False,
                            event="MAINTENANCE",
                            toast=ToastMessage(
                                level="error",
                                title="机台维护中",
                                subtitle="暂不接受排队",
                            ),
                            snapshot=snapshot,
                            player_id=0,
                            nickname="",
                            web_token=None,
                        )
                    rl_allowed = await self._redis.set(
                        qr_rl_key(arcade_id, client_ip),
                        "1",
                        nx=True,
                        ex=self._settings.qr_rate_limit_sec,
                    )
                    if not rl_allowed:
                        raise RateLimitError("操作过于频繁，请 30 秒后再试")
                    new_token = secrets.token_hex(32)
                    nickname = f"游客#{new_token[:4].upper()}"
                    player = Player(web_token=new_token, nickname=nickname)
                    session.add(player)
                    await session.flush()

                bind_code: str | None = None
                if player.qq_id is None:
                    bind_code = await self._generate_bind_code(
                        player_id=player.id,
                        arcade_id=arcade_id,
                        card_hash=None,
                        web_token=player.web_token,
                    )

                result = await self._execute_player_toggle(
                    session=session,
                    arcade=arcade,
                    player=player,
                    card_hash=None,
                    bind_code=bind_code,
                    broadcast_toast=True,
                )
                if result.ok:
                    await self._redis.delete(qr_key(qr_code))
                return result

    async def next_player(self, arcade_id: int) -> QueueActionResult:
        """Finish all active PLAYING seats and skip pending CALLING seats, then call next batch."""
        async with DistributedLock(self._redis, lock_key(arcade_id), ttl_ms=LOCK_TTL_MS):
            async with self._session_factory() as session:
                arcade = await self._get_arcade(session, arcade_id)
                now = self.now()
                state = await self._get_state(arcade_id)
                playing_ids = state["playing_slot_ids"]
                calling_ids = state["calling_slot_ids"]
                finished_names: list[str] = []
                skipped_names: list[str] = []
                first_player_id = 0
                first_nickname = ""
                follow_up_event: DomainEvent | None = None

                for sid in playing_ids:
                    slot = await self._redis.hgetall(slot_key(sid))
                    if slot and slot.get("player_id"):
                        pid = int(slot["player_id"])
                        nick = slot.get("nickname", "")
                        if not first_player_id:
                            first_player_id = pid
                            first_nickname = nick
                        finished_names.append(nick)
                        joined_at = int(slot.get("joined_at") or now)
                        started_at = int(slot.get("started_at") or joined_at)
                        await self._redis.hdel(player_slot_key(arcade_id), str(pid))
                        await self._log_action(
                            session,
                            arcade_id,
                            pid,
                            "FINISH",
                            card_hash=slot.get("card_hash") or None,
                            wait_seconds=max(0, started_at - joined_at),
                        )
                    await self._redis.delete(slot_key(sid))

                for sid in calling_ids:
                    slot = await self._redis.hgetall(slot_key(sid))
                    if slot and slot.get("player_id"):
                        pid = int(slot["player_id"])
                        nick = slot.get("nickname", "")
                        if not first_player_id:
                            first_player_id = pid
                            first_nickname = nick
                        skipped_names.append(nick)
                        joined_at = int(slot.get("joined_at") or now)
                        await self._redis.hdel(player_slot_key(arcade_id), str(pid))
                        await self._log_action(
                            session,
                            arcade_id,
                            pid,
                            "SKIP",
                            card_hash=slot.get("card_hash") or None,
                            wait_seconds=max(0, now - joined_at),
                        )
                    await self._redis.delete(slot_key(sid))

                if finished_names or skipped_names:
                    follow_up_event = await self._promote_next_batch_or_idle(
                        arcade, state, now
                    )
                    event_name = "NEXT_PLAYER"
                    if finished_names:
                        toast = ToastMessage(
                            level="info",
                            title="已切换下一批",
                            subtitle=f"已结束 {'、'.join(finished_names)}",
                        )
                    else:
                        toast = ToastMessage(
                            level="warn",
                            title="已跳过叫号玩家",
                            subtitle="、".join(skipped_names),
                        )
                else:
                    queue_len = await self._redis.llen(queue_key(arcade_id))
                    if queue_len > 0:
                        follow_up_event = await self._promote_next_batch_or_idle(
                            arcade, state, now
                        )
                        event_name = "NEXT_PLAYER"
                        toast = ToastMessage(level="info", title="已叫下一批")
                    else:
                        event_name = "IDLE"
                        toast = ToastMessage(level="info", title="当前无人排队")

                await session.commit()
                snapshot = await self._build_snapshot_unlocked(arcade, toast=toast)
                await self._publish_queue_updated(snapshot, follow_up_event=follow_up_event)
                return QueueActionResult(
                    ok=True,
                    event=event_name,
                    toast=toast,
                    snapshot=snapshot,
                    player_id=first_player_id,
                    nickname=first_nickname,
                )

    async def skip_expired_calling(self, arcade_id: int, now: int | None = None) -> bool:
        current_ts = self.now() if now is None else now
        async with DistributedLock(self._redis, lock_key(arcade_id), ttl_ms=LOCK_TTL_MS):
            state = await self._get_state(arcade_id)
            calling_ids = state["calling_slot_ids"]
            if not calling_ids:
                return False

            expired_ids: list[str] = []
            remaining_calling: list[str] = []
            remaining_expires: list[int] = []
            for sid in calling_ids:
                slot = await self._redis.hgetall(slot_key(sid))
                if not slot:
                    expired_ids.append(sid)
                    continue
                expire_at = int(
                    slot.get("calling_expire_at") or state["calling_expire_at"] or 0
                )
                if expire_at > 0 and current_ts > expire_at:
                    expired_ids.append(sid)
                else:
                    remaining_calling.append(sid)
                    if expire_at > 0:
                        remaining_expires.append(expire_at)

            if not expired_ids:
                return False

            async with self._session_factory() as session:
                arcade = await self._get_arcade(session, arcade_id)
                skipped_names: list[str] = []
                for sid in expired_ids:
                    slot = await self._redis.hgetall(slot_key(sid))
                    if slot and slot.get("player_id"):
                        pid = int(slot["player_id"])
                        skipped_names.append(slot.get("nickname", ""))
                        joined_at = int(slot.get("joined_at") or current_ts)
                        await self._redis.hdel(player_slot_key(arcade_id), str(pid))
                        await self._log_action(
                            session,
                            arcade_id,
                            pid,
                            "SKIP",
                            card_hash=slot.get("card_hash") or None,
                            wait_seconds=max(0, current_ts - joined_at),
                        )
                    await self._redis.delete(slot_key(sid))

                playing_ids = state["playing_slot_ids"]
                is_maint = state["status"] == "MAINTENANCE"
                follow_up_event: DomainEvent | None = None

                if remaining_calling:
                    await self._save_state(
                        arcade_id=arcade_id,
                        status="MAINTENANCE" if is_maint else "CALLING",
                        playing_slot_ids=playing_ids,
                        calling_slot_ids=remaining_calling,
                        calling_expire_at=min(remaining_expires) if remaining_expires else 0,
                        join_window_until=0,
                    )
                elif playing_ids:
                    # Confirmed player(s) stay locked for this round without mid-round insertion.
                    await self._save_state(
                        arcade_id=arcade_id,
                        status="MAINTENANCE" if is_maint else "PLAYING",
                        playing_slot_ids=playing_ids,
                        calling_slot_ids=[],
                        calling_expire_at=0,
                        join_window_until=0,
                    )
                else:
                    follow_up_event = await self._promote_next_batch_or_idle(
                        arcade, state, current_ts
                    )

                await session.commit()
                toast = ToastMessage(
                    level="warn",
                    title="叫号超时已顺延",
                    subtitle="、".join(skipped_names),
                )
                snapshot = await self._build_snapshot_unlocked(arcade, toast=toast)
                await self._publish_queue_updated(snapshot, follow_up_event=follow_up_event)
                return True

    async def leave_by_qq(self, arcade_id: int, qq_id: int) -> tuple[bool, str]:
        async with DistributedLock(self._redis, lock_key(arcade_id), ttl_ms=LOCK_TTL_MS):
            async with self._session_factory() as session:
                arcade = await self._get_arcade(session, arcade_id)
                player = await session.scalar(select(Player).where(Player.qq_id == qq_id))
                if player is None:
                    return False, "你还没有绑定排卡身份，请先在机台刷卡或扫码后 /绑定。"
                slot_id = await self._redis.hget(player_slot_key(arcade_id), str(player.id))
                if not slot_id:
                    return False, "你当前不在排队中。"
                slot = await self._redis.hgetall(slot_key(slot_id))
                if not slot:
                    await self._redis.hdel(player_slot_key(arcade_id), str(player.id))
                    return False, "你当前不在排队中。"
                if slot.get("status", "") != "WAITING":
                    return False, "当前已叫号或正在游玩，无法远程退卡，请在机台操作。"
                now = self.now()
                joined_at = int(slot.get("joined_at") or now)
                await self._redis.lrem(queue_key(arcade_id), 0, slot_id)
                await self._redis.hdel(player_slot_key(arcade_id), str(player.id))
                await self._redis.delete(slot_key(slot_id))
                await self._log_action(
                    session,
                    arcade_id,
                    player.id,
                    "LEAVE",
                    card_hash=slot.get("card_hash") or None,
                    wait_seconds=max(0, now - joined_at),
                )
                await session.commit()
                snapshot = await self._build_snapshot_unlocked(arcade)
                await self._publish_queue_updated(snapshot)
                return True, f"已为你退出 {arcade.name} 的排队。"

    async def clear_queue(self, arcade_id: int) -> QueueSnapshot:
        async with DistributedLock(self._redis, lock_key(arcade_id), ttl_ms=LOCK_TTL_MS):
            async with self._session_factory() as session:
                arcade = await self._get_arcade(session, arcade_id)
                state = await self._get_state(arcade_id)
                all_slot_ids: set[str] = set(await self._redis.lrange(queue_key(arcade_id), 0, -1))
                all_slot_ids.update(state["playing_slot_ids"])
                all_slot_ids.update(state["calling_slot_ids"])
                for sid in all_slot_ids:
                    slot = await self._redis.hgetall(slot_key(sid))
                    if slot and slot.get("player_id"):
                        await self._log_action(
                            session,
                            arcade_id,
                            int(slot["player_id"]),
                            "KICK",
                            card_hash=slot.get("card_hash") or None,
                        )
                    await self._redis.delete(slot_key(sid))
                await self._redis.delete(queue_key(arcade_id))
                await self._redis.delete(player_slot_key(arcade_id))
                new_status = "MAINTENANCE" if state["status"] == "MAINTENANCE" else "IDLE"
                await self._save_state(
                    arcade_id=arcade_id,
                    status=new_status,
                    playing_slot_ids=[],
                    calling_slot_ids=[],
                    calling_expire_at=0,
                    join_window_until=0,
                )
                await session.commit()
                toast = ToastMessage(level="warn", title="队列已清空")
                snapshot = await self._build_snapshot_unlocked(arcade, toast=toast)
                await self._publish_queue_updated(snapshot)
                return snapshot

    async def kick_position(self, arcade_id: int, pos: int) -> tuple[str, QueueSnapshot]:
        if pos < 1:
            raise InvalidPositionError("序号必须大于等于 1")
        async with DistributedLock(self._redis, lock_key(arcade_id), ttl_ms=LOCK_TTL_MS):
            async with self._session_factory() as session:
                arcade = await self._get_arcade(session, arcade_id)
                slot_ids = await self._redis.lrange(queue_key(arcade_id), 0, -1)
                if pos > len(slot_ids):
                    raise InvalidPositionError(f"当前等待队列共 {len(slot_ids)} 人，序号无效")
                target_slot_id = slot_ids[pos - 1]
                slot = await self._redis.hgetall(slot_key(target_slot_id))
                nickname = slot.get("nickname", "未知玩家")
                await self._redis.lrem(queue_key(arcade_id), 1, target_slot_id)
                if slot and slot.get("player_id"):
                    player_id = int(slot["player_id"])
                    await self._redis.hdel(player_slot_key(arcade_id), str(player_id))
                    await self._log_action(
                        session,
                        arcade_id,
                        player_id,
                        "KICK",
                        card_hash=slot.get("card_hash") or None,
                    )
                await self._redis.delete(slot_key(target_slot_id))
                await session.commit()
                toast = ToastMessage(
                    level="warn",
                    title="已移出队列",
                    subtitle=nickname,
                )
                snapshot = await self._build_snapshot_unlocked(arcade, toast=toast)
                await self._publish_queue_updated(snapshot)
                return nickname, snapshot

    async def set_maintenance(self, arcade_id: int, enabled: bool) -> QueueSnapshot:
        async with DistributedLock(self._redis, lock_key(arcade_id), ttl_ms=LOCK_TTL_MS):
            async with self._session_factory() as session:
                arcade = await self._get_arcade(session, arcade_id)
            state = await self._get_state(arcade_id)
            if enabled:
                new_status = "MAINTENANCE"
                toast = ToastMessage(level="error", title="机台已进入维护")
            else:
                if state["calling_slot_ids"]:
                    new_status = "CALLING"
                elif state["playing_slot_ids"]:
                    new_status = "PLAYING"
                else:
                    new_status = "IDLE"
                toast = ToastMessage(level="success", title="机台已恢复营业")
            await self._save_state(
                arcade_id=arcade_id,
                status=new_status,
                playing_slot_ids=state["playing_slot_ids"],
                calling_slot_ids=state["calling_slot_ids"],
                calling_expire_at=state["calling_expire_at"],
                join_window_until=state["join_window_until"],
            )
            snapshot = await self._build_snapshot_unlocked(arcade, toast=toast)
            await self._publish_queue_updated(snapshot)
            return snapshot

    async def refresh_player_in_queues(
        self,
        player_id: int,
        nickname: str,
        qq_id: int | None,
        merge_from_player_id: int | None = None,
    ) -> None:
        async with self._session_factory() as session:
            arcades = list((await session.scalars(select(Arcade))).all())

        for arcade in arcades:
            async with DistributedLock(self._redis, lock_key(arcade.id), ttl_ms=LOCK_TTL_MS):
                changed = False
                ps_key = player_slot_key(arcade.id)
                primary_slot_id = await self._redis.hget(ps_key, str(player_id))

                if merge_from_player_id is not None and merge_from_player_id != player_id:
                    old_slot_id = await self._redis.hget(ps_key, str(merge_from_player_id))
                    if old_slot_id:
                        if primary_slot_id and primary_slot_id != old_slot_id:
                            old_slot = await self._redis.hgetall(slot_key(old_slot_id))
                            primary_slot = await self._redis.hgetall(slot_key(primary_slot_id))
                            rank = {"PLAYING": 3, "CALLING": 2, "WAITING": 1}
                            old_rank = rank.get(old_slot.get("status", "WAITING"), 0)
                            pri_rank = rank.get(primary_slot.get("status", "WAITING"), 0)

                            if old_rank > pri_rank:
                                drop_id, keep_id = primary_slot_id, old_slot_id
                            else:
                                drop_id, keep_id = old_slot_id, primary_slot_id

                            await self._redis.lrem(queue_key(arcade.id), 0, drop_id)
                            await self._redis.delete(slot_key(drop_id))
                            state = await self._get_state(arcade.id)
                            if drop_id in state["playing_slot_ids"] or drop_id in state["calling_slot_ids"]:
                                await self._save_state(
                                    arcade_id=arcade.id,
                                    status=state["status"],
                                    playing_slot_ids=[s for s in state["playing_slot_ids"] if s != drop_id],
                                    calling_slot_ids=[s for s in state["calling_slot_ids"] if s != drop_id],
                                    calling_expire_at=state["calling_expire_at"],
                                    join_window_until=state["join_window_until"],
                                )
                            await self._redis.hset(ps_key, str(player_id), keep_id)
                            await self._redis.hdel(ps_key, str(merge_from_player_id))
                            primary_slot_id = keep_id
                            changed = True
                        else:
                            await self._redis.hset(ps_key, str(player_id), old_slot_id)
                            await self._redis.hdel(ps_key, str(merge_from_player_id))
                            primary_slot_id = old_slot_id
                            changed = True

                if primary_slot_id and await self._redis.exists(slot_key(primary_slot_id)):
                    await self._redis.hset(
                        slot_key(primary_slot_id),
                        mapping={
                            "player_id": str(player_id),
                            "nickname": nickname,
                            "qq_id": str(qq_id) if qq_id is not None else "",
                        },
                    )
                    changed = True

                if changed:
                    snapshot = await self._build_snapshot_unlocked(arcade)
                    await self._publish_queue_updated(snapshot)

    async def touch_pi_heartbeat(self, arcade_id: int) -> None:
        now = self.now()
        await self._redis.hset(state_key(arcade_id), mapping={"pi_last_seen": str(now)})
        async with self._session_factory() as session:
            arcade = await session.get(Arcade, arcade_id)
            if arcade is not None and arcade.status != "ONLINE":
                arcade.status = "ONLINE"
                await session.commit()

    def format_queue_message(
        self,
        snapshot: QueueSnapshot,
        short_name: str = "",
    ) -> str:
        status_map: dict[str, str] = {
            "IDLE": "空闲",
            "PLAYING": "游玩中",
            "CALLING": "叫号中",
            "MAINTENANCE": "维护中",
        }
        primary_short = ""
        if short_name:
            for part in short_name.replace("，", ",").replace("/", ",").split(","):
                cleaned = part.strip()
                if cleaned:
                    primary_short = cleaned
                    break
        title = (
            f"【{snapshot.arcade_name}（{primary_short}）】"
            if primary_short and primary_short != snapshot.arcade_name
            else f"【{snapshot.arcade_name}】"
        )
        lines = [
            f"{title}状态：{status_map.get(snapshot.status, snapshot.status)}",
            f"当前总卡数：{snapshot.total_cards} 卡 | 预计等待：约 {snapshot.est_wait_min} 分钟",
        ]
        if snapshot.playing_list:
            names = "、".join(p.nickname for p in snapshot.playing_list)
            lines.append(f"正在游玩：{names}")
        if snapshot.calling_list:
            parts = [
                f"{c.nickname}（剩 {max(0, c.expire_at - snapshot.server_ts)}s）"
                for c in snapshot.calling_list
            ]
            lines.append(f"正在叫号：{'、'.join(parts)}")
        if snapshot.queue_top:
            preview = "、".join(
                f"{item.pos}.{item.nickname}" for item in snapshot.queue_top[:5]
            )
            extra = len(snapshot.queue_top) - 5
            suffix = f" 等共 {len(snapshot.queue_top)} 人" if extra > 0 else ""
            lines.append(f"排队列表：{preview}{suffix}")
        return "\n".join(lines)

    async def get_arcades_by_group(self, qq_group_id: int) -> list[Arcade]:
        async with self._session_factory() as session:
            return list(
                (
                    await session.scalars(
                        select(Arcade)
                        .where(Arcade.qq_group_id == qq_group_id)
                        .order_by(Arcade.id)
                    )
                ).all()
            )

    async def get_arcade_by_group(self, qq_group_id: int) -> Arcade | None:
        arcades = await self.get_arcades_by_group(qq_group_id)
        return arcades[0] if arcades else None

    async def get_player_waiting_arcade_ids(
        self,
        arcade_ids: list[int],
        qq_id: int,
    ) -> list[int]:
        async with self._session_factory() as session:
            player = await session.scalar(select(Player).where(Player.qq_id == qq_id))
            if player is None:
                return []
        waiting_ids: list[int] = []
        for aid in arcade_ids:
            slot_id = await self._redis.hget(player_slot_key(aid), str(player.id))
            if not slot_id:
                continue
            status = await self._redis.hget(slot_key(slot_id), "status")
            if status == "WAITING":
                waiting_ids.append(aid)
        return waiting_ids

    def as_dict(self, data: Any) -> dict[str, Any]:
        return data.model_dump() if hasattr(data, "model_dump") else dict(data)
