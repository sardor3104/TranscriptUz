"""Gemini parsing, merging, long-audio segmentation and worker integration."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core.constants import Stage, TaskStatus, TranscriptionMode
from app.core.exceptions import (
    EmptyTranscriptionError,
    GeminiError,
    GeminiInvalidResponseError,
    GeminiQuotaError,
    InvalidMediaError,
)
from app.database.repository import Repository
from app.queue.redis_queue import RedisQueue
from app.services.formatter import (
    SpeakerNormalizer,
    TranscriptSegment,
    format_timestamp,
    format_transcript,
    merge_chunk_segments,
)
from app.services.gemini_service import GeminiService
from app.services.media_service import MediaService
from app.services.transcription_service import TranscriptionService
from app.workers.task_worker import TaskWorker


def seg(speaker: str, start: float, end: float, text: str) -> TranscriptSegment:
    return TranscriptSegment(speaker=speaker, start=start, end=end, text=text)


# --------------------------------------------------------------------- parsing
def test_parse_json_with_code_fence(settings):
    service = GeminiService(settings)
    raw = """```json
    {"segments": [
      {"speaker": "Speaker 1", "start": 12.5, "end": 18.2, "text": "Assalomu alaykum."},
      {"speaker": "Speaker 2", "start": "00:00:25", "end": "00:00:30", "text": "Vaalaykum assalom."}
    ]}
    ```"""
    segments = service.parse_response(raw, chunk_duration=60)
    assert len(segments) == 2
    assert segments[0].start == 12.5
    assert segments[1].start == 25.0
    assert segments[1].end == 30.0


def test_parse_rejects_non_json(settings):
    service = GeminiService(settings)
    with pytest.raises(GeminiInvalidResponseError):
        service.parse_response("Bu shunchaki matn, JSON emas.", chunk_duration=60)


def test_parse_marks_missing_timestamps_approximate(settings):
    service = GeminiService(settings)
    segments = service.parse_response(
        '{"segments":[{"speaker":"Speaker 1","text":"Salom"}]}', chunk_duration=30
    )
    assert len(segments) == 1
    assert segments[0].approximate is True
    assert segments[0].start == 0


def test_parse_tolerates_trailing_commas(settings):
    service = GeminiService(settings)
    raw = (
        '{\n  "segments": [\n'
        '    {"speaker": "Speaker 1", "start": 1.0, "end": 2.0, "text": "Salom, davom etamiz,"},\n'
        '  ]\n}'
    )
    segments = service.parse_response(raw, chunk_duration=30)
    assert [s.text for s in segments] == ["Salom, davom etamiz,"]


def test_parse_keeps_commas_inside_text(settings):
    service = GeminiService(settings)
    raw = '{"segments":[{"speaker":"Speaker 1","start":0,"end":1,"text":"bir, ikki, uch"}]}'
    segments = service.parse_response(raw, chunk_duration=30)
    assert segments[0].text == "bir, ikki, uch"


def test_parse_ignores_empty_segments(settings):
    service = GeminiService(settings)
    segments = service.parse_response(
        '{"segments":[{"speaker":"Speaker 1","start":0,"end":1,"text":"  "},'
        '{"speaker":"Speaker 1","start":1,"end":2,"text":"Salom"}]}',
        chunk_duration=30,
    )
    assert [s.text for s in segments] == ["Salom"]


def test_build_prompt_is_configurable(settings_factory):
    settings = settings_factory(gemini_prompt="CUSTOM PROMPT UZ")
    service = GeminiService(settings)
    prompt = service.build_prompt(chunk_index=1, chunk_count=3, known_speakers=["So‘zlovchi 1"])
    assert "segments" in prompt
    assert "Speaker 1" in prompt
    assert settings.base_prompt == "CUSTOM PROMPT UZ"


def test_prompt_file_is_used(tmp_path, settings_factory):
    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_text("FILE PROMPT", encoding="utf-8")
    settings = settings_factory(gemini_prompt=None, gemini_prompt_file=prompt_file)
    assert settings.base_prompt == "FILE PROMPT"


# --------------------------------------------------------------------- merging
def test_merge_offsets_and_no_duplicates_at_boundary():
    left = [
        seg("Speaker 1", 0.0, 4.0, "Assalomu alaykum, hurmatli hamkasblar."),
    ]
    right = [
        seg("Speaker 1", 0.5, 2.0, "hamkasblar. Bugun uchta masala bor."),
        seg("Speaker 2", 2.5, 4.0, "Vaalaykum assalom."),
    ]
    merged = merge_chunk_segments(
        [(0.0, 5.0, left), (4.0, 5.0, right)],
        overlap_seconds=1.0,
        merge_gap_seconds=1.5,
    )
    assert merged[0].text.startswith("Assalomu alaykum")
    assert "hamkasblar. hamkasblar" not in merged[0].text
    assert all(segment.text.strip() for segment in merged)
    assert [segment.speaker for segment in merged] == ["Speaker 1", "Speaker 2"]


def test_merge_drops_fully_duplicated_overlap_segment():
    merged = merge_chunk_segments(
        [
            (0.0, 10.0, [seg("Speaker 1", 7.0, 10.0, "Bugungi kun tartibimizda uchta masala bor.")]),
            (8.0, 10.0, [seg("Speaker 1", 0.0, 2.0, "Bugungi kun tartibimizda uchta masala bor.")]),
        ],
        overlap_seconds=2.0,
    )
    assert len(merged) == 1


def test_merge_chronological_and_monotonic():
    merged = merge_chunk_segments(
        [
            (0.0, 5.0, [seg("Speaker 1", 0, 1, "Birinchi.")]),
            (4.0, 5.0, [seg("Speaker 2", 0, 1, "Ikkinchi.")]),
        ],
        overlap_seconds=1.0,
    )
    assert merged[0].start <= merged[1].start
    assert merged[1].start == pytest.approx(4.0)


def test_default_mode_hides_timestamps_in_output():
    segments = [seg("So‘zlovchi 1", 12.5, 18.2, "Assalomu alaykum.")]
    text = format_transcript(segments, TranscriptionMode.DEFAULT)
    assert "Yig‘ilish transkripsiyasi" in text
    assert "[00:00:12]" not in text
    assert "So‘zlovchi 1:\nAssalomu alaykum." in text


def test_withtime_mode_adds_formatted_timestamps():
    segments = [
        seg("So‘zlovchi 1", 12.5, 18.2, "Assalomu alaykum."),
        seg("So‘zlovchi 2", 25.0, 30.5, "Vaalaykum assalom."),
        seg("So‘zlovchi 1", 70.0, 80.0, "Uchta masala bor."),
    ]
    text = format_transcript(segments, TranscriptionMode.WITHTIME)
    assert "[00:00:12] So‘zlovchi 1:" in text
    assert "[00:00:25] So‘zlovchi 2:" in text
    assert "[00:01:10] So‘zlovchi 1:" in text
    assert "(WithTime)" in text


def test_timestamp_formatter():
    assert format_timestamp(0) == "00:00:00"
    assert format_timestamp(12.5) == "00:00:12"
    assert format_timestamp(3670) == "01:01:10"
    assert format_timestamp(None) == "00:00:00"


def test_speaker_normalizer_is_consistent():
    normalizer = SpeakerNormalizer()
    assert normalizer.normalize("Speaker 1") == "So‘zlovchi 1"
    assert normalizer.normalize("speaker 1") == "So‘zlovchi 1"
    assert normalizer.normalize("Speaker 2") == "So‘zlovchi 2"
    assert normalizer.normalize("Unknown") == "So‘zlovchi noma'lum"


# ---------------------------------------------------------------- gemini retries
@pytest.mark.asyncio
async def test_retry_exponential_backoff_succeeds(settings_factory):
    settings = settings_factory(gemini_retry_base_seconds=0.001)
    service = GeminiService(settings)
    calls = {"n": 0}

    async def operation() -> str:
        calls["n"] += 1
        if calls["n"] < 3:
            raise RuntimeError("503 UNAVAILABLE")
        return "ok"

    assert await service._call_with_retries(operation, description="test") == "ok"
    assert calls["n"] == 3


@pytest.mark.asyncio
async def test_quota_error_is_reported(settings_factory):
    settings = settings_factory(gemini_retry_base_seconds=0.001, gemini_max_retries=1)
    service = GeminiService(settings)

    async def operation() -> str:
        raise RuntimeError("429 RESOURCE_EXHAUSTED quota")

    with pytest.raises(GeminiQuotaError):
        await service._call_with_retries(operation, description="test")


@pytest.mark.asyncio
async def test_non_retryable_error_is_not_retried(settings_factory):
    settings = settings_factory(gemini_retry_base_seconds=0.001, gemini_max_retries=3)
    service = GeminiService(settings)
    calls = {"n": 0}

    async def operation() -> str:
        calls["n"] += 1
        raise RuntimeError("400 INVALID_ARGUMENT")

    with pytest.raises(GeminiError):
        await service._call_with_retries(operation, description="test")
    assert calls["n"] == 1


# ------------------------------------------------------- long audio transcription
class StubGemini:
    def __init__(self) -> None:
        self.calls: list[tuple[int, int, float]] = []

    async def transcribe_chunk(self, audio_path: Path, **kwargs) -> list[TranscriptSegment]:
        index = kwargs["chunk_index"]
        self.calls.append((index, kwargs["chunk_count"], kwargs["chunk_duration"]))
        return [
            TranscriptSegment(
                speaker="Speaker 1",
                start=1.0,
                end=min(2.0, kwargs["chunk_duration"]),
                text=f"Bo‘lak {index + 1} matni.",
            )
        ]


@pytest.mark.asyncio
async def test_transcription_service_chunks_and_offsets(settings_factory, make_audio, tmp_path):
    settings = settings_factory(chunk_duration_seconds=5, chunk_overlap_seconds=1.0)
    media = MediaService(settings)
    audio = make_audio(13.0)
    info = await media.probe(audio)
    stub = StubGemini()
    service = TranscriptionService(settings, media, stub, file_manager=None)  # type: ignore[arg-type]

    stages: list[Stage] = []

    async def on_progress(stage: Stage, percent: int) -> None:
        stages.append(stage)

    result = await service.process(
        audio,
        info,
        mode=TranscriptionMode.WITHTIME,
        work_dir=tmp_path / "work",
        on_progress=on_progress,
    )

    assert result.chunk_count == 3
    assert len(stub.calls) == 3
    assert [call[0] for call in stub.calls] == [0, 1, 2]
    assert all(call[1] == 3 for call in stub.calls)
    # Segment local start 1.0s + chunk offsets 0/4/8 seconds.
    assert "[00:00:01] So‘zlovchi 1:" in result.text
    assert "[00:00:05] So‘zlovchi 1:" in result.text
    assert "[00:00:09] So‘zlovchi 1:" in result.text
    assert Stage.NORMALIZING in stages
    assert Stage.TRANSCRIBING in stages
    assert Stage.FORMATTING in stages


@pytest.mark.asyncio
async def test_empty_transcription_raises(settings_factory, make_audio, tmp_path):
    class EmptyGemini:
        async def transcribe_chunk(self, *args, **kwargs):
            return []

    settings = settings_factory()
    media = MediaService(settings)
    audio = make_audio(2.0)
    info = await media.probe(audio)
    service = TranscriptionService(settings, media, EmptyGemini(), file_manager=None)  # type: ignore[arg-type]
    with pytest.raises(EmptyTranscriptionError):
        await service.process(
            audio, info, mode=TranscriptionMode.DEFAULT, work_dir=tmp_path / "work"
        )


# ------------------------------------------------------------- worker integration
class FakeBot:
    def __init__(self, source: Path) -> None:
        self.source_bytes = source.read_bytes()
        self.edits: list[str] = []
        self.documents: list[dict] = []
        self.messages: list[str] = []

    async def get_file(self, file_id):
        return SimpleNamespace(
            file_id=file_id,
            file_path=f"documents/{file_id}.m4a",
            file_size=len(self.source_bytes),
        )

    async def download(self, file, destination, timeout=None):
        Path(destination).parent.mkdir(parents=True, exist_ok=True)
        Path(destination).write_bytes(self.source_bytes)

    async def edit_message_text(self, **kwargs):
        self.edits.append(kwargs.get("text", ""))
        return True

    async def send_message(self, chat_id, text):
        self.messages.append(text)
        return SimpleNamespace(message_id=len(self.messages))

    async def send_document(self, chat_id, document, caption=None, **kwargs):
        self.documents.append({"chat_id": chat_id, "caption": caption})
        assert Path(document.path).is_file()
        return True


async def _run_worker_pipeline(
    *,
    settings,
    repo: Repository,
    queue: RedisQueue,
    file_manager,
    source: Path,
    mode: str,
    filename: str,
) -> str:
    media = MediaService(settings, allowed_root=settings.temp_dir)
    transcription = TranscriptionService(settings, media, StubGemini(), file_manager)
    bot = FakeBot(source)
    worker = TaskWorker(
        settings=settings,
        bot=bot,  # type: ignore[arg-type]
        repo=repo,
        queue=queue,
        media=media,
        transcription=transcription,
        file_manager=file_manager,
        download_semaphore=None,
    )
    user = await repo.get_or_create_user(telegram_id=555001, username="tester")
    task = await repo.create_task(
        user_id=user.id,
        chat_id=555001,
        telegram_file_id="file-id",
        telegram_file_unique_id="unique",
        file_type="video" if filename.endswith((".mp4", ".mov")) else "audio",
        original_filename=filename,
        mode=mode,
    )
    await queue.enqueue(task.id)
    await worker.start()
    try:
        for _ in range(600):
            stored = await repo.get_task(task.id)
            if stored is not None and stored.status in {
                TaskStatus.COMPLETED.value,
                TaskStatus.FAILED.value,
                TaskStatus.CANCELED.value,
            }:
                break
            await asyncio.sleep(0.05)
        stored = await repo.get_task(task.id)
        assert stored is not None
        assert stored.status == TaskStatus.COMPLETED.value, stored.error_message
        assert stored.transcription
        for _ in range(100):
            if not file_manager.task_dir(task.id).exists():
                break
            await asyncio.sleep(0.05)
        assert not file_manager.task_dir(task.id).exists(), "temporary files were not cleaned"
        assert bot.documents, "TXT document was not delivered"
    finally:
        await worker.stop()
    return stored.transcription


@pytest.mark.asyncio
async def test_worker_processes_audio_end_to_end(
    settings_factory, make_audio, repo, queue, file_manager
):
    settings = settings_factory(chunk_duration_seconds=5, chunk_overlap_seconds=1.0)
    audio = make_audio(7.0)
    text = await _run_worker_pipeline(
        settings=settings,
        repo=repo,
        queue=queue,
        file_manager=file_manager,
        source=audio,
        mode=TranscriptionMode.DEFAULT.value,
        filename="zoom_meeting.wav",
    )
    assert "Yig‘ilish transkripsiyasi" in text
    assert not re.search(r"\[\d{2}:\d{2}:\d{2}\]", text)


@pytest.mark.asyncio
async def test_worker_processes_video_with_withtime_mode(
    settings_factory, make_video, repo, queue, file_manager
):
    settings = settings_factory(chunk_duration_seconds=5, chunk_overlap_seconds=1.0)
    video = make_video(6.0)
    text = await _run_worker_pipeline(
        settings=settings,
        repo=repo,
        queue=queue,
        file_manager=file_manager,
        source=video,
        mode=TranscriptionMode.WITHTIME.value,
        filename="zoom_recording.mp4",
    )
    assert "(WithTime)" in text
    assert "[00:00:01] So‘zlovchi 1:" in text


# --------------------------------------------------------- download contract
class _DownloadBot:
    """Mimics aiogram: ``Bot.download`` returns None for path destinations."""

    def __init__(self, *, written: int, declared: int, file_path: str | None) -> None:
        self.written = written
        self.declared = declared
        self.file_path = file_path

    async def get_file(self, file_id: str):
        return SimpleNamespace(
            file_id=file_id,
            file_path=self.file_path,
            file_size=self.declared,
        )

    async def download(self, file, destination, timeout=None):
        # aiogram returns None when destination is a path; keep that contract.
        Path(destination).write_bytes(b"\0" * self.written)


def _download_worker(settings, bot: _DownloadBot) -> TaskWorker:
    return TaskWorker(
        settings=settings,
        bot=bot,  # type: ignore[arg-type]
        repo=None,  # type: ignore[arg-type]
        queue=None,  # type: ignore[arg-type]
        media=None,  # type: ignore[arg-type]
        transcription=None,  # type: ignore[arg-type]
        file_manager=None,  # type: ignore[arg-type]
        download_semaphore=None,
    )


@pytest.mark.asyncio
async def test_download_accepts_none_return_value(settings_factory, tmp_path):
    settings = settings_factory()
    worker = _download_worker(settings, _DownloadBot(written=32, declared=32, file_path="a.m4a"))
    destination = tmp_path / "a.m4a"

    await worker._download("file-id", destination)

    assert destination.stat().st_size == 32


@pytest.mark.asyncio
async def test_download_rejects_truncated_file(settings_factory, tmp_path):
    settings = settings_factory()
    worker = _download_worker(settings, _DownloadBot(written=8, declared=64, file_path="a.m4a"))

    with pytest.raises(InvalidMediaError):
        await worker._download("file-id", tmp_path / "a.m4a")


@pytest.mark.asyncio
async def test_download_rejects_missing_file_path(settings_factory, tmp_path):
    settings = settings_factory()
    worker = _download_worker(settings, _DownloadBot(written=0, declared=64, file_path=None))

    with pytest.raises(InvalidMediaError):
        await worker._download("file-id", tmp_path / "a.m4a")


@pytest.mark.asyncio
async def test_download_rejects_empty_destination(settings_factory, tmp_path):
    settings = settings_factory()
    worker = _download_worker(settings, _DownloadBot(written=0, declared=0, file_path="a.m4a"))

    with pytest.raises(InvalidMediaError):
        await worker._download("file-id", tmp_path / "a.m4a")
