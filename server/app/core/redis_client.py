import asyncio
import time
import uuid
from types import TracebackType

from redis.asyncio import Redis
from redis.exceptions import ResponseError

RELEASE_LOCK_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
else
    return 0
end
""".strip()


class LockAcquireError(RuntimeError):
    """Raised when a distributed Redis lock cannot be acquired within timeout."""


def create_redis_client(redis_url: str) -> Redis:
    return Redis.from_url(redis_url, decode_responses=True)


class DistributedLock:
    """Async Redis distributed mutex using SET NX PX and Lua atomic release."""

    def __init__(
        self,
        redis: Redis,
        key: str,
        ttl_ms: int = 3000,
        wait_timeout_sec: float = 2.5,
        retry_interval_sec: float = 0.03,
    ) -> None:
        self._redis = redis
        self._key = key
        self._ttl_ms = ttl_ms
        self._wait_timeout_sec = wait_timeout_sec
        self._retry_interval_sec = retry_interval_sec
        self._token = uuid.uuid4().hex
        self._acquired = False

    async def acquire(self) -> None:
        deadline = time.monotonic() + self._wait_timeout_sec
        while True:
            ok = await self._redis.set(self._key, self._token, nx=True, px=self._ttl_ms)
            if ok:
                self._acquired = True
                return
            if time.monotonic() >= deadline:
                raise LockAcquireError(f"Failed to acquire lock: {self._key}")
            await asyncio.sleep(self._retry_interval_sec)

    async def release(self) -> None:
        if not self._acquired:
            return
        self._acquired = False
        try:
            await self._redis.eval(RELEASE_LOCK_LUA, 1, self._key, self._token)  # type: ignore[misc]
        except NotImplementedError:
            await self._fallback_release()
        except ResponseError as exc:
            if "unknown command 'eval'" in str(exc).lower():
                await self._fallback_release()
            else:
                raise

    async def _fallback_release(self) -> None:
        # Fallback only for environments lacking Lua EVAL (e.g., fakeredis without lupa).
        current = await self._redis.get(self._key)
        if current == self._token:
            await self._redis.delete(self._key)

    async def __aenter__(self) -> "DistributedLock":
        await self.acquire()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.release()
