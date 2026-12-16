"""Command handlers: /start, /help, /status, /cancel, /mode, /withtime, /default."""

from __future__ import annotations

import html

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, Message

from app.bot.keyboards.inline import main_menu_keyboard, mode_keyboard
from app.core.config import Settings
from app.core.constants import (
    HELP_TEXT,
    STATUS_LABELS,
    WELCOME_TEXT,
    TaskStatus,
    TranscriptionMode,
)
from app.core.logging import get_logger
from app.database.models import User
from app.database.repository import Repository
from app.queue.redis_queue import RedisQueue
from app.utils.text import format_duration

logger = get_logger(__name__)
router = Router(name="commands")


def mode_text(mode: str) -> str:
    current = TranscriptionMode(mode).label
    return (
        f"Current mode: {current}\n\n"
        "Available commands:\n"
        "/default - Transcription without timestamps\n"
        "/withtime - Transcription with timestamps"
    )


def mode_confirmation(mode: TranscriptionMode) -> str:
    if mode is TranscriptionMode.WITHTIME:
        return "Transkripsiya rejimi: WithTime. Vaqt belgilari ko‘rsatiladi."
    return "Transkripsiya rejimi: Default. Vaqt belgilari ko‘rsatilmaydi."


def _short_id(task_id: str) -> str:
    return task_id[:8]


async def build_status_text(
    user: User,
    repo: Repository,
    queue: RedisQueue,
) -> str:
    task = await repo.get_active_task(user.id)
    if task is None:
        task = await repo.get_last_task(user.id)

    if task is None:
        return (
            "📭 Sizda hali vazifa yo‘q.\n\n"
            "Audio yoki video fayl yuboring — transkripsiya qilaman."
        )

    status_label = STATUS_LABELS.get(task.status, task.status)
    lines = [
        "📋 <b>Vazifa holati</b>",
        f"ID: <code>{_short_id(task.id)}</code>",
        f"Fayl: {html.escape(task.original_filename or 'noma’lum')}",
        f"Holat: <b>{html.escape(status_label)}</b>",
        f"Jarayon: {task.progress}%",
        f"Rejim: {TranscriptionMode(task.mode).label}",
    ]
    if task.duration:
        lines.append(f"Davomiylik: {format_duration(task.duration)}")
    if task.status == TaskStatus.QUEUED.value:
        position = await queue.position(task.id)
        if position is not None:
            lines.append(f"Navbatdagi o‘rin: {position + 1}")
        else:
            lines.append("Navbat holati: tekshirilmoqda")
    if task.error_message and task.status in {
        TaskStatus.FAILED.value,
        TaskStatus.CANCELED.value,
    }:
        lines.append(f"Sabab: {html.escape(task.error_message[:300])}")
    if task.created_at:
        lines.append(f"Yaratilgan: {task.created_at:%Y-%m-%d %H:%M}")
    return "\n".join(lines)


async def _cancel_active(
    *, user: User, repo: Repository, queue: RedisQueue, bot: Bot, chat_id: int
) -> str:
    task = await repo.get_active_task(user.id)
    if task is None:
        return "ℹ️ Sizda faol vazifa yo‘q."

    if task.status == TaskStatus.QUEUED.value:
        await repo.cancel_task_if_waiting(task.id)
        await queue.remove(task.id)
        await queue.clear_cancel(task.id)
        if task.status_message_id:
            try:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=task.status_message_id,
                    text="🚫 Vazifa bekor qilindi.",
                )
            except Exception:
                logger.debug("cancel_status_edit_failed", exc_info=True)
        return "🚫 Navbatdagi vazifa bekor qilindi."

    await queue.request_cancel(task.id)
    return "🛑 Bekor qilish so‘raldi. Vazifa joriy bosqichdan so‘ng to‘xtatiladi."


@router.message(CommandStart())
async def cmd_start(message: Message, db_user: User, settings: Settings) -> None:
    await message.answer(WELCOME_TEXT, reply_markup=main_menu_keyboard())


@router.message(Command("help"))
async def cmd_help(message: Message, settings: Settings) -> None:
    text = HELP_TEXT.format(
        max_mb=settings.max_file_size_mb,
        download_mb=settings.telegram_max_download_mb,
        max_hours=settings.max_audio_duration_seconds / 3600,
    )
    await message.answer(text, reply_markup=main_menu_keyboard())


@router.message(Command("mode"))
async def cmd_mode(message: Message, db_user: User) -> None:
    await message.answer(mode_text(db_user.mode), reply_markup=mode_keyboard(db_user.mode))


@router.message(Command("withtime"))
async def cmd_withtime(message: Message, db_user: User, repo: Repository) -> None:
    await repo.set_user_mode(db_user.telegram_id, TranscriptionMode.WITHTIME)
    await message.answer(
        mode_confirmation(TranscriptionMode.WITHTIME), reply_markup=mode_keyboard("withtime")
    )


@router.message(Command("default"))
async def cmd_default(message: Message, db_user: User, repo: Repository) -> None:
    await repo.set_user_mode(db_user.telegram_id, TranscriptionMode.DEFAULT)
    await message.answer(
        mode_confirmation(TranscriptionMode.DEFAULT), reply_markup=mode_keyboard("default")
    )


@router.message(Command("status"))
async def cmd_status(message: Message, db_user: User, repo: Repository, queue: RedisQueue) -> None:
    await message.answer(await build_status_text(db_user, repo, queue))


@router.message(Command("cancel"))
async def cmd_cancel(
    message: Message, bot: Bot, db_user: User, repo: Repository, queue: RedisQueue
) -> None:
    text = await _cancel_active(
        user=db_user, repo=repo, queue=queue, bot=bot, chat_id=message.chat.id
    )
    await message.answer(text)


# --------------------------------------------------------------------- callbacks
@router.callback_query(F.data == "menu:status")
async def cb_status(
    callback: CallbackQuery, db_user: User, repo: Repository, queue: RedisQueue
) -> None:
    await callback.answer()
    if callback.message is not None:
        await callback.message.answer(await build_status_text(db_user, repo, queue))


@router.callback_query(F.data == "menu:mode")
async def cb_mode(callback: CallbackQuery, db_user: User) -> None:
    await callback.answer()
    if callback.message is not None:
        await callback.message.answer(mode_text(db_user.mode), reply_markup=mode_keyboard(db_user.mode))


@router.callback_query(F.data == "menu:cancel")
async def cb_cancel(
    callback: CallbackQuery,
    bot: Bot,
    db_user: User,
    repo: Repository,
    queue: RedisQueue,
) -> None:
    text = await _cancel_active(
        user=db_user,
        repo=repo,
        queue=queue,
        bot=bot,
        chat_id=callback.message.chat.id if callback.message is not None else callback.from_user.id,
    )
    await callback.answer(text, show_alert=True)


@router.callback_query(F.data.startswith("mode:"))
async def cb_set_mode(callback: CallbackQuery, db_user: User, repo: Repository) -> None:
    value = (callback.data or "").split(":", 1)[-1]
    try:
        mode = TranscriptionMode(value)
    except ValueError:
        await callback.answer("Noma’lum rejim.")
        return
    await repo.set_user_mode(db_user.telegram_id, mode)
    await callback.answer(mode_confirmation(mode))
    if callback.message is not None:
        try:
            await callback.message.edit_text(
                mode_text(mode.value), reply_markup=mode_keyboard(mode.value)
            )
        except Exception:
            logger.debug("mode_message_edit_failed", exc_info=True)
