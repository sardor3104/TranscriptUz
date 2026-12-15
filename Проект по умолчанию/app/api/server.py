"""FastAPI service for health checks and administration."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from redis.asyncio import Redis

from app.core.config import Settings
from app.core.constants import TaskStatus
from app.core.logging import get_logger
from app.database.models import Task, User
from app.database.repository import Repository
from app.database.session import Database
from app.queue.redis_queue import RedisQueue

logger = get_logger(__name__)

STARTED_AT = datetime.now(UTC)


def _task_payload(task: Task) -> dict[str, Any]:
    return {
        "id": task.id,
        "user_id": task.user_id,
        "chat_id": task.chat_id,
        "file_type": task.file_type,
        "original_filename": task.original_filename,
        "mode": task.mode,
        "status": task.status,
        "progress": task.progress,
        "duration": task.duration,
        "chunk_count": task.chunk_count,
        "error_message": task.error_message,
        "created_at": task.created_at.isoformat() if task.created_at else None,
        "started_at": task.started_at.isoformat() if task.started_at else None,
        "completed_at": task.completed_at.isoformat() if task.completed_at else None,
        "characters": len(task.transcription or ""),
    }


def create_app(
    *,
    settings: Settings,
    repo: Repository,
    queue: RedisQueue,
    database: Database,
    redis: Redis,
    worker: Any | None = None,
    bot: Any | None = None,
    dispatcher: Any | None = None,
) -> FastAPI:
    app = FastAPI(
        title="Uzbek STT Bot API",
        version="1.0.0",
        docs_url="/docs" if settings.environment != "production" else None,
        redoc_url=None,
    )

    def require_admin(x_admin_token: Annotated[str | None, Header()] = None) -> None:
        configured = settings.admin_api_token
        if configured is None or not configured.get_secret_value():
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Admin API disabled: ADMIN_API_TOKEN is not configured",
            )
        if not x_admin_token or not secrets.compare_digest(
            x_admin_token, configured.get_secret_value()
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid admin token",
            )

    admin = Depends(require_admin)

    @app.get("/")
    async def root() -> dict[str, Any]:
        return {
            "name": "uzbek-stt-bot",
            "version": "1.0.0",
            "environment": settings.environment,
            "uptime_seconds": int((datetime.now(UTC) - STARTED_AT).total_seconds()),
        }

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz() -> JSONResponse:
        checks: dict[str, str] = {}
        ok = True
        try:
            await database.ping()
            checks["database"] = "ok"
        except Exception as exc:  # noqa: BLE001
            checks["database"] = f"error: {exc.__class__.__name__}"
            ok = False
        try:
            await redis.ping()
            checks["redis"] = "ok"
        except Exception as exc:  # noqa: BLE001
            checks["redis"] = f"error: {exc.__class__.__name__}"
            ok = False
        checks["worker_alive"] = str(bool(worker and worker.alive))
        return JSONResponse(
            status_code=200 if ok else 503,
            content={"status": "ok" if ok else "unavailable", "checks": checks},
        )

    if settings.webhook_base_url:

        @app.post(settings.webhook_path)
        async def telegram_webhook(
            request: Request,
            x_telegram_bot_api_secret_token: Annotated[str | None, Header()] = None,
        ) -> dict[str, bool]:
            if bot is None or dispatcher is None:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Webhook mode is not configured",
                )
            expected = (
                settings.webhook_secret_token.get_secret_value()
                if settings.webhook_secret_token is not None
                else ""
            )
            provided = x_telegram_bot_api_secret_token or ""
            if not expected or not secrets.compare_digest(provided, expected):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Invalid webhook secret",
                )
            payload = await request.json()
            from aiogram.types import Update

            try:
                update = Update.model_validate(payload)
            except Exception as exc:
                logger.warning("invalid_webhook_update", extra={"error": str(exc)[:200]})
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid update payload"
                ) from exc

            try:
                await dispatcher.feed_webhook_update(bot, update)
            except Exception:
                # Telegram retries non-2xx responses; the dispatcher already
                # reports handler errors, so acknowledge the update.
                logger.exception("webhook_update_failed")
            return {"ok": True}

    @app.get("/admin/stats", dependencies=[admin])
    async def stats() -> dict[str, Any]:
        return {
            "users": await repo.count_users(),
            "tasks": await repo.task_stats(),
            "queue": {
                "active": await queue.active_count(),
                "waiting": await queue.waiting_count(),
                "limit": queue.limit,
            },
            "semaphores": {
                "gemini": await redis.zcard("stt:sem:gemini"),
                "downloads": await redis.zcard("stt:sem:downloads"),
                "ffmpeg": await redis.zcard("stt:sem:ffmpeg"),
                "gemini_limit": settings.gemini_max_concurrency,
                "downloads_limit": settings.max_concurrent_downloads,
                "ffmpeg_limit": settings.max_concurrent_ffmpeg,
            },
            "worker": {"running": getattr(worker, "running_count", 0)},
            "uptime_seconds": int((datetime.now(UTC) - STARTED_AT).total_seconds()),
        }

    @app.get("/admin/tasks", dependencies=[admin])
    async def list_tasks(
        status_filter: Annotated[str | None, Query(alias="status")] = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ) -> dict[str, Any]:
        tasks = await repo.list_tasks(status=status_filter, limit=limit)
        return {"count": len(tasks), "tasks": [_task_payload(task) for task in tasks]}

    @app.get("/admin/tasks/{task_id}", dependencies=[admin])
    async def get_task(task_id: str) -> dict[str, Any]:
        task = await repo.get_task(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="Task not found")
        return _task_payload(task)

    @app.post("/admin/tasks/{task_id}/cancel", dependencies=[admin])
    async def cancel_task(task_id: str) -> dict[str, Any]:
        task = await repo.get_task(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="Task not found")
        if task.is_terminal:
            raise HTTPException(status_code=409, detail="Task already finished")
        await queue.request_cancel(task_id)
        if task.status == TaskStatus.QUEUED.value:
            await repo.cancel_task_if_waiting(task_id)
            await queue.remove(task_id)
        return {"task_id": task_id, "status": "cancellation_requested"}

    @app.get("/admin/users", dependencies=[admin])
    async def list_users(limit: Annotated[int, Query(ge=1, le=500)] = 100) -> dict[str, Any]:
        users = await repo.list_users(limit=limit)
        return {"count": len(users), "users": [_user_payload(user) for user in users]}

    return app


def _user_payload(user: User) -> dict[str, Any]:
    return {
        "id": user.id,
        "telegram_id": user.telegram_id,
        "username": user.username,
        "first_name": user.first_name,
        "mode": user.mode,
        "created_at": user.created_at.isoformat() if user.created_at else None,
    }
