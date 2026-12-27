import threading
import time
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ToastState:
    level: str
    title: str
    subtitle: str
    expire_at: float


@dataclass(frozen=True)
class QrModalState:
    url: str
    expire_at: float


@dataclass(frozen=True)
class StateView:
    snapshot: dict[str, Any]
    ws_connected: bool
    toast: ToastState | None
    qr_modal: QrModalState | None
    confirm_next_active: bool
    dirty: bool
    snapshot_received_at: float = 0.0

    def estimated_server_ts(self, now_mono: float | None = None) -> int:
        server_ts = int(self.snapshot.get("server_ts") or 0)
        if server_ts <= 0 or self.snapshot_received_at <= 0:
            return int(time.time())
        mono = time.monotonic() if now_mono is None else now_mono
        elapsed = max(0, int(mono - self.snapshot_received_at))
        return server_ts + elapsed


def _default_snapshot(arcade_id: int) -> dict[str, Any]:
    return {
        "type": "QUEUE_SNAPSHOT",
        "arcade_id": arcade_id,
        "arcade_name": f"舞萌DX #{arcade_id}",
        "status": "IDLE",
        "total_cards": 0,
        "est_wait_min": 0,
        "playing": None,
        "calling": None,
        "playing_list": [],
        "calling_list": [],
        "join_window_until": 0,
        "queue_top": [],
        "toast": None,
        "server_ts": int(time.time()),
    }


class AppState:
    """Thread-safe shared state between Pygame main thread and background workers."""

    def __init__(
        self,
        arcade_id: int = 1,
        toast_duration_sec: float = 2.5,
        qr_modal_duration_sec: float = 20.0,
        confirm_next_duration_sec: float = 4.0,
        audio_player: Any = None,
    ) -> None:
        self._lock = threading.Lock()
        self._audio_player = audio_player
        self._snapshot: dict[str, Any] = _default_snapshot(arcade_id)
        self._snapshot_received_at: float = time.monotonic()
        self._ws_connected: bool = False
        self._toast: ToastState | None = None
        self._qr_modal: QrModalState | None = None
        self._confirm_next_until: float = 0.0
        self._dirty: bool = True
        self._toast_duration_sec = toast_duration_sec
        self._qr_modal_duration_sec = qr_modal_duration_sec
        self._confirm_next_duration_sec = confirm_next_duration_sec

    def set_ws_connected(self, connected: bool) -> None:
        with self._lock:
            if self._ws_connected != connected:
                self._ws_connected = connected
                self._dirty = True

    def show_toast(
        self,
        level: str,
        title: str,
        subtitle: str = "",
        duration_sec: float | None = None,
        now: float | None = None,
    ) -> None:
        ts = time.monotonic() if now is None else now
        dur = self._toast_duration_sec if duration_sec is None else duration_sec
        with self._lock:
            self._toast = ToastState(
                level=level,
                title=title,
                subtitle=subtitle,
                expire_at=ts + dur,
            )
            self._dirty = True
            audio = self._audio_player
        if audio is not None:
            audio.play_toast_feedback(level, title)

    def dismiss_toast(self) -> None:
        with self._lock:
            if self._toast is not None:
                self._toast = None
                self._dirty = True

    def show_qr_modal(
        self,
        url: str,
        duration_sec: float | None = None,
        now: float | None = None,
    ) -> None:
        ts = time.monotonic() if now is None else now
        dur = self._qr_modal_duration_sec if duration_sec is None else duration_sec
        with self._lock:
            self._qr_modal = QrModalState(url=url, expire_at=ts + dur)
            self._dirty = True

    def dismiss_qr_modal(self) -> None:
        with self._lock:
            if self._qr_modal is not None:
                self._qr_modal = None
                self._dirty = True

    def has_active_modal(self, now: float | None = None) -> bool:
        ts = time.monotonic() if now is None else now
        with self._lock:
            self._expire_locked(ts)
            return self._toast is not None or self._qr_modal is not None

    def request_or_consume_next_confirm(self, now: float | None = None) -> bool:
        """Return True if already armed (confirmed); otherwise arm confirmation and return False."""
        ts = time.monotonic() if now is None else now
        with self._lock:
            if ts < self._confirm_next_until:
                self._confirm_next_until = 0.0
                self._dirty = True
                return True
            self._confirm_next_until = ts + self._confirm_next_duration_sec
            self._dirty = True
            return False

    def clear_next_confirm(self) -> None:
        with self._lock:
            if self._confirm_next_until > 0:
                self._confirm_next_until = 0.0
                self._dirty = True

    def update_snapshot(self, snapshot: dict[str, Any], now: float | None = None) -> None:
        ts = time.monotonic() if now is None else now
        toast_to_play: tuple[str, str] | None = None
        with self._lock:
            self._snapshot = dict(snapshot)
            self._snapshot_received_at = ts
            toast_raw = snapshot.get("toast")
            if isinstance(toast_raw, dict) and toast_raw.get("title"):
                # Close QR modal automatically when cloud reports a guest scan / queue toast.
                self._qr_modal = None
                level = str(toast_raw.get("level") or "info")
                title = str(toast_raw.get("title") or "")
                self._toast = ToastState(
                    level=level,
                    title=title,
                    subtitle=str(toast_raw.get("subtitle") or ""),
                    expire_at=ts + self._toast_duration_sec,
                )
                toast_to_play = (level, title)
            self._dirty = True
            audio = self._audio_player
        if audio is not None:
            if toast_to_play is not None:
                audio.play_toast_feedback(toast_to_play[0], toast_to_play[1])
            audio.announce_calling_if_new(snapshot)

    def _expire_locked(self, ts: float) -> None:
        if self._toast is not None and ts >= self._toast.expire_at:
            self._toast = None
            self._dirty = True
        if self._qr_modal is not None and ts >= self._qr_modal.expire_at:
            self._qr_modal = None
            self._dirty = True
        if self._confirm_next_until > 0 and ts >= self._confirm_next_until:
            self._confirm_next_until = 0.0
            self._dirty = True

    def get_view(self, now: float | None = None, consume_dirty: bool = True) -> StateView:
        ts = time.monotonic() if now is None else now
        with self._lock:
            self._expire_locked(ts)
            view = StateView(
                snapshot=dict(self._snapshot),
                ws_connected=self._ws_connected,
                toast=self._toast,
                qr_modal=self._qr_modal,
                confirm_next_active=ts < self._confirm_next_until,
                dirty=self._dirty,
                snapshot_received_at=self._snapshot_received_at,
            )
            if consume_dirty:
                self._dirty = False
            return view

    def mark_dirty(self) -> None:
        with self._lock:
            self._dirty = True
