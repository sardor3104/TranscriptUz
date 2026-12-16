"""Shared pytest fixtures."""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
import pytest_asyncio
from fakeredis.aioredis import FakeRedis

from app.core.config import Settings
from app.database.repository import Repository
from app.database.session import Database
from app.queue.redis_queue import RedisQueue
from app.utils.file_manager import FileManager

WINGET_LINKS = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Links"
if WINGET_LINKS.is_dir():
    os.environ["PATH"] = f"{WINGET_LINKS}{os.pathsep}{os.environ.get('PATH', '')}"


def _find_binary(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    candidate = WINGET_LINKS / f"{name}.exe"
    if candidate.is_file():
        return str(candidate)
    pytest.skip(f"{name} is not installed", allow_module_level=False)
    raise RuntimeError("unreachable")


@pytest.fixture(scope="session")
def ffmpeg_binary() -> str:
    return _find_binary("ffmpeg")


@pytest.fixture(scope="session")
def ffprobe_binary() -> str:
    return _find_binary("ffprobe")


@pytest.fixture
def settings_factory(tmp_path: Path, ffmpeg_binary: str, ffprobe_binary: str) -> Callable[..., Settings]:
    def factory(**overrides: object) -> Settings:
        values: dict[str, object] = {
            "_env_file": None,
            "bot_token": "123456789:test-token",
            "gemini_api_key": "test-gemini-key",
            "gemini_model": "gemini-3.5-flash-lite",
            "telegram_api_url": "http://telegram-bot-api:8081",
            "telegram_api_local": True,
            "environment": "test",
            "log_json": False,
            "storage_dir": tmp_path / "data",
            "database_url": "sqlite+aiosqlite:///:memory:",
            "ffmpeg_binary": ffmpeg_binary,
            "ffprobe_binary": ffprobe_binary,
            "ffmpeg_threads": 1,
            "global_transcription_concurrency": 5,
            "worker_concurrency": 5,
            "max_concurrent_downloads": 3,
            "max_concurrent_ffmpeg": 2,
            "gemini_max_concurrency": 5,
            "chunk_duration_seconds": 600,
            "chunk_overlap_seconds": 1.0,
            "gemini_retry_base_seconds": 0.01,
            "gemini_max_retries": 2,
            "gemini_request_timeout_seconds": 5,
            "gemini_upload_timeout_seconds": 5,
        }
        values.update(overrides)
        settings = Settings(**values)  # type: ignore[arg-type]
        settings.ensure_directories()
        return settings

    return factory


@pytest.fixture
def settings(settings_factory: Callable[..., Settings]) -> Settings:
    return settings_factory()


@pytest_asyncio.fixture
async def database() -> Database:
    db = Database("sqlite+aiosqlite:///:memory:")
    await db.create_all()
    yield db
    await db.dispose()


@pytest_asyncio.fixture
async def repo(database: Database) -> Repository:
    return Repository(database.session_factory)


@pytest_asyncio.fixture
async def redis_client() -> FakeRedis:
    client = FakeRedis(decode_responses=True)
    try:
        yield client
    finally:
        await client.aclose()


@pytest_asyncio.fixture
async def queue(redis_client: FakeRedis) -> RedisQueue:
    return RedisQueue(redis_client, limit=5)


@pytest.fixture
def file_manager(settings: Settings) -> FileManager:
    return FileManager(settings.temp_dir)


@pytest.fixture
def make_audio(tmp_path: Path, ffmpeg_binary: str) -> Callable[..., Path]:
    def factory(duration: float = 3.0, name: str = "sample.wav") -> Path:
        path = tmp_path / name
        subprocess.run(
            [
                ffmpeg_binary,
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                f"sine=frequency=440:duration={duration}",
                "-ar",
                "16000",
                "-ac",
                "1",
                str(path),
            ],
            check=True,
            capture_output=True,
        )
        return path

    return factory


@pytest.fixture
def make_video(tmp_path: Path, ffmpeg_binary: str) -> Callable[..., Path]:
    def factory(duration: float = 3.0, name: str = "sample.mp4", with_audio: bool = True) -> Path:
        path = tmp_path / name
        cmd = [
            ffmpeg_binary,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c=black:s=64x64:r=10:d={duration}",
        ]
        if with_audio:
            cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}"]
        cmd += ["-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p"]
        if with_audio:
            cmd += ["-c:a", "aac"]
        cmd += [str(path)]
        try:
            subprocess.run(cmd, check=True, capture_output=True)
        except (subprocess.CalledProcessError, FileNotFoundError) as exc:
            pytest.skip(f"Cannot generate test video: {exc}")
        return path

    return factory
