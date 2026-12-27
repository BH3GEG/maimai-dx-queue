import time
from unittest.mock import MagicMock, patch

import pygame

from config import TerminalConfig
from nfc_worker import NFCWorker, hash_card_uid
from state import AppState
from ui_renderer import BTN_NEXT_RECT, BTN_QR_RECT, SCREEN_H, SCREEN_W, UIRenderer


def _test_config(**overrides) -> TerminalConfig:
    defaults = dict(
        server_http_url="http://127.0.0.1:8000",
        server_ws_url="ws://127.0.0.1:8000/ws/terminal",
        arcade_id=1,
        device_token="dev-tok",
        nfc_device="tty:AMA1:pn532",
        card_salt="salt123",
        mock_nfc=True,
        windowed=True,
    )
    defaults.update(overrides)
    return TerminalConfig(**defaults)


def test_app_state_lifecycle_and_expiry():
    state = AppState(
        arcade_id=1,
        toast_duration_sec=2.5,
        qr_modal_duration_sec=20.0,
        confirm_next_duration_sec=4.0,
    )
    state.set_ws_connected(True)
    state.show_qr_modal("https://queue.example.com/h5/scan?aid=1&qr=abc", now=10.0)
    assert state.has_active_modal(now=10.5) is True

    # Snapshot with toast automatically closes QR modal and triggers toast.
    state.update_snapshot(
        {
            "arcade_id": 1,
            "arcade_name": "舞萌DX #1",
            "status": "PLAYING",
            "total_cards": 2,
            "est_wait_min": 12,
            "playing": {"nickname": "阿明", "since_ts": 100},
            "calling": None,
            "queue_top": [{"pos": 1, "nickname": "游客#1234"}],
            "toast": {"level": "success", "title": "游客#1234 已入队", "subtitle": "第 1 位"},
            "server_ts": 100,
        },
        now=11.0,
    )
    v = state.get_view(now=11.5)
    assert v.qr_modal is None
    assert v.toast is not None and v.toast.level == "success"

    # Toast expires after 2.5s.
    v_after = state.get_view(now=14.0)
    assert v_after.toast is None

    # Two-step confirmation for next player.
    assert state.request_or_consume_next_confirm(now=20.0) is False
    assert state.get_view(now=21.0).confirm_next_active is True
    assert state.request_or_consume_next_confirm(now=22.0) is True
    assert state.get_view(now=22.1).confirm_next_active is False


def test_nfc_hash_and_cooldown_debounce():
    h1 = hash_card_uid("012e456789abcdef", "salt123")
    h2 = hash_card_uid("012E456789ABCDEF", "salt123")
    assert h1 == h2
    assert len(h1) == 64

    cfg = _test_config(card_cooldown_sec=2.5)
    state = AppState()
    worker = NFCWorker(cfg, state)

    fake_resp = MagicMock()
    fake_resp.status_code = 200
    fake_resp.json.return_value = {
        "ok": True,
        "event": "ENQUEUED",
        "toast": {"level": "success", "title": "已入队", "subtitle": "第 1 位"},
    }
    with patch("nfc_worker.requests.post", return_value=fake_resp) as mock_post:
        assert worker.report_swipe(h1, "FELICA") is True
        # Immediate repeat blocked by 2.5s cooldown.
        assert worker.report_swipe(h1, "FELICA") is False
        assert mock_post.call_count == 1


def test_ui_renderer_all_states_and_hit_test():
    pygame.init()
    try:
        surface = pygame.Surface((SCREEN_W, SCREEN_H))
        renderer = UIRenderer()
        state = AppState()

        # Hit testing buttons vs active modal.
        assert renderer.hit_test(BTN_NEXT_RECT.center, modal_active=False) == "NEXT_PLAYER"
        assert renderer.hit_test(BTN_QR_RECT.center, modal_active=False) == "SHOW_QR"
        assert renderer.hit_test(BTN_NEXT_RECT.center, modal_active=True) == "DISMISS_MODAL"
        assert renderer.hit_test((10, 10), modal_active=False) is None

        # IDLE
        renderer.render(surface, state.get_view())

        # 1P playing with join window open (2P empty · can join)
        now = int(time.time())
        state.set_ws_connected(True)
        state.update_snapshot(
            {
                "arcade_id": 1,
                "arcade_name": "舞萌DX #1",
                "status": "PLAYING",
                "total_cards": 1,
                "est_wait_min": 0,
                "playing": {"nickname": "阿明", "since_ts": now},
                "calling": None,
                "playing_list": [{"nickname": "阿明", "since_ts": now}],
                "calling_list": [],
                "join_window_until": now + 45,
                "queue_top": [],
                "toast": None,
                "server_ts": now,
            }
        )
        renderer.render(surface, state.get_view())

        # 1P + 2P PLAYING + >4 queue entries (plus confirm banner active)
        state.update_snapshot(
            {
                "arcade_id": 1,
                "arcade_name": "舞萌DX #1",
                "status": "PLAYING",
                "total_cards": 7,
                "est_wait_min": 36,
                "playing": {"nickname": "阿明", "since_ts": now},
                "calling": None,
                "playing_list": [
                    {"nickname": "阿明", "since_ts": now},
                    {"nickname": "小红", "since_ts": now},
                ],
                "calling_list": [],
                "join_window_until": 0,
                "queue_top": [
                    {"pos": 1, "nickname": "小黑"},
                    {"pos": 2, "nickname": "游客#7C4B"},
                    {"pos": 3, "nickname": "Miku"},
                    {"pos": 4, "nickname": "老王"},
                    {"pos": 5, "nickname": "小白"},
                ],
                "toast": None,
                "server_ts": now,
            }
        )
        renderer.render(surface, state.get_view())

        # Armed NEXT_PLAYER confirm state on footer bar
        assert state.request_or_consume_next_confirm(now=time.monotonic()) is False
        renderer.render(surface, state.get_view())
        state.clear_next_confirm()

        # 1P playing + 2P calling mixed state
        state.update_snapshot(
            {
                "arcade_id": 1,
                "arcade_name": "舞萌DX #1",
                "status": "CALLING",
                "total_cards": 3,
                "est_wait_min": 12,
                "playing": {"nickname": "阿明", "since_ts": now},
                "calling": {"nickname": "小黑", "expire_at": now + 90},
                "playing_list": [{"nickname": "阿明", "since_ts": now}],
                "calling_list": [{"nickname": "小黑", "expire_at": now + 90}],
                "join_window_until": 0,
                "queue_top": [{"pos": 1, "nickname": "老王"}],
                "toast": None,
                "server_ts": now,
            }
        )
        renderer.render(surface, state.get_view())

        # Both 1P and 2P calling
        state.update_snapshot(
            {
                "arcade_id": 1,
                "arcade_name": "舞萌DX #1",
                "status": "CALLING",
                "total_cards": 2,
                "est_wait_min": 12,
                "playing": None,
                "calling": {"nickname": "小黑", "expire_at": now + 90},
                "playing_list": [],
                "calling_list": [
                    {"nickname": "小黑", "expire_at": now + 90},
                    {"nickname": "老王", "expire_at": now + 90},
                ],
                "join_window_until": 0,
                "queue_top": [],
                "toast": None,
                "server_ts": now,
            }
        )
        renderer.render(surface, state.get_view())

        # 1P playing with round locked (join window closed)
        state.update_snapshot(
            {
                "arcade_id": 1,
                "arcade_name": "舞萌DX #1",
                "status": "PLAYING",
                "total_cards": 1,
                "est_wait_min": 12,
                "playing": {"nickname": "阿明", "since_ts": now},
                "calling": None,
                "playing_list": [{"nickname": "阿明", "since_ts": now}],
                "calling_list": [],
                "join_window_until": 0,
                "queue_top": [],
                "toast": None,
                "server_ts": now,
            }
        )
        renderer.render(surface, state.get_view())

        # MAINTENANCE
        state.update_snapshot(
            {
                "arcade_id": 1,
                "arcade_name": "舞萌DX #1",
                "status": "MAINTENANCE",
                "total_cards": 0,
                "est_wait_min": 0,
                "playing": None,
                "calling": None,
                "queue_top": [],
                "toast": None,
                "server_ts": int(time.time()),
            }
        )
        renderer.render(surface, state.get_view())

        # QR Modal
        state.show_qr_modal("https://queue.example.com/h5/scan?aid=1&qr=deadbeef")
        renderer.render(surface, state.get_view())
        state.dismiss_qr_modal()

        # All 4 toast levels
        for lvl in ("success", "info", "warn", "error"):
            state.show_toast(lvl, f"标题 {lvl}", "副标题")
            renderer.render(surface, state.get_view())
    finally:
        pygame.quit()


def test_estimated_server_ts_handles_clock_skew():
    state = AppState(arcade_id=1)
    # Simulate server clock 1 year behind/ahead of local machine.
    fake_server_ts = 1_700_000_000
    state.update_snapshot(
        {
            "arcade_id": 1,
            "arcade_name": "舞萌DX #1",
            "status": "PLAYING",
            "total_cards": 1,
            "est_wait_min": 0,
            "playing": {"nickname": "阿明", "since_ts": fake_server_ts},
            "calling": None,
            "playing_list": [{"nickname": "阿明", "since_ts": fake_server_ts}],
            "calling_list": [],
            "join_window_until": fake_server_ts + 60,
            "queue_top": [],
            "toast": None,
            "server_ts": fake_server_ts,
        },
        now=100.0,
    )
    view = state.get_view(now=115.0)
    assert view.estimated_server_ts(now_mono=115.0) == fake_server_ts + 15
    assert int(view.snapshot["join_window_until"]) - view.estimated_server_ts(now_mono=115.0) == 45

    pygame.init()
    try:
        surface = pygame.Surface((SCREEN_W, SCREEN_H))
        renderer = UIRenderer()
        renderer.render(surface, view)
    finally:
        pygame.quit()


def test_audio_player_wav_generation_and_call_dedup(tmp_path):
    import wave

    from audio_player import SFX_PATTERNS, AudioPlayer

    cfg = _test_config(enable_audio=True, enable_tts=True, tts_engine="auto")
    player = AudioPlayer(cfg, sounds_dir=tmp_path, enable_playback=False)

    # All 5 built-in WAV files generated and readable.
    for name in SFX_PATTERNS:
        wav_file = tmp_path / f"{name}.wav"
        assert wav_file.exists()
        with wave.open(str(wav_file), "rb") as wf:
            assert wf.getnchannels() == 1
            assert wf.getnframes() > 0

    played_sfx: list[str] = []
    spoken: list[str] = []
    player.play_sfx = played_sfx.append  # type: ignore[method-assign]
    player.speak = spoken.append  # type: ignore[method-assign]

    state = AppState(arcade_id=1, audio_player=player)
    snap_call = {
        "arcade_id": 1,
        "arcade_name": "星光机厅",
        "status": "CALLING",
        "total_cards": 2,
        "est_wait_min": 12,
        "playing": None,
        "calling": {"nickname": "阿明", "expire_at": 1000},
        "playing_list": [],
        "calling_list": [
            {"nickname": "阿明", "expire_at": 1000},
            {"nickname": "小黑", "expire_at": 1000},
        ],
        "join_window_until": 0,
        "queue_top": [],
        "toast": None,
        "server_ts": 900,
    }
    state.update_snapshot(snap_call)
    # Duplicate snapshot with same calling batch does NOT re-announce.
    state.update_snapshot(snap_call)
    assert played_sfx == ["call"]
    assert spoken == ["请 阿明，小黑 上机"]

    # New calling batch triggers again.
    snap_call2 = dict(
        snap_call,
        calling_list=[{"nickname": "老王", "expire_at": 1200}],
    )
    state.update_snapshot(snap_call2)
    assert played_sfx == ["call", "call"]
    assert spoken[-1] == "请 老王 上机"

    # Toast triggers corresponding SFX + speech.
    state.show_toast("success", "已入队 · 第 1 位", "")
    assert played_sfx[-1] == "success"
    assert "已入队" in spoken[-1]


def test_framebuffer_output_rgb565_and_xrgb8888(tmp_path):
    from fb_backend import FramebufferOutput

    pygame.init()
    try:
        src = pygame.Surface((480, 320))
        src.fill((255, 0, 0))

        # 16-bit RGB565
        fb16_path = tmp_path / "fb16"
        fb16 = FramebufferOutput(str(fb16_path), size=(480, 320), bpp=16, stride=960)
        fb16.present(src)
        fb16.close()
        data16 = fb16_path.read_bytes()
        assert len(data16) == 480 * 320 * 2
        # Pure red in RGB565 little-endian is 0xF800 -> bytes \x00\xf8
        assert data16[:2] == b"\x00\xf8"

        # 32-bit XRGB8888 with extra stride padding
        fb32_path = tmp_path / "fb32"
        fb32 = FramebufferOutput(str(fb32_path), size=(480, 320), bpp=32, stride=2048)
        fb32.present(src)
        fb32.close()
        data32 = fb32_path.read_bytes()
        assert len(data32) == 2048 * 320
        assert any(b != 0 for b in data32[:4])

        # Horizontal flip moves left-side marker pixel to the right edge
        asym = pygame.Surface((480, 320))
        asym.fill((0, 0, 0))
        asym.set_at((0, 0), (255, 0, 0))
        fb_flip_path = tmp_path / "fb_flip"
        fb_flip = FramebufferOutput(
            str(fb_flip_path), size=(480, 320), bpp=16, stride=960, flip_x=True
        )
        fb_flip.present(asym)
        fb_flip.close()
        flip_data = fb_flip_path.read_bytes()
        assert flip_data[:2] == b"\x00\x00"
        assert flip_data[479 * 2 : 480 * 2] == b"\x00\xf8"

        # Auto-rotate landscape 480x320 UI into portrait 320x480 SPI framebuffer
        portrait_path = tmp_path / "fb_portrait"
        fb_p = FramebufferOutput(
            str(portrait_path), size=(320, 480), bpp=16, stride=640, rotate="auto"
        )
        marker = pygame.Surface((480, 320))
        marker.fill((0, 0, 0))
        marker.set_at((0, 0), (255, 0, 0))
        fb_p.present(marker)
        fb_p.close()
        pdata = portrait_path.read_bytes()
        assert len(pdata) == 320 * 480 * 2
        # pygame.transform.rotate(src, 90) maps top-left (0,0) -> bottom-left (0,479)
        bot_left_off = (479 * 320 + 0) * 2
        assert pdata[bot_left_off : bot_left_off + 2] == b"\x00\xf8"
    finally:
        pygame.quit()


def test_touch_coordinate_mapping():
    from fb_backend import map_touch_coords

    # Swap X/Y without inversion
    assert map_touch_coords(0, 4095, 0, 4095, 0, 4095, 480, 320, swap_xy=True) == (479, 0)
    assert map_touch_coords(4095, 0, 0, 4095, 0, 4095, 480, 320, swap_xy=True) == (0, 319)
    # With X/Y inversion
    assert (
        map_touch_coords(0, 0, 0, 4095, 0, 4095, 480, 320, swap_xy=False, inv_x=True, inv_y=True)
        == (479, 319)
    )
    # Out-of-bounds clamping
    assert map_touch_coords(-500, 9999, 0, 4095, 0, 4095, 480, 320, swap_xy=False) == (0, 319)


def test_gpio_button_debouncer_and_line_request():
    import struct

    from gpio_buttons import (
        GPIO_V2_LINE_FLAG_BIAS_PULL_UP,
        GPIO_V2_LINE_FLAG_EDGE_FALLING,
        GPIO_V2_LINE_FLAG_INPUT,
        LINE_REQUEST_SIZE,
        ButtonDebouncer,
        build_line_request,
    )

    debouncer = ButtonDebouncer(debounce_sec=0.22)
    assert debouncer.allow(5, now=1.00) is True
    assert debouncer.allow(5, now=1.10) is False
    # Independent pin is not blocked by pin 5's cooldown.
    assert debouncer.allow(26, now=1.10) is True
    assert debouncer.allow(5, now=1.25) is True

    buf = build_line_request([5, 26], consumer="maimai-buttons")
    assert len(buf) == LINE_REQUEST_SIZE == 592
    assert struct.unpack_from("<II", buf, 0) == (5, 26)
    consumer = bytes(buf[256:288]).split(b"\x00", 1)[0].decode("ascii")
    assert consumer == "maimai-buttons"
    flags = struct.unpack_from("<Q", buf, 288)[0]
    assert flags == (
        GPIO_V2_LINE_FLAG_INPUT
        | GPIO_V2_LINE_FLAG_EDGE_FALLING
        | GPIO_V2_LINE_FLAG_BIAS_PULL_UP
    )
    num_lines, ev_buf_size = struct.unpack_from("<II", buf, 560)
    assert num_lines == 2
    assert ev_buf_size == 16


def test_dispatch_ui_action_button_flows():
    from main import _request_next_player, _request_qr, dispatch_ui_action

    cfg = _test_config()
    state = AppState(arcade_id=1, confirm_next_duration_sec=4.0)
    spawned: list = []

    # First press of Button 1 arms confirm without sending HTTP request.
    assert dispatch_ui_action("NEXT_PLAYER", cfg, state, spawn_worker=spawned.append) == "NEXT_ARMED"
    assert state.get_view().confirm_next_active is True
    assert spawned == []

    # Button 2 clears armed confirm and triggers QR request.
    assert dispatch_ui_action("SHOW_QR", cfg, state, spawn_worker=spawned.append) == "QR_SENT"
    assert state.get_view().confirm_next_active is False
    assert spawned == [_request_qr]

    # Arm and confirm NEXT_PLAYER with 2 consecutive presses.
    assert dispatch_ui_action("NEXT_PLAYER", cfg, state, spawn_worker=spawned.append) == "NEXT_ARMED"
    assert dispatch_ui_action("NEXT_PLAYER", cfg, state, spawn_worker=spawned.append) == "NEXT_SENT"
    assert spawned == [_request_qr, _request_next_player]

    # Either button dismisses an active QR modal or toast without firing actions.
    state.show_qr_modal("https://queue.example.com/h5/scan?aid=1&qr=xyz")
    assert dispatch_ui_action("NEXT_PLAYER", cfg, state, spawn_worker=spawned.append) == "DISMISSED"
    assert state.has_active_modal() is False
    assert len(spawned) == 2

    state.show_toast("success", "已入队", "第 1 位")
    assert dispatch_ui_action("SHOW_QR", cfg, state, spawn_worker=spawned.append) == "DISMISSED"
    assert state.has_active_modal() is False
    assert len(spawned) == 2


def test_nfc_resolve_tty_and_extract_target_uid():
    from types import SimpleNamespace

    from nfc_worker import extract_target_uid, resolve_tty_path

    assert resolve_tty_path("tty:AMA5:pn532") == "/dev/ttyAMA5"
    assert resolve_tty_path("tty:ttyAMA5:pn532") == "/dev/ttyAMA5"
    assert resolve_tty_path("tty:/dev/ttyAMA5:pn532") == "/dev/ttyAMA5"
    assert resolve_tty_path("usb") is None

    # 106A (MIFARE Classic / Type2 / legacy Aime)
    target_a = SimpleNamespace(sensf_res=None, sdd_res=bytes.fromhex("753DA03C"), sensb_res=None)
    assert extract_target_uid(target_a) == ("753DA03C", "ISO14443A")

    # 212F (FeliCa / Amusement IC)
    sensf = b"\x01" + bytes.fromhex("012E456789ABCDEF") + b"\x00" * 10
    target_f = SimpleNamespace(sensf_res=sensf, sdd_res=None, sensb_res=None)
    assert extract_target_uid(target_f) == ("012E456789ABCDEF", "FELICA")

    # 106B
    target_b = SimpleNamespace(
        sensf_res=None, sdd_res=None, sensb_res=b"\x50\x11\x22\x33\x44\x00\x00"
    )
    assert extract_target_uid(target_b) == ("11223344", "ISO14443B")

    # Empty / unknown target
    assert extract_target_uid(SimpleNamespace(sensf_res=None, sdd_res=None, sensb_res=None)) is None


