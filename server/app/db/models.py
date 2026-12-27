from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Arcade(Base):
    __tablename__ = "arcades"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    short_name: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    qq_group_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    bot_self_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    device_token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    avg_round_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=12)
    call_timeout_sec: Mapped[int] = mapped_column(Integer, nullable=False, default=120)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="OFFLINE")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        server_default=func.now(),
    )


class Player(Base):
    __tablename__ = "players"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    qq_id: Mapped[int | None] = mapped_column(BigInteger, unique=True, nullable=True, index=True)
    web_token: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True, index=True)
    nickname: Mapped[str] = mapped_column(String(64), nullable=False)
    is_admin: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        onupdate=_utcnow,
        server_default=func.now(),
    )

    cards: Mapped[list["NfcCard"]] = relationship("NfcCard", back_populates="player")


class NfcCard(Base):
    __tablename__ = "nfc_cards"

    card_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    card_type: Mapped[str] = mapped_column(String(16), nullable=False)
    player_id: Mapped[int] = mapped_column(ForeignKey("players.id"), nullable=False, index=True)
    label: Mapped[str] = mapped_column(String(32), nullable=False, default="默认卡")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        server_default=func.now(),
    )

    player: Mapped[Player] = relationship("Player", back_populates="cards")


class QueueLog(Base):
    __tablename__ = "queue_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    arcade_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    player_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    card_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    wait_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_utcnow,
        server_default=func.now(),
    )
