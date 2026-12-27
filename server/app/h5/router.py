from pathlib import Path

from fastapi import APIRouter, Cookie, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from app.config import Settings
from app.core.queue_service import (
    ArcadeNotFoundError,
    InvalidQrError,
    QueueService,
    RateLimitError,
)
from app.terminal.schemas import H5ActionRequest, H5ActionResponse

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
router = APIRouter()


def get_queue_service(request: Request) -> QueueService:
    return request.app.state.queue_service


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def _get_client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


@router.get("/h5/scan", response_class=HTMLResponse)
async def h5_scan_page(
    request: Request,
    aid: int = Query(...),
    qr: str = Query(...),
    queue_service: QueueService = Depends(get_queue_service),
) -> HTMLResponse:
    valid = await queue_service.validate_qr_token(aid, qr)
    snapshot = None
    if valid:
        try:
            snapshot = await queue_service.build_snapshot(aid)
        except ArcadeNotFoundError:
            valid = False
    return templates.TemplateResponse(
        request=request,
        name="scan.html",
        context={
            "valid": valid,
            "arcade_id": aid,
            "qr_code": qr,
            "arcade_name": snapshot.arcade_name if snapshot else "舞萌DX",
            "total_cards": snapshot.total_cards if snapshot else 0,
            "est_wait_min": snapshot.est_wait_min if snapshot else 0,
            "status_text": snapshot.status if snapshot else "OFFLINE",
        },
    )


@router.post("/api/v1/h5/action", response_model=H5ActionResponse)
async def h5_action(
    body: H5ActionRequest,
    request: Request,
    response: Response,
    web_token_cookie: str | None = Cookie(default=None, alias="web_token"),
    queue_service: QueueService = Depends(get_queue_service),
    settings: Settings = Depends(get_settings),
) -> H5ActionResponse:
    effective_token = web_token_cookie or body.web_token
    client_ip = _get_client_ip(request)
    try:
        result = await queue_service.handle_h5_action(
            arcade_id=body.arcade_id,
            qr_code=body.qr_code,
            web_token=effective_token,
            client_ip=client_ip,
        )
    except InvalidQrError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except RateLimitError as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=str(exc),
        ) from exc
    except ArcadeNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc

    if result.web_token:
        response.set_cookie(
            key="web_token",
            value=result.web_token,
            max_age=60 * 60 * 24 * 180,
            httponly=True,
            samesite="lax",
            secure=settings.cookie_secure,
        )

    return H5ActionResponse(
        ok=result.ok,
        event=result.event,
        nickname=result.nickname,
        web_token=result.web_token or "",
        bind_code=result.bind_code,
        position=result.position,
        status=result.snapshot.status,
        toast=result.toast,
        snapshot=result.snapshot,
    )
