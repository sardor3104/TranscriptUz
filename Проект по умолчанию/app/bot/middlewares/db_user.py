"""Injects the database user into every private-chat update."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject
from aiogram.types import User as TgUser

from app.core.logging import get_logger, user_id_var
from app.database.repository import Repository

logger = get_logger(__name__)


class DbUserMiddleware(BaseMiddleware):
    def __init__(self, repo: Repository) -> None:
        self.repo = repo

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        tg_user: TgUser | None = data.get("event_from_user")
        if tg_user is None and isinstance(event, (Message, CallbackQuery)):
            tg_user = event.from_user

        if tg_user is not None and not tg_user.is_bot:
            try:
                data["db_user"] = await self.repo.get_or_create_user(
                    telegram_id=tg_user.id,
                    username=tg_user.username,
                    first_name=tg_user.first_name,
                )
                user_id_var.set(str(tg_user.id))
            except Exception:
                logger.exception("db_user_middleware_failed")
                raise
        return await handler(event, data)
