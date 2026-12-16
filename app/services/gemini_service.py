"""Google Gemini transcription service (official ``google-genai`` SDK).

Design notes
------------
* The model name and API key come exclusively from ``Settings``.
* Short audio is sent inline; long audio is uploaded through the Files API and
  always deleted afterwards.
* Every network call has a timeout and retries with exponential backoff for
  transient/rate-limit errors.
* Gemini is asked for structured JSON, which is validated before use.
"""

from __future__ import annotations

import asyncio
import json
import math
import random
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, TypeVar

import httpx

from app.core.config import Settings
from app.core.exceptions import (
    GeminiError,
    GeminiInvalidResponseError,
    GeminiQuotaError,
    TaskCanceledError,
)
from app.core.logging import get_logger
from app.services.formatter import TranscriptSegment

logger = get_logger(__name__)

T = TypeVar("T")

JSON_CONTRACT = """
OUTPUT FORMAT (mandatory):
Return ONLY a valid JSON object, with no markdown fences and no commentary.
The object must have this exact shape:

{{
  "segments": [
    {{
      "speaker": "Speaker 1",
      "start": 12.5,
      "end": 18.2,
      "text": "Assalomu alaykum, hurmatli hamkasblar.",
      "approximate": false
    }}
  ]
}}

Rules:
- "speaker" is a stable label such as "Speaker 1", "Speaker 2".
- "start" and "end" are seconds from the BEGINNING OF THIS AUDIO SEGMENT.
- Keep segments in chronological order. Do not invent speech that is not heard.
- If speaker identity is uncertain, use "So‘zlovchi noma'lum".
- If a timestamp is approximate, set "approximate": true.
- If there is no intelligible speech, return {{"segments": []}}.
""".strip()

_RETRYABLE_STATUS = {408, 409, 425, 429, 500, 502, 503, 504}
_QUOTA_MARKERS = ("RESOURCE_EXHAUSTED", "quota", "rate limit", "429")


def _state_name(state: Any) -> str:
    if state is None:
        return ""
    name = getattr(state, "name", None)
    if isinstance(name, str):
        return name.upper()
    return str(state).upper()


class GeminiService:
    def __init__(self, settings: Settings, *, semaphore: Any | None = None) -> None:
        self.settings = settings
        self.semaphore = semaphore
        self._client: Any | None = None
        self._closed = False

    # ------------------------------------------------------------------ client
    def _get_client(self) -> Any:
        if self._closed:
            raise GeminiError("Gemini klienti yopilgan.")
        if self._client is None:
            try:
                from google import genai
                from google.genai import types
            except ImportError as exc:  # pragma: no cover - dependency missing
                raise GeminiError("google-genai SDK o‘rnatilmagan.") from exc

            timeout_ms = int(
                max(self.settings.gemini_request_timeout_seconds, self.settings.gemini_upload_timeout_seconds)
                * 1000
            )
            self._client = genai.Client(
                api_key=self.settings.gemini_api_key.get_secret_value(),
                http_options=types.HttpOptions(timeout=timeout_ms),
            )
        return self._client

    async def close(self) -> None:
        self._closed = True
        client = self._client
        self._client = None
        if client is None:
            return
        for candidate in ("aio",):
            aio = getattr(client, candidate, None)
            if aio is None:
                continue
            close = getattr(aio, "aclose", None) or getattr(aio, "close", None)
            if close is None:
                continue
            try:
                result = close()
                if asyncio.iscoroutine(result):
                    await result
            except Exception:  # pragma: no cover - best effort cleanup
                logger.debug("gemini_client_close_failed", exc_info=True)
        # The SDK also exposes a synchronous close on the top-level client.
        close = getattr(client, "close", None)
        if close is not None:
            try:
                result = close()
                if asyncio.iscoroutine(result):
                    await result
            except Exception:  # pragma: no cover
                logger.debug("gemini_sync_close_failed", exc_info=True)

    # -------------------------------------------------------------- public API
    async def transcribe_chunk(
        self,
        audio_path: Path,
        *,
        mime_type: str,
        chunk_index: int,
        chunk_count: int,
        chunk_duration: float,
        known_speakers: list[str] | None = None,
        previous_tail: str | None = None,
        extra_instruction: str | None = None,
    ) -> list[TranscriptSegment]:
        """Transcribe one audio file and return validated, chunk-relative segments."""
        audio_path = Path(audio_path)
        if not audio_path.is_file():
            raise GeminiError("Transkripsiya uchun audio fayl topilmadi.")

        prompt = self.build_prompt(
            chunk_index=chunk_index,
            chunk_count=chunk_count,
            known_speakers=known_speakers or [],
            previous_tail=previous_tail,
            extra_instruction=extra_instruction,
        )

        if self.semaphore is not None:
            acquired = await self.semaphore.acquire(
                timeout=self.settings.gemini_upload_timeout_seconds
            )
            if not acquired:
                raise GeminiError("Gemini navbati vaqtida bo‘shamadi.")
        try:
            return await self._transcribe_with_retries(
                audio_path,
                mime_type=mime_type,
                prompt=prompt,
                chunk_duration=chunk_duration,
            )
        finally:
            if self.semaphore is not None:
                await self.semaphore.release()

    def build_prompt(
        self,
        *,
        chunk_index: int = 0,
        chunk_count: int = 1,
        known_speakers: list[str] | None = None,
        previous_tail: str | None = None,
        extra_instruction: str | None = None,
    ) -> str:
        parts = [
            "Follow the system transcription instructions exactly.",
            "",
            "You are transcribing a part of a longer recording."
            if chunk_count > 1
            else "You are transcribing a recording.",
            f"This is segment {chunk_index + 1} of {chunk_count}.",
            "Timestamps must be relative to the start of THIS segment, not the whole recording.",
        ]
        if chunk_count > 1:
            parts.append(
                "The segment may start or end in the middle of a sentence. "
                "Transcribe exactly what is audible; do not invent context."
            )
        speakers = [s for s in (known_speakers or []) if s]
        if speakers:
            parts.append(
                "Speakers already present in earlier segments: "
                + ", ".join(speakers)
                + ". Reuse the same labels for the same voices. "
                "Give a NEW number to a voice that has not appeared before."
            )
        else:
            parts.append(
                'Use labels "Speaker 1", "Speaker 2", ... consistently within this recording.'
            )
        if previous_tail:
            tail = previous_tail.strip()[-500:]
            if tail:
                parts.append(
                    "The previous segment ended with the following text (do not repeat it; "
                    f"use it only for continuity): \"{tail}\""
                )
        if extra_instruction:
            parts.append(extra_instruction.strip())
        parts.extend(["", JSON_CONTRACT])
        return "\n".join(parts)

    # --------------------------------------------------------------- internals
    async def _transcribe_with_retries(
        self,
        audio_path: Path,
        *,
        mime_type: str,
        prompt: str,
        chunk_duration: float,
    ) -> list[TranscriptSegment]:
        last_parse_error: Exception | None = None
        parse_attempts = 3
        for attempt in range(parse_attempts):
            raw = await self._generate(audio_path, mime_type=mime_type, prompt=prompt)
            try:
                return self.parse_response(raw, chunk_duration=chunk_duration)
            except GeminiInvalidResponseError as exc:
                last_parse_error = exc
                logger.warning(
                    "gemini_invalid_json",
                    extra={
                        "attempt": attempt + 1,
                        "error": str(exc),
                        "raw_length": len(raw or ""),
                        "raw_tail": (raw or "").strip()[-160:],
                    },
                )
                if attempt + 1 < parse_attempts:
                    prompt = (
                        prompt
                        + "\n\nYour previous answer was not valid JSON. "
                        "Return ONLY the JSON object described above."
                    )
        raise GeminiInvalidResponseError(
            f"Gemini javobini tekshirib bo‘lmadi: {last_parse_error}"
        )

    async def _generate(self, audio_path: Path, *, mime_type: str, prompt: str) -> str:
        from google.genai import types

        client = self._get_client()
        uploaded_name: str | None = None
        try:
            size = audio_path.stat().st_size
            if size <= self.settings.gemini_inline_max_bytes:
                data = await asyncio.to_thread(audio_path.read_bytes)
                audio_part = types.Part.from_bytes(data=data, mime_type=mime_type)
                contents: list[Any] = [audio_part, prompt]
            else:
                uploaded = await self._call_with_retries(
                    lambda: client.aio.files.upload(
                        file=str(audio_path),
                        config=types.UploadFileConfig(
                            mime_type=mime_type,
                            display_name=audio_path.name,
                        ),
                    ),
                    description="files.upload",
                )
                uploaded_name = uploaded.name
                file_info = await self._wait_for_file_active(uploaded)
                contents = [
                    types.Part.from_uri(
                        file_uri=file_info.uri,
                        mime_type=file_info.mime_type or mime_type,
                    ),
                    prompt,
                ]

            config = types.GenerateContentConfig(
                system_instruction=self.settings.base_prompt,
                temperature=self.settings.gemini_temperature,
                max_output_tokens=self.settings.gemini_max_output_tokens,
                response_mime_type="application/json",
                automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            )
            thinking_config = self._thinking_config(types)
            if thinking_config is not None:
                config.thinking_config = thinking_config

            response = await self._call_with_retries(
                lambda: client.aio.models.generate_content(
                    model=self.settings.gemini_model,
                    contents=contents,
                    config=config,
                ),
                description="models.generate_content",
            )
            text = getattr(response, "text", None)
            if not text:
                candidates = getattr(response, "candidates", None) or []
                if candidates:
                    parts = getattr(getattr(candidates[0], "content", None), "parts", None) or []
                    text = "".join(getattr(part, "text", "") or "" for part in parts)
            if not text:
                raise GeminiError("Gemini bo‘sh javob qaytardi.")
            candidate = (getattr(response, "candidates", None) or [None])[0]
            usage = getattr(response, "usage_metadata", None)
            logger.debug(
                "gemini_response",
                extra={
                    "finish_reason": str(getattr(candidate, "finish_reason", None)),
                    "prompt_tokens": getattr(usage, "prompt_token_count", None),
                    "output_tokens": getattr(usage, "candidates_token_count", None),
                    "thought_tokens": getattr(usage, "thoughts_token_count", None),
                    "text_length": len(text),
                },
            )
            return text
        finally:
            if uploaded_name:
                try:
                    await asyncio.wait_for(
                        client.aio.files.delete(name=uploaded_name),
                        timeout=60,
                    )
                    logger.info("gemini_file_deleted", extra={"file_name": uploaded_name})
                except Exception:  # pragma: no cover - cleanup is best effort
                    logger.warning(
                        "gemini_file_delete_failed",
                        extra={"file_name": uploaded_name},
                        exc_info=True,
                    )

    def _thinking_config(self, types: Any) -> Any | None:
        """Return a thinking config that disables hidden reasoning tokens."""
        budget = self.settings.gemini_thinking_budget
        if budget is None or budget < 0:
            return None
        thinking_cls = getattr(types, "ThinkingConfig", None)
        if thinking_cls is None:  # older SDK without thinking support
            return None
        try:
            return thinking_cls(thinking_budget=budget)
        except TypeError:  # pragma: no cover - defensive for SDK changes
            return None

    async def _wait_for_file_active(self, uploaded: Any) -> Any:
        client = self._get_client()
        file_name = getattr(uploaded, "name", None)
        if not file_name:
            raise GeminiError("Gemini fayl yuklash javobi noto‘g‘ri.")

        async def _poll() -> Any:
            delay = 1.0
            for _ in range(60):
                info = await self._call_with_retries(
                    lambda: client.aio.files.get(name=file_name),
                    description="files.get",
                    max_attempts=2,
                )
                state = _state_name(getattr(info, "state", None))
                if "ACTIVE" in state:
                    return info
                if "FAILED" in state:
                    raise GeminiError("Gemini faylni qayta ishlay olmadi.")
                await asyncio.sleep(delay)
                delay = min(delay * 1.5, 5.0)
            raise GeminiError("Gemini fayli vaqtida ACTIVE holatiga o‘tmadi.")

        try:
            return await asyncio.wait_for(_poll(), timeout=self.settings.gemini_upload_timeout_seconds)
        except TimeoutError as exc:
            raise GeminiError("Gemini faylini yuklash vaqti tugadi.") from exc

    async def _call_with_retries(
        self,
        operation: Callable[[], Awaitable[T]],
        *,
        description: str,
        max_attempts: int | None = None,
    ) -> T:
        attempts = max_attempts or (self.settings.gemini_max_retries + 1)
        last_error: Exception | None = None
        for attempt in range(attempts):
            try:
                return await asyncio.wait_for(
                    operation(), timeout=self.settings.gemini_request_timeout_seconds
                )
            except asyncio.CancelledError:
                raise TaskCanceledError("Gemini so‘rovi bekor qilindi.")
            except TaskCanceledError:
                raise
            except Exception as exc:  # noqa: BLE001 - classified below
                last_error = exc
                if not self._is_retryable(exc) or attempt + 1 >= attempts:
                    break
                delay = min(
                    self.settings.gemini_retry_base_seconds * (2**attempt),
                    self.settings.gemini_retry_max_seconds,
                )
                delay += random.uniform(0, delay * 0.25)
                logger.warning(
                    "gemini_retry",
                    extra={
                        "operation": description,
                        "attempt": attempt + 1,
                        "delay": round(delay, 2),
                        "error": self._safe_error(exc),
                    },
                )
                await asyncio.sleep(delay)

        assert last_error is not None
        if self._is_quota_error(last_error):
            raise GeminiQuotaError(f"Gemini kvota chegarasi: {self._safe_error(last_error)}") from last_error
        raise GeminiError(
            f"Gemini so‘rovi muvaffaqiyatsiz ({description}): {self._safe_error(last_error)}"
        ) from last_error

    # -------------------------------------------------------------- validation
    def parse_response(self, raw: str, *, chunk_duration: float) -> list[TranscriptSegment]:
        payload = self._extract_json(raw)
        if isinstance(payload, dict) and isinstance(payload.get("segments"), list):
            raw_segments = payload["segments"]
        elif isinstance(payload, list):
            raw_segments = payload
        elif isinstance(payload, dict) and isinstance(payload.get("text"), str):
            raw_segments = [
                {
                    "speaker": payload.get("speaker") or "So‘zlovchi noma'lum",
                    "start": 0,
                    "end": chunk_duration,
                    "text": payload["text"],
                    "approximate": True,
                }
            ]
        else:
            raise GeminiInvalidResponseError("JSON tarkibida 'segments' massivi yo‘q.")

        segments: list[TranscriptSegment] = []
        for item in raw_segments:
            if not isinstance(item, dict):
                continue
            text = str(item.get("text") or "").strip()
            if not text:
                continue
            start = self._parse_time(item.get("start"))
            end = self._parse_time(item.get("end"))
            approximate = bool(item.get("approximate", False))
            if start is None:
                start = segments[-1].end if segments else 0.0
                approximate = True
            if end is None or end < start:
                end = start
                approximate = True
            if chunk_duration > 0:
                if start > chunk_duration + 5:
                    approximate = True
                end = min(max(end, start), chunk_duration + 5)
            segments.append(
                TranscriptSegment(
                    speaker=str(item.get("speaker") or "So‘zlovchi noma'lum").strip(),
                    start=max(0.0, float(start)),
                    end=max(0.0, float(end)),
                    text=text,
                    approximate=approximate,
                )
            )

        segments.sort(key=lambda segment: segment.start)
        return segments

    @staticmethod
    def _extract_json(raw: str) -> Any:
        text = (raw or "").strip()
        if text.startswith("\ufeff"):
            text = text.lstrip("\ufeff")
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
        for candidate in GeminiService._json_candidates(text):
            try:
                return json.loads(candidate)
            except json.JSONDecodeError:
                continue
        raise GeminiInvalidResponseError("Gemini javobi JSON formatida emas.")

    @staticmethod
    def _json_candidates(text: str) -> list[str]:
        """Yield plausible JSON slices, tolerating trailing commas."""
        candidates: list[str] = []
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            candidates.append(text[start : end + 1])
        start = text.find("[")
        end = text.rfind("]")
        if start != -1 and end > start:
            candidates.append(text[start : end + 1])
        candidates.append(text)

        expanded: list[str] = []
        for candidate in candidates:
            expanded.append(candidate)
            # Some models append a comma before a closing bracket, which is
            # invalid JSON but trivial to repair without touching strings.
            fixed = GeminiService._strip_trailing_commas(candidate)
            if fixed != candidate:
                expanded.append(fixed)
        return expanded

    @staticmethod
    def _strip_trailing_commas(text: str) -> str:
        out: list[str] = []
        in_string = False
        escaped = False
        index = 0
        length = len(text)
        while index < length:
            char = text[index]
            if in_string:
                out.append(char)
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
                index += 1
                continue
            if char == '"':
                in_string = True
                out.append(char)
                index += 1
                continue
            if char == ",":
                lookahead = index + 1
                while lookahead < length and text[lookahead] in " \t\r\n":
                    lookahead += 1
                if lookahead < length and text[lookahead] in "}]":
                    index += 1
                    continue
            out.append(char)
            index += 1
        return "".join(out)

    @staticmethod
    def _parse_time(value: Any) -> float | None:
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            number = float(value)
            return number if math.isfinite(number) else None
        text = str(value).strip()
        if not text:
            return None
        try:
            return float(text.replace(",", "."))
        except ValueError:
            pass
        match = re.fullmatch(r"(?:(\d+):)?(\d{1,2}):(\d{1,2}(?:\.\d+)?)", text)
        if match:
            hours = int(match.group(1) or 0)
            minutes = int(match.group(2))
            seconds = float(match.group(3))
            return hours * 3600 + minutes * 60 + seconds
        return None

    # ---------------------------------------------------------------- helpers
    @staticmethod
    def _safe_error(exc: Exception) -> str:
        message = str(exc) or exc.__class__.__name__
        return message[:500]

    @staticmethod
    def _status_code(exc: Exception) -> int | None:
        for attr in ("code", "status_code", "http_status"):
            value = getattr(exc, attr, None)
            if isinstance(value, int):
                return value
        response = getattr(exc, "response", None)
        if response is not None:
            code = getattr(response, "status_code", None)
            if isinstance(code, int):
                return code
        match = re.search(r"\b(4\d{2}|5\d{2})\b", str(exc))
        return int(match.group(1)) if match else None

    def _is_retryable(self, exc: Exception) -> bool:
        if isinstance(exc, (TaskCanceledError, GeminiInvalidResponseError)):
            return False
        if isinstance(exc, (httpx.TimeoutException, httpx.TransportError, TimeoutError)):
            return True
        code = self._status_code(exc)
        if code is not None:
            return code in _RETRYABLE_STATUS
        name = exc.__class__.__name__.lower()
        if "server" in name or "timeout" in name or "connection" in name:
            return True
        lowered = str(exc).lower()
        return any(marker in lowered for marker in ("timeout", "temporar", "unavailable", "429"))

    @staticmethod
    def _is_quota_error(exc: Exception) -> bool:
        message = str(exc).lower()
        code = GeminiService._status_code(exc)
        return code == 429 or any(marker.lower() in message for marker in _QUOTA_MARKERS)
