"""Distributed semaphores for downloads, FFmpeg processes and Gemini calls.

A sorted set stores one member per held slot, scored with an expiry timestamp.
Acquisition is a single atomic Lua script, so several application containers
share the same limit.  Expired slots (from crashed workers) are reclaimed
automatically.
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from typing import Self

from redis.asyncio import Redis

from app.core.logging import get_logger

logger = get_logger(__name__)

_ACQUIRE = """
local limit = tonumber(ARGV[1])
local now = tonumber(ARGV[2])
local ttl = tonumber(ARGV[3])
local token = ARGV[4]
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - ttl)
if redis.call('ZCARD', KEYS[1]) >= limit then
  return 0
end
redis.call('ZADD', KEYS[1], now + ttl, token)
return 1
"""

_RELEASE = """
return redis.call('ZREM', KEYS[1], ARGV[1])
"""


class RedisSemaphore:
    """A fair-ish async semaphore backed by Redis."""

    def __init__(
        self,
        redis: Redis,
        *,
        key: str,
        limit: int,
        ttl_seconds: float = 1800.0,
        poll_interval: float = 0.2,
    ) -> None:
        if limit < 1:
            raise ValueError("Semaphore limit must be >= 1")
        self.redis = redis
        self.key = key
        self.limit = limit
        self.ttl = float(ttl_seconds)
        self.poll_interval = poll_interval
        self._token = f"{os.getpid()}:{uuid.uuid4().hex}"
        self._held = False
        self._acquire_script = redis.register_script(_ACQUIRE)
        self._release_script = redis.register_script(_RELEASE)

    @property
    def held(self) -> bool:
        return self._held

    async def acquire(self, *, timeout: float | None = None) -> bool:
        if self._held:
            return True
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            acquired = await self._acquire_script(
                keys=[self.key],
                args=[self.limit, time.time(), self.ttl, self._token],
            )
            if int(acquired) == 1:
                self._held = True
                return True
            if deadline is not None and time.monotonic() >= deadline:
                return False
            await asyncio.sleep(self.poll_interval)

    async def release(self) -> None:
        if not self._held:
            return
        self._held = False
        await self._release_script(keys=[self.key], args=[self._token])

    async def refresh(self) -> None:
        if not self._held:
            return
        await self.redis.zadd(self.key, {self._token: time.time() + self.ttl})

    async def __aenter__(self) -> Self:
        await self.acquire()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.release()


class LocalSemaphoreGuard:
    """Fallback guard used when Redis is unavailable (e.g. in unit tests)."""

    def __init__(self, limit: int) -> None:
        self._semaphore = asyncio.Semaphore(limit)
        self.limit = limit
        self._held = False

    @property
    def held(self) -> bool:
        return self._held

    async def acquire(self, *, timeout: float | None = None) -> bool:
        try:
            if timeout is None:
                await self._semaphore.acquire()
            else:
                await asyncio.wait_for(self._semaphore.acquire(), timeout=timeout)
        except TimeoutError:
            return False
        self._held = True
        return True

    async def release(self) -> None:
        if self._held:
            self._held = False
            self._semaphore.release()

    async def refresh(self) -> None:
        return None

    async def __aenter__(self) -> Self:
        await self.acquire()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.release()
