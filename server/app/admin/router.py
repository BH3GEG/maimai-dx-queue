import hashlib
import hmac
import re
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Query, Request, Response, status
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import desc, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.admin.schemas import (
    AdminLoginRequest,
    ArcadeCreateRequest,
    ArcadeUpdateRequest,
    CardBindRequest,
    CardReassignRequest,
    MaintenanceRequest,
    PlayerUpdateRequest,
    PlayerUpsertRequest,
)
from app.config import Settings
from app.core.queue_service import (
    ArcadeNotFoundError,
    InvalidPositionError,
    QueueService,
)
from app.db.models import Arcade, NfcCard, Player, QueueLog
from app.db.session import hash_token

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
router = APIRouter()

SESSION_COOKIE_NAME = "admin_session"
SESSION_TTL_SEC = 60 * 60 * 24 * 7
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def _sign_session(secret: str, expire_ts: int) -> str:
    payload = str(expire_ts)
    sig = hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def _verify_session(secret: str, token: str | None) -> bool:
    if not token or "." not in token:
        return False
    payload, sig = token.split(".", 1)
    if not payload.isdigit():
        return False
    expire_ts = int(payload)
    if expire_ts < int(time.time()):
        return False
    expected = hmac.new(
        secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(sig, expected)


def _extract_bearer(authorization: str | None) -> str | None:
    if not authorization:
        return None
    parts = authorization.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    return parts[1].strip() or None


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_session_factory(request: Request) -> async_sessionmaker[AsyncSession]:
    return request.app.state.session_factory


def get_queue_service(request: Request) -> QueueService:
    return request.app.state.queue_service


def require_admin(
    settings: Settings = Depends(get_settings),
    admin_session: str | None = Cookie(default=None, alias=SESSION_COOKIE_NAME),
    authorization: str | None = Header(default=None),
) -> None:
    bearer = _extract_bearer(authorization)
    if bearer and hmac.compare_digest(bearer, settings.admin_password):
        return
    if _verify_session(settings.admin_password, admin_session):
        return
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="未登录或登录已过期",
    )


@router.get("/admin", response_class=HTMLResponse)
async def admin_page(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(request=request, name="admin.html", context={})


@router.post("/api/v1/admin/login")
async def admin_login(
    body: AdminLoginRequest,
    response: Response,
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    if not hmac.compare_digest(body.password, settings.admin_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="管理密码错误",
        )
    expire_ts = int(time.time()) + SESSION_TTL_SEC
    token = _sign_session(settings.admin_password, expire_ts)
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=SESSION_TTL_SEC,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
    )
    return {"ok": True}


@router.post("/api/v1/admin/logout")
async def admin_logout(response: Response) -> dict[str, Any]:
    response.delete_cookie(key=SESSION_COOKIE_NAME)
    return {"ok": True}


@router.get("/api/v1/admin/me")
async def admin_me(_: None = Depends(require_admin)) -> dict[str, Any]:
    return {"ok": True, "authenticated": True}


# --- Arcades & live queue controls ---


@router.get("/api/v1/admin/arcades")
async def list_arcades(
    _: None = Depends(require_admin),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
    queue_service: QueueService = Depends(get_queue_service),
) -> dict[str, Any]:
    async with session_factory() as session:
        arcades = list((await session.scalars(select(Arcade).order_by(Arcade.id))).all())
    items: list[dict[str, Any]] = []
    for a in arcades:
        snapshot = await queue_service.build_snapshot(a.id)
        items.append(
            {
                "id": a.id,
                "name": a.name,
                "short_name": a.short_name,
                "qq_group_id": a.qq_group_id,
                "bot_self_id": a.bot_self_id,
                "avg_round_minutes": a.avg_round_minutes,
                "call_timeout_sec": a.call_timeout_sec,
                "online_status": a.status,
                "snapshot": snapshot.model_dump(),
            }
        )
    return {"ok": True, "items": items}


@router.post("/api/v1/admin/arcades")
async def create_arcade(
    body: ArcadeCreateRequest,
    _: None = Depends(require_admin),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
) -> dict[str, Any]:
    async with session_factory() as session:
        arcade = Arcade(
            name=body.name.strip(),
            short_name=body.short_name.strip(),
            qq_group_id=body.qq_group_id,
            bot_self_id=body.bot_self_id,
            device_token_hash=hash_token(body.device_token.strip()),
            avg_round_minutes=body.avg_round_minutes,
            call_timeout_sec=body.call_timeout_sec,
            status="OFFLINE",
        )
        session.add(arcade)
        await session.commit()
        await session.refresh(arcade)
    return {"ok": True, "id": arcade.id}


@router.put("/api/v1/admin/arcades/{arcade_id}")
async def update_arcade(
    arcade_id: int,
    body: ArcadeUpdateRequest,
    _: None = Depends(require_admin),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
) -> dict[str, Any]:
    async with session_factory() as session:
        arcade = await session.get(Arcade, arcade_id)
        if arcade is None:
            raise HTTPException(status_code=404, detail="机台不存在")
        if body.name is not None:
            arcade.name = body.name.strip()
        if body.short_name is not None:
            arcade.short_name = body.short_name.strip()
        if body.qq_group_id is not None:
            arcade.qq_group_id = body.qq_group_id
        if body.bot_self_id is not None:
            arcade.bot_self_id = body.bot_self_id
        if body.device_token is not None and body.device_token.strip():
            arcade.device_token_hash = hash_token(body.device_token.strip())
        if body.avg_round_minutes is not None:
            arcade.avg_round_minutes = body.avg_round_minutes
        if body.call_timeout_sec is not None:
            arcade.call_timeout_sec = body.call_timeout_sec
        await session.commit()
    return {"ok": True}


@router.post("/api/v1/admin/arcades/{arcade_id}/next")
async def admin_next_batch(
    arcade_id: int,
    _: None = Depends(require_admin),
    queue_service: QueueService = Depends(get_queue_service),
) -> dict[str, Any]:
    try:
        result = await queue_service.next_player(arcade_id)
    except ArcadeNotFoundError as exc:
        raise HTTPException(status_code=404, detail="机台不存在") from exc
    return {"ok": True, "toast": result.toast.model_dump(), "snapshot": result.snapshot.model_dump()}


@router.post("/api/v1/admin/arcades/{arcade_id}/clear")
async def admin_clear_queue(
    arcade_id: int,
    _: None = Depends(require_admin),
    queue_service: QueueService = Depends(get_queue_service),
) -> dict[str, Any]:
    try:
        snapshot = await queue_service.clear_queue(arcade_id)
    except ArcadeNotFoundError as exc:
        raise HTTPException(status_code=404, detail="机台不存在") from exc
    return {"ok": True, "snapshot": snapshot.model_dump()}


@router.post("/api/v1/admin/arcades/{arcade_id}/maintenance")
async def admin_set_maintenance(
    arcade_id: int,
    body: MaintenanceRequest,
    _: None = Depends(require_admin),
    queue_service: QueueService = Depends(get_queue_service),
) -> dict[str, Any]:
    try:
        snapshot = await queue_service.set_maintenance(arcade_id, body.enabled)
    except ArcadeNotFoundError as exc:
        raise HTTPException(status_code=404, detail="机台不存在") from exc
    return {"ok": True, "snapshot": snapshot.model_dump()}


@router.post("/api/v1/admin/arcades/{arcade_id}/kick/{pos}")
async def admin_kick_position(
    arcade_id: int,
    pos: int,
    _: None = Depends(require_admin),
    queue_service: QueueService = Depends(get_queue_service),
) -> dict[str, Any]:
    try:
        kicked_name, snapshot = await queue_service.kick_position(arcade_id, pos)
    except ArcadeNotFoundError as exc:
        raise HTTPException(status_code=404, detail="机台不存在") from exc
    except InvalidPositionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "kicked": kicked_name, "snapshot": snapshot.model_dump()}


# --- Players & manual NFC card binding ---


@router.get("/api/v1/admin/players")
async def list_players(
    q: str = Query(default="", max_length=64),
    _: None = Depends(require_admin),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
) -> dict[str, Any]:
    async with session_factory() as session:
        stmt = select(Player).order_by(desc(Player.is_admin), desc(Player.id))
        keyword = q.strip()
        if keyword:
            if keyword.isdigit():
                stmt = stmt.where(
                    or_(Player.qq_id == int(keyword), Player.nickname.contains(keyword))
                )
            else:
                stmt = stmt.where(Player.nickname.contains(keyword))
        players = list((await session.scalars(stmt.limit(200))).all())
        cards = list((await session.scalars(select(NfcCard))).all())

    cards_by_player: dict[int, list[dict[str, Any]]] = {}
    for c in cards:
        cards_by_player.setdefault(c.player_id, []).append(
            {
                "card_hash": c.card_hash,
                "card_type": c.card_type,
                "label": c.label,
            }
        )

    items = [
        {
            "id": p.id,
            "qq_id": p.qq_id,
            "nickname": p.nickname,
            "is_admin": p.is_admin,
            "has_web_token": bool(p.web_token),
            "cards": cards_by_player.get(p.id, []),
            "created_at": p.created_at.isoformat() if p.created_at else "",
        }
        for p in players
    ]
    return {"ok": True, "items": items}


@router.post("/api/v1/admin/players")
async def upsert_player(
    body: PlayerUpsertRequest,
    _: None = Depends(require_admin),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
    queue_service: QueueService = Depends(get_queue_service),
) -> dict[str, Any]:
    async with session_factory() as session:
        player: Player | None = None
        if body.qq_id is not None:
            player = await session.scalar(select(Player).where(Player.qq_id == body.qq_id))
        if player is None:
            player = Player(
                qq_id=body.qq_id,
                nickname=body.nickname.strip(),
                is_admin=body.is_admin,
            )
            session.add(player)
        else:
            player.nickname = body.nickname.strip()
            player.is_admin = body.is_admin
        await session.commit()
        await session.refresh(player)

    await queue_service.refresh_player_in_queues(
        player_id=player.id,
        nickname=player.nickname,
        qq_id=player.qq_id,
    )
    return {
        "ok": True,
        "item": {
            "id": player.id,
            "qq_id": player.qq_id,
            "nickname": player.nickname,
            "is_admin": player.is_admin,
        },
    }


@router.put("/api/v1/admin/players/{player_id}")
async def update_player(
    player_id: int,
    body: PlayerUpdateRequest,
    _: None = Depends(require_admin),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
    queue_service: QueueService = Depends(get_queue_service),
) -> dict[str, Any]:
    async with session_factory() as session:
        player = await session.get(Player, player_id)
        if player is None:
            raise HTTPException(status_code=404, detail="玩家不存在")
        if body.qq_id is not None and body.qq_id != player.qq_id:
            dup = await session.scalar(select(Player).where(Player.qq_id == body.qq_id))
            if dup is not None and dup.id != player.id:
                raise HTTPException(status_code=409, detail="该 QQ 已被其他玩家记录占用")
            player.qq_id = body.qq_id
        if body.nickname is not None:
            player.nickname = body.nickname.strip()
        if body.is_admin is not None:
            player.is_admin = body.is_admin
        await session.commit()
        await session.refresh(player)

    await queue_service.refresh_player_in_queues(
        player_id=player.id,
        nickname=player.nickname,
        qq_id=player.qq_id,
    )
    return {"ok": True}


@router.get("/api/v1/admin/cards")
async def list_cards(
    _: None = Depends(require_admin),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
) -> dict[str, Any]:
    async with session_factory() as session:
        rows = (
            await session.execute(
                select(NfcCard, Player)
                .join(Player, NfcCard.player_id == Player.id)
                .order_by(desc(NfcCard.created_at))
            )
        ).all()

    items = [
        {
            "card_hash": card.card_hash,
            "card_type": card.card_type,
            "label": card.label,
            "player_id": player.id,
            "qq_id": player.qq_id,
            "nickname": player.nickname,
            "created_at": card.created_at.isoformat() if card.created_at else "",
        }
        for card, player in rows
    ]
    return {"ok": True, "items": items}


@router.post("/api/v1/admin/cards/bind")
async def bind_card(
    body: CardBindRequest,
    _: None = Depends(require_admin),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
    queue_service: QueueService = Depends(get_queue_service),
) -> dict[str, Any]:
    # 1. Resolve card_hash either directly or from raw UID + salt.
    if body.card_hash and body.card_hash.strip():
        resolved_hash = body.card_hash.strip().lower()
        if not HEX64_RE.match(resolved_hash):
            raise HTTPException(
                status_code=400, detail="card_hash 必须是 64 位十六进制 SHA256 字符串"
            )
    elif body.card_uid and body.card_uid.strip():
        uid_norm = body.card_uid.strip().upper()
        resolved_hash = hashlib.sha256(
            f"{uid_norm}{body.card_salt}".encode("utf-8")
        ).hexdigest()
    else:
        raise HTTPException(status_code=400, detail="请填写 card_hash 或原始 UID")

    # 2. Resolve or create target player.
    merge_from_id: int | None = None
    async with session_factory() as session:
        target_player: Player | None = None
        if body.player_id is not None:
            target_player = await session.get(Player, body.player_id)
            if target_player is None:
                raise HTTPException(status_code=404, detail="目标玩家不存在")
        elif body.qq_id is not None:
            target_player = await session.scalar(
                select(Player).where(Player.qq_id == body.qq_id)
            )
            if target_player is None:
                target_nick = (body.nickname or "").strip() or f"QQ#{body.qq_id}"
                target_player = Player(qq_id=body.qq_id, nickname=target_nick)
                session.add(target_player)
                await session.flush()
            elif body.nickname and body.nickname.strip():
                target_player.nickname = body.nickname.strip()
        else:
            raise HTTPException(status_code=400, detail="请指定目标 player_id 或 qq_id")

        card = await session.get(NfcCard, resolved_hash)
        if card is None:
            card = NfcCard(
                card_hash=resolved_hash,
                card_type=body.card_type.strip().upper(),
                player_id=target_player.id,
                label=body.label.strip() or "手动绑定",
            )
            session.add(card)
        else:
            old_player_id = card.player_id
            card.player_id = target_player.id
            card.card_type = body.card_type.strip().upper()
            card.label = body.label.strip() or card.label
            if old_player_id != target_player.id:
                old_player = await session.get(Player, old_player_id)
                if old_player is not None and old_player.qq_id is None:
                    # Only auto-merge queue slot when moving away from a temporary unbound player.
                    merge_from_id = old_player.id

        await session.commit()
        await session.refresh(target_player)

    await queue_service.refresh_player_in_queues(
        player_id=target_player.id,
        nickname=target_player.nickname,
        qq_id=target_player.qq_id,
        merge_from_player_id=merge_from_id,
    )

    return {
        "ok": True,
        "card_hash": resolved_hash,
        "player_id": target_player.id,
        "qq_id": target_player.qq_id,
        "nickname": target_player.nickname,
    }


@router.put("/api/v1/admin/cards/{card_hash}")
async def reassign_card(
    card_hash: str,
    body: CardReassignRequest,
    _: None = Depends(require_admin),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
    queue_service: QueueService = Depends(get_queue_service),
) -> dict[str, Any]:
    norm_hash = card_hash.strip().lower()
    merge_from_id: int | None = None
    async with session_factory() as session:
        card = await session.get(NfcCard, norm_hash)
        if card is None:
            raise HTTPException(status_code=404, detail="卡片不存在")
        target_player = await session.get(Player, body.player_id)
        if target_player is None:
            raise HTTPException(status_code=404, detail="目标玩家不存在")
        old_player_id = card.player_id
        card.player_id = target_player.id
        if body.label is not None and body.label.strip():
            card.label = body.label.strip()
        if old_player_id != target_player.id:
            old_player = await session.get(Player, old_player_id)
            if old_player is not None and old_player.qq_id is None:
                merge_from_id = old_player.id
        await session.commit()
        await session.refresh(target_player)

    await queue_service.refresh_player_in_queues(
        player_id=target_player.id,
        nickname=target_player.nickname,
        qq_id=target_player.qq_id,
        merge_from_player_id=merge_from_id,
    )
    return {"ok": True}


@router.delete("/api/v1/admin/cards/{card_hash}")
async def delete_card(
    card_hash: str,
    _: None = Depends(require_admin),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
) -> dict[str, Any]:
    norm_hash = card_hash.strip().lower()
    async with session_factory() as session:
        card = await session.get(NfcCard, norm_hash)
        if card is None:
            raise HTTPException(status_code=404, detail="卡片不存在")
        await session.delete(card)
        await session.commit()
    return {"ok": True}


# --- Queue logs ---


@router.get("/api/v1/admin/logs")
async def list_logs(
    arcade_id: int | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    _: None = Depends(require_admin),
    session_factory: async_sessionmaker[AsyncSession] = Depends(get_session_factory),
) -> dict[str, Any]:
    async with session_factory() as session:
        stmt = (
            select(QueueLog, Player.nickname, Player.qq_id, Arcade.name)
            .outerjoin(Player, QueueLog.player_id == Player.id)
            .outerjoin(Arcade, QueueLog.arcade_id == Arcade.id)
            .order_by(desc(QueueLog.id))
            .limit(limit)
        )
        if arcade_id is not None:
            stmt = stmt.where(QueueLog.arcade_id == arcade_id)
        rows = (await session.execute(stmt)).all()

    items = [
        {
            "id": log.id,
            "arcade_id": log.arcade_id,
            "arcade_name": arcade_name or f"机台#{log.arcade_id}",
            "player_id": log.player_id,
            "nickname": nickname or f"#{log.player_id}",
            "qq_id": qq_id,
            "card_hash": log.card_hash,
            "action": log.action,
            "wait_seconds": log.wait_seconds,
            "created_at": log.created_at.isoformat() if log.created_at else "",
        }
        for log, nickname, qq_id, arcade_name in rows
    ]
    return {"ok": True, "items": items}
