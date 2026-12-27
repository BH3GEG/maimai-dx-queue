from urllib.parse import parse_qs, urlparse

from fakeredis.aioredis import FakeRedis
from fastapi.testclient import TestClient

from app.config import Settings
from app.db.session import create_engine_and_sessionmaker
from app.main import create_app


def _card(prefix: str) -> str:
    return (prefix * 64)[:64].lower()


def _make_test_app():
    settings = Settings(
        database_url="sqlite+aiosqlite:///:memory:",
        public_base_url="https://queue.example.com",
        default_arcade_name="舞萌DX #1",
        default_arcade_qq_group_id=111222333,
        default_arcade_bot_self_id=999888777,
        default_device_token="pi-secret",
        onebot_token="ob-secret",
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
    return app


def test_terminal_auth_swipe_action_qr_h5_and_ws():
    app = _make_test_app()
    headers = {"Authorization": "Bearer pi-secret"}

    with TestClient(app) as client:
        # Unauthorized swipe is rejected.
        bad = client.post(
            "/api/v1/terminal/swipe",
            json={"arcade_id": 1, "card_hash": _card("a"), "card_type": "FELICA", "ts": 1735228800},
            headers={"Authorization": "Bearer wrong"},
        )
        assert bad.status_code == 401

        with client.websocket_connect("/ws/terminal?arcade_id=1", headers=headers) as ws:
            initial = ws.receive_json()
            assert initial["type"] == "QUEUE_SNAPSHOT"
            assert initial["status"] == "IDLE"
            assert initial["total_cards"] == 0

            # Heartbeat PING/PONG.
            ws.send_json({"type": "PING"})
            assert ws.receive_json() == {"type": "PONG"}

            # Swipe triggers snapshot broadcast.
            r_swipe = client.post(
                "/api/v1/terminal/swipe",
                json={
                    "arcade_id": 1,
                    "card_hash": _card("a"),
                    "card_type": "FELICA",
                    "ts": 1735228800,
                },
                headers=headers,
            )
            assert r_swipe.status_code == 200
            assert r_swipe.json()["event"] == "STARTED"
            snap_after_swipe = ws.receive_json()
            assert snap_after_swipe["status"] == "PLAYING"
            assert snap_after_swipe["total_cards"] == 1

            # Second swipe joins 2P to fill the round.
            r_swipe2 = client.post(
                "/api/v1/terminal/swipe",
                json={
                    "arcade_id": 1,
                    "card_hash": _card("b"),
                    "card_type": "FELICA",
                    "ts": 1735228801,
                },
                headers=headers,
            )
            assert r_swipe2.status_code == 200
            assert r_swipe2.json()["event"] == "STARTED"
            snap_after_swipe2 = ws.receive_json()
            assert snap_after_swipe2["total_cards"] == 2
            assert len(snap_after_swipe2["playing_list"]) == 2

            # Request dynamic QR code.
            r_qr = client.post("/api/v1/terminal/qr", json={"arcade_id": 1}, headers=headers)
            assert r_qr.status_code == 200
            qr_url = r_qr.json()["url"]
            assert qr_url.startswith("https://queue.example.com/h5/scan?")
            qs = parse_qs(urlparse(qr_url).query)
            qr_code = qs["qr"][0]

            # H5 scan page loads with valid QR.
            page = client.get(f"/h5/scan?aid=1&qr={qr_code}")
            assert page.status_code == 200
            assert "舞萌DX #1" in page.text
            assert "立即排卡" in page.text

            # H5 guest action enqueues, sets HttpOnly cookie, and broadcasts toast to Pi WS.
            h5_resp = client.post(
                "/api/v1/h5/action",
                json={"arcade_id": 1, "qr_code": qr_code},
            )
            assert h5_resp.status_code == 200
            h5_data = h5_resp.json()
            assert h5_data["event"] == "ENQUEUED"
            assert h5_data["nickname"].startswith("游客#")
            assert len(h5_data["bind_code"]) == 4
            assert "web_token" in h5_resp.cookies

            snap_after_h5 = ws.receive_json()
            assert snap_after_h5["total_cards"] == 3
            assert snap_after_h5["toast"] is not None
            assert h5_data["nickname"] in snap_after_h5["toast"]["title"]

            # Second QR + fresh guest from same IP hits 429 rate limit.
            r_qr2 = client.post("/api/v1/terminal/qr", json={"arcade_id": 1}, headers=headers)
            qr_code2 = parse_qs(urlparse(r_qr2.json()["url"]).query)["qr"][0]
            client.cookies.clear()
            rl_resp = client.post(
                "/api/v1/h5/action",
                json={"arcade_id": 1, "qr_code": qr_code2},
            )
            assert rl_resp.status_code == 429
            assert "30 秒" in rl_resp.json()["detail"]

            # Touch NEXT_PLAYER finishes both 1P & 2P and calls the queued guest.
            r_next = client.post(
                "/api/v1/terminal/action",
                json={"arcade_id": 1, "action": "NEXT_PLAYER"},
                headers=headers,
            )
            assert r_next.status_code == 200
            assert r_next.json()["snapshot"]["status"] == "CALLING"
            assert len(r_next.json()["snapshot"]["calling_list"]) == 1
            snap_after_next = ws.receive_json()
            assert snap_after_next["status"] == "CALLING"
