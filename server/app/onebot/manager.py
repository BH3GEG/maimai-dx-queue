import asyncio
import logging
import uuid
from typing import Any

from fastapi import WebSocket

logger = logging.getLogger(__name__)


class OneBotNotConnectedError(RuntimeError):
    """Raised when the requested bot self_id has no active reverse WS connection."""


class OneBotManager:
    """Manages active NapCat OneBot v11 reverse WS connections and echo-correlated RPCs."""

    def __init__(self, rpc_timeout_sec: float = 5.0) -> None:
        self.active_bots: dict[int, WebSocket] = {}
        self._pending_rpcs: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._rpc_timeout_sec = rpc_timeout_sec
        self._lock = asyncio.Lock()

    async def register(self, self_id: int, websocket: WebSocket) -> None:
        async with self._lock:
            self.active_bots[self_id] = websocket
        logger.info("OneBot connected: self_id=%s", self_id)

    async def unregister(self, self_id: int, websocket: WebSocket) -> None:
        async with self._lock:
            if self.active_bots.get(self_id) is websocket:
                del self.active_bots[self_id]
        logger.info("OneBot disconnected: self_id=%s", self_id)

    def handle_echo_response(self, payload: dict[str, Any]) -> bool:
        echo = payload.get("echo")
        if not echo or not isinstance(echo, str):
            return False
        fut = self._pending_rpcs.pop(echo, None)
        if fut is not None and not fut.done():
            fut.set_result(payload)
            return True
        return False

    async def call_api(
        self,
        self_id: int,
        action: str,
        params: dict[str, Any],
        timeout: float | None = None,
    ) -> dict[str, Any]:
        ws = self.active_bots.get(self_id)
        if ws is None:
            raise OneBotNotConnectedError(f"OneBot {self_id} is not connected")
        echo = uuid.uuid4().hex
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending_rpcs[echo] = fut
        try:
            await ws.send_json({"action": action, "params": params, "echo": echo})
            return await asyncio.wait_for(fut, timeout=timeout or self._rpc_timeout_sec)
        except Exception:
            self._pending_rpcs.pop(echo, None)
            raise

    async def send_group_msg(
        self,
        self_id: int,
        group_id: int,
        segments: list[dict[str, Any]],
    ) -> dict[str, Any]:
        return await self.call_api(
            self_id=self_id,
            action="send_group_msg",
            params={"group_id": group_id, "message": segments},
        )

    async def get_group_member_info(
        self,
        self_id: int,
        group_id: int,
        user_id: int,
    ) -> str | None:
        try:
            resp = await self.call_api(
                self_id=self_id,
                action="get_group_member_info",
                params={"group_id": group_id, "user_id": user_id, "no_cache": False},
            )
        except Exception:
            logger.warning(
                "get_group_member_info failed self_id=%s group_id=%s user_id=%s",
                self_id,
                group_id,
                user_id,
            )
            return None
        if resp.get("retcode", -1) != 0:
            return None
        data = resp.get("data") or {}
        if not isinstance(data, dict):
            return None
        card = str(data.get("card") or "").strip()
        nickname = str(data.get("nickname") or "").strip()
        return card or nickname or None
