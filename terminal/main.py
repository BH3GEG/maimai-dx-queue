import logging
import os
import sys
import threading
import time

import pygame
import requests

from audio_player import AudioPlayer
from config import TerminalConfig
from fb_backend import EvdevTouchReader, FramebufferOutput, find_touch_device
from gpio_buttons import GPIOButtonReader
from nfc_worker import NFCWorker
from state import AppState
from ui_renderer import SCREEN_H, SCREEN_W, UIRenderer
from ws_client import WSClient

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("terminal.main")

BUTTON_EVENT = pygame.USEREVENT + 1

KEY_TO_MOCK_SLOT: dict[int, int] = {
    pygame.K_1: 1,
    pygame.K_2: 2,
    pygame.K_3: 3,
    pygame.K_4: 4,
    pygame.K_5: 5,
}


def _request_next_player(config: TerminalConfig, state: AppState) -> None:
    url = f"{config.server_http_url}/api/v1/terminal/action"
    headers = {"Authorization": f"Bearer {config.device_token}"}
    try:
        resp = requests.post(
            url,
            json={"arcade_id": config.arcade_id, "action": "NEXT_PLAYER"},
            headers=headers,
            timeout=config.request_timeout_sec,
        )
        if resp.status_code >= 400:
            state.show_toast("error", "切人失败", f"HTTP {resp.status_code}")
            return
        data = resp.json()
        if isinstance(data.get("snapshot"), dict):
            state.update_snapshot(data["snapshot"])
        else:
            toast = data.get("toast") or {}
            state.show_toast(
                str(toast.get("level") or "info"),
                str(toast.get("title") or "已切换下一位"),
                str(toast.get("subtitle") or ""),
            )
    except Exception:
        logger.exception("NEXT_PLAYER action failed")
        state.show_toast("error", "网络超时，请重试", "")


def _request_qr(config: TerminalConfig, state: AppState) -> None:
    url = f"{config.server_http_url}/api/v1/terminal/qr"
    headers = {"Authorization": f"Bearer {config.device_token}"}
    try:
        resp = requests.post(
            url,
            json={"arcade_id": config.arcade_id},
            headers=headers,
            timeout=config.request_timeout_sec,
        )
        if resp.status_code >= 400:
            state.show_toast("error", "获取二维码失败", f"HTTP {resp.status_code}")
            return
        data = resp.json()
        qr_url = str(data.get("url") or "")
        if not qr_url:
            state.show_toast("error", "二维码为空", "")
            return
        state.show_qr_modal(qr_url, duration_sec=config.qr_modal_duration_sec)
    except Exception:
        logger.exception("QR request failed")
        state.show_toast("error", "网络超时，请重试", "")


def dispatch_ui_action(
    action: str | None,
    config: TerminalConfig,
    state: AppState,
    spawn_worker=None,
) -> str:
    """Unified handler for physical GPIO buttons, keyboard shortcuts, and touch/mouse clicks."""
    if not action:
        return "NOOP"
    if state.has_active_modal():
        state.dismiss_toast()
        state.dismiss_qr_modal()
        return "DISMISSED"
    if action == "DISMISS_MODAL":
        state.dismiss_toast()
        state.dismiss_qr_modal()
        return "DISMISSED"

    def _default_spawn(target) -> None:
        threading.Thread(target=target, args=(config, state), daemon=True).start()

    launcher = spawn_worker or _default_spawn

    if action == "NEXT_PLAYER":
        if state.request_or_consume_next_confirm():
            launcher(_request_next_player)
            return "NEXT_SENT"
        return "NEXT_ARMED"
    if action == "SHOW_QR":
        state.clear_next_confirm()
        launcher(_request_qr)
        return "QR_SENT"
    return "NOOP"


def main() -> int:
    config = TerminalConfig.from_env()
    audio_player = AudioPlayer(config)
    state = AppState(
        arcade_id=config.arcade_id,
        toast_duration_sec=config.toast_duration_sec,
        qr_modal_duration_sec=config.qr_modal_duration_sec,
        confirm_next_duration_sec=config.confirm_next_duration_sec,
        audio_player=audio_player,
    )
    audio_player.start()

    def _post_touch(px: int, py: int) -> None:
        pygame.event.post(
            pygame.event.Event(pygame.MOUSEBUTTONDOWN, {"pos": (px, py), "button": 1})
        )

    def _post_button(action: str) -> None:
        pygame.event.post(pygame.event.Event(BUTTON_EVENT, {"action": action}))

    fb_output: FramebufferOutput | None = None
    touch_reader: EvdevTouchReader | None = None
    gpio_reader: GPIOButtonReader | None = None

    def _init_fb_mode(fb_path: str) -> pygame.Surface:
        nonlocal fb_output, touch_reader
        os.environ["SDL_VIDEODRIVER"] = "dummy"
        pygame.display.quit()
        pygame.display.init()
        pygame.font.init()
        fb_output = FramebufferOutput(
            fb_path,
            rotate=config.fb_rotate,
            flip_x=config.fb_flip_x,
            flip_y=config.fb_flip_y,
        )
        if config.enable_touch:
            touch_dev = find_touch_device(config.touch_device)
            if touch_dev:
                touch_reader = EvdevTouchReader(
                    dev_path=touch_dev,
                    width=SCREEN_W,
                    height=SCREEN_H,
                    on_touch=_post_touch,
                    swap_xy=config.touch_swap_xy,
                    inv_x=config.touch_inv_x,
                    inv_y=config.touch_inv_y,
                )
                touch_reader.start()
            else:
                logger.warning("ENABLE_TOUCH=1 but no evdev touch device found")
        return pygame.Surface((SCREEN_W, SCREEN_H))

    if not config.windowed and config.fb_device:
        pygame.font.init()
        screen = _init_fb_mode(config.fb_device)
    else:
        pygame.init()
        flags = 0 if config.windowed else (pygame.FULLSCREEN | pygame.NOFRAME)
        try:
            screen = pygame.display.set_mode((SCREEN_W, SCREEN_H), flags)
            pygame.display.set_caption(f"maimaiDX Terminal #{config.arcade_id}")
            if not config.windowed:
                pygame.mouse.set_visible(False)
        except pygame.error as exc:
            if not config.windowed and os.path.exists("/dev/fb0"):
                logger.warning(
                    "SDL display failed (%s); falling back to direct /dev/fb0 output",
                    exc,
                )
                screen = _init_fb_mode("/dev/fb0")
            else:
                raise

    renderer = UIRenderer()
    clock = pygame.time.Clock()

    ws_client = WSClient(config, state)
    nfc_worker = NFCWorker(config, state)
    ws_client.start()
    nfc_worker.start()

    if config.enable_gpio_buttons:
        pin_actions: dict[int, str] = {}
        if config.btn_next_pin >= 0:
            pin_actions[config.btn_next_pin] = "NEXT_PLAYER"
        if config.btn_qr_pin >= 0 and config.btn_qr_pin != config.btn_next_pin:
            pin_actions[config.btn_qr_pin] = "SHOW_QR"
        if pin_actions:
            gpio_reader = GPIOButtonReader(
                pin_actions=pin_actions,
                on_press=_post_button,
                chip_path=config.gpio_chip,
                debounce_ms=config.btn_debounce_ms,
            )
            gpio_reader.start()

    last_second = -1
    running = True
    try:
        while running:
            for event in pygame.event.get():
                if event.type == pygame.QUIT:
                    running = False
                elif event.type == BUTTON_EVENT:
                    dispatch_ui_action(getattr(event, "action", None), config, state)
                elif event.type == pygame.KEYDOWN:
                    if event.key == pygame.K_ESCAPE:
                        running = False
                    elif event.key == pygame.K_n:
                        dispatch_ui_action("NEXT_PLAYER", config, state)
                    elif event.key in (pygame.K_q, pygame.K_SPACE):
                        dispatch_ui_action("SHOW_QR", config, state)
                    elif config.mock_nfc and event.key in KEY_TO_MOCK_SLOT:
                        nfc_worker.trigger_mock_card(KEY_TO_MOCK_SLOT[event.key])
                elif event.type == pygame.MOUSEBUTTONDOWN and event.button == 1:
                    action = renderer.hit_test(event.pos, modal_active=state.has_active_modal())
                    dispatch_ui_action(action, config, state)

            cur_sec = int(time.time())
            view = state.get_view(consume_dirty=True)
            est_now = view.estimated_server_ts()
            need_timer_redraw = cur_sec != last_second and (
                view.qr_modal is not None
                or view.snapshot.get("status") == "CALLING"
                or int(view.snapshot.get("join_window_until") or 0) >= est_now
            )
            if view.dirty or need_timer_redraw:
                renderer.render(screen, view)
                if fb_output is not None:
                    fb_output.present(screen)
                else:
                    pygame.display.flip()
                last_second = cur_sec

            clock.tick(config.fps)
    finally:
        if gpio_reader is not None:
            gpio_reader.stop()
        if touch_reader is not None:
            touch_reader.stop()
        if fb_output is not None:
            fb_output.close()
        ws_client.stop()
        nfc_worker.stop()
        audio_player.stop()
        pygame.quit()
    return 0


if __name__ == "__main__":
    sys.exit(main())
