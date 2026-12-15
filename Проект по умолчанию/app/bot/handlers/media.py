"""Media upload handler: validates, deduplicates, queues and confirms."""

from __future__ import annotations

import html

from aiogram import Bot, F, Router
from aiogram.types import FSInputFile, Message

from app.core.config import Settings
from app.core.constants import TranscriptionMode
from app.core.exceptions import AppError, QueueUnavailableError
from app.core.logging import get_logger
from app.database.models import User
from app.database.repository import Repository
from app.queue.redis_queue import RedisQueue
from app.utils.file_manager import FileManager
from app.utils.text import split_message

logger = get_logger(__name__)
router = Router(name="media")

MIME_EXTENSIONS = {
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
    "audio/mp4": "m4a",
    "audio/x-m4a": "m4a",
    "audio/aac": "aac",
    "audio/ogg": "ogg",
    "audio/opus": "opus",
    "audio/flac": "flac",
    "audio/x-flac": "flac",
    "video/mp4": "mp4",
    "video/quicktime": "mov",
    "video/x-matroska": "mkv",
    "video/webm": "webm",
    "video/x-msvideo": "avi",
    "video/mpeg": "mpeg",
}

DEFAULT_EXTENSION = {"audio": "mp3", "video": "mp4", "document": "mp3", "voice": "ogg"}

MAX_TEXT_MESSAGES = 3


def _media_payload(message: Message) -> tuple[str, object, str | None, str | None, int | None]:
    """Return ``(kind, telegram_file, filename, mime_type, size)``."""
    if message.voice is not None:
        voice = message.voice
        return "voice", voice, f"voice_{voice.file_unique_id}.ogg", voice.mime_type, voice.file_size
    if message.audio is not None:
        audio = message.audio
        return "audio", audio, audio.file_name, audio.mime_type, audio.file_size
    if message.video is not None:
        video = message.video
        return "video", video, video.file_name, video.mime_type, video.file_size
    if message.document is not None:
        document = message.document
        return "document", document, document.file_name, document.mime_type, document.file_size
    return "unknown", None, None, None, None


def _resolve_filename(
    filename: str | None, mime_type: str | None, kind: str, unique_id: str
) -> str:
    extension = FileManager.extension(filename)
    if not extension and mime_type:
        extension = MIME_EXTENSIONS.get(mime_type.lower(), "")
    if not extension:
        extension = DEFAULT_EXTENSION.get(kind, "bin")
    if filename:
        return FileManager.sanitize_filename(filename)
    return f"{kind}_{unique_id}.{extension}"


@router.message(F.audio | F.video | F.document | F.voice)
async def handle_media(
    message: Message,
    bot: Bot,
    db_user: User,
    repo: Repository,
    queue: RedisQueue,
    settings: Settings,
    file_manager: FileManager,
) -> None:
    kind, media, raw_filename, mime_type, file_size = _media_payload(message)
    if media is None:
        return

    file_unique_id = getattr(media, "file_unique_id", "") or ""
    file_id = getattr(media, "file_id", "") or ""
    filename = _resolve_filename(raw_filename, mime_type, kind, file_unique_id)
    extension = FileManager.extension(filename)

    if not _is_supported(extension, kind, settings):
        await message.answer(
            f"❌ <b>.{html.escape(extension or '?')}</b> formati qo‘llab-quvvatlanmaydi.\n\n"
            "Audio: MP3, WAV, M4A, AAC, OGG, FLAC, OPUS\n"
            "Video: MP4, MOV, MKV, WEBM, AVI\n\n"
            "Batafsil: /help"
        )
        return

    if file_size and file_size > settings.max_download_bytes:
        await message.answer(
            "❌ Fayl juda katta. Telegram Bot API orqali yuklab olish limiti "
            f"{settings.telegram_max_download_mb} MB.\n\n"
            "Kattaroq fayllar uchun lokal Bot API serveridan foydalanish kerak."
        )
        return
    if file_size and file_size > settings.max_file_size_bytes:
        await message.answer(
            f"❌ Fayl hajmi {settings.max_file_size_mb} MB limitdan katta."
        )
        return

    try:
        duplicate = await repo.find_active_duplicate(db_user.id, file_unique_id)
        if duplicate is not None:
            await message.answer(
                "⏳ Bu fayl allaqachon qayta ishlanmoqda.\n"
                f"ID: <code>{duplicate.id[:8]}</code>\n"
                "Holatni /status orqali kuzatishingiz mumkin."
            )
            return

        cached = await repo.find_cached_transcription(
            db_user.id, file_unique_id, db_user.mode, settings.transcription_cache_ttl_seconds
        )
        if cached is not None and cached.transcription:
            await message.answer("♻️ Bu fayl avval transkripsiya qilingan. Natija keshdan yuborilmoqda...")
            await _send_transcript(
                bot, message.chat.id, cached.transcription, file_manager, cached.id, cached.mode
            )
            return

        active = await repo.get_active_task(db_user.id)
        if active is not None and settings.max_active_tasks_per_user <= 1:
            await message.answer(
                "⏳ Sizda faol vazifa bor.\n"
                f"ID: <code>{active.id[:8]}</code>\n"
                "Yangi fayl yuborishdan oldin /cancel bilan bekor qiling yoki /status orqali kuting."
            )
            return

        lock_key = f"stt:submit:{db_user.telegram_id}"
        acquired_lock = await queue.redis.set(lock_key, "1", nx=True, ex=15)
        if not acquired_lock:
            await message.answer("⏳ Oldingi fayl qabul qilinmoqda. Bir necha soniyadan so‘ng qayta urinib ko‘ring.")
            return

        try:
            task = await repo.create_task(
                user_id=db_user.id,
                chat_id=message.chat.id,
                telegram_file_id=file_id,
                telegram_file_unique_id=file_unique_id or None,
                file_type=kind,
                original_filename=filename,
                mode=db_user.mode,
            )
            status_message = await message.answer(
                "🎙 <b>Fayl qabul qilindi.</b>\n\nNavbatga qo‘yilmoqda..."
            )
            await repo.set_status_message(task.id, status_message.message_id)
            try:
                await queue.enqueue(task.id)
            except Exception as exc:
                logger.exception("queue_enqueue_failed")
                await repo.fail_task(task.id, f"Navbatga qo‘shib bo‘lmadi: {exc}")
                raise QueueUnavailableError("Navbatga qo‘shib bo‘lmadi.") from exc

            position = await queue.position(task.id)
            if position is not None and position > 0:
                try:
                    await bot.edit_message_text(
                        chat_id=message.chat.id,
                        message_id=status_message.message_id,
                        text=(
                            "🎙 <b>Fayl qabul qilindi.</b>\n\n"
                            f"⏳ Navbatda kutmoqda. Navbatdagi o‘rningiz: <b>{position + 1}</b>"
                        ),
                    )
                except Exception:
                    logger.debug("queue_status_edit_failed", exc_info=True)

            logger.info(
                "task_enqueued",
                extra={
                    "task_id": task.id,
                    "file_type": kind,
                    "mode": db_user.mode,
                    "size_bytes": file_size,
                    "queue_position": position,
                },
            )
        finally:
            await queue.redis.delete(lock_key)

    except AppError as exc:
        logger.warning("media_submit_failed", extra={"error": exc.detail})
        await message.answer(f"❌ {html.escape(exc.user_message)}")
    except Exception:
        logger.exception("media_submit_unexpected_error")
        await message.answer(
            "❌ Faylni qabul qilishda xatolik yuz berdi. Iltimos, keyinroq qayta urinib ko‘ring."
        )


def _is_supported(extension: str, kind: str, settings: Settings) -> bool:
    if kind == "audio":
        return extension in settings.allowed_audio_extensions
    if kind == "voice":
        return extension in {"ogg", "opus", "oga"}
    if kind == "video":
        return extension in settings.allowed_video_extensions
    return extension in settings.allowed_document_extensions


@router.message(F.chat.type == "private")
async def unsupported_content(message: Message) -> None:
    await message.answer(
        "📎 Iltimos, audio yoki video fayl yuboring.\n\n"
        "Qo‘llab-quvvatlanadigan formatlar: /help\n"
        "Rejimni tanlash: /mode"
    )


async def _send_transcript(
    bot: Bot,
    chat_id: int,
    text: str,
    file_manager: FileManager,
    task_id: str,
    mode: str,
) -> None:
    """Send a cached transcript as TXT plus copyable text messages."""
    filename = f"transkripsiya_{task_id[:8]}.txt"
    path = await file_manager.write_text(task_id, filename, text)
    chunks = split_message(text)
    try:
        await bot.send_document(
            chat_id=chat_id,
            document=FSInputFile(path, filename=filename),
            caption=(
                "✅ Transkripsiya tayyor.\n"
                f"Rejim: {TranscriptionMode(mode).label}"
            ),
        )
    except Exception:
        logger.warning("cached_transcript_document_failed", exc_info=True)
    for index, chunk in enumerate(chunks[:MAX_TEXT_MESSAGES]):
        suffix = ""
        if index == MAX_TEXT_MESSAGES - 1 and len(chunks) > MAX_TEXT_MESSAGES:
            suffix = "\n\n<i>To‘liq matn TXT faylida.</i>"
        try:
            await bot.send_message(chat_id, html.escape(chunk) + suffix)
        except Exception:
            logger.warning("cached_transcript_text_failed", exc_info=True)
    await file_manager.cleanup_task_dir(task_id)
