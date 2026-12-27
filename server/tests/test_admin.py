import hashlib

from fakeredis.aioredis import FakeRedis
from fastapi.testclient import TestClient

from app.config import Settings
from app.db.session import create_engine_and_sessionmaker
from app.main import create_app


def _card(prefix: str) -> str:
    return (prefix * 64)[:64].lower()


def _make_app():
    settings = Settings(
        database_url="sqlite+aiosqlite:///:memory:",
        public_base_url="https://queue.example.com",
        default_arcade_name="星光机厅",
        default_arcade_qq_group_id=100001,
        default_arcade_bot_self_id=900001,
        default_device_token="old-token",
        onebot_token="ob-tok",
        admin_password="super-secret-admin",
        cookie_secure=False,
    )
    engine, session_factory = create_engine_and_sessionmaker(settings.database_url)
    redis = FakeRedis(decode_responses=True)
    return create_app(
        settings=settings,
        engine=engine,
        session_factory=session_factory,
        redis=redis,
        start_background_tasks=False,
    )


def test_admin_auth_arcades_cards_players_and_logs():
    app = _make_app()
    with TestClient(app) as client:
        # Admin page renders HTML.
        page = client.get("/admin")
        assert page.status_code == 200
        assert "maimaiDX 管理后台" in page.text

        # Protected endpoints reject unauthenticated access.
        assert client.get("/api/v1/admin/arcades").status_code == 401

        # Wrong password rejected.
        assert (
            client.post("/api/v1/admin/login", json={"password": "wrong"}).status_code
            == 401
        )

        # Valid login sets HttpOnly session cookie.
        login = client.post(
            "/api/v1/admin/login", json={"password": "super-secret-admin"}
        )
        assert login.status_code == 200
        assert "admin_session" in login.cookies

        # List seeded arcade.
        arcades = client.get("/api/v1/admin/arcades").json()["items"]
        assert len(arcades) == 1
        assert arcades[0]["name"] == "星光机厅"

        # Reset device_token via admin API and verify new token works immediately.
        upd = client.put(
            "/api/v1/admin/arcades/1",
            json={"device_token": "test-device-token"},
        )
        assert upd.status_code == 200
        qr_resp = client.post(
            "/api/v1/terminal/qr",
            json={"arcade_id": 1},
            headers={"Authorization": "Bearer test-device-token"},
        )
        assert qr_resp.status_code == 200

        # Create a second arcade with short_name and update arcade 1 short_name.
        upd_short = client.put(
            "/api/v1/admin/arcades/1",
            json={"short_name": "星光,xg"},
        )
        assert upd_short.status_code == 200
        created = client.post(
            "/api/v1/admin/arcades",
            json={
                "name": "二号店",
                "short_name": "二号",
                "qq_group_id": 123456,
                "bot_self_id": 654321,
                "device_token": "tok-2",
            },
        )
        assert created.status_code == 200
        items = client.get("/api/v1/admin/arcades").json()["items"]
        assert len(items) == 2
        assert items[0]["short_name"] == "星光,xg"
        assert items[1]["short_name"] == "二号"

        # Swipe a temporary NFC card, then bind it to a real QQ via admin API -> live queue updates!
        swipe = client.post(
            "/api/v1/terminal/swipe",
            json={
                "arcade_id": 1,
                "card_hash": _card("a"),
                "card_type": "FELICA",
                "ts": 1735228800,
            },
            headers={"Authorization": "Bearer test-device-token"},
        )
        assert swipe.status_code == 200

        bind_existing = client.post(
            "/api/v1/admin/cards/bind",
            json={
                "card_hash": _card("a"),
                "card_type": "FELICA",
                "qq_id": 20002,
                "nickname": "阿明",
            },
        )
        assert bind_existing.status_code == 200
        assert bind_existing.json()["nickname"] == "阿明"

        # Queue snapshot nickname synced immediately.
        arc1 = client.get("/api/v1/admin/arcades").json()["items"][0]
        assert arc1["snapshot"]["playing_list"][0]["nickname"] == "阿明"

        # Manual card bind using raw UID + CARD_SALT computes exact SHA256.
        raw_uid = "012e456789abcdef"
        salt = "my-salt"
        expected_hash = hashlib.sha256(f"{raw_uid.upper()}{salt}".encode()).hexdigest()
        bind_uid = client.post(
            "/api/v1/admin/cards/bind",
            json={
                "card_uid": raw_uid,
                "card_salt": salt,
                "card_type": "FELICA",
                "qq_id": 30003,
                "nickname": "小黑",
            },
        )
        assert bind_uid.status_code == 200
        assert bind_uid.json()["card_hash"] == expected_hash

        # Swiping the newly bound raw UID card immediately recognizes 小黑.
        swipe2 = client.post(
            "/api/v1/terminal/swipe",
            json={
                "arcade_id": 1,
                "card_hash": expected_hash,
                "card_type": "FELICA",
                "ts": 1735228801,
            },
            headers={"Authorization": "Bearer test-device-token"},
        )
        assert swipe2.status_code == 200
        arc1_after = client.get("/api/v1/admin/arcades").json()["items"][0]
        names = [p["nickname"] for p in arc1_after["snapshot"]["playing_list"]]
        assert names == ["阿明", "小黑"]

        # Queue controls: enqueue 3rd, kick position 1, toggle maintenance, next, clear.
        client.post(
            "/api/v1/terminal/swipe",
            json={
                "arcade_id": 1,
                "card_hash": _card("c"),
                "card_type": "FELICA",
                "ts": 1735228802,
            },
            headers={"Authorization": "Bearer test-device-token"},
        )
        assert client.post("/api/v1/admin/arcades/1/kick/1").status_code == 200
        assert (
            client.post(
                "/api/v1/admin/arcades/1/maintenance", json={"enabled": True}
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/api/v1/admin/arcades/1/maintenance", json={"enabled": False}
            ).status_code
            == 200
        )
        assert client.post("/api/v1/admin/arcades/1/next").status_code == 200
        assert client.post("/api/v1/admin/arcades/1/clear").status_code == 200

        # Logs and delete card.
        logs = client.get("/api/v1/admin/logs?arcade_id=1&limit=20").json()["items"]
        assert len(logs) >= 3
        assert client.delete(f"/api/v1/admin/cards/{expected_hash}").status_code == 200

        # Logout clears cookie.
        client.post("/api/v1/admin/logout")
        assert client.get("/api/v1/admin/arcades").status_code == 401


def test_init_db_migrates_missing_short_name_column(tmp_path):
    import asyncio
    import sqlite3

    from app.db.session import init_db

    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE arcades (
            id INTEGER PRIMARY KEY,
            name VARCHAR(64) NOT NULL,
            qq_group_id BIGINT NOT NULL,
            bot_self_id BIGINT NOT NULL,
            device_token_hash VARCHAR(64) NOT NULL,
            avg_round_minutes INTEGER NOT NULL DEFAULT 12,
            call_timeout_sec INTEGER NOT NULL DEFAULT 120,
            status VARCHAR(16) NOT NULL DEFAULT 'OFFLINE',
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    conn.execute(
        "INSERT INTO arcades (id, name, qq_group_id, bot_self_id, device_token_hash) VALUES (1, '旧机台', 123, 456, 'abc')"
    )
    conn.commit()
    conn.close()

    async def run():
        engine, _ = create_engine_and_sessionmaker(f"sqlite+aiosqlite:///{db_path}")
        await init_db(engine)
        await engine.dispose()

    asyncio.run(run())

    conn2 = sqlite3.connect(db_path)
    cols = {row[1] for row in conn2.execute("PRAGMA table_info(arcades)").fetchall()}
    row = conn2.execute("SELECT name, short_name FROM arcades WHERE id=1").fetchone()
    conn2.close()
    assert "short_name" in cols
    assert row == ("旧机台", "")
