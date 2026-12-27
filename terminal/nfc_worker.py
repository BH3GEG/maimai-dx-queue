import hashlib
import logging
import os
import threading
import time
from typing import Any

import requests

from config import TerminalConfig
from state import AppState

logger = logging.getLogger(__name__)

MOCK_CARDS: dict[int, tuple[str, str]] = {
    1: ("012E456789ABCDEF", "FELICA"),
    2: ("012E456789ABCDE2", "FELICA"),
    3: ("04A1B2C3D4E5F6", "ISO14443A"),
    4: ("04112233445566", "ISO14443A"),
    5: ("012E998877665544", "FELICA"),
}

RETRY_BACKOFFS = (1.0, 2.0, 5.0)

# HSU wake-up preamble + SAMConfiguration(Normal, timeout=1s, IRQ=1)
_PN532_WAKE_FRAME = bytes.fromhex(
    "55 55 00 00 00 00 00 00 00 00 00 00 00 00 00 00 FF 05 FB D4 14 01 14 01 02 00"
)


def hash_card_uid(uid_hex: str, salt: str) -> str:
    normalized = uid_hex.strip().upper()
    return hashlib.sha256(f"{normalized}{salt}".encode("utf-8")).hexdigest()


def detect_card_type(tag: Any) -> str:
    cls_name = type(tag).__name__.upper()
    if "TYPE3" in cls_name or "FELICA" in cls_name:
        return "FELICA"
    if "TYPE2" in cls_name or "TYPE4" in cls_name:
        return "ISO14443A"
    return "NFC"


def resolve_tty_path(nfc_device: str) -> str | None:
    """Convert nfcpy tty device string (e.g. 'tty:AMA5:pn532') into '/dev/ttyAMA5'."""
    if not nfc_device or not nfc_device.startswith("tty:"):
        return None
    parts = nfc_device.split(":")
    if len(parts) < 2 or not parts[1]:
        return None
    port = parts[1].strip()
    if port.startswith("/dev/"):
        return port
    if port.startswith("tty"):
        return f"/dev/{port}"
    return f"/dev/tty{port}"


def wake_pn532_uart(nfc_device: str) -> bool:
    """Send an HSU wake-up preamble and SAMConfiguration frame before nfcpy opens the port."""
    dev_path = resolve_tty_path(nfc_device)
    if not dev_path or not os.path.exists(dev_path):
        return False
    try:
        import serial  # type: ignore[import-not-found]

        with serial.Serial(dev_path, 115200, timeout=0.3) as ser:
            ser.reset_input_buffer()
            ser.reset_output_buffer()
            ser.write(_PN532_WAKE_FRAME)
            ser.flush()
            time.sleep(0.08)
            ser.read(64)
        logger.debug("Sent PN532 UART wake-up frame on %s", dev_path)
        return True
    except Exception as exc:
        logger.warning("PN532 UART wake-up skipped on %s: %s", dev_path, exc)
        return False


def extract_target_uid(target: Any) -> tuple[str, str] | None:
    """Extract (UID_HEX, CARD_TYPE) directly from a low-level nfcpy RemoteTarget."""
    sensf_res = getattr(target, "sensf_res", None)
    if sensf_res:
        raw = bytes(sensf_res)
        uid = raw[1:9] if len(raw) >= 9 and raw[0] == 0x01 else raw[:8]
        if uid:
            return uid.hex().upper(), "FELICA"

    sdd_res = getattr(target, "sdd_res", None)
    if sdd_res:
        uid = bytes(sdd_res)
        if uid:
            return uid.hex().upper(), "ISO14443A"

    sensb_res = getattr(target, "sensb_res", None)
    if sensb_res:
        raw = bytes(sensb_res)
        uid = raw[1:5] if len(raw) >= 5 else raw
        if uid:
            return uid.hex().upper(), "ISO14443B"

    return None


class NFCWorker(threading.Thread):
    """Background daemon reading PN532 via nfcpy clf.sense() or handling mock card swipes."""

    def __init__(self, config: TerminalConfig, state: AppState) -> None:
        super().__init__(name="nfc-worker", daemon=True)
        self._config = config
        self._state = state
        self._stop_event = threading.Event()
        self._last_seen_lock = threading.Lock()
        self._last_card_ts: dict[str, float] = {}

    def stop(self) -> None:
        self._stop_event.set()

    def _check_cooldown(self, card_hash: str, now: float | None = None) -> bool:
        ts = time.monotonic() if now is None else now
        with self._last_seen_lock:
            prev = self._last_card_ts.get(card_hash, 0.0)
            if ts - prev < self._config.card_cooldown_sec:
                return False
            self._last_card_ts[card_hash] = ts
            return True

    def report_swipe(self, card_hash: str, card_type: str) -> bool:
        if not self._check_cooldown(card_hash):
            return False
        url = f"{self._config.server_http_url}/api/v1/terminal/swipe"
        headers = {"Authorization": f"Bearer {self._config.device_token}"}
        payload = {
            "arcade_id": self._config.arcade_id,
            "card_hash": card_hash,
            "card_type": card_type,
            "ts": int(time.time()),
        }
        logger.info("NFC swipe sending: type=%s hash=%s...", card_type, card_hash[:12])
        try:
            resp = requests.post(
                url,
                json=payload,
                headers=headers,
                timeout=self._config.request_timeout_sec,
            )
            if resp.status_code >= 400:
                logger.warning("NFC swipe HTTP %d: %s", resp.status_code, resp.text[:200])
                self._state.show_toast("error", "上报失败", f"HTTP {resp.status_code}")
                return False
            data = resp.json()
            toast = data.get("toast") or {}
            logger.info("NFC swipe ok: event=%s toast=%s", data.get("event"), toast.get("title"))
            self._state.dismiss_qr_modal()
            self._state.show_toast(
                level=str(toast.get("level") or "info"),
                title=str(toast.get("title") or "操作完成"),
                subtitle=str(toast.get("subtitle") or ""),
            )
            return True
        except Exception:
            logger.exception("NFC swipe HTTP report failed")
            self._state.show_toast("error", "网络超时，请重试", "")
            return False

    def trigger_mock_card(self, slot_num: int) -> None:
        card = MOCK_CARDS.get(slot_num)
        if card is None:
            return
        uid_hex, card_type = card
        card_hash = hash_card_uid(uid_hex, self._config.card_salt)
        threading.Thread(
            target=self.report_swipe,
            args=(card_hash, card_type),
            daemon=True,
        ).start()

    def _on_tag_connect(self, tag: Any) -> bool:
        try:
            uid_hex = tag.identifier.hex().upper()
            card_type = detect_card_type(tag)
            card_hash = hash_card_uid(uid_hex, self._config.card_salt)
            self.report_swipe(card_hash, card_type)
        except Exception:
            logger.exception("Error processing NFC tag")
        return True

    def run(self) -> None:
        if self._config.mock_nfc:
            logger.info("NFCWorker running in MOCK_NFC mode (press keys 1-5 to simulate)")
            self._stop_event.wait()
            return

        # Lazy import so Windows/desktop MOCK_NFC environments do not require nfcpy/libusb.
        import nfc  # type: ignore[import-not-found]
        from nfc.clf import RemoteTarget  # type: ignore[import-not-found]

        targets = (
            RemoteTarget("106A"),
            RemoteTarget("212F"),
            RemoteTarget("424F"),
        )

        attempt = 0
        while not self._stop_event.is_set():
            try:
                wake_pn532_uart(self._config.nfc_device)
                logger.info("Opening NFC device: %s", self._config.nfc_device)
                with nfc.ContactlessFrontend(self._config.nfc_device) as clf:
                    attempt = 0
                    logger.info("NFC polling active (clf.sense: 106A/212F/424F)")
                    held_uid: str | None = None
                    absent_polls = 0
                    while not self._stop_event.is_set():
                        target = clf.sense(*targets, iterations=1, interval=0.05)
                        if target is None:
                            absent_polls += 1
                            if absent_polls >= 2:
                                held_uid = None
                            self._stop_event.wait(0.08)
                            continue
                        absent_polls = 0
                        parsed = extract_target_uid(target)
                        if parsed is None:
                            self._stop_event.wait(0.1)
                            continue
                        uid_hex, card_type = parsed
                        if uid_hex != held_uid:
                            held_uid = uid_hex
                            logger.info("NFC card detected: type=%s uid=%s", card_type, uid_hex)
                            card_hash = hash_card_uid(uid_hex, self._config.card_salt)
                            self.report_swipe(card_hash, card_type)
                        self._stop_event.wait(0.15)
            except Exception:
                delay = RETRY_BACKOFFS[min(attempt, len(RETRY_BACKOFFS) - 1)]
                attempt += 1
                logger.exception("NFC device error; retrying in %.1fs", delay)
                self._stop_event.wait(timeout=delay)
