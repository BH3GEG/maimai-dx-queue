from typing import Literal

from pydantic import BaseModel, Field

ToastLevel = Literal["success", "info", "warn", "error"]
ArcadeStatus = Literal["IDLE", "PLAYING", "CALLING", "MAINTENANCE"]


class ToastMessage(BaseModel):
    level: ToastLevel
    title: str
    subtitle: str = ""


class PlayingInfo(BaseModel):
    nickname: str
    since_ts: int


class CallingInfo(BaseModel):
    nickname: str
    expire_at: int


class QueueEntry(BaseModel):
    pos: int
    nickname: str


class QueueSnapshot(BaseModel):
    type: Literal["QUEUE_SNAPSHOT"] = "QUEUE_SNAPSHOT"
    arcade_id: int
    arcade_name: str
    status: ArcadeStatus
    total_cards: int
    est_wait_min: int
    playing: PlayingInfo | None = None
    calling: CallingInfo | None = None
    playing_list: list[PlayingInfo] = Field(default_factory=list)
    calling_list: list[CallingInfo] = Field(default_factory=list)
    join_window_until: int = 0
    queue_top: list[QueueEntry] = Field(default_factory=list)
    toast: ToastMessage | None = None
    server_ts: int


class SwipeRequest(BaseModel):
    arcade_id: int
    card_hash: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
    card_type: str = Field(min_length=1, max_length=16)
    ts: int


class SwipeResponse(BaseModel):
    ok: bool
    event: str
    toast: ToastMessage


class TerminalActionRequest(BaseModel):
    arcade_id: int
    action: Literal["NEXT_PLAYER"]


class TerminalActionResponse(BaseModel):
    ok: bool
    event: str
    toast: ToastMessage
    snapshot: QueueSnapshot


class QrRequest(BaseModel):
    arcade_id: int


class QrResponse(BaseModel):
    ok: bool
    url: str
    expire_sec: int


class H5ActionRequest(BaseModel):
    arcade_id: int
    qr_code: str = Field(min_length=4, max_length=64)
    web_token: str | None = Field(default=None, max_length=128)


class H5ActionResponse(BaseModel):
    ok: bool
    event: str
    nickname: str
    web_token: str
    bind_code: str | None = None
    position: int | None = None
    status: str
    toast: ToastMessage
    snapshot: QueueSnapshot
