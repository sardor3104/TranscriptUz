"""Enumerations, stage descriptions and user-facing texts."""

from __future__ import annotations

from enum import StrEnum


class TranscriptionMode(StrEnum):
    DEFAULT = "default"
    WITHTIME = "withtime"

    @property
    def label(self) -> str:
        return "WithTime" if self is TranscriptionMode.WITHTIME else "Default"


class TaskStatus(StrEnum):
    QUEUED = "queued"
    DOWNLOADING = "downloading"
    PROCESSING = "processing"
    TRANSCRIBING = "transcribing"
    FORMATTING = "formatting"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELED = "canceled"

    @property
    def is_terminal(self) -> bool:
        return self in {TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELED}

    @property
    def is_active(self) -> bool:
        return not self.is_terminal


ACTIVE_STATUSES: frozenset[str] = frozenset(
    s.value for s in TaskStatus if s.is_active
)


class MediaKind(StrEnum):
    AUDIO = "audio"
    VIDEO = "video"
    DOCUMENT = "document"
    VOICE = "voice"


class Stage(StrEnum):
    """Progress stages shown to the user (Uzbek)."""

    QUEUED = "Navbatda kutmoqda..."
    ACCEPTED = "Fayl qabul qilindi."
    DOWNLOADING = "Audio fayl yuklanmoqda..."
    EXTRACTING = "Video bo'lsa, audiosi ajratilmoqda..."
    NORMALIZING = "Audio fayl qayta ishlanmoqda..."
    TRANSCRIBING = "Gemini orqali nutq matnga aylantirilmoqda..."
    FORMATTING = "Transkripsiya tayyorlanmoqda..."
    COMPLETED = "Transkripsiya muvaffaqiyatli yakunlandi."


STATUS_LABELS: dict[str, str] = {
    TaskStatus.QUEUED.value: "Navbatda",
    TaskStatus.DOWNLOADING.value: "Yuklanmoqda",
    TaskStatus.PROCESSING.value: "Qayta ishlanmoqda",
    TaskStatus.TRANSCRIBING.value: "Transkripsiya qilinmoqda",
    TaskStatus.FORMATTING.value: "Tayyorlanmoqda",
    TaskStatus.COMPLETED.value: "Yakunlandi",
    TaskStatus.FAILED.value: "Xatolik",
    TaskStatus.CANCELED.value: "Bekor qilindi",
}

TRANSCRIPT_TITLE = "Yig‘ilish transkripsiyasi"
TRANSCRIPT_TITLE_WITHTIME = "Yig‘ilish transkripsiyasi (WithTime)"
UNKNOWN_SPEAKER = "So‘zlovchi noma'lum"

WELCOME_TEXT = (
    "🎙 <b>O‘zbek nutqini matnga aylantiruvchi bot</b>\n\n"
    "Yig‘ilish yozuvlari (Zoom va boshqa) hamda video fayllardagi nutqni "
    "o‘zbek tilida matnga aylantiraman. Faqat audio trek qayta ishlanadi.\n\n"
    "<b>Qanday foydalaniladi:</b>\n"
    "1. Audio yoki video faylni yuboring.\n"
    "2. Bot faylni navbatga qo‘yadi va holatini xabar qiladi.\n"
    "3. Tayyor transkripsiyani matn va TXT fayl sifatida olasiz.\n\n"
    "<b>Buyruqlar:</b>\n"
    "/help — formatlar, limitlar va rejimlar\n"
    "/status — joriy vazifa holati\n"
    "/cancel — faol vazifani bekor qilish\n"
    "/mode — joriy transkripsiya rejimi\n"
    "/default — vaqt belgilarisiz rejim\n"
    "/withtime — vaqt belgilari bilan rejim\n\n"
    "Bir vaqtda 5 tagacha vazifa parallel bajariladi, qolganlari navbatda kutadi."
)

HELP_TEXT = (
    "<b>Yordam</b>\n\n"
    "<b>Qo‘llab-quvvatlanadigan audio formatlar:</b>\n"
    "MP3, WAV, M4A, AAC, OGG, FLAC, OPUS\n\n"
    "<b>Qo‘llab-quvvatlanadigan video formatlar:</b>\n"
    "MP4, MOV, MKV, WEBM, AVI\n\n"
    "Video fayllardan faqat audio trek ajratib olinadi; kadrlar tahlil qilinmaydi.\n\n"
    "<b>Cheklovlar:</b>\n"
    "• Maksimal fayl hajmi: {max_mb} MB\n"
    "• Telegram Bot API orqali yuklab olish limiti: {download_mb} MB\n"
    "• Maksimal audio davomiyligi: {max_hours:g} soat\n"
    "• Bir foydalanuvchida bir vaqtda bitta faol vazifa\n\n"
    "<b>Transkripsiya rejimlari:</b>\n"
    "/default — faqat so‘zlovchilar va matn (vaqt belgilarisiz)\n"
    "/withtime — so‘zlovchilar, matn va boshlanish vaqtlari [HH:MM:SS]\n"
    "/mode — joriy rejimni ko‘rsatish\n\n"
    "<b>Buyruqlar:</b>\n"
    "/start — boshlash\n"
    "/status — vazifa holati\n"
    "/cancel — vazifani bekor qilish\n\n"
    "<i>Eslatma: uzoq yozuvlar avtomatik bo‘laklarga bo‘linadi, hech qanday qism "
    "tashlab yuborilmaydi.</i>"
)
