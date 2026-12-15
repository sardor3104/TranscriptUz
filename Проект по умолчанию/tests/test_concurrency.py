"""Redis queue concurrency, queueing, cancellation and load simulation."""

from __future__ import annotations

import asyncio
import time

import pytest

from app.core.constants import TaskStatus
from app.database.repository import Repository
from app.queue.limits import RedisSemaphore
from app.queue.redis_queue import RedisQueue


@pytest.mark.asyncio
async def test_global_limit_is_five_and_sixth_waits(redis_client):
    queue = RedisQueue(redis_client, limit=5)
    ids = [f"job-{index}" for index in range(6)]
    for index, task_id in enumerate(ids):
        await queue.enqueue(task_id, score=float(index))

    acquired = [await queue.try_acquire() for _ in range(6)]
    assert acquired[:5] == ids[:5]
    assert acquired[5] is None
    assert await queue.active_count() == 5
    assert await queue.waiting_count() == 1
    assert await queue.position(ids[5]) == 0

    await queue.release(ids[0])
    assert await queue.try_acquire() == ids[5]
    assert await queue.active_count() == 5
    assert await queue.waiting_count() == 0


@pytest.mark.asyncio
async def test_limit_is_shared_between_application_instances(redis_client):
    first = RedisQueue(redis_client, limit=5, prefix="stt")
    second = RedisQueue(redis_client, limit=5, prefix="stt")
    for index in range(7):
        await first.enqueue(f"task-{index}", score=float(index))

    assert [await first.try_acquire() for _ in range(5)] == [f"task-{i}" for i in range(5)]
    assert await second.try_acquire() is None
    assert await second.waiting_count() == 2


@pytest.mark.asyncio
async def test_fifo_order(redis_client):
    queue = RedisQueue(redis_client, limit=5)
    for index, task_id in enumerate(["c", "a", "b"]):
        await queue.enqueue(task_id, score=float(index))
    assert [await queue.try_acquire() for _ in range(3)] == ["c", "a", "b"]


@pytest.mark.asyncio
async def test_enqueue_is_idempotent(redis_client):
    queue = RedisQueue(redis_client, limit=5)
    await queue.enqueue("same", score=1.0)
    await queue.enqueue("same", score=2.0)
    assert await queue.waiting_count() == 1


@pytest.mark.asyncio
async def test_cancel_and_requeue(redis_client):
    queue = RedisQueue(redis_client, limit=5)
    await queue.enqueue("task-1", score=1.0)
    assert await queue.try_acquire() == "task-1"
    await queue.request_cancel("task-1")
    assert await queue.is_cancel_requested("task-1") is True
    await queue.clear_cancel("task-1")
    assert await queue.is_cancel_requested("task-1") is False

    await queue.requeue("task-1")
    assert await queue.active_count() == 0
    assert await queue.position("task-1") == 0
    assert await queue.try_acquire() == "task-1"


@pytest.mark.asyncio
async def test_stale_active_jobs_are_detected(redis_client):
    queue = RedisQueue(redis_client, limit=5)
    await queue.enqueue("stale", score=1.0)
    assert await queue.try_acquire(now=100.0) == "stale"
    stale = await queue.stale_active(older_than_seconds=10, now=120.0)
    assert stale == ["stale"]
    assert await queue.stale_active(older_than_seconds=10, now=105.0) == []


@pytest.mark.asyncio
async def test_task_cancellation_marks_database(redis_client, repo: Repository):
    queue = RedisQueue(redis_client, limit=5)
    user = await repo.get_or_create_user(telegram_id=9001, username="cancel")
    task = await repo.create_task(
        user_id=user.id,
        chat_id=9001,
        telegram_file_id="file",
        telegram_file_unique_id="unique-cancel",
        file_type="audio",
        original_filename="a.mp3",
        mode="default",
    )
    await queue.enqueue(task.id, score=1.0)
    await queue.request_cancel(task.id)
    removed = await repo.cancel_task_if_waiting(task.id)
    await queue.remove(task.id)

    stored = await repo.get_task(task.id)
    assert removed is True
    assert stored is not None
    assert stored.status == TaskStatus.CANCELED.value
    assert await queue.position(task.id) is None


@pytest.mark.asyncio
async def test_redis_semaphore_limits_and_releases(redis_client):
    first = RedisSemaphore(redis_client, key="test:sem", limit=2, ttl_seconds=30, poll_interval=0.01)
    second = RedisSemaphore(redis_client, key="test:sem", limit=2, ttl_seconds=30, poll_interval=0.01)
    third = RedisSemaphore(redis_client, key="test:sem", limit=2, ttl_seconds=30, poll_interval=0.01)

    assert await first.acquire() is True
    assert await second.acquire() is True
    assert await third.acquire(timeout=0.05) is False

    await first.release()
    assert await third.acquire(timeout=0.5) is True
    await second.release()
    await third.release()
    assert await redis_client.zcard("test:sem") == 0


@pytest.mark.asyncio
async def test_redis_semaphore_recovers_expired_slots(redis_client):
    semaphore = RedisSemaphore(redis_client, key="test:exp", limit=1, ttl_seconds=0.05)
    assert await semaphore.acquire() is True
    await asyncio.sleep(0.1)
    other = RedisSemaphore(redis_client, key="test:exp", limit=1, ttl_seconds=0.05)
    assert await other.acquire(timeout=0.5) is True
    await other.release()


@pytest.mark.asyncio
async def test_load_six_users_five_concurrent(redis_client):
    """Load test: six users submit simultaneously; at most five run, the sixth waits."""
    queue = RedisQueue(redis_client, limit=5)
    for index in range(6):
        await queue.enqueue(f"user-{index}", score=float(index))

    processed: list[str] = []
    running = 0
    peak = 0
    done = asyncio.Event()
    started_at = time.perf_counter()

    async def process(task_id: str) -> None:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.15)
        processed.append(task_id)
        running -= 1
        if len(processed) == 6:
            done.set()

    async def worker() -> None:
        while not done.is_set():
            task_id = await queue.try_acquire()
            if task_id is None:
                await asyncio.sleep(0.01)
                continue
            try:
                await process(task_id)
            finally:
                await queue.release(task_id)

    workers = [asyncio.create_task(worker()) for _ in range(5)]
    try:
        await asyncio.wait_for(done.wait(), timeout=10)
    finally:
        for task in workers:
            task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)

    elapsed = time.perf_counter() - started_at
    assert peak <= 5
    assert len(processed) == 6
    assert processed[-1] == "user-5"
    assert await queue.active_count() == 0
    assert await queue.waiting_count() == 0
    # The five first jobs ran in parallel instead of 6 * 0.15s sequentially.
    assert elapsed < 0.75
