import json
import logging
import threading
from urllib.parse import urlencode

import websocket

from config import TerminalConfig
from state import AppState

logger = logging.getLogger(__name__)

WS_BACKOFFS = (1.0, 2.0, 4.0, 8.0, 15.0)


class WSClient(threading.Thread):
    """Background daemon maintaining WSS subscription to cloud queue snapshots."""

    def __init__(self, config: TerminalConfig, state: AppState) -> None:
        super().__init__(name="ws-client", daemon=True)
        self._config = config
        self._state = state
        self._stop_event = threading.Event()
        self._current_ws: websocket.WebSocketApp | None = None
        self._ping_stop = threading.Event()

    def stop(self) -> None:
        self._stop_event.set()
        self._ping_stop.set()
        if self._current_ws is not None:
            try:
                self._current_ws.close()
            except Exception:
                pass

    def _build_url(self) -> str:
        query = urlencode({"arcade_id": self._config.arcade_id})
        return f"{self._config.server_ws_url}?{query}"

    def _ping_loop(self, ws_app: websocket.WebSocketApp) -> None:
        while not self._ping_stop.wait(timeout=self._config.ping_interval_sec):
            if self._stop_event.is_set():
                return
            try:
                ws_app.send(json.dumps({"type": "PING"}))
            except Exception:
                return

    def _on_open(self, ws_app: websocket.WebSocketApp) -> None:
        logger.info("Connected to cloud WS: %s", self._build_url())
        self._state.set_ws_connected(True)
        self._ping_stop.clear()
        threading.Thread(target=self._ping_loop, args=(ws_app,), daemon=True).start()

    def _on_message(self, _ws_app: websocket.WebSocketApp, message: str) -> None:
        try:
            payload = json.loads(message)
        except json.JSONDecodeError:
            return
        if not isinstance(payload, dict):
            return
        msg_type = payload.get("type")
        if msg_type == "QUEUE_SNAPSHOT":
            self._state.update_snapshot(payload)

    def _on_error(self, _ws_app: websocket.WebSocketApp, error: object) -> None:
        logger.warning("Cloud WS error: %s", error)

    def _on_close(
        self,
        _ws_app: websocket.WebSocketApp,
        status_code: int | None,
        close_msg: str | None,
    ) -> None:
        logger.info("Cloud WS closed: code=%s msg=%s", status_code, close_msg)
        self._ping_stop.set()
        self._state.set_ws_connected(False)

    def run(self) -> None:
        attempt = 0
        while not self._stop_event.is_set():
            url = self._build_url()
            headers = [f"Authorization: Bearer {self._config.device_token}"]
            ws_app = websocket.WebSocketApp(
                url,
                header=headers,
                on_open=self._on_open,
                on_message=self._on_message,
                on_error=self._on_error,
                on_close=self._on_close,
            )
            self._current_ws = ws_app
            try:
                ws_app.run_forever(ping_interval=0)
            except Exception:
                logger.exception("WSClient run_forever crashed")
            finally:
                self._ping_stop.set()
                self._state.set_ws_connected(False)

            if self._stop_event.is_set():
                break
            delay = WS_BACKOFFS[min(attempt, len(WS_BACKOFFS) - 1)]
            attempt += 1
            self._stop_event.wait(timeout=delay)
