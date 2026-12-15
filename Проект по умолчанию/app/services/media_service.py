"""FFmpeg / FFprobe media handling.

Only the audio track of a video is ever extracted; video frames are ignored.
Large files are processed on disk and never fully loaded into memory.
"""

from __future__ import annotations

import asyncio
import json
import math
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from app.core.config import Settings
from app.core.exceptions import (
    DurationTooLongError,
    FileTooLargeError,
    InvalidMediaError,
    MediaProcessingError,
    NoAudioStreamError,
    TaskCanceledError,
)
from app.core.logging import get_logger

logger = get_logger(__name__)


class SemaphoreLike(Protocol):
    async def acquire(self, *, timeout: float | None = None) -> bool: ...
    async def release(self) -> None: ...
    async def refresh(self) -> None: ...


@dataclass(slots=True)
class MediaInfo:
    duration: float
    size_bytes: int
    format_name: str
    audio_codec: str | None
    audio_channels: int | None
    sample_rate: int | None
    has_audio: bool
    has_video: bool
    audio_stream_index: int | None = None

    @property
    def is_video(self) -> bool:
        return self.has_video


@dataclass(slots=True)
class AudioChunk:
    index: int
    path: Path
    start: float
    duration: float

    @property
    def end(self) -> float:
        return self.start + self.duration


class MediaService:
    """Probing, validation, audio extraction and segmentation."""

    def __init__(
        self,
        settings: Settings,
        *,
        semaphore: SemaphoreLike | None = None,
        allowed_root: Path | None = None,
    ) -> None:
        self.settings = settings
        self.semaphore = semaphore
        self.allowed_root = Path(allowed_root).resolve() if allowed_root else None
        self.ffmpeg = settings.ffmpeg_binary
        self.ffprobe = settings.ffprobe_binary

    # ------------------------------------------------------------------ probe
    async def probe(self, path: Path) -> MediaInfo:
        path = Path(path)
        if not path.is_file():
            raise InvalidMediaError("Fayl topilmadi.")
        self._assert_allowed(path)
        size = path.stat().st_size
        if size == 0:
            raise InvalidMediaError("Fayl bo‘sh.")
        if size > self.settings.max_file_size_bytes:
            raise FileTooLargeError(
                f"Fayl hajmi {size} bayt, limit {self.settings.max_file_size_bytes} bayt."
            )

        cmd = [
            self.ffprobe,
            "-v",
            "error",
            "-hide_banner",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(path),
        ]
        try:
            stdout, _stderr = await self._run(
                cmd, timeout=self.settings.ffprobe_timeout_seconds
            )
        except MediaProcessingError as exc:
            raise InvalidMediaError(
                "Media fayl shikastlangan yoki formati qo‘llab-quvvatlanmaydi."
            ) from exc
        try:
            payload: dict[str, Any] = json.loads(stdout or "{}")
        except json.JSONDecodeError as exc:
            raise InvalidMediaError("Media fayl tuzilishini o‘qib bo‘lmadi.") from exc

        streams: list[dict[str, Any]] = payload.get("streams") or []
        fmt: dict[str, Any] = payload.get("format") or {}
        audio_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
        video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)

        duration = self._to_float(fmt.get("duration"))
        if duration is None and audio_stream is not None:
            duration = self._to_float(audio_stream.get("duration"))
        if duration is None:
            # Some containers (e.g. raw ADTS) do not store duration.  Decode
            # timestamps are not available, so the duration is unknown -> reject
            # instead of silently guessing.
            raise InvalidMediaError("Audio davomiyligini aniqlab bo‘lmadi.")
        if not math.isfinite(duration) or duration <= 0:
            raise InvalidMediaError("Audio davomiyligi noto‘g‘ri.")

        if audio_stream is None:
            raise NoAudioStreamError("Faylda audio trek yo‘q.")

        return MediaInfo(
            duration=float(duration),
            size_bytes=size,
            format_name=str(fmt.get("format_name") or ""),
            audio_codec=audio_stream.get("codec_name"),
            audio_channels=self._to_int(audio_stream.get("channels")),
            sample_rate=self._to_int(audio_stream.get("sample_rate")),
            has_audio=True,
            has_video=video_stream is not None,
            audio_stream_index=audio_stream.get("index"),
        )

    async def validate(
        self,
        path: Path,
        *,
        original_filename: str | None = None,
        include_video: bool = True,
    ) -> MediaInfo:
        info = await self.probe(path)
        extension = self._extension(original_filename or path.name)
        audio_exts = self.settings.allowed_audio_extensions
        video_exts = self.settings.allowed_video_extensions
        allowed = audio_exts | (video_exts if include_video else frozenset())
        if extension and extension not in allowed:
            raise InvalidMediaError(f"'.{extension}' formati qo‘llab-quvvatlanmaydi.")
        if info.duration > self.settings.max_audio_duration_seconds:
            raise DurationTooLongError(
                f"Davomiylik {info.duration:.0f}s, limit {self.settings.max_audio_duration_seconds}s."
            )
        return info

    # -------------------------------------------------------- audio extraction
    async def extract_audio(self, source: Path, destination: Path) -> Path:
        source = Path(source)
        destination = Path(destination)
        self._assert_allowed(source)
        destination.parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            self.ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-y",
            "-threads",
            str(self.settings.ffmpeg_threads),
            "-i",
            str(source),
            "-map",
            "0:a:0",
            "-vn",
            "-sn",
            "-dn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "flac",
            "-sample_fmt",
            "s16",
            "-compression_level",
            "5",
            str(destination),
        ]
        await self._run(cmd, timeout=self.settings.ffmpeg_timeout_seconds)
        if not destination.is_file() or destination.stat().st_size == 0:
            raise MediaProcessingError("Audio ajratib olish natijasi bo‘sh.")
        return destination

    async def normalize_audio(self, source: Path, destination: Path) -> Path:
        """Alias for :meth:`extract_audio` (used for plain audio inputs too)."""
        return await self.extract_audio(source, destination)

    # ------------------------------------------------------------- segmentation
    def plan_segments(self, duration: float) -> list[tuple[float, float]]:
        """Return ``(start, length)`` pairs covering the whole recording.

        Adjacent segments overlap slightly so that a word spoken exactly at a
        boundary is not lost.  Duplicates introduced by the overlap are removed
        later during merging.
        """
        chunk = float(self.settings.chunk_duration_seconds)
        overlap = float(self.settings.chunk_overlap_seconds)
        if duration <= chunk + 0.001:
            return [(0.0, duration)]

        step = chunk - overlap
        if step <= 0:
            raise ValueError("Invalid chunk configuration")

        segments: list[tuple[float, float]] = []
        start = 0.0
        while start < duration - 0.001:
            length = min(chunk, duration - start)
            if length < self.settings.min_chunk_seconds and segments:
                # Extend the previous chunk instead of emitting a tiny tail.
                prev_start, prev_len = segments[-1]
                segments[-1] = (prev_start, max(prev_len, duration - prev_start))
                break
            segments.append((start, length))
            if start + length >= duration - 0.001:
                break
            start += step
        return segments

    async def create_chunks(
        self,
        audio_path: Path,
        duration: float,
        output_dir: Path,
    ) -> list[AudioChunk]:
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        plan = self.plan_segments(duration)

        if len(plan) == 1:
            return [AudioChunk(index=0, path=audio_path, start=0.0, duration=duration)]

        chunks: list[AudioChunk] = []
        for index, (start, length) in enumerate(plan):
            chunk_path = output_dir / f"chunk_{index:04d}.flac"
            cmd = [
                self.ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-y",
                "-threads",
                str(self.settings.ffmpeg_threads),
                "-ss",
                f"{start:.3f}",
                "-t",
                f"{length:.3f}",
                "-i",
                str(audio_path),
                "-ac",
                "1",
                "-ar",
                "16000",
                "-c:a",
                "flac",
                "-sample_fmt",
                "s16",
                "-compression_level",
                "5",
                str(chunk_path),
            ]
            await self._run(cmd, timeout=self.settings.ffmpeg_timeout_seconds)
            if not chunk_path.is_file() or chunk_path.stat().st_size == 0:
                raise MediaProcessingError(
                    f"Audio bo‘lagi yaratilmadi (start={start:.2f}s, len={length:.2f}s)."
                )
            actual = await self._probe_duration(chunk_path)
            chunks.append(
                AudioChunk(
                    index=index,
                    path=chunk_path,
                    start=start,
                    duration=actual if actual and actual > 0 else length,
                )
            )
        return chunks

    # ----------------------------------------------------------------- helpers
    async def _probe_duration(self, path: Path) -> float | None:
        cmd = [
            self.ffprobe,
            "-v",
            "error",
            "-hide_banner",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ]
        try:
            stdout, _ = await self._run(cmd, timeout=self.settings.ffprobe_timeout_seconds)
        except MediaProcessingError:
            return None
        return self._to_float(stdout.strip())

    async def _run(self, cmd: list[str], *, timeout: float) -> tuple[str, str]:
        if self.semaphore is not None:
            acquired = await self.semaphore.acquire(timeout=max(timeout, 60))
            if not acquired:
                raise MediaProcessingError("FFmpeg navbati vaqtida bo‘shamadi.")
        else:
            acquired = False
        try:
            logger.debug("ffmpeg_exec", extra={"command": cmd[0], "args_count": len(cmd)})
            try:
                process = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
            except FileNotFoundError as exc:
                raise MediaProcessingError(
                    f"'{cmd[0]}' topilmadi. FFmpeg o‘rnatilganini tekshiring."
                ) from exc

            try:
                stdout_b, stderr_b = await asyncio.wait_for(process.communicate(), timeout=timeout)
            except TimeoutError as exc:
                with_suppress = getattr(process, "kill", None)
                if with_suppress:
                    process.kill()
                await process.wait()
                raise MediaProcessingError("Media qayta ishlash vaqti tugadi.") from exc
            except asyncio.CancelledError:
                process.kill()
                await process.wait()
                raise TaskCanceledError("Media qayta ishlash bekor qilindi.")

            stdout = stdout_b.decode("utf-8", errors="replace")
            stderr = stderr_b.decode("utf-8", errors="replace")
            if process.returncode != 0:
                tail = stderr.strip()[-1500:]
                logger.warning(
                    "ffmpeg_failed",
                    extra={"returncode": process.returncode, "stderr": tail},
                )
                raise MediaProcessingError(f"FFmpeg xatosi: {tail or 'noma’lum xato'}")
            return stdout, stderr
        finally:
            if acquired and self.semaphore is not None:
                await self.semaphore.release()

    def _assert_allowed(self, path: Path) -> None:
        if self.allowed_root is None:
            return
        resolved = Path(path).resolve()
        try:
            resolved.relative_to(self.allowed_root)
        except ValueError as exc:
            raise InvalidMediaError("Xavfsiz bo‘lmagan fayl yo‘li.") from exc

    @staticmethod
    def _extension(name: str) -> str:
        return Path(name).suffix.lower().lstrip(".")

    @staticmethod
    def _to_float(value: Any) -> float | None:
        try:
            if value is None or value == "N/A":
                return None
            return float(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _to_int(value: Any) -> int | None:
        try:
            if value is None or value == "N/A":
                return None
            return int(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def binary_available(binary: str) -> bool:
        return shutil.which(binary) is not None
