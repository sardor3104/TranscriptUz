"""Data access layer (async SQLAlchemy)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.constants import ACTIVE_STATUSES, TaskStatus, TranscriptionMode
from app.core.logging import get_logger
from app.database.models import Task, User, utcnow

logger = get_logger(__name__)


def _as_naive_utc(value: datetime) -> datetime:
    """Normalise aware datetimes for engines that store naive timestamps (SQLite)."""
    if value.tzinfo is not None:
        return value.astimezone(UTC).replace(tzinfo=None)
    return value


class Repository:
    """Small, explicit repository.  Every method opens its own transaction."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    # ------------------------------------------------------------------ users
    async def get_or_create_user(
        self, telegram_id: int, username: str | None = None, first_name: str | None = None
    ) -> User:
        async with self._session_factory() as session:
            user = await session.scalar(select(User).where(User.telegram_id == telegram_id))
            if user is None:
                user = User(
                    telegram_id=telegram_id,
                    username=username,
                    first_name=first_name,
                    mode=TranscriptionMode.DEFAULT.value,
                )
                session.add(user)
                try:
                    await session.commit()
                except IntegrityError:
                    await session.rollback()
                    user = await session.scalar(
                        select(User).where(User.telegram_id == telegram_id)
                    )
                    if user is None:  # pragma: no cover - highly unlikely
                        raise
                    return user
                await session.refresh(user)
                logger.info("user_created", extra={"user_id": str(telegram_id)})
            elif (username and user.username != username) or (
                first_name and user.first_name != first_name
            ):
                user.username = username or user.username
                user.first_name = first_name or user.first_name
                await session.commit()
            return user

    async def get_user(self, telegram_id: int) -> User | None:
        async with self._session_factory() as session:
            return await session.scalar(select(User).where(User.telegram_id == telegram_id))

    async def set_user_mode(self, telegram_id: int, mode: TranscriptionMode | str) -> User | None:
        value = mode.value if isinstance(mode, TranscriptionMode) else mode
        async with self._session_factory() as session:
            user = await session.scalar(select(User).where(User.telegram_id == telegram_id))
            if user is None:
                return None
            user.mode = value
            user.updated_at = utcnow()
            await session.commit()
            return user

    async def count_users(self) -> int:
        async with self._session_factory() as session:
            return int(await session.scalar(select(func.count()).select_from(User)) or 0)

    async def list_users(self, limit: int = 100) -> Sequence[User]:
        async with self._session_factory() as session:
            return (
                await session.scalars(select(User).order_by(User.created_at.desc()).limit(limit))
            ).all()

    # ------------------------------------------------------------------ tasks
    async def create_task(
        self,
        *,
        user_id: int,
        chat_id: int,
        telegram_file_id: str,
        telegram_file_unique_id: str | None,
        file_type: str,
        original_filename: str | None,
        mode: str,
    ) -> Task:
        async with self._session_factory() as session:
            task = Task(
                user_id=user_id,
                chat_id=chat_id,
                telegram_file_id=telegram_file_id,
                telegram_file_unique_id=telegram_file_unique_id,
                file_type=file_type,
                original_filename=original_filename,
                mode=mode,
                status=TaskStatus.QUEUED.value,
                progress=0,
            )
            session.add(task)
            await session.commit()
            await session.refresh(task)
            return task

    async def get_task(self, task_id: str) -> Task | None:
        async with self._session_factory() as session:
            return await session.get(Task, task_id)

    async def get_active_task(self, user_id: int) -> Task | None:
        async with self._session_factory() as session:
            return await session.scalar(
                select(Task)
                .where(Task.user_id == user_id, Task.status.in_(ACTIVE_STATUSES))
                .order_by(Task.created_at.desc())
                .limit(1)
            )

    async def get_last_task(self, user_id: int) -> Task | None:
        async with self._session_factory() as session:
            return await session.scalar(
                select(Task)
                .where(Task.user_id == user_id)
                .order_by(Task.created_at.desc())
                .limit(1)
            )

    async def find_active_duplicate(self, user_id: int, file_unique_id: str) -> Task | None:
        if not file_unique_id:
            return None
        async with self._session_factory() as session:
            return await session.scalar(
                select(Task)
                .where(
                    Task.user_id == user_id,
                    Task.telegram_file_unique_id == file_unique_id,
                    Task.status.in_(ACTIVE_STATUSES),
                )
                .order_by(Task.created_at.desc())
                .limit(1)
            )

    async def find_cached_transcription(
        self, user_id: int, file_unique_id: str, mode: str, ttl_seconds: int
    ) -> Task | None:
        if not file_unique_id or ttl_seconds <= 0:
            return None
        cutoff = _as_naive_utc(datetime.now(UTC) - timedelta(seconds=ttl_seconds))
        async with self._session_factory() as session:
            return await session.scalar(
                select(Task)
                .where(
                    Task.user_id == user_id,
                    Task.telegram_file_unique_id == file_unique_id,
                    Task.mode == mode,
                    Task.status == TaskStatus.COMPLETED.value,
                    Task.transcription.is_not(None),
                    Task.created_at >= cutoff,
                )
                .order_by(Task.completed_at.desc())
                .limit(1)
            )

    async def mark_started(self, task_id: str) -> None:
        async with self._session_factory() as session:
            await session.execute(
                update(Task)
                .where(Task.id == task_id)
                .values(
                    status=TaskStatus.DOWNLOADING.value,
                    progress=5,
                    started_at=utcnow(),
                    error_message=None,
                )
            )
            await session.commit()

    async def update_task(
        self,
        task_id: str,
        *,
        status: str | None = None,
        progress: int | None = None,
        duration: float | None = None,
        chunk_count: int | None = None,
        error_message: str | None = None,
        transcription: str | None = None,
    ) -> None:
        values: dict[str, Any] = {}
        if status is not None:
            values["status"] = status
        if progress is not None:
            values["progress"] = max(0, min(100, int(progress)))
        if duration is not None:
            values["duration"] = float(duration)
        if chunk_count is not None:
            values["chunk_count"] = int(chunk_count)
        if error_message is not None:
            values["error_message"] = error_message
        if transcription is not None:
            values["transcription"] = transcription
        if not values:
            return
        async with self._session_factory() as session:
            await session.execute(update(Task).where(Task.id == task_id).values(**values))
            await session.commit()

    async def set_status_message(self, task_id: str, message_id: int) -> None:
        async with self._session_factory() as session:
            await session.execute(
                update(Task).where(Task.id == task_id).values(status_message_id=message_id)
            )
            await session.commit()

    async def complete_task(
        self, task_id: str, transcription: str, duration: float | None, chunk_count: int | None
    ) -> None:
        async with self._session_factory() as session:
            await session.execute(
                update(Task)
                .where(Task.id == task_id)
                .values(
                    status=TaskStatus.COMPLETED.value,
                    progress=100,
                    transcription=transcription,
                    duration=duration,
                    chunk_count=chunk_count,
                    error_message=None,
                    completed_at=utcnow(),
                )
            )
            await session.commit()

    async def fail_task(self, task_id: str, error_message: str, *, canceled: bool = False) -> None:
        status = TaskStatus.CANCELED.value if canceled else TaskStatus.FAILED.value
        async with self._session_factory() as session:
            await session.execute(
                update(Task)
                .where(Task.id == task_id)
                .values(
                    status=status,
                    error_message=error_message[:2000],
                    completed_at=utcnow(),
                )
            )
            await session.commit()

    async def cancel_task_if_waiting(self, task_id: str) -> bool:
        """Mark a queued task canceled. Returns True when it was still waiting."""
        async with self._session_factory() as session:
            result = await session.execute(
                update(Task)
                .where(Task.id == task_id, Task.status == TaskStatus.QUEUED.value)
                .values(
                    status=TaskStatus.CANCELED.value,
                    error_message="Foydalanuvchi tomonidan bekor qilindi.",
                    completed_at=utcnow(),
                )
            )
            await session.commit()
            return bool(result.rowcount)

    async def fail_stale_tasks(self, older_than_seconds: int) -> int:
        cutoff = _as_naive_utc(datetime.now(UTC) - timedelta(seconds=older_than_seconds))
        async with self._session_factory() as session:
            result = await session.execute(
                update(Task)
                .where(Task.status.in_(ACTIVE_STATUSES), Task.created_at < cutoff)
                .values(
                    status=TaskStatus.FAILED.value,
                    error_message="Vazifa vaqti tugadi (eski vazifa tozalandi).",
                    completed_at=utcnow(),
                )
            )
            await session.commit()
            count = int(result.rowcount or 0)
            if count:
                logger.warning("stale_tasks_failed", extra={"count": count})
            return count

    async def list_tasks(self, status: str | None = None, limit: int = 50) -> Sequence[Task]:
        async with self._session_factory() as session:
            query = select(Task).order_by(Task.created_at.desc()).limit(limit)
            if status:
                query = query.where(Task.status == status)
            return (await session.scalars(query)).all()

    async def task_stats(self) -> dict[str, int]:
        async with self._session_factory() as session:
            rows = await session.execute(
                select(Task.status, func.count()).group_by(Task.status)
            )
            return {status: int(count) for status, count in rows.all()}
