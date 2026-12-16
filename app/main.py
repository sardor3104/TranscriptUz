"""Application entrypoint: Telegram polling + background workers + FastAPI."""

from __future__ import annotations

import asyncio
import contextlib
import shutil
import signal
import sys

import uvicorn
from aiogram import Bot
from aiogram.types import BotCommand
from redis.asyncio import Redis

from app.api.server import create_app
from app.bot.bot import create_bot, create_dispatcher
from app.core.config import get_settings
from app.core.logging import configure_logging, get_logger
from app.database.repository import Repository
from app.database.session import Database
from app.queue.limits import RedisSemaphore
from app.queue.redis_queue import RedisQueue
from app.services.gemini_service import GeminiService
from app.services.media_service import MediaService
from app.services.transcription_service import TranscriptionService
from app.utils.file_manager import FileManager
from app.workers.task_worker import StaleJobReaper, TaskWorker

logger = get_logger(__name__)

BOT_COMMANDS = [
    BotCommand(command="start", description="Boshlash"),
    BotCommand(command="help", description="Yordam va formatlar"),
    BotCommand(command="status", description="Vazifa holati"),
    BotCommand(command="cancel", description="Vazifani bekor qilish"),
    BotCommand(command="mode", description="Joriy transkripsiya rejimi"),
    BotCommand(command="default", description="Vaqt belgilarisiz rejim"),
    BotCommand(command="withtime", description="Vaqt belgilari bilan rejim"),
]


async def _wait_for_telegram_api(
    bot: Bot, attempts: int = 30, delay_seconds: float = 2.0
) -> None:
    """Wait until the Bot API (cloud or self-hosted) accepts requests.

    A local ``telegram-bot-api`` container may still be starting when the bot
    process is ready; retrying avoids a crash loop during deployments.
    """
    for attempt in range(1, attempts + 1):
        try:
            await bot.set_my_commands(BOT_COMMANDS)
            return
        except Exception:
            if attempt == attempts:
                raise
            if attempt == 1 or attempt % 5 == 0:
                logger.warning(
                    "telegram_api_not_ready",
                    extra={"attempt": attempt, "max_attempts": attempts},
                )
            await asyncio.sleep(delay_seconds)


def _install_signal_handlers(loop: asyncio.AbstractEventLoop, stop: asyncio.Event) -> None:
    def _handler(signum: int) -> None:
        logger.info("shutdown_signal_received", extra={"signal": signum})
        loop.call_soon_threadsafe(stop.set)

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _handler, sig)
        except (NotImplementedError, RuntimeError):
            # Windows ProactorEventLoop does not support add_signal_handler.
            with contextlib.suppress(ValueError, OSError):
                signal.signal(sig, lambda signum, _frame: _handler(signum))


async def _run() -> int:
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_json)
    settings.ensure_directories()

    logger.info(
        "application_starting",
        extra={
            "environment": settings.environment,
            "gemini_model": settings.gemini_model,
            "global_concurrency": settings.global_transcription_concurrency,
            "worker_concurrency": settings.worker_concurrency,
            "chunk_seconds": settings.chunk_duration_seconds,
            "ffmpeg": shutil.which(settings.ffmpeg_binary) or "NOT FOUND",
        },
    )
    if not shutil.which(settings.ffmpeg_binary) or not shutil.which(settings.ffprobe_binary):
        raise RuntimeError(
            "FFmpeg/FFprobe topilmadi. Docker image ichida ular o‘rnatilgan; "
            "lokal ishga tushirishda FFmpeg PATH'da bo‘lishi kerak."
        )

    database = Database(
        settings.database_url,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
    )
    await database.create_all()
    redis: Redis = Redis.from_url(settings.redis_url, decode_responses=True)
    await redis.ping()

    file_manager = FileManager(settings.temp_dir)
    repo = Repository(database.session_factory)
    queue = RedisQueue(
        redis,
        limit=settings.global_transcription_concurrency,
        cancel_ttl_seconds=settings.task_timeout_seconds + 600,
    )
    semaphore_ttl = settings.task_timeout_seconds + 600
    downloads_sem = RedisSemaphore(
        redis, key="stt:sem:downloads", limit=settings.max_concurrent_downloads, ttl_seconds=semaphore_ttl
    )
    ffmpeg_sem = RedisSemaphore(
        redis, key="stt:sem:ffmpeg", limit=settings.max_concurrent_ffmpeg, ttl_seconds=semaphore_ttl
    )
    gemini_sem = RedisSemaphore(
        redis, key="stt:sem:gemini", limit=settings.gemini_max_concurrency, ttl_seconds=semaphore_ttl
    )

    media = MediaService(
        settings,
        semaphore=ffmpeg_sem,
        allowed_root=settings.temp_dir,
    )
    gemini = GeminiService(settings, semaphore=gemini_sem)
    transcription = TranscriptionService(settings, media, gemini, file_manager)
    bot = create_bot(settings)
    dispatcher = create_dispatcher(settings, repo)

    worker = TaskWorker(
        settings=settings,
        bot=bot,
        repo=repo,
        queue=queue,
        media=media,
        transcription=transcription,
        file_manager=file_manager,
        download_semaphore=downloads_sem,
    )
    reaper = StaleJobReaper(settings=settings, repo=repo, queue=queue, file_manager=file_manager)

    dispatcher["settings"] = settings
    dispatcher["repo"] = repo
    dispatcher["queue"] = queue
    dispatcher["file_manager"] = file_manager
    dispatcher["media"] = media
    dispatcher["transcription"] = transcription
    dispatcher["worker"] = worker

    api = create_app(
        settings=settings,
        repo=repo,
        queue=queue,
        database=database,
        redis=redis,
        worker=worker,
        bot=bot,
        dispatcher=dispatcher,
    )
    server = uvicorn.Server(
        uvicorn.Config(
            api,
            host=settings.api_host,
            port=settings.api_port,
            log_config=None,
            access_log=False,
            lifespan="on",
        )
    )
    # We manage shutdown ourselves (polling + workers + API).
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

    stop_event = asyncio.Event()
    _install_signal_handlers(asyncio.get_running_loop(), stop_event)

    await _wait_for_telegram_api(bot)

    await reaper.start()
    await worker.start()

    webhook_enabled = bool(settings.webhook_base_url)
    allowed_updates = dispatcher.resolve_used_update_types()

    async def _poll() -> None:
        await dispatcher.start_polling(
            bot,
            allowed_updates=allowed_updates,
            handle_signals=False,
            close_bot_session=False,
        )

    api_task = asyncio.create_task(server.serve(), name="http-api")
    polling_task: asyncio.Task | None = None

    if webhook_enabled:
        # Wait until FastAPI is accepting connections before registering the
        # webhook, otherwise Telegram could receive connection errors.
        for _ in range(200):
            if server.started or api_task.done():
                break
            await asyncio.sleep(0.05)
        if api_task.done():
            logger.error("api_server_failed_to_start")
        else:
            webhook_url = (
                (settings.webhook_base_url or "").rstrip("/") + settings.webhook_path
            )
            secret = settings.webhook_secret_token
            await bot.set_webhook(
                url=webhook_url,
                secret_token=secret.get_secret_value() if secret is not None else None,
                allowed_updates=allowed_updates,
                drop_pending_updates=False,
                max_connections=settings.webhook_max_connections,
            )
            logger.info("webhook_registered", extra={"url": webhook_url})
    else:
        await bot.delete_webhook(drop_pending_updates=False)
        polling_task = asyncio.create_task(_poll(), name="telegram-polling")

    stop_task = asyncio.create_task(stop_event.wait(), name="shutdown-waiter")

    logger.info(
        "application_started",
        extra={
            "api_port": settings.api_port,
            "api_host": settings.api_host,
            "mode": "webhook" if webhook_enabled else "polling",
        },
    )

    wait_for = {api_task, stop_task}
    if polling_task is not None:
        wait_for.add(polling_task)

    try:
        done, _pending = await asyncio.wait(wait_for, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            if task is stop_task:
                continue
            exc = task.exception()
            if exc is not None:
                logger.error("background_task_failed", extra={"task": task.get_name()}, exc_info=exc)
            else:
                logger.warning("background_task_stopped", extra={"task": task.get_name()})
    finally:
        logger.info("application_stopping")
        stop_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await stop_task

        if polling_task is not None:
            if not polling_task.done():
                polling_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await polling_task

        await worker.stop()
        await reaper.stop()

        server.should_exit = True
        if not api_task.done():
            api_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await api_task

        await gemini.close()
        with contextlib.suppress(Exception):
            await bot.session.close()
        with contextlib.suppress(Exception):
            await redis.aclose()
        await database.dispose()
        logger.info("application_stopped")
    return 0


def main() -> int:
    try:
        return asyncio.run(_run())
    except KeyboardInterrupt:  # pragma: no cover
        return 130
    except Exception:
        import logging

        logging.basicConfig(level=logging.INFO)
        logging.getLogger(__name__).exception("fatal_startup_error")
        return 1


if __name__ == "__main__":
    sys.exit(main())
