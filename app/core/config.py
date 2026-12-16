"""Application configuration.

Every tunable value is read from environment variables (optionally loaded from
``.env``).  Nothing secret is ever hardcoded here.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    """Strongly typed application settings."""

    model_config = SettingsConfigDict(
        env_file=(BASE_DIR / ".env", ".env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ------------------------------------------------------------------ core
    environment: Literal["development", "staging", "production", "test"] = "development"
    log_level: str = "INFO"
    log_json: bool = True

    # ------------------------------------------------------------- telegram
    bot_token: SecretStr
    bot_download_timeout_seconds: float = 300.0
    telegram_max_download_mb: int = 100
    # Optional self-hosted Bot API server.  Only its `--local` mode removes the
    # 20 MB download limit; the bot then reads absolute file paths from the
    # server's directory, so both containers must share that directory.
    telegram_api_url: str | None = None
    telegram_api_local: bool = False
    max_active_tasks_per_user: int = 1
    transcription_cache_ttl_seconds: int = 24 * 60 * 60

    # --------------------------------------------------------------- gemini
    gemini_api_key: SecretStr
    # Model name is mandatory and comes only from the environment/.env file.
    gemini_model: str
    # Prompt may be supplied inline or through a file.  Empty -> built-in prompt.
    gemini_prompt: str | None = None
    gemini_prompt_file: Path | None = None
    gemini_request_timeout_seconds: float = 240.0
    gemini_upload_timeout_seconds: float = 300.0
    gemini_max_retries: int = 8
    gemini_retry_base_seconds: float = 2.0
    gemini_retry_max_seconds: float = 60.0
    gemini_max_concurrency: int = 5
    gemini_inline_max_bytes: int = 15 * 1024 * 1024
    gemini_temperature: float = 0.05
    gemini_max_output_tokens: int = 65536
    # Optional thinking budget passed to Gemini. ``None`` keeps the model
    # default; some models reject 0 with 400 INVALID_ARGUMENT, so leave it unset
    # unless the model is known to accept it.
    gemini_thinking_budget: int | None = None

    # ------------------------------------------------------- concurrency/queue
    global_transcription_concurrency: int = 5
    worker_concurrency: int = 5
    max_concurrent_downloads: int = 3
    max_concurrent_ffmpeg: int = 2
    queue_poll_interval_seconds: float = 0.75
    queue_heartbeat_seconds: float = 10.0
    queue_stale_after_seconds: float = 120.0
    queue_reaper_interval_seconds: float = 30.0

    # ------------------------------------------------------------- media
    max_file_size_mb: int = 100
    max_audio_duration_seconds: int = 6 * 60 * 60
    chunk_duration_seconds: int = 600
    chunk_overlap_seconds: float = 1.0
    merge_gap_seconds: float = 1.5
    min_chunk_seconds: float = 1.0
    ffmpeg_threads: int = 2
    ffmpeg_timeout_seconds: int = 1800
    ffprobe_timeout_seconds: int = 60
    ffmpeg_binary: str = "ffmpeg"
    ffprobe_binary: str = "ffprobe"

    # ------------------------------------------------------------- lifecycle
    task_timeout_seconds: int = 2 * 60 * 60
    shutdown_grace_seconds: int = 45
    temp_ttl_hours: int = 12
    storage_dir: Path = BASE_DIR / "data"

    # ------------------------------------------------------------------- api
    api_host: str = "0.0.0.0"
    api_port: int = 8080
    admin_api_token: SecretStr | None = None

    # Webhook mode is optional. When WEBHOOK_BASE_URL is set, the bot registers
    # a webhook and updates are received through FastAPI instead of polling;
    # this makes horizontal scaling behind a load balancer possible.
    webhook_base_url: str | None = None
    webhook_path: str = "/telegram/webhook"
    webhook_secret_token: SecretStr | None = None
    webhook_max_connections: int = 40

    # --------------------------------------------------------------- storage
    database_url: str = "postgresql+asyncpg://stt:stt@localhost:5432/stt"
    redis_url: str = "redis://localhost:6379/0"
    db_pool_size: int = 10
    db_max_overflow: int = 20

    # -------------------------------------------------------------- formats
    audio_extensions: str = "mp3,wav,m4a,aac,ogg,flac,opus,oga,wma"
    video_extensions: str = "mp4,mov,mkv,webm,avi,m4v,mpeg,mpg,ts"
    document_extensions: str = "mp3,wav,m4a,aac,ogg,flac,opus,mp4,mov,mkv,webm,avi"

    # ------------------------------------------------------------- defaults
    default_transcription_mode: Literal["default", "withtime"] = "default"

    @property
    def allowed_audio_extensions(self) -> frozenset[str]:
        return frozenset(self._split(self.audio_extensions))

    @property
    def allowed_video_extensions(self) -> frozenset[str]:
        return frozenset(self._split(self.video_extensions))

    @property
    def allowed_document_extensions(self) -> frozenset[str]:
        return frozenset(self._split(self.document_extensions))

    @property
    def storage_path(self) -> Path:
        path = Path(os.path.expanduser(str(self.storage_dir)))
        if not path.is_absolute():
            path = (BASE_DIR / path).resolve()
        return path

    @property
    def temp_dir(self) -> Path:
        return self.storage_path / "tmp"

    @property
    def transcripts_dir(self) -> Path:
        return self.storage_path / "transcripts"

    @property
    def max_file_size_bytes(self) -> int:
        return self.max_file_size_mb * 1024 * 1024

    @property
    def max_download_bytes(self) -> int:
        return self.telegram_max_download_mb * 1024 * 1024

    @property
    def base_prompt(self) -> str:
        """Prompt supplied by the operator (inline or from a file)."""
        if self.gemini_prompt and self.gemini_prompt.strip():
            return self.gemini_prompt.strip()
        if self.gemini_prompt_file:
            path = Path(self.gemini_prompt_file)
            if not path.is_absolute():
                path = BASE_DIR / path
            if path.is_file():
                return path.read_text(encoding="utf-8").strip()
            raise RuntimeError(f"GEMINI_PROMPT_FILE not found: {path}")
        return DEFAULT_TRANSCRIPTION_PROMPT

    @staticmethod
    def _split(value: str) -> set[str]:
        return {item.strip().lower().lstrip(".") for item in value.split(",") if item.strip()}

    @field_validator("log_level")
    @classmethod
    def _normalize_log_level(cls, value: str) -> str:
        level = value.upper()
        if level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ValueError("LOG_LEVEL must be one of DEBUG/INFO/WARNING/ERROR/CRITICAL")
        return level

    @field_validator("gemini_model")
    @classmethod
    def _validate_model(cls, value: str) -> str:
        model = value.strip()
        if not model:
            raise ValueError("GEMINI_MODEL must not be empty")
        return model

    @field_validator("webhook_path")
    @classmethod
    def _validate_webhook_path(cls, value: str) -> str:
        path = value.strip()
        if not path.startswith("/"):
            raise ValueError("WEBHOOK_PATH must start with '/'")
        return path

    @field_validator("telegram_api_url")
    @classmethod
    def _validate_telegram_api_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        url = value.strip().rstrip("/")
        if not url:
            return None
        if not url.startswith(("http://", "https://")):
            raise ValueError("TELEGRAM_API_URL must start with http:// or https://")
        return url

    @model_validator(mode="after")
    def _validate_consistency(self) -> Settings:
        if self.chunk_overlap_seconds >= self.chunk_duration_seconds:
            raise ValueError("CHUNK_OVERLAP_SECONDS must be smaller than CHUNK_DURATION_SECONDS")
        if self.chunk_duration_seconds < 5:
            raise ValueError("CHUNK_DURATION_SECONDS must be at least 5 seconds")
        for name, value in (
            ("GLOBAL_TRANSCRIPTION_CONCURRENCY", self.global_transcription_concurrency),
            ("WORKER_CONCURRENCY", self.worker_concurrency),
            ("MAX_CONCURRENT_DOWNLOADS", self.max_concurrent_downloads),
            ("MAX_CONCURRENT_FFMPEG", self.max_concurrent_ffmpeg),
            ("GEMINI_MAX_CONCURRENCY", self.gemini_max_concurrency),
        ):
            if value < 1:
                raise ValueError(f"{name} must be >= 1")
        if self.worker_concurrency < self.global_transcription_concurrency:
            # A single process must be able to use the full global budget.
            object.__setattr__(self, "worker_concurrency", self.global_transcription_concurrency)
        if self.telegram_max_download_mb < 1:
            raise ValueError("TELEGRAM_MAX_DOWNLOAD_MB must be >= 1")
        if self.telegram_max_download_mb > 2000:
            raise ValueError("TELEGRAM_MAX_DOWNLOAD_MB must be <= 2000")
        if self.telegram_max_download_mb > 20 and not (
            self.telegram_api_url and self.telegram_api_local
        ):
            raise ValueError(
                "TELEGRAM_MAX_DOWNLOAD_MB > 20 requires TELEGRAM_API_URL and "
                "TELEGRAM_API_LOCAL=true (a self-hosted Bot API server running with --local)"
            )
        if self.telegram_api_local and not self.telegram_api_url:
            raise ValueError("TELEGRAM_API_LOCAL=true requires TELEGRAM_API_URL")
        if self.webhook_base_url:
            if not self.webhook_base_url.startswith(("https://", "http://")):
                raise ValueError("WEBHOOK_BASE_URL must start with http:// or https://")
            if self.webhook_secret_token is None or len(
                self.webhook_secret_token.get_secret_value()
            ) < 16:
                raise ValueError(
                    "WEBHOOK_SECRET_TOKEN (>=16 chars) is required when WEBHOOK_BASE_URL is set"
                )
        return self

    def ensure_directories(self) -> None:
        for path in (self.storage_path, self.temp_dir, self.transcripts_dir):
            path.mkdir(parents=True, exist_ok=True)


DEFAULT_TRANSCRIPTION_PROMPT = """You are a professional Uzbek speech recognition system.

Transcribe the provided audio into accurate Uzbek text.

Requirements:
- The primary language is Uzbek.
- Use Uzbek Latin alphabet.
- Preserve the original meaning.
- Do not translate the speech into another language.
- Preserve technical terms, names, abbreviations and numbers.
- Correctly recognize Uzbek grammatical structures.
- Add punctuation and paragraph breaks.
- Distinguish speakers when possible.
- Do not summarize or shorten the conversation.
- Do not invent words that cannot be heard.
- If a word is unclear, mark it as [aniq emas].
- Return only the transcription without explanations."""


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return a cached Settings instance."""
    return Settings()  # type: ignore[call-arg]
