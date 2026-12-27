import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)


class EventType(str, Enum):
    QUEUE_UPDATED = "QUEUE_UPDATED"
    PLAYER_CALLED = "PLAYER_CALLED"
    ARCADE_IDLE = "ARCADE_IDLE"
    TERMINAL_OFFLINE = "TERMINAL_OFFLINE"


class DomainEvent(BaseModel):
    type: EventType
    arcade_id: int
    payload: dict[str, Any] = Field(default_factory=dict)


EventHandler = Callable[[DomainEvent], Awaitable[None]]


class EventBus:
    """In-process async publish/subscribe bus with handler fault isolation."""

    def __init__(self) -> None:
        self._subscribers: dict[EventType, list[EventHandler]] = defaultdict(list)

    def subscribe(self, event_type: EventType, handler: EventHandler) -> None:
        self._subscribers[event_type].append(handler)

    async def publish(self, event: DomainEvent) -> None:
        handlers = list(self._subscribers.get(event.type, ()))
        for handler in handlers:
            try:
                await handler(event)
            except Exception:
                logger.exception(
                    "Event handler failed for event=%s arcade_id=%s",
                    event.type.value,
                    event.arcade_id,
                )
