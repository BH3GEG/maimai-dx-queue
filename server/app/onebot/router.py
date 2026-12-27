import asyncio
import hmac
import logging

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.config import Settings
from app.onebot.dispatcher import OneBotDispatcher
from app.onebot.manager import OneBotManager

logger = logging.getLogger(__name__)
router = APIRouter()


def _extract_bearer_token(authorization: str | None) -> str | None:
    if not authorization:
        return None
    parts = authorization.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


async def _run_event_task(
    dispatcher: OneBotDispatcher,
    payload: dict,
    self_id: int,
) -> None:
    try:
        await dispatcher.handle_event(payload, self_id=self_id)
    except Exception:
        logger.exception("OneBot event dispatch failed self_id=%s", self_id)


@router.websocket("/ws/onebot")
async def onebot_ws(websocket: WebSocket) -> None:
    settings: Settings = websocket.app.state.settings
    manager: OneBotManager = websocket.app.state.onebot_manager
    dispatcher: OneBotDispatcher = websocket.app.state.onebot_dispatcher

    token = _extract_bearer_token(websocket.headers.get("authorization"))
    self_id_raw = websocket.headers.get("x-self-id")

    if not token or not hmac.compare_digest(token, settings.onebot_token):
        await websocket.close(code=4001)
        return
    if not self_id_raw or not self_id_raw.isdigit():
        await websocket.close(code=4001)
        return

    self_id = int(self_id_raw)
    await websocket.accept()
    await manager.register(self_id, websocket)
    tasks: set[asyncio.Task[None]] = set()
    try:
        while True:
            payload = await websocket.receive_json()
            if not isinstance(payload, dict):
                continue
            if payload.get("echo"):
                manager.handle_echo_response(payload)
                continue
            # Dispatch asynchronously so this receive loop stays free to read echo RPC responses.
            task = asyncio.create_task(_run_event_task(dispatcher, payload, self_id))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.exception("OneBot WS error self_id=%s", self_id)
    finally:
        await manager.unregister(self_id, websocket)
