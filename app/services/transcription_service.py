"""End-to-end transcription orchestration for a single media file."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path

from app.core.config import Settings
from app.core.constants import Stage, TranscriptionMode
from app.core.exceptions import EmptyTranscriptionError, TaskCanceledError
from app.core.logging import get_logger
from app.services.formatter import (
    SpeakerNormalizer,
    TranscriptionResult,
    format_transcript,
    merge_chunk_segments,
)
from app.services.gemini_service import GeminiService
from app.services.media_service import MediaInfo, MediaService
from app.utils.file_manager import FileManager

logger = get_logger(__name__)

ProgressCallback = Callable[[Stage, int], Awaitable[None]]
CancelCheck = Callable[[], Awaitable[bool]]

MIME_TYPES = {
    ".flac": "audio/flac",
    ".wav": "audio/wav",
    ".mp3": "audio/mp3",
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
}


class TranscriptionService:
    def __init__(
        self,
        settings: Settings,
        media: MediaService,
        gemini: GeminiService,
        file_manager: FileManager,
    ) -> None:
        self.settings = settings
        self.media = media
        self.gemini = gemini
        self.file_manager = file_manager

    async def process(
        self,
        media_path: Path,
        media_info: MediaInfo,
        *,
        mode: TranscriptionMode,
        work_dir: Path,
        on_progress: ProgressCallback | None = None,
        is_canceled: CancelCheck | None = None,
    ) -> TranscriptionResult:
        work_dir = Path(work_dir)
        work_dir.mkdir(parents=True, exist_ok=True)

        async def report(stage: Stage, percent: int) -> None:
            if on_progress is not None:
                await on_progress(stage, percent)

        async def ensure_not_canceled() -> None:
            if is_canceled is not None and await is_canceled():
                raise TaskCanceledError("Vazifa bekor qilindi.")

        await ensure_not_canceled()
        await report(Stage.EXTRACTING if media_info.is_video else Stage.NORMALIZING, 20)

        audio_path = work_dir / "audio.flac"
        await self.media.extract_audio(media_path, audio_path)
        await ensure_not_canceled()

        normalized_info = await self.media.probe(audio_path)
        duration = normalized_info.duration or media_info.duration
        chunks = await self.media.create_chunks(audio_path, duration, work_dir / "chunks")
        logger.info(
            "audio_prepared",
            extra={
                "duration": round(duration, 2),
                "chunks": len(chunks),
                "chunk_duration": self.settings.chunk_duration_seconds,
            },
        )

        normalizer = SpeakerNormalizer()
        chunk_results: list[tuple[float, float, list]] = []
        previous_tail: str | None = None
        total = len(chunks)

        for chunk in chunks:
            await ensure_not_canceled()
            percent = 30 + int((chunk.index / max(total, 1)) * 55)
            await report(Stage.TRANSCRIBING, min(percent, 85))
            mime = MIME_TYPES.get(chunk.path.suffix.lower(), "audio/flac")
            segments = await self.gemini.transcribe_chunk(
                chunk.path,
                mime_type=mime,
                chunk_index=chunk.index,
                chunk_count=total,
                chunk_duration=chunk.duration,
                known_speakers=[
                    self._prompt_label(label) for label in normalizer.known_labels()
                ],
                previous_tail=previous_tail,
                extra_instruction=None,
            )
            for segment in segments:
                segment.speaker = normalizer.normalize(segment.speaker)
            chunk_results.append((chunk.start, chunk.duration, segments))
            if segments:
                previous_tail = segments[-1].text
            await ensure_not_canceled()
            logger.info(
                "chunk_transcribed",
                extra={
                    "chunk": chunk.index + 1,
                    "total": total,
                    "segments": len(segments),
                    "start": round(chunk.start, 2),
                },
            )

        await report(Stage.FORMATTING, 90)
        merged = merge_chunk_segments(
            chunk_results,
            overlap_seconds=self.settings.chunk_overlap_seconds,
            merge_gap_seconds=self.settings.merge_gap_seconds,
        )
        if not merged:
            raise EmptyTranscriptionError("Audioda nutq aniqlanmadi.")

        text = format_transcript(merged, mode)
        return TranscriptionResult(
            text=text,
            segments=merged,
            duration=duration,
            chunk_count=total,
            mode=mode,
        )

    @staticmethod
    def _prompt_label(canonical: str) -> str:
        number = canonical.rsplit(" ", 1)[-1]
        return f"Speaker {number}" if number.isdigit() else canonical
