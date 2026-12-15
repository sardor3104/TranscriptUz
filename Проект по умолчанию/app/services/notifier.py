"""Throttled Telegram status notifications (a single edited message)."""

from __future__ import annotations

import html
import time

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter

from app.core.constants import Stage
from app.core.logging import get_logger

logger = get_logger(__name__)

_BAR_FILLED = "▰"
_BAR_EMPTY = "▱"


def progress_bar(percent: int, width: int = 10) -> str:
    percent = max(0, min(100, int(percent)))
    filled = round(width * percent / 100)
    return _BAR_FILLED * filled + _BAR_EMPTY * (width - filled)


def render_status(stage: str | Stage, percent: int, detail: str | None = None) -> str:
    lines = [f"⏳ <b>{html.escape(str(stage))}</b>", f"{progress_bar(percent)} {percent}%"]
    if detail:
        lines.append(html.escape(detail))
    return "\n".join(lines)


class StatusNotifier:
    """Edits one message instead of sending a flood of updates."""

    def __init__(
        self,
        bot: Bot,
        chat_id: int,
        message_id: int | None,
        *,
        min_interval: float = 2.0,
    ) -> None:
        self.bot = bot
        self.chat_id = chat_id
        self.message_id = message_id
        self.min_interval = min_interval
        self._last_sent_at = 0.0
        self._last_text: str | None = None
        self._last_percent = -100
        self._last_stage: str | None = None

    async def update(
        self,
        stage: str | Stage,
        percent: int,
        *,
        detail: str | None = None,
        force: bool = False,
    ) -> None:
        percent = max(0, min(100, int(percent)))
        stage_text = str(stage)
        now = time.monotonic()
        stage_changed = stage_text != self._last_stage
        percent_changed = percent - self._last_percent >= 5
        time_ready = now - self._last_sent_at >= self.min_interval
        if not force and not stage_changed and not (percent_changed and time_ready):
            return

        text = render_status(stage_text, percent, detail)
        if text == self._last_text:
            return
        self._last_stage = stage_text
        self._last_percent = percent
        await self._send(text)

    async def _send(self, text: str, *, retry: bool = True) -> None:
        self._last_sent_at = time.monotonic()
        if self.message_id is None:
            try:
                message = await self.bot.send_message(self.chat_id, text)
                self.message_id = message.message_id
                self._last_text = text
            except Exception:
                logger.warning("status_message_send_failed", exc_info=True)
            return
        try:
            await self.bot.edit_message_text(
                text=text,
                chat_id=self.chat_id,
                message_id=self.message_id,
            )
            self._last_text = text
        except TelegramRetryAfter as exc:
            if retry:
                import asyncio

                await asyncio.sleep(exc.retry_after)
                await self._send(text, retry=False)
        except TelegramBadRequest as exc:
            if "message is not modified" in exc.message.lower():
                self._last_text = text
                return
            logger.warning("status_edit_failed", extra={"error": exc.message})
        except Exception:
            logger.warning("status_edit_failed", exc_info=True)

    async def fail(self, text: str) -> None:
        await self.update("❌ Xatolik", 100, detail=text, force=True)

    async def cancel(self) -> None:
        await self.update("🚫 Vazifa bekor qilindi", 100, force=True)
