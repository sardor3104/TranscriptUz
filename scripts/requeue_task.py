"""Re-queue a single task by id (operator utility).

Usage (inside the bot container):

    python /tmp/requeue_task.py <task_id>

Useful after fixing an infrastructure problem (for example file permissions on
the local Bot API volume) when the user should not have to re-upload the media.
"""

from __future__ import annotations

import asyncio
import sys

from redis.asyncio import Redis

from app.core.config import Settings
from app.core.constants import TaskStatus
from app.database.repository import Repository
from app.database.session import Database
from app.queue.redis_queue import RedisQueue


async def main(task_id: str) -> None:
    settings = Settings()  # type: ignore[call-arg]
    database = Database(
        settings.database_url,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
    )
    redis = Redis.from_url(settings.redis_url)
    try:
        repo = Repository(database.session_factory)
        task = await repo.get_task(task_id)
        if task is None:
            raise SystemExit(f"task {task_id} not found")
        print(
            "before:",
            task.status,
            f"{task.progress}%",
            task.original_filename,
            task.file_type,
            task.mode,
        )
        if task.status not in {"failed", "canceled"}:
            raise SystemExit(f"task is {task.status}, refusing to requeue")

        await repo.update_task(
            task_id,
            status=TaskStatus.QUEUED.value,
            progress=0,
            error_message="",
        )
        queue = RedisQueue(redis, limit=settings.global_transcription_concurrency)
        await queue.clear_cancel(task_id)
        position = await queue.enqueue(task_id)

        refreshed = await repo.get_task(task_id)
        print("after:", refreshed.status, "queue position:", position)
    finally:
        await redis.aclose()
        await database.dispose()


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: requeue_task.py <task_id>")
    asyncio.run(main(sys.argv[1]))
