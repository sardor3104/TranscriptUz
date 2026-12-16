"""Background worker: downloads media, runs FFmpeg and Gemini, delivers results.

Concurrency has two layers:

* the Redis queue admits at most ``GLOBAL_TRANSCRIPTION_CONCURRENCY`` jobs
  across *all* application instances;
* each instance keeps at most ``WORKER_CONCURRENCY`` local asyncio tasks.

Progress is reported by editing a single Telegram status message.
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import time
from pathlib import Path

from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import FSInputFile

from app.core.config import Settings
from app.core.constants import (
    Stage,
    TaskStatus,
    TranscriptionMode,
)
from app.core.exceptions import (
    AppError,
    FileTooLargeError,
    InvalidMediaError,
    QueueUnavailableError,
    TaskCanceledError,
)
from app.core.logging import get_logger, task_id_var
from app.database.models import Task
from app.database.repository import Repository
from app.queue.redis_queue import RedisQueue
from app.services.formatter import TranscriptionResult
from app.services.media_service import MediaService
from app.services.notifier import StatusNotifier
from app.services.transcription_service import TranscriptionService
from app.utils.file_manager import FileManager

logger = get_logger(__name__)

DEFAULT_EXTENSIONS = {
    "audio": "mp3",
    "voice": "ogg",
    "video": "mp4",
    "document": "bin",
}

MAX_TRANSCRIPT_MESSAGES = 3
MESSAGE_CHUNK = 3900


class TaskWorker:
    def __init__(
        self,
        *,
        settings: Settings,
        bot: Bot,
        repo: Repository,
        queue: RedisQueue,
        media: MediaService,
        transcription: TranscriptionService,
        file_manager: FileManager,
        download_semaphore: object | None = None,
    ) -> None:
        self.settings = settings
        self.bot = bot
        self.repo = repo
        self.queue = queue
        self.media = media
        self.transcription = transcription
        self.file_manager = file_manager
        self.download_semaphore = download_semaphore
        self._running: dict[str, asyncio.Task] = {}
        self._stopping = asyncio.Event()
        self._loop_task: asyncio.Task | None = None
        self._background: set[asyncio.Task] = set()

    # ------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        if self._loop_task is not None:
            return
        self._stopping.clear()
        self._loop_task = asyncio.create_task(self._admission_loop(), name="queue-admission")
        logger.info(
            "worker_started",
            extra={
                "worker_concurrency": self.settings.worker_concurrency,
                "global_concurrency": self.settings.global_transcription_concurrency,
            },
        )

    async def stop(self) -> None:
        self._stopping.set()
        if self._loop_task is not None:
            self._loop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._loop_task
            self._loop_task = None

        if self._running:
            logger.info("worker_draining", extra={"running": len(self._running)})
            tasks = list(self._running.values())
            done, pending = await asyncio.wait(tasks, timeout=self.settings.shutdown_grace_seconds)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                with contextlib.suppress(Exception):
                    task.result()

        # Anything that did not finish goes back to the queue for another worker.
        for task_id in list(self._running):
            try:
                task = await self.repo.get_task(task_id)
                if task is not None and not task.is_terminal:
                    await self.queue.requeue(task_id)
                    logger.info("job_requeued_on_shutdown", extra={"task_id": task_id})
                else:
                    await self.queue.release(task_id)
            except Exception:
                logger.warning("job_requeue_failed", extra={"task_id": task_id}, exc_info=True)
        self._running.clear()
        for task in self._background:
            task.cancel()
        if self._background:
            await asyncio.gather(*self._background, return_exceptions=True)
        logger.info("worker_stopped")

    @property
    def running_count(self) -> int:
        return len(self._running)

    @property
    def alive(self) -> bool:
        return self._loop_task is not None and not self._loop_task.done()

    # -------------------------------------------------------------- admission
    async def _admission_loop(self) -> None:
        while not self._stopping.is_set():
            try:
                admitted = 0
                while len(self._running) < self.settings.worker_concurrency:
                    task_id = await self.queue.try_acquire()
                    if not task_id:
                        break
                    if task_id in self._running:
                        await self.queue.release(task_id)
                        continue
                    self._spawn(task_id)
                    admitted += 1
                await asyncio.sleep(
                    self.settings.queue_poll_interval_seconds if admitted == 0 else 0.05
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("admission_loop_error")
                await asyncio.sleep(2.0)

    def _spawn(self, task_id: str) -> None:
        task = asyncio.create_task(self._handle_job(task_id), name=f"job-{task_id[:8]}")
        self._running[task_id] = task
        task.add_done_callback(lambda _: self._running.pop(task_id, None))

    # --------------------------------------------------------------- job flow
    async def _handle_job(self, task_id: str) -> None:
        token = task_id_var.set(task_id)
        notifier: StatusNotifier | None = None
        heartbeat: asyncio.Task | None = None
        try:
            task = await self.repo.get_task(task_id)
            if task is None:
                logger.warning("task_not_found")
                return
            if task.is_terminal:
                await self.queue.clear_cancel(task_id)
                return
            if await self.queue.is_cancel_requested(task_id):
                await self.repo.fail_task(
                    task_id, "Foydalanuvchi tomonidan bekor qilindi.", canceled=True
                )
                return

            notifier = StatusNotifier(self.bot, task.chat_id, task.status_message_id)
            heartbeat = asyncio.create_task(self._heartbeat(task_id))
            await asyncio.wait_for(
                self._process(task, notifier), timeout=self.settings.task_timeout_seconds
            )
        except TaskCanceledError:
            logger.info("task_canceled")
            if notifier is not None:
                await notifier.cancel()
            await self.repo.fail_task(
                task_id, "Foydalanuvchi tomonidan bekor qilindi.", canceled=True
            )
        except TimeoutError:
            logger.error("task_timeout")
            if notifier is not None:
                await notifier.fail("Vazifa vaqti tugadi. Iltimos, faylni qayta yuboring.")
            await self.repo.fail_task(task_id, "Vazifa vaqti tugadi.")
        except AppError as exc:
            logger.warning("task_failed", extra={"error": exc.detail}, exc_info=True)
            if notifier is not None:
                await notifier.fail(exc.user_message)
            await self.repo.fail_task(task_id, exc.detail)
        except asyncio.CancelledError:
            logger.warning("task_cancelled_worker_shutdown")
            raise
        except Exception as exc:
            logger.exception("task_unexpected_error")
            if notifier is not None:
                await notifier.fail("Kutilmagan xatolik yuz berdi.")
            await self.repo.fail_task(task_id, f"{exc.__class__.__name__}: {exc}")
        finally:
            if heartbeat is not None:
                heartbeat.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await heartbeat
            await self.queue.release(task_id)
            await self.queue.clear_cancel(task_id)
            await self.file_manager.cleanup_task_dir(task_id)
            task_id_var.reset(token)

    async def _heartbeat(self, task_id: str) -> None:
        while True:
            try:
                await self.queue.heartbeat(task_id)
            except Exception:
                logger.debug("queue_heartbeat_failed", exc_info=True)
            await asyncio.sleep(self.settings.queue_heartbeat_seconds)

    async def _process(self, task: Task, notifier: StatusNotifier) -> None:
        mode = TranscriptionMode(task.mode)
        task_dir = self.file_manager.create_task_dir(task.id)

        await self.repo.mark_started(task.id)
        await notifier.update(Stage.DOWNLOADING, 5, force=True)

        extension = self._extension_for(task)
        destination = task_dir / f"input_{task.id[:8]}.{extension}"

        await self.repo.update_task(task.id, status=TaskStatus.DOWNLOADING.value, progress=8)
        await self._download(task.telegram_file_id, destination)
        if await self.queue.is_cancel_requested(task.id):
            raise TaskCanceledError("Vazifa bekor qilindi.")
        if not destination.is_file() or destination.stat().st_size == 0:
            raise InvalidMediaError("Yuklangan fayl bo‘sh.")
        if destination.stat().st_size > self.settings.max_file_size_bytes:
            raise FileTooLargeError("Fayl hajmi ruxsat etilgan limitdan katta.")

        await notifier.update(Stage.DOWNLOADING, 15)
        media_info = await self.media.validate(
            destination,
            original_filename=task.original_filename or destination.name,
        )
        if await self.queue.is_cancel_requested(task.id):
            raise TaskCanceledError("Vazifa bekor qilindi.")
        await self.repo.update_task(
            task.id, status=TaskStatus.PROCESSING.value, progress=20, duration=media_info.duration
        )

        async def on_progress(stage: Stage, percent: int) -> None:
            status = {
                Stage.EXTRACTING: TaskStatus.PROCESSING.value,
                Stage.NORMALIZING: TaskStatus.PROCESSING.value,
                Stage.TRANSCRIBING: TaskStatus.TRANSCRIBING.value,
                Stage.FORMATTING: TaskStatus.FORMATTING.value,
            }.get(stage, TaskStatus.PROCESSING.value)
            await self.repo.update_task(task.id, status=status, progress=percent)
            await notifier.update(stage, percent)

        result = await self.transcription.process(
            destination,
            media_info,
            mode=mode,
            work_dir=task_dir,
            on_progress=on_progress,
            is_canceled=lambda: self.queue.is_cancel_requested(task.id),
        )
        if await self.queue.is_cancel_requested(task.id):
            raise TaskCanceledError("Vazifa bekor qilindi.")

        await notifier.update(Stage.FORMATTING, 95, force=True)
        await self.repo.complete_task(
            task.id, result.text, result.duration, result.chunk_count
        )
        await notifier.update(Stage.COMPLETED, 100, force=True)
        await self._deliver(task, result)
        logger.info(
            "task_completed",
            extra={
                "duration": round(result.duration, 2),
                "chunks": result.chunk_count,
                "characters": len(result.text),
                "mode": mode.value,
            },
        )

    # -------------------------------------------------------------- utilities
    def _extension_for(self, task: Task) -> str:
        extension = self.file_manager.extension(task.original_filename)
        allowed = (
            self.settings.allowed_audio_extensions
            | self.settings.allowed_video_extensions
            | {"oga", "bin", "opus"}
        )
        if extension and extension in allowed:
            return extension
        return DEFAULT_EXTENSIONS.get(task.file_type, "bin")

    async def _download(self, file_id: str, destination: Path) -> None:
        acquired = False
        if self.download_semaphore is not None:
            acquired = await self.download_semaphore.acquire(  # type: ignore[attr-defined]
                timeout=self.settings.bot_download_timeout_seconds + 60
            )
            if not acquired:
                raise QueueUnavailableError("Yuklab olish navbati band.")
        try:
            file = await self.bot.get_file(file_id)
            if not getattr(file, "file_path", None):
                raise InvalidMediaError("Fayl Telegram serverida topilmadi.")
            # aiogram returns ``None`` when the destination is a path (and a
            # stream otherwise), so the written file is the only reliable
            # success signal.  ``File`` is passed directly to avoid a second
            # getFile request.
            await self.bot.download(
                file=file,
                destination=destination,
                timeout=int(self.settings.bot_download_timeout_seconds),
            )
            downloaded = destination.stat().st_size if destination.is_file() else 0
            expected = int(getattr(file, "file_size", 0) or 0)
        finally:
            if acquired and self.download_semaphore is not None:
                await self.download_semaphore.release()  # type: ignore[attr-defined]
        if downloaded == 0:
            raise InvalidMediaError("Faylni Telegramdan yuklab bo‘lmadi.")
        if expected and downloaded != expected:
            raise InvalidMediaError(
                f"Fayl to‘liq yuklanmadi ({downloaded} / {expected} bayt)."
            )

    async def _deliver(self, task: Task, result: TranscriptionResult) -> None:
        filename = f"transkripsiya_{task.id[:8]}.txt"
        transcript_path = await self.file_manager.write_text(task.id, filename, result.text)
        duration_text = _format_duration(result.duration)
        caption = (
            "✅ <b>Transkripsiya muvaffaqiyatli yakunlandi.</b>\n"
            f"Davomiylik: {duration_text}\n"
            f"Rejim: {TranscriptionMode(task.mode).label}"
        )
        document_error: Exception | None = None
        try:
            await self.bot.send_document(
                chat_id=task.chat_id,
                document=FSInputFile(transcript_path, filename=filename),
                caption=caption,
            )
        except TelegramRetryAfter as exc:
            await asyncio.sleep(exc.retry_after)
            try:
                await self.bot.send_document(
                    chat_id=task.chat_id,
                    document=FSInputFile(transcript_path, filename=filename),
                    caption=caption,
                )
            except Exception as retry_exc:  # noqa: BLE001
                document_error = retry_exc
        except Exception as exc:  # noqa: BLE001
            document_error = exc

        if document_error is not None:
            logger.error("delivery_document_failed", exc_info=document_error)
            await self._safe_send(
                task.chat_id,
                "✅ Transkripsiya tayyor, lekin TXT faylni yuborishda xatolik yuz berdi.",
            )

        chunks = _split_message(result.text, MESSAGE_CHUNK)
        for index, chunk in enumerate(chunks[:MAX_TRANSCRIPT_MESSAGES]):
            suffix = ""
            if index == MAX_TRANSCRIPT_MESSAGES - 1 and len(chunks) > MAX_TRANSCRIPT_MESSAGES:
                suffix = "\n\n<i>To‘liq matn TXT faylida.</i>"
            await self._safe_send(task.chat_id, html.escape(chunk) + suffix)

    async def _safe_send(self, chat_id: int, text: str) -> None:
        try:
            await self.bot.send_message(chat_id, text)
        except Exception:
            logger.warning("telegram_send_failed", exc_info=True)


class StaleJobReaper:
    """Requeues jobs whose worker died and cleans abandoned tasks/files."""

    def __init__(
        self,
        *,
        settings: Settings,
        repo: Repository,
        queue: RedisQueue,
        file_manager: FileManager,
    ) -> None:
        self.settings = settings
        self.repo = repo
        self.queue = queue
        self.file_manager = file_manager
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._last_file_cleanup = 0.0

    async def start(self) -> None:
        await self.repo.fail_stale_tasks(self.settings.task_timeout_seconds + 300)
        await self.file_manager.cleanup_stale(self.settings.temp_ttl_hours)
        self._last_file_cleanup = time.monotonic()
        self._task = asyncio.create_task(self._run(), name="stale-job-reaper")

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _run(self) -> None:
        while not self._stop.is_set():
            try:
                await self.reap_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("reaper_error")
            try:
                await asyncio.wait_for(
                    self._stop.wait(), timeout=self.settings.queue_reaper_interval_seconds
                )
            except TimeoutError:
                continue

    async def reap_once(self) -> int:
        stale = await self.queue.stale_active(
            older_than_seconds=self.settings.queue_stale_after_seconds
        )
        requeued = 0
        for task_id in stale:
            task = await self.repo.get_task(task_id)
            if task is None or task.is_terminal:
                await self.queue.release(task_id)
                continue
            logger.warning("stale_job_requeued", extra={"task_id": task_id})
            await self.queue.requeue(task_id)
            requeued += 1
        if time.monotonic() - self._last_file_cleanup > 6 * 3600:
            await self.file_manager.cleanup_stale(self.settings.temp_ttl_hours)
            self._last_file_cleanup = time.monotonic()
        return requeued


def _split_message(text: str, limit: int) -> list[str]:
    text = (text or "").strip()
    if not text:
        return []
    chunks: list[str] = []
    while len(text) > limit:
        split_at = text.rfind("\n\n", 0, limit)
        if split_at < limit // 2:
            split_at = text.rfind("\n", 0, limit)
        if split_at < limit // 2:
            split_at = limit
        chunks.append(text[:split_at].strip())
        text = text[split_at:].strip()
    if text:
        chunks.append(text)
    return [chunk for chunk in chunks if chunk]


def _format_duration(seconds: float | None) -> str:
    total = int(seconds or 0)
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours} soat {minutes} daqiqa"
    if minutes:
        return f"{minutes} daqiqa {secs} sekund"
    return f"{secs} sekund"
