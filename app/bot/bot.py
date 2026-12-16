"""Bot and dispatcher factory."""

from __future__ import annotations

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import ErrorEvent

from app.bot.handlers import commands, media
from app.bot.middlewares.db_user import DbUserMiddleware
from app.core.config import Settings
from app.core.logging import get_logger
from app.database.repository import Repository

logger = get_logger(__name__)


def create_bot(settings: Settings) -> Bot:
    session = None
    if settings.telegram_api_url:
        # A self-hosted Bot API server.  With --local the server returns
        # absolute paths and aiogram reads them directly from disk.
        session = AiohttpSession(
            api=TelegramAPIServer.from_base(
                settings.telegram_api_url,
                is_local=settings.telegram_api_local,
            )
        )
    return Bot(
        token=settings.bot_token.get_secret_value(),
        session=session,
        default=DefaultBotProperties(
            parse_mode=ParseMode.HTML,
            link_preview_is_disabled=True,
        ),
    )


def create_dispatcher(settings: Settings, repo: Repository) -> Dispatcher:
    dispatcher = Dispatcher(storage=MemoryStorage())
    db_middleware = DbUserMiddleware(repo)
    dispatcher.message.middleware(db_middleware)
    dispatcher.callback_query.middleware(db_middleware)

    dispatcher.include_router(commands.router)
    dispatcher.include_router(media.router)

    @dispatcher.errors()
    async def on_error(event: ErrorEvent) -> bool:
        logger.exception(
            "update_handler_error",
            exc_info=event.exception,
            extra={"update_id": getattr(event.update, "update_id", None)},
        )
        update = event.update
        target = update.message or (update.callback_query.message if update.callback_query else None)
        try:
            if update.callback_query is not None:
                await update.callback_query.answer(
                    "Xatolik yuz berdi. Iltimos, qayta urinib ko‘ring.", show_alert=True
                )
            elif target is not None:
                await target.answer(
                    "❌ Kutilmagan xatolik yuz berdi. Iltimos, keyinroq qayta urinib ko‘ring."
                )
        except Exception:
            logger.warning("error_handler_reply_failed", exc_info=True)
        return True

    return dispatcher
