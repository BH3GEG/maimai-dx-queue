from dataclasses import dataclass
from typing import Any

import pytest
import pytest_asyncio
from fakeredis.aioredis import FakeRedis
from sqlalchemy import select

from app.config import Settings
from app.core.events import DomainEvent, EventBus, EventType
from app.core.queue_service import QueueService
from app.db.models import Arcade, NfcCard, Player
from app.db.session import create_engine_and_sessionmaker, hash_token, init_db
from app.onebot.dispatcher import OneBotDispatcher
from app.onebot.notifier import OneBotNotifier, OutboundMessage


class FakeOneBotManager:
    def __init__(self, member_cards: dict[int, str] | None = None, retcode: int = 0) -> None:
        self.sent: list[tuple[int, int, list[dict[str, Any]]]] = []
        self.member_cards = member_cards or {}
        self.retcode = retcode

    async def send_group_msg(
        self, self_id: int, group_id: int, segments: list[dict[str, Any]]
    ) -> dict[str, Any]:
        self.sent.append((self_id, group_id, segments))
        return {"retcode": self.retcode, "status": "ok" if self.retcode == 0 else "failed"}

    async def get_group_member_info(
        self, self_id: int, group_id: int, user_id: int
    ) -> str | None:
        return self.member_cards.get(user_id)


@dataclass
class FakeMonotonic:
    value: float = 100.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def _card(prefix: str) -> str:
    return (prefix * 64)[:64].lower()


def _msg_payload(group_id: int, user_id: int, text: str) -> dict[str, Any]:
    return {
        "post_type": "message",
        "message_type": "group",
        "group_id": group_id,
        "user_id": user_id,
        "message": [{"type": "text", "data": {"text": text}}],
    }


@pytest_asyncio.fixture
async def ob_ctx():
    settings = Settings(
        database_url="sqlite+aiosqlite:///:memory:",
        bot_query_cd_sec=10,
        bot_send_interval_sec=0.0,
        bot_circuit_breaker_sec=60,
        bot_broadcast_cd_sec=180,
    )
    engine, session_factory = create_engine_and_sessionmaker(settings.database_url)
    await init_db(engine)
    async with session_factory() as session:
        arcade = Arcade(
            name="舞萌DX #1",
            qq_group_id=555666,
            bot_self_id=999000,
            device_token_hash=hash_token("dev-tok"),
            avg_round_minutes=12,
            call_timeout_sec=120,
            status="ONLINE",
        )
        admin = Player(qq_id=10001, nickname="管理员", is_admin=True)
        session.add_all([arcade, admin])
        await session.commit()
        await session.refresh(arcade)
        aid = arcade.id

    redis = FakeRedis(decode_responses=True)
    event_bus = EventBus()
    service = QueueService(session_factory, redis, event_bus, settings)
    manager = FakeOneBotManager(member_cards={20002: "群佬阿明"})
    dispatcher = OneBotDispatcher(session_factory, redis, service, manager, settings)  # type: ignore[arg-type]
    clock = FakeMonotonic()
    notifier = OneBotNotifier(manager, redis, settings, clock=clock)  # type: ignore[arg-type]

    yield {
        "settings": settings,
        "engine": engine,
        "session_factory": session_factory,
        "redis": redis,
        "event_bus": event_bus,
        "service": service,
        "manager": manager,
        "dispatcher": dispatcher,
        "notifier": notifier,
        "clock": clock,
        "arcade_id": aid,
        "group_id": 555666,
        "self_id": 999000,
    }
    await redis.aclose()
    await engine.dispose()


@pytest.mark.asyncio
async def test_whitelist_and_query_cooldown(ob_ctx):
    dispatcher: OneBotDispatcher = ob_ctx["dispatcher"]
    manager: FakeOneBotManager = ob_ctx["manager"]
    gid: int = ob_ctx["group_id"]
    sid: int = ob_ctx["self_id"]

    # Non-whitelisted group is ignored.
    res = await dispatcher.handle_event(_msg_payload(999999, 20002, "几卡"), self_id=sid)
    assert res is None
    assert len(manager.sent) == 0

    # First query responds.
    res1 = await dispatcher.handle_event(_msg_payload(gid, 20002, "几卡"), self_id=sid)
    assert res1 is not None and "当前总卡数：0 卡" in res1
    assert len(manager.sent) == 1

    # Immediate repeat hits 10s cooldown.
    res2 = await dispatcher.handle_event(_msg_payload(gid, 20002, "舞萌几卡"), self_id=sid)
    assert res2 is None
    assert len(manager.sent) == 1


@pytest.mark.asyncio
async def test_bind_nfc_then_merge_h5_guest_and_sync_nickname(ob_ctx):
    dispatcher: OneBotDispatcher = ob_ctx["dispatcher"]
    service: QueueService = ob_ctx["service"]
    session_factory = ob_ctx["session_factory"]
    aid: int = ob_ctx["arcade_id"]
    gid: int = ob_ctx["group_id"]
    sid: int = ob_ctx["self_id"]

    # 1. NFC card swipes and binds to QQ 20002 (syncing group card "群佬阿明").
    r_nfc = await service.handle_nfc_swipe(aid, _card("a"), "FELICA")
    assert r_nfc.bind_code is not None
    reply1 = await dispatcher.handle_event(
        _msg_payload(gid, 20002, f"/绑定 {r_nfc.bind_code}"),
        self_id=sid,
    )
    assert reply1 is not None and "群佬阿明" in reply1

    snap = await service.build_snapshot(aid)
    assert snap.playing is not None and snap.playing.nickname == "群佬阿明"

    # 2. Same user later scans H5 QR as a new guest and binds to same QQ 20002 -> merged!
    qr, _ = await service.create_qr_token(aid)
    r_guest = await service.handle_h5_action(aid, qr, web_token=None, client_ip="127.0.0.1")
    assert r_guest.bind_code is not None
    reply2 = await dispatcher.handle_event(
        _msg_payload(gid, 20002, f"/绑定 {r_guest.bind_code}"),
        self_id=sid,
    )
    assert reply2 is not None and "合并绑定" in reply2

    # Verify both NFC card and web_token now belong to the single QQ 20002 player.
    async with session_factory() as session:
        players = list((await session.scalars(select(Player).where(Player.qq_id == 20002))).all())
        assert len(players) == 1
        assert players[0].web_token == r_guest.web_token
        assert players[0].nickname == "群佬阿明"
        card = await session.get(NfcCard, _card("a"))
        assert card is not None and card.player_id == players[0].id

    # Duplicate waiting slot created before merge was cleaned up.
    snap2 = await service.build_snapshot(aid)
    assert snap2.total_cards == 1


@pytest.mark.asyncio
async def test_leave_and_admin_commands_auth(ob_ctx):
    dispatcher: OneBotDispatcher = ob_ctx["dispatcher"]
    service: QueueService = ob_ctx["service"]
    aid: int = ob_ctx["arcade_id"]
    gid: int = ob_ctx["group_id"]
    sid: int = ob_ctx["self_id"]

    # Seed players: A & B playing (full round), C & D waiting.
    await service.handle_nfc_swipe(aid, _card("a"), "FELICA")
    await service.handle_nfc_swipe(aid, _card("b"), "FELICA")
    rc = await service.handle_nfc_swipe(aid, _card("c"), "FELICA")
    await service.handle_nfc_swipe(aid, _card("d"), "FELICA")

    # Bind C to QQ 20002.
    assert rc.bind_code is not None
    await dispatcher.handle_event(_msg_payload(gid, 20002, f"/绑定 {rc.bind_code}"), self_id=sid)

    # Non-admin denied admin commands.
    for cmd in ("/清队", "/踢出 1", "/维护 开", "/维护 关"):
        msg = await dispatcher.handle_event(_msg_payload(gid, 20002, cmd), self_id=sid)
        assert msg is not None and "权限不足" in msg

    # Voluntary /退卡 for waiting player succeeds.
    leave_msg = await dispatcher.handle_event(_msg_payload(gid, 20002, "/退卡"), self_id=sid)
    assert leave_msg is not None and "已为你退出" in leave_msg

    # Admin kicks position 1 (D).
    kick_msg = await dispatcher.handle_event(_msg_payload(gid, 10001, "/踢出 1"), self_id=sid)
    assert kick_msg is not None and "移出第 1 位玩家" in kick_msg

    # Admin toggles maintenance.
    m_on = await dispatcher.handle_event(_msg_payload(gid, 10001, "/维护 开"), self_id=sid)
    assert m_on is not None and "进入维护模式" in m_on
    assert (await service.build_snapshot(aid)).status == "MAINTENANCE"

    m_off = await dispatcher.handle_event(_msg_payload(gid, 10001, "/维护 关"), self_id=sid)
    assert m_off is not None and "恢复排卡" in m_off

    # Admin clears queue.
    clr = await dispatcher.handle_event(_msg_payload(gid, 10001, "/清队"), self_id=sid)
    assert clr is not None and "已清空" in clr
    snap = await service.build_snapshot(aid)
    assert snap.status == "IDLE" and snap.total_cards == 0


@pytest.mark.asyncio
async def test_notifier_at_segment_debounce_and_circuit_breaker(ob_ctx):
    notifier: OneBotNotifier = ob_ctx["notifier"]
    manager: FakeOneBotManager = ob_ctx["manager"]
    clock: FakeMonotonic = ob_ctx["clock"]
    gid: int = ob_ctx["group_id"]
    sid: int = ob_ctx["self_id"]

    # Batch PLAYER_CALLED includes @at segments for both bound QQ players in ONE message.
    await notifier.handle_event(
        DomainEvent(
            type=EventType.PLAYER_CALLED,
            arcade_id=1,
            payload={
                "arcade_name": "舞萌DX #1",
                "qq_group_id": gid,
                "bot_self_id": sid,
                "players": [
                    {"nickname": "阿明", "qq_id": 20002},
                    {"nickname": "小黑", "qq_id": 30003},
                ],
                "call_timeout_sec": 120,
            },
        )
    )
    # ARCADE_IDLE emitted twice -> second is debounced by broadcast_cd.
    idle_ev = DomainEvent(
        type=EventType.ARCADE_IDLE,
        arcade_id=1,
        payload={"arcade_name": "舞萌DX #1", "qq_group_id": gid, "bot_self_id": sid},
    )
    await notifier.handle_event(idle_ev)
    await notifier.handle_event(idle_ev)

    assert notifier._queue.qsize() == 2
    msg1 = notifier._queue.get_nowait()
    assert msg1.segments[0] == {"type": "at", "data": {"qq": "20002"}}
    assert msg1.segments[2] == {"type": "at", "data": {"qq": "30003"}}
    assert await notifier.send_one(msg1) is True

    # Simulate failure retcode -> opens circuit breaker for 60s.
    manager.retcode = 100
    msg2 = notifier._queue.get_nowait()
    assert await notifier.send_one(msg2) is False
    assert notifier.is_circuit_open() is True

    # Proactive messages dropped while circuit open.
    await notifier.enqueue(
        OutboundMessage(
            self_id=sid,
            group_id=gid,
            segments=[{"type": "text", "data": {"text": "test"}}],
            event_type="TERMINAL_OFFLINE",
        )
    )
    assert notifier._queue.qsize() == 0

    # Circuit closes after 60s.
    clock.advance(61)
    assert notifier.is_circuit_open() is False


def test_onebot_ws_concurrent_rpc_no_deadlock():
    from fastapi.testclient import TestClient

    from app.main import create_app

    settings = Settings(
        database_url="sqlite+aiosqlite:///:memory:",
        default_arcade_name="舞萌DX #1",
        default_arcade_qq_group_id=555666,
        default_arcade_bot_self_id=999000,
        default_device_token="dev-tok",
        onebot_token="ob-tok",
        bot_rpc_timeout_sec=2.0,
    )
    engine, session_factory = create_engine_and_sessionmaker(settings.database_url)
    redis = FakeRedis(decode_responses=True)
    app = create_app(
        settings=settings,
        engine=engine,
        session_factory=session_factory,
        redis=redis,
        start_background_tasks=False,
    )

    with TestClient(app) as client:
        # Swipe a card via terminal REST API to obtain a real 4-digit bind code.
        r_swipe = client.post(
            "/api/v1/terminal/swipe",
            json={"arcade_id": 1, "card_hash": _card("f"), "card_type": "FELICA", "ts": 1735228800},
            headers={"Authorization": "Bearer dev-tok"},
        )
        assert r_swipe.status_code == 200
        subtitle = r_swipe.json()["toast"]["subtitle"]
        bind_code = subtitle.split("/绑定 ")[1].split(" ")[0]

        with client.websocket_connect(
            "/ws/onebot",
            headers={"Authorization": "Bearer ob-tok", "X-Self-ID": "999000"},
        ) as ws:
            ws.send_json(_msg_payload(555666, 20002, f"/绑定 {bind_code}"))

            # Server must immediately send get_group_member_info AND receive our echo reply without deadlocking.
            req1 = ws.receive_json()
            assert req1["action"] == "get_group_member_info"
            ws.send_json(
                {
                    "status": "ok",
                    "retcode": 0,
                    "data": {"card": "实时群名片", "nickname": "原昵称"},
                    "echo": req1["echo"],
                }
            )

            # Then server sends the bind success reply containing the synced group card.
            req2 = ws.receive_json()
            assert req2["action"] == "send_group_msg"
            reply_text = req2["params"]["message"][0]["data"]["text"]
            assert "绑定成功" in reply_text
            assert "实时群名片" in reply_text
            ws.send_json({"status": "ok", "retcode": 0, "data": {}, "echo": req2["echo"]})


@pytest.mark.asyncio
async def test_multi_arcade_group_short_name_commands(ob_ctx):
    dispatcher: OneBotDispatcher = ob_ctx["dispatcher"]
    service: QueueService = ob_ctx["service"]
    session_factory = ob_ctx["session_factory"]
    gid: int = ob_ctx["group_id"]
    sid: int = ob_ctx["self_id"]
    aid1: int = ob_ctx["arcade_id"]

    # Give arcade 1 short_name "星光,xg" and add arcade 2 in the SAME group with short_name "万达".
    async with session_factory() as session:
        a1 = await session.get(Arcade, aid1)
        assert a1 is not None
        a1.name = "星光机厅"
        a1.short_name = "星光,xg"
        a2 = Arcade(
            name="万达广场",
            short_name="万达",
            qq_group_id=gid,
            bot_self_id=sid,
            device_token_hash=hash_token("dev-tok-2"),
            avg_round_minutes=12,
            call_timeout_sec=120,
            status="ONLINE",
        )
        session.add(a2)
        await session.commit()
        await session.refresh(a2)
        aid2 = a2.id

    # Enqueue players on both arcades so counts differ clearly.
    await service.handle_nfc_swipe(aid1, _card("a"), "FELICA")
    await service.handle_nfc_swipe(aid1, _card("b"), "FELICA")
    r_c = await service.handle_nfc_swipe(aid1, _card("c"), "FELICA")
    await service.handle_nfc_swipe(aid2, _card("d"), "FELICA")

    # Help menu lists both arcades and their short names.
    help_msg = await dispatcher.handle_event(_msg_payload(gid, 20002, "/帮助"), self_id=sid)
    assert help_msg is not None and "星光 / xg" in help_msg and "万达" in help_msg

    # Query all arcades in group.
    all_msg = await dispatcher.handle_event(_msg_payload(gid, 20002, "几卡"), self_id=sid)
    assert all_msg is not None and "星光机厅（星光）" in all_msg and "万达广场（万达）" in all_msg

    # Query by short name (independent per-arcade cooldown!).
    q1 = await dispatcher.handle_event(_msg_payload(gid, 20002, "星光几卡"), self_id=sid)
    assert q1 is not None and "当前总卡数：3 卡" in q1
    # Same arcade within 10s hits cooldown; second alias also shares arcade cooldown.
    assert await dispatcher.handle_event(_msg_payload(gid, 20002, "xg几卡"), self_id=sid) is None
    # Different arcade is NOT blocked by arcade 1's cooldown.
    q2 = await dispatcher.handle_event(_msg_payload(gid, 20002, "万达几卡"), self_id=sid)
    assert q2 is not None and "当前总卡数：1 卡" in q2

    # Random unmatched "<chat>几卡" is ignored silently; explicit /queue <bad> hints available shorts.
    assert await dispatcher.handle_event(_msg_payload(gid, 20002, "隔壁店几卡"), self_id=sid) is None
    bad_q = await dispatcher.handle_event(_msg_payload(gid, 20002, "/queue 不存在"), self_id=sid)
    assert bad_q is not None and "可用简称" in bad_q

    # Bind C without space (/绑定XXXX) -> auto-detected waiting arcade on /退卡.
    assert r_c.bind_code is not None
    b_msg = await dispatcher.handle_event(
        _msg_payload(gid, 20002, f"/绑定{r_c.bind_code}"), self_id=sid
    )
    assert b_msg is not None and "绑定成功" in b_msg
    leave_auto = await dispatcher.handle_event(_msg_payload(gid, 20002, "/退卡"), self_id=sid)
    assert leave_auto is not None and "星光机厅" in leave_auto

    # Admin commands require short name when group has multiple arcades.
    need_short = await dispatcher.handle_event(_msg_payload(gid, 10001, "/清队"), self_id=sid)
    assert need_short is not None and "请指定简称" in need_short

    # Admin /维护 <简称> 开 and /维护 关 <简称>
    m_on = await dispatcher.handle_event(_msg_payload(gid, 10001, "/维护 星光 开"), self_id=sid)
    assert m_on is not None and "星光机厅" in m_on
    assert (await service.build_snapshot(aid1)).status == "MAINTENANCE"
    assert (await service.build_snapshot(aid2)).status == "PLAYING"

    m_off = await dispatcher.handle_event(_msg_payload(gid, 10001, "/维护 关 xg"), self_id=sid)
    assert m_off is not None and "星光机厅" in m_off

    # Admin /清队 <简称> only clears target arcade.
    clr1 = await dispatcher.handle_event(_msg_payload(gid, 10001, "/清队 星光"), self_id=sid)
    assert clr1 is not None and "星光机厅" in clr1
    assert (await service.build_snapshot(aid1)).total_cards == 0
    assert (await service.build_snapshot(aid2)).total_cards == 1
