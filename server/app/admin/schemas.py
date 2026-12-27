from pydantic import BaseModel, Field


class AdminLoginRequest(BaseModel):
    password: str = Field(min_length=1, max_length=256)


class ArcadeCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    short_name: str = Field(default="", max_length=32)
    qq_group_id: int = 0
    bot_self_id: int = 0
    device_token: str = Field(min_length=1, max_length=256)
    avg_round_minutes: int = Field(default=12, ge=1, le=120)
    call_timeout_sec: int = Field(default=120, ge=15, le=1800)


class ArcadeUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=64)
    short_name: str | None = Field(default=None, max_length=32)
    qq_group_id: int | None = None
    bot_self_id: int | None = None
    device_token: str | None = Field(default=None, max_length=256)
    avg_round_minutes: int | None = Field(default=None, ge=1, le=120)
    call_timeout_sec: int | None = Field(default=None, ge=15, le=1800)


class MaintenanceRequest(BaseModel):
    enabled: bool


class PlayerUpsertRequest(BaseModel):
    qq_id: int | None = None
    nickname: str = Field(min_length=1, max_length=64)
    is_admin: bool = False


class PlayerUpdateRequest(BaseModel):
    qq_id: int | None = None
    nickname: str | None = Field(default=None, min_length=1, max_length=64)
    is_admin: bool | None = None


class CardBindRequest(BaseModel):
    # Provide either card_hash (64 hex chars) OR card_uid (+ optional card_salt).
    card_hash: str | None = Field(default=None, max_length=64)
    card_uid: str | None = Field(default=None, max_length=64)
    card_salt: str = Field(default="", max_length=128)
    card_type: str = Field(default="FELICA", min_length=1, max_length=16)
    label: str = Field(default="手动绑定", min_length=1, max_length=32)
    # Target player: provide player_id OR qq_id (+ optional nickname).
    player_id: int | None = None
    qq_id: int | None = None
    nickname: str | None = Field(default=None, max_length=64)


class CardReassignRequest(BaseModel):
    player_id: int
    label: str | None = Field(default=None, max_length=32)
