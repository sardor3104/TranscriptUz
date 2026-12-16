"""Telegram handler and HTTP API tests (no real Telegram/Gemini calls)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from app.api.server import create_app
from app.bot.handlers.commands import (
    cmd_cancel,
    cmd_help,
    cmd_start,
    cmd_status,
)
from app.bot.handlers.media import handle_media
from app.core.constants import HELP_TEXT, WELCOME_TEXT, TaskStatus, TranscriptionMode
from app.database.repository import Repository
from app.queue.redis_queue import RedisQueue


class HandlerBot:
    def __init__(self) -> None:
        self.edits: list[str] = []
        self.documents: list[dict] = []
        self.messages: list[str] = []

    async def edit_message_text(self, **kwargs):
        self.edits.append(kwargs.get("text", ""))
        return True

    async def send_document(self, chat_id, document, caption=None, **kwargs):
        self.documents.append({"chat_id": chat_id, "caption": caption})
        return True

    async def send_message(self, chat_id, text):
        self.messages.append(text)
        return SimpleNamespace(message_id=999)


def make_message(
    *,
    kind: str | None = None,
    filename: str | None = "meeting.mp3",
    size: int = 1024,
    unique: str = "unique-file-1",
    mime: str = "audio/mpeg",
):
    message = SimpleNamespace()
    message.chat = SimpleNamespace(id=4242)
    message.from_user = SimpleNamespace(id=4242, username="tester", is_bot=False)
    message.answer = AsyncMock(return_value=SimpleNamespace(message_id=500))
    message.voice = None
    message.audio = None
    message.video = None
    message.document = None
    payload = SimpleNamespace(
        file_id="telegram-file-id",
        file_unique_id=unique,
        file_name=filename,
        mime_type=mime,
        file_size=size,
    )
    if kind == "audio":
        message.audio = payload
    elif kind == "video":
        message.video = payload
    elif kind == "document":
        message.document = payload
    elif kind == "voice":
        message.voice = SimpleNamespace(
            file_id="telegram-file-id",
            file_unique_id=unique,
            mime_type="audio/ogg",
            file_size=size,
        )
    return message


async def _user(repo: Repository, telegram_id: int = 4242):
    return await repo.get_or_create_user(telegram_id=telegram_id, username="tester")


# ----------------------------------------------------------------- commands
@pytest.mark.asyncio
async def test_start(settings, repo):
    user = await _user(repo)
    message = make_message()
    await cmd_start(message, db_user=user, settings=settings)
    text = message.answer.await_args.args[0]
    assert text == WELCOME_TEXT
    assert "/withtime" in text


@pytest.mark.asyncio
async def test_help_lists_formats_and_limits(settings):
    message = make_message()
    await cmd_help(message, settings=settings)
    text = message.answer.await_args.args[0]
    assert text == HELP_TEXT.format(
        max_mb=settings.max_file_size_mb,
        download_mb=settings.telegram_max_download_mb,
        max_hours=settings.max_audio_duration_seconds / 3600,
    )
    assert "MP3" in text and "MP4" in text and "/withtime" in text


@pytest.mark.asyncio
async def test_status_without_tasks(repo, queue):
    user = await _user(repo)
    message = make_message()
    await cmd_status(message, db_user=user, repo=repo, queue=queue)
    assert "Sizda hali vazifa yo‘q" in message.answer.await_args.args[0]


@pytest.mark.asyncio
async def test_status_shows_queue_position_and_mode(repo, queue):
    user = await _user(repo)
    await repo.set_user_mode(user.telegram_id, TranscriptionMode.WITHTIME)
    user = await repo.get_user(user.telegram_id)
    task = await repo.create_task(
        user_id=user.id,
        chat_id=4242,
        telegram_file_id="f",
        telegram_file_unique_id="u",
        file_type="audio",
        original_filename="meeting.mp3",
        mode=user.mode,
    )
    await queue.enqueue(task.id, score=1.0)
    message = make_message()
    await cmd_status(message, db_user=user, repo=repo, queue=queue)
    text = message.answer.await_args.args[0]
    assert "Navbatdagi o‘rin: 1" in text
    assert "Rejim: WithTime" in text
    assert "meeting.mp3" in text


@pytest.mark.asyncio
async def test_cancel_queued_task(repo, queue):
    user = await _user(repo)
    task = await repo.create_task(
        user_id=user.id,
        chat_id=4242,
        telegram_file_id="f",
        telegram_file_unique_id="u",
        file_type="audio",
        original_filename="meeting.mp3",
        mode="default",
    )
    await repo.set_status_message(task.id, 500)
    await queue.enqueue(task.id, score=1.0)
    bot = HandlerBot()
    message = make_message()
    await cmd_cancel(message, bot=bot, db_user=user, repo=repo, queue=queue)
    assert "bekor qilindi" in message.answer.await_args.args[0].lower()
    stored = await repo.get_task(task.id)
    assert stored is not None and stored.status == TaskStatus.CANCELED.value
    assert await queue.position(task.id) is None


@pytest.mark.asyncio
async def test_cancel_without_active_task(repo, queue):
    user = await _user(repo)
    message = make_message()
    await cmd_cancel(message, bot=HandlerBot(), db_user=user, repo=repo, queue=queue)
    assert "faol vazifa yo‘q" in message.answer.await_args.args[0]


# -------------------------------------------------------------------- media
@pytest.mark.asyncio
async def test_audio_upload_is_queued(settings, repo, queue, file_manager):
    user = await _user(repo)
    message = make_message(kind="audio")
    await handle_media(
        message,
        bot=HandlerBot(),
        db_user=user,
        repo=repo,
        queue=queue,
        settings=settings,
        file_manager=file_manager,
    )
    assert "Fayl qabul qilindi" in message.answer.await_args.args[0]
    task = await repo.get_active_task(user.id)
    assert task is not None
    assert task.status == TaskStatus.QUEUED.value
    assert task.original_filename == "meeting.mp3"
    assert task.mode == "default"
    assert await queue.position(task.id) == 0


@pytest.mark.asyncio
async def test_video_upload_uses_current_mode(settings, repo, queue, file_manager):
    user = await _user(repo)
    await repo.set_user_mode(user.telegram_id, TranscriptionMode.WITHTIME)
    user = await repo.get_user(user.telegram_id)

    message = make_message(
        kind="video", filename="zoom.MP4", unique="video-unique", mime="video/mp4"
    )
    await handle_media(
        message,
        bot=HandlerBot(),
        db_user=user,
        repo=repo,
        queue=queue,
        settings=settings,
        file_manager=file_manager,
    )
    task = await repo.get_active_task(user.id)
    assert task is not None
    assert task.file_type == "video"
    assert task.mode == "withtime"


@pytest.mark.asyncio
async def test_unsupported_extension_is_rejected(settings, repo, queue, file_manager):
    user = await _user(repo)
    message = make_message(
        kind="document", filename="report.pdf", unique="pdf-unique", mime="application/pdf"
    )
    await handle_media(
        message,
        bot=HandlerBot(),
        db_user=user,
        repo=repo,
        queue=queue,
        settings=settings,
        file_manager=file_manager,
    )
    text = message.answer.await_args.args[0]
    assert "qo‘llab-quvvatlanmaydi" in text
    assert await repo.get_active_task(user.id) is None


@pytest.mark.asyncio
async def test_too_large_file_is_rejected(settings, repo, queue, file_manager):
    user = await _user(repo)
    message = make_message(kind="audio", size=101 * 1024 * 1024, unique="big")
    await handle_media(
        message,
        bot=HandlerBot(),
        db_user=user,
        repo=repo,
        queue=queue,
        settings=settings,
        file_manager=file_manager,
    )
    assert "juda katta" in message.answer.await_args.args[0]
    assert await repo.get_active_task(user.id) is None


@pytest.mark.asyncio
async def test_100_mb_file_is_accepted(settings_factory, repo, queue, file_manager):
    user = await _user(repo)
    settings = settings_factory(
        telegram_max_download_mb=100,
        max_file_size_mb=100,
        telegram_api_url="http://telegram-bot-api:8081",
        telegram_api_local=True,
    )
    message = make_message(kind="audio", size=100 * 1024 * 1024, unique="100-mb")

    await handle_media(
        message,
        bot=HandlerBot(),
        db_user=user,
        repo=repo,
        queue=queue,
        settings=settings,
        file_manager=file_manager,
    )

    assert await repo.get_active_task(user.id) is not None


@pytest.mark.asyncio
async def test_duplicate_file_is_not_queued_twice(settings, repo, queue, file_manager):
    user = await _user(repo)
    message = make_message(kind="audio", unique="duplicate")
    await handle_media(
        message,
        bot=HandlerBot(),
        db_user=user,
        repo=repo,
        queue=queue,
        settings=settings,
        file_manager=file_manager,
    )
    second = make_message(kind="audio", unique="duplicate")
    await handle_media(
        second,
        bot=HandlerBot(),
        db_user=user,
        repo=repo,
        queue=queue,
        settings=settings,
        file_manager=file_manager,
    )
    assert "allaqachon" in second.answer.await_args.args[0]
    assert await queue.waiting_count() == 1


@pytest.mark.asyncio
async def test_second_task_rejected_while_one_is_active(settings, repo, queue, file_manager):
    user = await _user(repo)
    first = make_message(kind="audio", unique="first")
    await handle_media(
        first,
        bot=HandlerBot(),
        db_user=user,
        repo=repo,
        queue=queue,
        settings=settings,
        file_manager=file_manager,
    )
    second = make_message(kind="audio", unique="second")
    await handle_media(
        second,
        bot=HandlerBot(),
        db_user=user,
        repo=repo,
        queue=queue,
        settings=settings,
        file_manager=file_manager,
    )
    assert "faol vazifa bor" in second.answer.await_args.args[0]


@pytest.mark.asyncio
async def test_cached_transcription_is_reused(settings, repo, queue, file_manager):
    user = await _user(repo)
    task = await repo.create_task(
        user_id=user.id,
        chat_id=4242,
        telegram_file_id="f",
        telegram_file_unique_id="cached-unique",
        file_type="audio",
        original_filename="cached.mp3",
        mode="default",
    )
    await repo.complete_task(task.id, "Yig‘ilish transkripsiyasi\n\nSo‘zlovchi 1:\nSalom.", 3.0, 1)

    bot = HandlerBot()
    message = make_message(kind="audio", unique="cached-unique")
    await handle_media(
        message,
        bot=bot,
        db_user=user,
        repo=repo,
        queue=queue,
        settings=settings,
        file_manager=file_manager,
    )
    assert bot.documents, "cached transcription must be delivered as TXT"
    assert await queue.waiting_count() == 0


@pytest.mark.asyncio
async def test_handler_queue_edit_reports_waiting(settings_factory, repo, queue, file_manager):
    settings = settings_factory(global_transcription_concurrency=1)
    limited_queue = RedisQueue(queue.redis, limit=1)
    for index in range(2):
        owner = await repo.get_or_create_user(telegram_id=7000 + index)
        task = await repo.create_task(
            user_id=owner.id,
            chat_id=owner.id,
            telegram_file_id="f",
            telegram_file_unique_id=f"u{index}",
            file_type="audio",
            original_filename="a.mp3",
            mode="default",
        )
        await limited_queue.enqueue(task.id, score=float(index))
    await limited_queue.try_acquire()

    user = await repo.get_or_create_user(telegram_id=8000)
    bot = HandlerBot()
    message = make_message(kind="audio", unique="waiting-file")
    await handle_media(
        message,
        bot=bot,
        db_user=user,
        repo=repo,
        queue=limited_queue,
        settings=settings,
        file_manager=file_manager,
    )
    assert bot.edits, "waiting status should be shown"
    assert "Navbatdagi o‘rningiz" in bot.edits[-1]


# ---------------------------------------------------------------------- API
@pytest.mark.asyncio
async def test_health_and_ready_endpoints(settings_factory, repo, queue, database, redis_client):
    settings = settings_factory(admin_api_token="secret-token")
    app = create_app(
        settings=settings,
        repo=repo,
        queue=queue,
        database=database,
        redis=redis_client,
        worker=None,
    )
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        health = await client.get("/healthz")
        assert health.status_code == 200
        ready = await client.get("/readyz")
        assert ready.status_code == 200
        unauthorized = await client.get("/admin/stats")
        assert unauthorized.status_code == 401
        authorized = await client.get(
            "/admin/stats", headers={"X-Admin-Token": "secret-token"}
        )
        assert authorized.status_code == 200
        payload = authorized.json()
        assert payload["queue"]["limit"] == 5
        assert payload["users"] == 0


@pytest.mark.asyncio
async def test_admin_can_cancel_task(settings_factory, repo, queue, database, redis_client):
    settings = settings_factory(admin_api_token="secret-token")
    user = await repo.get_or_create_user(telegram_id=9100)
    task = await repo.create_task(
        user_id=user.id,
        chat_id=9100,
        telegram_file_id="f",
        telegram_file_unique_id="admin-cancel",
        file_type="audio",
        original_filename="a.mp3",
        mode="default",
    )
    await queue.enqueue(task.id, score=1.0)
    app = create_app(
        settings=settings,
        repo=repo,
        queue=queue,
        database=database,
        redis=redis_client,
        worker=None,
    )
    transport = ASGITransport(app=app)
    headers = {"X-Admin-Token": "secret-token"}
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(f"/admin/tasks/{task.id}/cancel", headers=headers)
        assert response.status_code == 200
        details = await client.get(f"/admin/tasks/{task.id}", headers=headers)
        assert details.status_code == 200
        assert details.json()["status"] == TaskStatus.CANCELED.value


class _FakeDispatcher:
    def __init__(self) -> None:
        self.updates: list[object] = []

    async def feed_webhook_update(self, bot, update) -> None:
        self.updates.append(update)


@pytest.mark.asyncio
async def test_webhook_endpoint_requires_secret(
    settings_factory, repo, queue, database, redis_client
):
    settings = settings_factory(
        admin_api_token="admin-token",
        webhook_base_url="https://example.com",
        webhook_secret_token="0123456789abcdef0123456789abcdef",
    )
    dispatcher = _FakeDispatcher()
    app = create_app(
        settings=settings,
        repo=repo,
        queue=queue,
        database=database,
        redis=redis_client,
        worker=None,
        bot=object(),
        dispatcher=dispatcher,
    )
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        wrong = await client.post(
            "/telegram/webhook",
            json={"update_id": 1},
            headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"},
        )
        assert wrong.status_code == 403

        good = await client.post(
            "/telegram/webhook",
            json={"update_id": 1},
            headers={"X-Telegram-Bot-Api-Secret-Token": "0123456789abcdef0123456789abcdef"},
        )
        assert good.status_code == 200
        assert good.json() == {"ok": True}
        assert len(dispatcher.updates) == 1


@pytest.mark.asyncio
async def test_webhook_route_absent_without_webhook_mode(
    settings_factory, repo, queue, database, redis_client
):
    settings = settings_factory(admin_api_token="admin-token")
    app = create_app(
        settings=settings,
        repo=repo,
        queue=queue,
        database=database,
        redis=redis_client,
        worker=None,
    )
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/telegram/webhook", json={"update_id": 1})
        assert response.status_code == 404
