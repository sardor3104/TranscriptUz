"""Redis-based distributed queue with a hard global concurrency limit.

The waiting jobs live in a sorted set (FIFO by enqueue time).  A Lua script
atomically moves a job from the waiting set into the active set, but only while
fewer than ``limit`` jobs are active.  Because Redis executes scripts serially,
two application processes can never exceed the limit together.

Cancellation is signalled through a per-job Redis key so that any worker (not
only the one that accepted the job) can observe it.
"""

from __future__ import annotations

import time
from typing import Any

from redis.asyncio import Redis

from app.core.logging import get_logger

logger = get_logger(__name__)

_ACQUIRE_JOB = """
local limit = tonumber(ARGV[1])
local now = tonumber(ARGV[2])
if redis.call('ZCARD', KEYS[2]) >= limit then
  return nil
end
local ids = redis.call('ZRANGE', KEYS[1], 0, 0)
if #ids == 0 then
  return nil
end
local id = ids[1]
redis.call('ZREM', KEYS[1], id)
redis.call('ZADD', KEYS[2], now, id)
return id
"""


class RedisQueue:
    def __init__(
        self,
        redis: Redis,
        *,
        limit: int,
        prefix: str = "stt",
        cancel_ttl_seconds: int = 3600,
    ) -> None:
        if limit < 1:
            raise ValueError("Queue limit must be >= 1")
        self.redis = redis
        self.limit = limit
        self.prefix = prefix
        self.cancel_ttl_seconds = cancel_ttl_seconds
        self.queue_key = f"{prefix}:queue"
        self.active_key = f"{prefix}:active"
        self._acquire_script = redis.register_script(_ACQUIRE_JOB)

    # ------------------------------------------------------------------ keys
    def _cancel_key(self, task_id: str) -> str:
        return f"{self.prefix}:cancel:{task_id}"

    # --------------------------------------------------------------- producer
    async def enqueue(self, task_id: str, *, score: float | None = None) -> int:
        """Add a job.  Returns its 0-based position in the waiting queue."""
        await self.redis.zadd(
            self.queue_key, {task_id: score if score is not None else time.time()}, nx=True
        )
        position = await self.position(task_id)
        return position if position is not None else 0

    async def position(self, task_id: str) -> int | None:
        rank = await self.redis.zrank(self.queue_key, task_id)
        return int(rank) if rank is not None else None

    async def waiting_count(self) -> int:
        return int(await self.redis.zcard(self.queue_key))

    async def active_count(self) -> int:
        return int(await self.redis.zcard(self.active_key))

    async def active_ids(self) -> list[str]:
        items = await self.redis.zrange(self.active_key, 0, -1)
        return [item.decode() if isinstance(item, bytes) else str(item) for item in items]

    async def is_active(self, task_id: str) -> bool:
        return bool(await self.redis.zscore(self.active_key, task_id))

    # --------------------------------------------------------------- consumer
    async def try_acquire(self, *, now: float | None = None) -> str | None:
        result = await self._acquire_script(
            keys=[self.queue_key, self.active_key],
            args=[self.limit, now if now is not None else time.time()],
        )
        if result is None:
            return None
        task_id = result.decode() if isinstance(result, bytes) else str(result)
        logger.debug("queue_job_acquired", extra={"task_id": task_id})
        return task_id

    async def heartbeat(self, task_id: str, *, now: float | None = None) -> None:
        # Only refresh jobs that are still marked active in this queue.
        if await self.redis.zscore(self.active_key, task_id) is None:
            return
        await self.redis.zadd(
            self.active_key, {task_id: now if now is not None else time.time()}, xx=True
        )

    async def release(self, task_id: str) -> None:
        await self.redis.zrem(self.active_key, task_id)

    async def requeue(self, task_id: str, *, now: float | None = None) -> None:
        """Put an interrupted job back at the front of the waiting queue."""
        pipe = self.redis.pipeline()
        pipe.zrem(self.active_key, task_id)
        pipe.zadd(self.queue_key, {task_id: (now if now is not None else time.time()) - 1e6})
        await pipe.execute()

    async def remove(self, task_id: str) -> None:
        pipe = self.redis.pipeline()
        pipe.zrem(self.queue_key, task_id)
        pipe.zrem(self.active_key, task_id)
        await pipe.execute()

    async def stale_active(self, *, older_than_seconds: float, now: float | None = None) -> list[str]:
        cutoff = (now if now is not None else time.time()) - older_than_seconds
        result = await self.redis.zrangebyscore(self.active_key, "-inf", cutoff)
        return [item.decode() if isinstance(item, bytes) else str(item) for item in result]

    # ----------------------------------------------------------- cancellation
    async def request_cancel(self, task_id: str) -> None:
        await self.redis.set(self._cancel_key(task_id), "1", ex=self.cancel_ttl_seconds)

    async def is_cancel_requested(self, task_id: str) -> bool:
        value = await self.redis.get(self._cancel_key(task_id))
        return value in ("1", b"1", 1)

    async def clear_cancel(self, task_id: str) -> None:
        await self.redis.delete(self._cancel_key(task_id))

    # ------------------------------------------------------------------- misc
    async def snapshot(self) -> dict[str, Any]:
        return {
            "limit": self.limit,
            "active": await self.active_ids(),
            "waiting": await self.waiting_count(),
        }

    async def reset(self) -> None:
        """Test/diagnostic helper: wipe queue state (not used in production flow)."""
        await self.redis.delete(self.queue_key, self.active_key)
