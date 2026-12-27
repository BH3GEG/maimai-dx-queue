import hmac
import logging
from urllib.parse import urlencode

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.core.queue_service import ArcadeNotFoundError, QueueService
from app.db.models import Arcade
from app.db.session import hash_token
from app.terminal.schemas import (
    QrRequest,
    QrResponse,
    SwipeRequest,
    SwipeResponse,
    TerminalActionRequest,
    TerminalActionResponse,
)
from app.terminal.ws_manager import TerminalWSManager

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


async def _verify_arcade_token(
    session_factory: async_sessionmaker[AsyncSession],
    arcade_id: int,
    authorization: str | None,
) -> Arcade:
    raw_token = _extract_bearer_token(authorization)
    if not raw_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid Bearer token",
        )
    async with session_factory() as session:
        arcade = await session.get(Arcade, arcade_id)
    if arcade is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Arcade not found")
    if not hmac.compare_digest(hash_token(raw_token), arcade.device_token_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid device token",
        )
    return arcade


def get_queue_service(request: Request) -> QueueService:
    return request.app.state.queue_service


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_session_factory(request: Request) -> async_sessionmaker[AsyncSession]:
    return request.app.state.session_factory


@router.post("/api/v1/terminal/swipe", response_model=SwipeResponse)
async def terminal_swipe(
    body: SwipeRequest,
    authorization: str | None = Header(default=None),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
    queue_service: QueueService = Depends(get_queue_service),
) -> SwipeResponse:
    await _verify_arcade_token(session_factory, body.arcade_id, authorization)
    await queue_service.touch_pi_heartbeat(body.arcade_id)
    result = await queue_service.handle_nfc_swipe(
        arcade_id=body.arcade_id,
        card_hash=body.card_hash,
        card_type=body.card_type,
        ts=body.ts,
    )
    return SwipeResponse(ok=result.ok, event=result.event, toast=result.toast)


@router.post("/api/v1/terminal/action", response_model=TerminalActionResponse)
async def terminal_action(
    body: TerminalActionRequest,
    authorization: str | None = Header(default=None),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
    queue_service: QueueService = Depends(get_queue_service),
) -> TerminalActionResponse:
    await _verify_arcade_token(session_factory, body.arcade_id, authorization)
    await queue_service.touch_pi_heartbeat(body.arcade_id)
    result = await queue_service.next_player(body.arcade_id)
    return TerminalActionResponse(
        ok=result.ok,
        event=result.event,
        toast=result.toast,
        snapshot=result.snapshot,
    )


@router.post("/api/v1/terminal/qr", response_model=QrResponse)
async def terminal_qr(
    body: QrRequest,
    authorization: str | None = Header(default=None),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
    queue_service: QueueService = Depends(get_queue_service),
    settings: Settings = Depends(get_settings),
) -> QrResponse:
    await _verify_arcade_token(session_factory, body.arcade_id, authorization)
    await queue_service.touch_pi_heartbeat(body.arcade_id)
    try:
        qr_code, expire_sec = await queue_service.create_qr_token(body.arcade_id)
    except ArcadeNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    base = settings.public_base_url.rstrip("/")
    query = urlencode({"aid": body.arcade_id, "qr": qr_code})
    return QrResponse(ok=True, url=f"{base}/h5/scan?{query}", expire_sec=expire_sec)


@router.websocket("/ws/terminal")
async def terminal_ws(
    websocket: WebSocket,
    arcade_id: int = Query(...),
) -> None:
    session_factory: async_sessionmaker[AsyncSession] = websocket.app.state.session_factory
    queue_service: QueueService = websocket.app.state.queue_service
    ws_manager: TerminalWSManager = websocket.app.state.terminal_ws_manager

    try:
        await _verify_arcade_token(
            session_factory,
            arcade_id,
            websocket.headers.get("authorization"),
        )
    except HTTPException:
        await websocket.close(code=4001)
        return

    await ws_manager.connect(arcade_id, websocket)
    try:
        await queue_service.touch_pi_heartbeat(arcade_id)
        snapshot = await queue_service.build_snapshot(arcade_id)
        await websocket.send_json(snapshot.model_dump())

        while True:
            data = await websocket.receive_json()
            msg_type = data.get("type") if isinstance(data, dict) else None
            if msg_type == "PING":
                await queue_service.touch_pi_heartbeat(arcade_id)
                await websocket.send_json({"type": "PONG"})
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.exception("Terminal WS error arcade_id=%s", arcade_id)
    finally:
        await ws_manager.disconnect(arcade_id, websocket)
