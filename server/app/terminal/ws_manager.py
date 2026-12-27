import asyncio
import logging

from fastapi import WebSocket

from app.core.events import DomainEvent
from app.terminal.schemas import QueueSnapshot

logger = logging.getLogger(__name__)


class TerminalWSManager:
    """Manages active Raspberry Pi WebSocket connections keyed by arcade_id."""

    def __init__(self) -> None:
        self._connections: dict[int, set[WebSocket]] = {}
        self._lock = asyncio.Lock()

    async def connect(self, arcade_id: int, websocket: WebSocket) -> None:
        await websocket.accept()
        async with self._lock:
            self._connections.setdefault(arcade_id, set()).add(websocket)

    async def disconnect(self, arcade_id: int, websocket: WebSocket) -> None:
        async with self._lock:
            conns = self._connections.get(arcade_id)
            if conns:
                conns.discard(websocket)
                if not conns:
                    del self._connections[arcade_id]

    async def broadcast_snapshot(self, arcade_id: int, snapshot: QueueSnapshot | dict) -> None:
        payload = snapshot.model_dump() if isinstance(snapshot, QueueSnapshot) else snapshot
        async with self._lock:
            targets = list(self._connections.get(arcade_id, ()))
        if not targets:
            return
        stale: list[WebSocket] = []
        for ws in targets:
            try:
                await ws.send_json(payload)
            except Exception:
                logger.warning("Failed sending snapshot to terminal arcade_id=%s", arcade_id)
                stale.append(ws)
        for ws in stale:
            await self.disconnect(arcade_id, ws)

    async def on_queue_updated(self, event: DomainEvent) -> None:
        snapshot = event.payload.get("snapshot")
        if snapshot is not None:
            await self.broadcast_snapshot(event.arcade_id, snapshot)
