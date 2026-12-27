import json
from dataclasses import dataclass

import pytest
import pytest_asyncio
from fakeredis.aioredis import FakeRedis
from sqlalchemy import select

from app.config import Settings
from app.core.events import DomainEvent, EventBus, EventType
from app.core.queue_service import (
    InvalidQrError,
    QueueService,
    RateLimitError,
    bind_key,
    state_key,
)
from app.core.scheduler import QueueScheduler
from app.db.models import Arcade, NfcCard, Player, QueueLog
from app.db.session import create_engine_and_sessionmaker, hash_token, init_db


@dataclass
class MutableClock:
    ts: int = 1_735_228_800

    def __call__(self) -> int:
        return self.ts

    def advance(self, seconds: int) -> None:
        self.ts += seconds


@pytest_asyncio.fixture
async def ctx():
    settings = Settings(
        database_url="sqlite+aiosqlite:///:memory:",
        redis_url="redis://localhost:6379/0",
        default_device_token="dev-token-123",
        max_players_per_round=2,
        join_window_sec=60,
    )
    engine, session_factory = create_engine_and_sessionmaker(settings.database_url)
    await init_db(engine)
    async with session_factory() as session:
        arcade = Arcade(
            name="舞萌DX #1",
            qq_group_id=123456789,
            bot_self_id=987654321,
            device_token_hash=hash_token("dev-token-123"),
            avg_round_minutes=12,
            call_timeout_sec=120,
            status="ONLINE",
        )
        session.add(arcade)
        await session.commit()
        await session.refresh(arcade)
        arcade_id = arcade.id

    redis = FakeRedis(decode_responses=True)
    event_bus = EventBus()
    events: list[DomainEvent] = []

    async def capture(ev: DomainEvent) -> None:
        events.append(ev)

    for et in EventType:
        event_bus.subscribe(et, capture)

    clock = MutableClock()
    service = QueueService(session_factory, redis, event_bus, settings, clock=clock)
    scheduler = QueueScheduler(session_factory, redis, service, event_bus, settings, clock=clock)
    yield {
        "settings": settings,
        "engine": engine,
        "session_factory": session_factory,
        "redis": redis,
        "event_bus": event_bus,
        "events": events,
        "clock": clock,
        "service": service,
        "scheduler": scheduler,
        "arcade_id": arcade_id,
    }
    await redis.aclose()
    await engine.dispose()


def _card(prefix: str) -> str:
    return (prefix * 64)[:64].lower()


@pytest.mark.asyncio
async def test_dual_seat_join_window_and_batch_wait_estimate(ctx):
    service: QueueService = ctx["service"]
    redis: FakeRedis = ctx["redis"]
    aid: int = ctx["arcade_id"]

    # 1P starts on IDLE arcade -> opens 60s join window, wait estimate is 0 min.
    r1 = await service.handle_nfc_swipe(aid, _card("a"), "FELICA")
    assert r1.ok is True
    assert r1.event == "STARTED"
    assert r1.toast.title == "当前空闲 · 1P 直接上机"
    assert r1.bind_code is not None and len(r1.bind_code) == 4
    assert r1.toast.subtitle == f"群发 /绑定 {r1.bind_code} 关联QQ"
    assert r1.snapshot.total_cards == 1
    assert r1.snapshot.est_wait_min == 0
    assert r1.snapshot.join_window_until > r1.snapshot.server_ts

    bind_raw = await redis.get(bind_key(r1.bind_code))
    assert bind_raw is not None
    assert json.loads(bind_raw)["card_hash"] == _card("a")

    # 2P joins within 60s window -> directly PLAYING on 2P, round now locked.
    r2 = await service.handle_nfc_swipe(aid, _card("b"), "ISO14443A")
    assert r2.ok is True
    assert r2.event == "STARTED"
    assert r2.toast.title == "同局拼机 · 2P 直接上机"
    assert r2.snapshot.total_cards == 2
    assert len(r2.snapshot.playing_list) == 2
    assert r2.snapshot.join_window_until == 0
    assert r2.snapshot.est_wait_min == 12

    # 3rd and 4th players enter queue (same next batch -> 12 min); 5th -> 24 min.
    r3 = await service.handle_nfc_swipe(aid, _card("c"), "FELICA")
    assert r3.event == "ENQUEUED" and r3.position == 1
    assert r3.snapshot.total_cards == 3 and r3.snapshot.est_wait_min == 12

    r4 = await service.handle_nfc_swipe(aid, _card("d"), "FELICA")
    assert r4.event == "ENQUEUED" and r4.position == 2
    assert r4.snapshot.total_cards == 4 and r4.snapshot.est_wait_min == 24

    r5 = await service.handle_nfc_swipe(aid, _card("e"), "FELICA")
    assert r5.event == "ENQUEUED" and r5.position == 3
    assert r5.snapshot.total_cards == 5 and r5.snapshot.est_wait_min == 24


@pytest.mark.asyncio
async def test_round_locked_after_join_window_expires(ctx):
    service: QueueService = ctx["service"]
    clock: MutableClock = ctx["clock"]
    aid: int = ctx["arcade_id"]

    # 1P starts solo.
    r1 = await service.handle_nfc_swipe(aid, _card("a"), "FELICA")
    assert r1.event == "STARTED"

    # After 61s the join window has expired; 2nd player must queue instead of joining mid-round.
    clock.advance(61)
    r2 = await service.handle_nfc_swipe(aid, _card("b"), "FELICA")
    assert r2.event == "ENQUEUED"
    assert r2.position == 1
    assert len(r2.snapshot.playing_list) == 1
    assert r2.snapshot.est_wait_min == 12


@pytest.mark.asyncio
async def test_one_player_multi_cards_no_duplicate(ctx):
    service: QueueService = ctx["service"]
    aid: int = ctx["arcade_id"]
    session_factory = ctx["session_factory"]

    async with session_factory() as session:
        player = Player(nickname="阿明", qq_id=10001)
        session.add(player)
        await session.flush()
        session.add(NfcCard(card_hash=_card("1"), card_type="FELICA", player_id=player.id))
        session.add(NfcCard(card_hash=_card("2"), card_type="ISO14443A", player_id=player.id))
        await session.commit()

    # Swipe card 1 -> start 1P.
    r1 = await service.handle_nfc_swipe(aid, _card("1"), "FELICA")
    assert r1.event == "STARTED" and r1.bind_code is None

    # Swipe card 2 (same player) -> finishes own seat instead of taking 2P.
    r2 = await service.handle_nfc_swipe(aid, _card("2"), "ISO14443A")
    assert r2.event == "FINISHED"
    assert r2.snapshot.status == "IDLE"
    assert r2.snapshot.total_cards == 0


@pytest.mark.asyncio
async def test_hybrid_exit_batch_call_and_confirm(ctx):
    service: QueueService = ctx["service"]
    events: list[DomainEvent] = ctx["events"]
    aid: int = ctx["arcade_id"]

    # Round 1: A & B playing; C, D, E waiting.
    await service.handle_nfc_swipe(aid, _card("a"), "FELICA")
    await service.handle_nfc_swipe(aid, _card("b"), "FELICA")
    await service.handle_nfc_swipe(aid, _card("c"), "FELICA")
    await service.handle_nfc_swipe(aid, _card("d"), "FELICA")
    await service.handle_nfc_swipe(aid, _card("e"), "FELICA")

    # A exits own seat only -> B stays playing, NO mid-round call yet.
    ra = await service.handle_nfc_swipe(aid, _card("a"), "FELICA")
    assert ra.event == "FINISHED"
    assert ra.toast.title == "已结束你的席位"
    assert ra.snapshot.status == "PLAYING"
    assert len(ra.snapshot.playing_list) == 1
    assert len(ra.snapshot.calling_list) == 0
    assert len(ra.snapshot.queue_top) == 3

    # B exits -> round ends, calls C & D in ONE batch PLAYER_CALLED event.
    rb = await service.handle_nfc_swipe(aid, _card("b"), "FELICA")
    assert rb.event == "FINISHED"
    assert rb.toast.title == "本局已结束"
    assert rb.snapshot.status == "CALLING"
    assert len(rb.snapshot.calling_list) == 2
    assert len(rb.snapshot.queue_top) == 1

    called_events = [e for e in events if e.type == EventType.PLAYER_CALLED]
    assert len(called_events) == 1
    assert len(called_events[0].payload["players"]) == 2

    # C confirms -> 1P PLAYING, D still CALLING.
    rc = await service.handle_nfc_swipe(aid, _card("c"), "FELICA")
    assert rc.event == "CONFIRMED"
    assert "1P" in rc.toast.subtitle
    assert rc.snapshot.status == "CALLING"
    assert len(rc.snapshot.playing_list) == 1
    assert len(rc.snapshot.calling_list) == 1

    # D confirms -> both PLAYING (round full).
    rd = await service.handle_nfc_swipe(aid, _card("d"), "FELICA")
    assert rd.event == "CONFIRMED"
    assert "2P" in rd.toast.subtitle
    assert rd.snapshot.status == "PLAYING"
    assert len(rd.snapshot.playing_list) == 2

    # Touch NEXT_PLAYER finishes both C & D and calls E.
    r_next = await service.next_player(aid)
    assert r_next.snapshot.status == "CALLING"
    assert len(r_next.snapshot.calling_list) == 1
    assert len(r_next.snapshot.queue_top) == 0


@pytest.mark.asyncio
async def test_scheduler_partial_timeout_and_full_batch_skip(ctx):
    service: QueueService = ctx["service"]
    scheduler: QueueScheduler = ctx["scheduler"]
    events: list[DomainEvent] = ctx["events"]
    clock: MutableClock = ctx["clock"]
    aid: int = ctx["arcade_id"]
    session_factory = ctx["session_factory"]

    await service.touch_pi_heartbeat(aid)
    # A & B playing; C, D, E waiting.
    for ch in ("a", "b", "c", "d", "e"):
        await service.handle_nfc_swipe(aid, _card(ch), "FELICA")

    # End round 1 -> calls C & D.
    await service.next_player(aid)
    # C confirms 1P, D does not show up.
    await service.handle_nfc_swipe(aid, _card("c"), "FELICA")

    clock.advance(121)
    await scheduler.run_once()
    snap = await service.build_snapshot(aid)
    # D is skipped, C plays solo without inserting E mid-round!
    assert snap.status == "PLAYING"
    assert len(snap.playing_list) == 1
    assert snap.playing_list[0].nickname == "玩家#CCCC"
    assert len(snap.calling_list) == 0
    assert len(snap.queue_top) == 1
    assert any(e.type == EventType.TERMINAL_OFFLINE for e in events)

    # Now finish C -> calls E.
    await service.handle_nfc_swipe(aid, _card("c"), "FELICA")
    # E ignores call -> skipped -> IDLE.
    clock.advance(121)
    await scheduler.run_once()
    snap2 = await service.build_snapshot(aid)
    assert snap2.status == "IDLE"
    assert snap2.total_cards == 0

    async with session_factory() as session:
        skip_logs = list(
            (await session.scalars(select(QueueLog).where(QueueLog.action == "SKIP"))).all()
        )
        assert len(skip_logs) == 2


@pytest.mark.asyncio
async def test_h5_guest_enqueue_rate_limit_and_token_reuse(ctx):
    service: QueueService = ctx["service"]
    events: list[DomainEvent] = ctx["events"]
    aid: int = ctx["arcade_id"]
    redis: FakeRedis = ctx["redis"]

    # Fill both seats so H5 guest gets queued.
    await service.handle_nfc_swipe(aid, _card("a"), "FELICA")
    await service.handle_nfc_swipe(aid, _card("b"), "FELICA")
    qr1, _ = await service.create_qr_token(aid)

    r_guest = await service.handle_h5_action(aid, qr1, web_token=None, client_ip="10.0.0.1")
    assert r_guest.ok is True
    assert r_guest.event == "ENQUEUED"
    assert r_guest.nickname.startswith("游客#")
    assert r_guest.web_token is not None and len(r_guest.web_token) == 64
    assert r_guest.bind_code is not None and len(r_guest.bind_code) == 4
    assert r_guest.position == 1

    q_events = [e for e in events if e.type == EventType.QUEUE_UPDATED]
    assert q_events[-1].payload["snapshot"]["toast"] is not None
    assert r_guest.nickname in q_events[-1].payload["snapshot"]["toast"]["title"]

    # Single-use QR.
    with pytest.raises(InvalidQrError):
        await service.handle_h5_action(aid, qr1, web_token=None, client_ip="10.0.0.2")

    # Rate limit blocks second new guest from same IP within 30s.
    qr2, _ = await service.create_qr_token(aid)
    with pytest.raises(RateLimitError):
        await service.handle_h5_action(aid, qr2, web_token=None, client_ip="10.0.0.1")

    # Existing guest with web_token can leave queue freely.
    r_leave = await service.handle_h5_action(
        aid, qr2, web_token=r_guest.web_token, client_ip="10.0.0.1"
    )
    assert r_leave.ok is True and r_leave.event == "LEFT"

    ttl = await redis.ttl(f"mq:qr_rl:{aid}:10.0.0.1")
    assert 0 < ttl <= 30
    await redis.delete(f"mq:qr_rl:{aid}:10.0.0.1")
    qr3, _ = await service.create_qr_token(aid)
    r_guest2 = await service.handle_h5_action(aid, qr3, web_token=None, client_ip="10.0.0.1")
    assert r_guest2.ok is True and r_guest2.event == "ENQUEUED"


@pytest.mark.asyncio
async def test_waiting_voluntary_leave_and_maintenance_block(ctx):
    service: QueueService = ctx["service"]
    redis: FakeRedis = ctx["redis"]
    aid: int = ctx["arcade_id"]

    await service.handle_nfc_swipe(aid, _card("a"), "FELICA")
    await service.handle_nfc_swipe(aid, _card("b"), "FELICA")
    r_wait = await service.handle_nfc_swipe(aid, _card("c"), "FELICA")
    assert r_wait.event == "ENQUEUED"

    r_leave = await service.handle_nfc_swipe(aid, _card("c"), "FELICA")
    assert r_leave.event == "LEFT"

    await service.set_maintenance(aid, True)
    assert await redis.hget(state_key(aid), "status") == "MAINTENANCE"
    r_blocked = await service.handle_nfc_swipe(aid, _card("d"), "FELICA")
    assert r_blocked.ok is False and r_blocked.event == "MAINTENANCE"

    snap = await service.set_maintenance(aid, False)
    assert snap.status == "PLAYING"


@pytest.mark.asyncio
async def test_solo_call_confirm_with_empty_queue_opens_join_window(ctx):
    service: QueueService = ctx["service"]
    aid: int = ctx["arcade_id"]

    # A & B play; C queues alone.
    await service.handle_nfc_swipe(aid, _card("a"), "FELICA")
    await service.handle_nfc_swipe(aid, _card("b"), "FELICA")
    await service.handle_nfc_swipe(aid, _card("c"), "FELICA")

    # End round 1 -> C is called alone (queue now empty).
    await service.next_player(aid)
    rc = await service.handle_nfc_swipe(aid, _card("c"), "FELICA")
    assert rc.event == "CONFIRMED"
    assert rc.snapshot.join_window_until > rc.snapshot.server_ts

    # D can join C on 2P within the join window.
    rd = await service.handle_nfc_swipe(aid, _card("d"), "FELICA")
    assert rd.event == "STARTED"
    assert rd.toast.title == "同局拼机 · 2P 直接上机"
    assert len(rd.snapshot.playing_list) == 2
