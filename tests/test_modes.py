"""Transcription mode management tests (Default / WithTime)."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.bot.handlers.commands import cmd_default, cmd_mode, cmd_withtime, mode_text
from app.core.constants import TranscriptionMode
from app.database.repository import Repository
from app.database.session import Database
from app.services.formatter import (
    TranscriptSegment,
    format_transcript,
    merge_chunk_segments,
)
from app.services.media_service import MediaService
from app.services.transcription_service import TranscriptionService


def _message():
    message = SimpleNamespace()
    message.chat = SimpleNamespace(id=77)
    message.answer = AsyncMock()
    return message


async def _make_user(repo: Repository, telegram_id: int = 1001):
    return await repo.get_or_create_user(telegram_id=telegram_id, username=f"user{telegram_id}")


@pytest.mark.asyncio
async def test_new_user_gets_default_mode(repo):
    user = await _make_user(repo)
    assert user.mode == TranscriptionMode.DEFAULT.value


@pytest.mark.asyncio
async def test_withtime_and_default_commands_update_mode(repo):
    user = await _make_user(repo)
    message = _message()

    await cmd_withtime(message, db_user=user, repo=repo)
    refreshed = await repo.get_user(user.telegram_id)
    assert refreshed is not None and refreshed.mode == TranscriptionMode.WITHTIME.value
    assert (
        message.answer.await_args.args[0]
        == "Transkripsiya rejimi: WithTime. Vaqt belgilari ko‘rsatiladi."
    )

    await cmd_default(message, db_user=refreshed, repo=repo)
    refreshed = await repo.get_user(user.telegram_id)
    assert refreshed is not None and refreshed.mode == TranscriptionMode.DEFAULT.value
    assert (
        message.answer.await_args.args[0]
        == "Transkripsiya rejimi: Default. Vaqt belgilari ko‘rsatilmaydi."
    )


@pytest.mark.asyncio
async def test_mode_command_displays_current_mode(repo):
    user = await _make_user(repo)
    message = _message()
    await cmd_mode(message, db_user=user)
    text = message.answer.await_args.args[0]
    assert "Current mode: Default" in text
    assert "/default - Transcription without timestamps" in text
    assert "/withtime - Transcription with timestamps" in text


@pytest.mark.asyncio
async def test_users_have_independent_modes(repo):
    first = await _make_user(repo, 2001)
    second = await _make_user(repo, 2002)
    await repo.set_user_mode(first.telegram_id, TranscriptionMode.WITHTIME)
    await repo.set_user_mode(second.telegram_id, TranscriptionMode.DEFAULT)

    assert (await repo.get_user(2001)).mode == "withtime"
    assert (await repo.get_user(2002)).mode == "default"

    await repo.set_user_mode(first.telegram_id, TranscriptionMode.DEFAULT)
    assert (await repo.get_user(2001)).mode == "default"
    assert (await repo.get_user(2002)).mode == "default"


@pytest.mark.asyncio
async def test_mode_persists_after_restart(tmp_path: Path):
    url = f"sqlite+aiosqlite:///{(tmp_path / 'persist.db').as_posix()}"

    database = Database(url)
    await database.create_all()
    repo = Repository(database.session_factory)
    user = await repo.get_or_create_user(telegram_id=3001)
    await repo.set_user_mode(user.telegram_id, TranscriptionMode.WITHTIME)
    await database.dispose()

    database = Database(url)
    await database.create_all()
    restarted_repo = Repository(database.session_factory)
    restored = await restarted_repo.get_user(3001)
    assert restored is not None
    assert restored.mode == "withtime"
    await database.dispose()


@pytest.mark.asyncio
async def test_active_task_keeps_mode_after_user_switch(repo):
    user = await _make_user(repo)
    task = await repo.create_task(
        user_id=user.id,
        chat_id=1001,
        telegram_file_id="f1",
        telegram_file_unique_id="u1",
        file_type="audio",
        original_filename="one.mp3",
        mode=TranscriptionMode.DEFAULT.value,
    )
    await repo.set_user_mode(user.telegram_id, TranscriptionMode.WITHTIME)

    stored = await repo.get_task(task.id)
    assert stored is not None and stored.mode == "default"

    new_task = await repo.create_task(
        user_id=user.id,
        chat_id=1001,
        telegram_file_id="f2",
        telegram_file_unique_id="u2",
        file_type="audio",
        original_filename="two.mp3",
        mode=(await repo.get_user(user.telegram_id)).mode,
    )
    assert new_task.mode == "withtime"


def test_mode_text_contains_commands():
    text = mode_text("withtime")
    assert text.startswith("Current mode: WithTime")
    assert "/default" in text and "/withtime" in text


class _StubGemini:
    async def transcribe_chunk(self, audio_path, **kwargs):
        return [
            TranscriptSegment(
                speaker="Speaker 1",
                start=1.0,
                end=2.0,
                text="Assalomu alaykum.",
            )
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [TranscriptionMode.DEFAULT, TranscriptionMode.WITHTIME])
@pytest.mark.parametrize("media_kind", ["audio", "video"])
async def test_both_modes_work_with_audio_and_video(
    settings_factory, make_audio, make_video, tmp_path, mode, media_kind
):
    settings = settings_factory()
    media = MediaService(settings)
    source = make_audio(2.0) if media_kind == "audio" else make_video(2.0)
    info = await media.probe(source)
    service = TranscriptionService(settings, media, _StubGemini(), file_manager=None)  # type: ignore[arg-type]

    result = await service.process(
        source, info, mode=mode, work_dir=tmp_path / f"work-{media_kind}-{mode.value}"
    )
    assert result.mode == mode
    assert "So‘zlovchi 1" in result.text
    if mode is TranscriptionMode.WITHTIME:
        assert re.search(r"\[\d{2}:\d{2}:\d{2}\] So‘zlovchi 1:", result.text)
    else:
        assert not re.search(r"\[\d{2}:\d{2}:\d{2}\]", result.text)


def test_timestamps_stay_correct_after_chunk_merge():
    merged = merge_chunk_segments(
        [
            (0.0, 600.0, [TranscriptSegment("So‘zlovchi 1", 12.5, 18.2, "Birinchi qism.")]),
            (599.0, 600.0, [TranscriptSegment("So‘zlovchi 2", 25.0, 30.5, "Ikkinchi qism.")]),
        ],
        overlap_seconds=1.0,
    )
    text = format_transcript(merged, TranscriptionMode.WITHTIME)
    assert "[00:00:12] So‘zlovchi 1:" in text
    # 599 + 25 = 624 seconds -> 00:10:24
    assert "[00:10:24] So‘zlovchi 2:" in text


def test_default_mode_has_speaker_paragraphs_without_timestamps():
    merged = [
        TranscriptSegment("So‘zlovchi 1", 0, 2, "Assalomu alaykum."),
        TranscriptSegment("So‘zlovchi 2", 3, 4, "Vaalaykum assalom."),
    ]
    text = format_transcript(merged, TranscriptionMode.DEFAULT)
    assert "So‘zlovchi 1:\nAssalomu alaykum." in text
    assert "So‘zlovchi 2:\nVaalaykum assalom." in text
    assert "[00:00:00]" not in text
