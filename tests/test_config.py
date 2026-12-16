"""Configuration validation for large files and custom Bot API servers."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.bot.bot import create_bot


def test_public_api_rejects_download_limit_above_20(settings_factory):
    with pytest.raises(ValidationError):
        settings_factory(
            telegram_max_download_mb=21,
            telegram_api_url=None,
            telegram_api_local=False,
        )


def test_default_file_limits_are_100_mb(settings_factory):
    settings = settings_factory(
        telegram_api_url="http://telegram-bot-api:8081",
        telegram_api_local=True,
    )

    assert settings.telegram_max_download_mb == 100
    assert settings.max_file_size_mb == 100


def test_self_hosted_api_without_local_mode_is_not_enough(settings_factory):
    with pytest.raises(ValidationError):
        settings_factory(
            telegram_max_download_mb=21,
            telegram_api_url="http://telegram-bot-api:8081",
            telegram_api_local=False,
        )


def test_local_api_allows_downloads_above_20(settings_factory):
    settings = settings_factory(
        telegram_max_download_mb=500,
        telegram_api_url="http://telegram-bot-api:8081/",
        telegram_api_local=True,
    )
    assert settings.telegram_max_download_mb == 500
    assert settings.telegram_api_url == "http://telegram-bot-api:8081"
    assert settings.max_download_bytes == 500 * 1024 * 1024


def test_download_limit_upper_bound(settings_factory):
    with pytest.raises(ValidationError):
        settings_factory(
            telegram_max_download_mb=2001,
            telegram_api_url="http://telegram-bot-api:8081",
            telegram_api_local=True,
        )
    with pytest.raises(ValidationError):
        settings_factory(telegram_max_download_mb=0)


def test_local_mode_requires_url(settings_factory):
    with pytest.raises(ValidationError):
        settings_factory(telegram_api_url=None, telegram_api_local=True)


def test_api_url_must_be_http(settings_factory):
    with pytest.raises(ValidationError):
        settings_factory(telegram_api_url="telegram-bot-api:8081")


@pytest.mark.asyncio
async def test_create_bot_uses_local_api_server(settings_factory):
    settings = settings_factory(
        telegram_api_url="http://telegram-bot-api:8081",
        telegram_api_local=True,
    )
    bot = create_bot(settings)
    try:
        assert bot.session.api.is_local is True
        assert bot.session.api.base == "http://telegram-bot-api:8081/bot{token}/{method}"
        assert bot.session.api.file == "http://telegram-bot-api:8081/file/bot{token}/{path}"
    finally:
        await bot.session.close()


@pytest.mark.asyncio
async def test_create_bot_defaults_to_public_api(settings_factory):
    bot = create_bot(
        settings_factory(
            telegram_max_download_mb=20,
            telegram_api_url=None,
            telegram_api_local=False,
        )
    )
    try:
        assert bot.session.api.is_local is False
        assert bot.session.api.base == "https://api.telegram.org/bot{token}/{method}"
    finally:
        await bot.session.close()
