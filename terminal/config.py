import os
from dataclasses import dataclass

from dotenv import load_dotenv


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class TerminalConfig:
    server_http_url: str
    server_ws_url: str
    arcade_id: int
    device_token: str
    nfc_device: str
    card_salt: str
    mock_nfc: bool
    windowed: bool
    fps: int = 15
    request_timeout_sec: float = 3.0
    card_cooldown_sec: float = 2.5
    toast_duration_sec: float = 2.5
    qr_modal_duration_sec: float = 20.0
    confirm_next_duration_sec: float = 4.0
    ping_interval_sec: float = 30.0
    enable_audio: bool = True
    audio_volume: float = 0.85
    enable_tts: bool = True
    tts_engine: str = "auto"
    tts_voice: str = "zh-CN-XiaoxiaoNeural"
    tts_announce_swipe: bool = True
    fb_device: str = ""
    fb_rotate: str = "auto"
    fb_flip_x: bool = False
    fb_flip_y: bool = False
    touch_device: str = ""
    touch_swap_xy: bool = True
    touch_inv_x: bool = False
    touch_inv_y: bool = False
    enable_touch: bool = False
    enable_gpio_buttons: bool = True
    gpio_chip: str = ""
    btn_next_pin: int = 5
    btn_qr_pin: int = 26
    btn_debounce_ms: int = 220

    @classmethod
    def from_env(cls, env_path: str | None = None) -> "TerminalConfig":
        load_dotenv(dotenv_path=env_path, override=False)
        try:
            vol = float(os.getenv("AUDIO_VOLUME", "0.85"))
        except ValueError:
            vol = 0.85
        vol = max(0.0, min(1.0, vol))
        try:
            debounce_ms = max(50, int(os.getenv("BTN_DEBOUNCE_MS", "220")))
        except ValueError:
            debounce_ms = 220
        return cls(
            server_http_url=os.getenv("SERVER_HTTP_URL", "http://127.0.0.1:8000").rstrip("/"),
            server_ws_url=os.getenv("SERVER_WS_URL", "ws://127.0.0.1:8000/ws/terminal").rstrip("/"),
            arcade_id=int(os.getenv("ARCADE_ID", "1")),
            device_token=os.getenv("DEVICE_TOKEN", ""),
            nfc_device=os.getenv("NFC_DEVICE", "tty:AMA5:pn532"),
            card_salt=os.getenv("CARD_SALT", "maimai-default-salt"),
            mock_nfc=_env_bool("MOCK_NFC", default=False),
            windowed=_env_bool("WINDOWED", default=False),
            fps=max(5, int(os.getenv("FPS", "15"))),
            enable_audio=_env_bool("ENABLE_AUDIO", default=True),
            audio_volume=vol,
            enable_tts=_env_bool("ENABLE_TTS", default=True),
            tts_engine=os.getenv("TTS_ENGINE", "auto").strip().lower(),
            tts_voice=os.getenv("TTS_VOICE", "zh-CN-XiaoxiaoNeural").strip(),
            tts_announce_swipe=_env_bool("TTS_ANNOUNCE_SWIPE", default=True),
            fb_device=os.getenv("FB_DEVICE", "").strip(),
            fb_rotate=os.getenv("FB_ROTATE", "auto").strip().lower(),
            fb_flip_x=_env_bool("FB_FLIP_X", default=False),
            fb_flip_y=_env_bool("FB_FLIP_Y", default=False),
            touch_device=os.getenv("TOUCH_DEVICE", "").strip(),
            touch_swap_xy=_env_bool("TOUCH_SWAP_XY", default=True),
            touch_inv_x=_env_bool("TOUCH_INV_X", default=False),
            touch_inv_y=_env_bool("TOUCH_INV_Y", default=False),
            enable_touch=_env_bool("ENABLE_TOUCH", default=False),
            enable_gpio_buttons=_env_bool("ENABLE_GPIO_BUTTONS", default=True),
            gpio_chip=os.getenv("GPIO_CHIP", "").strip(),
            btn_next_pin=int(os.getenv("BTN_NEXT_PIN", "5")),
            btn_qr_pin=int(os.getenv("BTN_QR_PIN", "26")),
            btn_debounce_ms=debounce_ms,
        )
