"""Media validation, audio extraction and segmentation tests."""

from __future__ import annotations

import pytest

from app.core.exceptions import (
    DurationTooLongError,
    InvalidMediaError,
    NoAudioStreamError,
)
from app.services.media_service import MediaService
from app.utils.file_manager import FileManager


@pytest.mark.asyncio
async def test_probe_audio(settings, make_audio):
    service = MediaService(settings)
    path = make_audio(3.0)
    info = await service.probe(path)
    assert info.has_audio is True
    assert 2.5 <= info.duration <= 3.5
    assert info.size_bytes > 0


@pytest.mark.asyncio
async def test_extract_audio_from_video(settings, make_video, tmp_path):
    service = MediaService(settings)
    video = make_video(3.0)
    output = tmp_path / "out" / "audio.flac"
    result = await service.extract_audio(video, output)
    assert result.is_file()
    info = await service.probe(result)
    assert info.has_audio
    assert 2.5 <= info.duration <= 3.5


@pytest.mark.asyncio
async def test_video_without_audio_rejected(settings, make_video):
    service = MediaService(settings)
    video = make_video(2.0, name="silent.mp4", with_audio=False)
    with pytest.raises(NoAudioStreamError):
        await service.probe(video)


@pytest.mark.asyncio
async def test_invalid_file_rejected(settings, tmp_path):
    service = MediaService(settings)
    broken = tmp_path / "broken.mp3"
    broken.write_bytes(b"this is not audio")
    with pytest.raises(InvalidMediaError):
        await service.validate(broken)


@pytest.mark.asyncio
async def test_unsupported_extension_rejected(settings, make_audio):
    service = MediaService(settings)
    path = make_audio(2.0)
    with pytest.raises(InvalidMediaError):
        await service.validate(path, original_filename="meeting.exe")


@pytest.mark.asyncio
async def test_duration_limit(settings_factory, make_audio):
    settings = settings_factory(max_audio_duration_seconds=1)
    service = MediaService(settings)
    with pytest.raises(DurationTooLongError):
        await service.validate(make_audio(3.0))


@pytest.mark.asyncio
async def test_long_audio_segmentation_covers_everything(settings_factory, make_audio, tmp_path):
    settings = settings_factory(chunk_duration_seconds=5, chunk_overlap_seconds=1.0)
    service = MediaService(settings)
    audio = make_audio(13.0, name="long.wav")
    info = await service.probe(audio)
    chunks = await service.create_chunks(audio, info.duration, tmp_path / "chunks")

    assert len(chunks) == 3
    assert chunks[0].start == 0.0
    assert chunks[0].end >= 5.0
    assert chunks[1].start == 4.0
    assert chunks[2].end >= info.duration - 0.1
    # Nothing is discarded: the plan ends at the real duration.
    assert chunks[-1].end == pytest.approx(info.duration, abs=0.2)
    for chunk in chunks:
        assert chunk.path.is_file()
        assert chunk.path.stat().st_size > 0
        assert chunk.duration > 0
    # Overlap is present only between neighbouring chunks.
    assert chunks[1].start < chunks[0].end
    assert chunks[2].start < chunks[1].end


def test_plan_segments_single_short_file(settings_factory):
    settings = settings_factory(chunk_duration_seconds=600)
    service = MediaService(settings)
    assert service.plan_segments(120.0) == [(0.0, 120.0)]


def test_plan_segments_tiny_tail_is_not_lost(settings_factory):
    settings = settings_factory(chunk_duration_seconds=10, chunk_overlap_seconds=1.0)
    service = MediaService(settings)
    plan = service.plan_segments(20.5)
    assert plan[-1][0] + plan[-1][1] >= 20.5 - 0.01


def test_file_manager_path_traversal(tmp_path):
    manager = FileManager(tmp_path / "root")
    directory = manager.create_task_dir("abc-123")
    assert directory.is_dir()
    with pytest.raises(InvalidMediaError):
        manager.task_dir("../escape")
    with pytest.raises(InvalidMediaError):
        manager.assert_safe_path(tmp_path / "outside.txt")


def test_sanitize_filename():
    assert FileManager.sanitize_filename("../../etc/passwd") == "passwd"
    assert FileManager.sanitize_filename("Zoom yig'ilish 2026.M4A") == "Zoom_yig_ilish_2026.M4A"
    assert FileManager.extension("MEETING.MP4") == "mp4"


@pytest.mark.asyncio
async def test_temp_cleanup(settings, file_manager):
    task_dir = file_manager.create_task_dir("task-cleanup")
    (task_dir / "audio.flac").write_bytes(b"data")
    assert task_dir.exists()
    await file_manager.cleanup_task_dir("task-cleanup")
    assert not task_dir.exists()
