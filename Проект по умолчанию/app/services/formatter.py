"""Transcript domain types, segment merging and mode-specific rendering."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher

from app.core.constants import (
    TRANSCRIPT_TITLE,
    TRANSCRIPT_TITLE_WITHTIME,
    UNKNOWN_SPEAKER,
    TranscriptionMode,
)

_APOSTROPHES = str.maketrans({"‘": "'", "’": "'", "`": "'", "´": "'"})
_PUNCT = re.compile(r"[^\w\s']+", re.UNICODE)
_SPACES = re.compile(r"\s+")
_SPEAKER_LABEL = re.compile(r"^(?:speaker|so'zlovchi|spk|субъект|говорящий)[\s_#-]*(\d+)$", re.IGNORECASE)


@dataclass(slots=True)
class TranscriptSegment:
    speaker: str
    start: float
    end: float
    text: str
    approximate: bool = False


@dataclass(slots=True)
class TranscriptionResult:
    text: str
    segments: list[TranscriptSegment]
    duration: float
    chunk_count: int
    mode: TranscriptionMode


def format_timestamp(seconds: float | None) -> str:
    """Convert seconds to ``HH:MM:SS`` (hours may exceed 99)."""
    total = max(0, int(float(seconds or 0)))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def normalize_for_comparison(text: str) -> str:
    value = unicodedata.normalize("NFKC", text or "").translate(_APOSTROPHES).lower()
    value = _PUNCT.sub(" ", value)
    return _SPACES.sub(" ", value).strip()


def similarity(left: str, right: str) -> float:
    a = normalize_for_comparison(left)
    b = normalize_for_comparison(right)
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


class SpeakerNormalizer:
    """Maps raw model labels onto stable ``So‘zlovchi N`` labels."""

    def __init__(self, known: dict[str, str] | None = None) -> None:
        self._mapping: dict[str, str] = dict(known or {})
        self._used_numbers: set[int] = set()
        for label in self._mapping.values():
            match = _SPEAKER_LABEL.match(label.replace("‘", "'"))
            if match:
                self._used_numbers.add(int(match.group(1)))

    @property
    def mapping(self) -> dict[str, str]:
        return dict(self._mapping)

    def known_labels(self) -> list[str]:
        return sorted(set(self._mapping.values()))

    def normalize(self, raw_label: str | None) -> str:
        label = (raw_label or "").strip().translate(_APOSTROPHES)
        if not label:
            return UNKNOWN_SPEAKER
        key = label.lower()
        if key in {"unknown", "noma'lum", "nomalum", "so'zlovchi noma'lum", "speaker unknown"}:
            return UNKNOWN_SPEAKER
        if key in self._mapping:
            return self._mapping[key]

        match = _SPEAKER_LABEL.match(label)
        if match:
            number = int(match.group(1))
            canonical = f"So‘zlovchi {number}"
            self._mapping[key] = canonical
            self._used_numbers.add(number)
            return canonical

        # A name or an unusual label: give it the next free speaker number so
        # the output stays consistent with the required format.
        number = 1
        while number in self._used_numbers:
            number += 1
        canonical = f"So‘zlovchi {number}"
        self._used_numbers.add(number)
        self._mapping[key] = canonical
        return canonical


def _strip_duplicate_prefix(new_text: str, previous_text: str, max_words: int = 12) -> str:
    """Remove a word prefix of ``new_text`` that repeats the tail of the previous text."""
    prev_words = normalize_for_comparison(previous_text).split()
    new_words = normalize_for_comparison(new_text).split()
    if not prev_words or not new_words:
        return new_text
    limit = min(max_words, len(prev_words), len(new_words))
    match_len = 0
    for size in range(limit, 0, -1):
        if prev_words[-size:] == new_words[:size]:
            match_len = size
            break
    if match_len == 0:
        return new_text

    # Remove the same number of *original* words (normalisation is 1:1 enough
    # for word boundaries, but we re-split the original text to be safe).
    original_words = new_text.split()
    if match_len >= len(original_words):
        return ""
    return " ".join(original_words[match_len:]).lstrip(" ,.;:—-")


def _merge_adjacent(
    segments: list[TranscriptSegment], merge_gap_seconds: float
) -> list[TranscriptSegment]:
    merged: list[TranscriptSegment] = []
    for segment in segments:
        if (
            merged
            and segment.speaker == merged[-1].speaker
            and segment.start - merged[-1].end <= merge_gap_seconds
            and segment.start >= merged[-1].start
        ):
            previous = merged[-1]
            previous.text = f"{previous.text.rstrip()} {segment.text.lstrip()}".strip()
            previous.end = max(previous.end, segment.end)
            previous.approximate = previous.approximate or segment.approximate
            continue
        merged.append(
            TranscriptSegment(
                speaker=segment.speaker,
                start=segment.start,
                end=segment.end,
                text=segment.text,
                approximate=segment.approximate,
            )
        )
    return merged


def merge_chunk_segments(
    chunk_results: list[tuple[float, float, list[TranscriptSegment]]],
    *,
    overlap_seconds: float,
    merge_gap_seconds: float = 1.5,
) -> list[TranscriptSegment]:
    """Merge per-chunk transcriptions into one chronological transcript.

    ``chunk_results`` contains ``(chunk_start, chunk_duration, segments)`` where
    segment timestamps are relative to the chunk.  Chunk offsets are added, and
    speech repeated inside the overlap window is removed.
    """
    accepted: list[TranscriptSegment] = []
    previous_chunk_end = 0.0

    for chunk_start, chunk_duration, segments in chunk_results:
        ordered = sorted(segments, key=lambda item: item.start)
        boundary = chunk_start + max(overlap_seconds, 0.0)
        for index, segment in enumerate(ordered):
            text = (segment.text or "").strip()
            if not text:
                continue
            start = chunk_start + max(0.0, float(segment.start or 0.0))
            end = chunk_start + max(float(segment.start or 0.0), float(segment.end or 0.0))
            if chunk_duration > 0:
                max_end = chunk_start + chunk_duration + 2.0
                end = min(end, max_end)
                start = min(start, max_end)
            end = max(end, start)

            if accepted:
                last = accepted[-1]
                # 1) The overlap makes the model repeat the last sentence.
                if index == 0 and start <= boundary + 1.0:
                    trimmed = _strip_duplicate_prefix(text, last.text)
                    if not trimmed:
                        continue
                    if trimmed != text:
                        text = trimmed
                # 2) Duplicate segment that lies fully inside the overlap.
                # Compare normalised text strictly (exact or containment) so
                # genuinely different short sentences are never dropped.
                norm_new = normalize_for_comparison(text)
                norm_last = normalize_for_comparison(last.text)
                if start < previous_chunk_end + 0.5 and norm_new and norm_last and (
                    norm_new == norm_last
                    or (len(norm_new) >= 20 and norm_new in norm_last)
                    or (len(norm_last) >= 20 and norm_last in norm_new)
                ):
                    continue
                # 3) Timestamps must be monotonic.
                if start < last.start:
                    start = last.start
                    end = max(end, start)

            accepted.append(
                TranscriptSegment(
                    speaker=segment.speaker,
                    start=start,
                    end=end,
                    text=text,
                    approximate=segment.approximate,
                )
            )
        previous_chunk_end = chunk_start + chunk_duration

    return _merge_adjacent(accepted, merge_gap_seconds)


def format_transcript(
    segments: list[TranscriptSegment],
    mode: TranscriptionMode | str,
) -> str:
    """Render merged segments for the selected transcription mode."""
    mode = TranscriptionMode(mode) if isinstance(mode, str) else mode
    if not segments:
        raise ValueError("Cannot format an empty transcript")

    with_time = mode is TranscriptionMode.WITHTIME
    title = TRANSCRIPT_TITLE_WITHTIME if with_time else TRANSCRIPT_TITLE
    blocks: list[str] = []
    for segment in segments:
        text = segment.text.strip()
        if not text:
            continue
        if with_time:
            stamp = format_timestamp(segment.start)
            blocks.append(f"[{stamp}] {segment.speaker}:\n{text}")
        else:
            blocks.append(f"{segment.speaker}:\n{text}")

    if not blocks:
        raise ValueError("Cannot format an empty transcript")

    result = f"{title}\n\n" + "\n\n".join(blocks)
    if with_time and any(segment.approximate for segment in segments):
        result = (
            f"{title}\n\nEslatma: vaqt belgilari taxminiy.\n\n" + "\n\n".join(blocks)
        )
    return result.strip() + "\n"
