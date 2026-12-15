"""Inline keyboards."""

from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder


def main_menu_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="📊 Holat", callback_data="menu:status"),
        InlineKeyboardButton(text="🚫 Bekor qilish", callback_data="menu:cancel"),
    )
    builder.row(
        InlineKeyboardButton(text="⚙️ Rejim", callback_data="menu:mode"),
    )
    return builder.as_markup()


def mode_keyboard(current_mode: str) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="✅ Default" if current_mode != "withtime" else "Default",
            callback_data="mode:default",
        ),
        InlineKeyboardButton(
            text="✅ WithTime" if current_mode == "withtime" else "WithTime",
            callback_data="mode:withtime",
        ),
    )
    return builder.as_markup()
