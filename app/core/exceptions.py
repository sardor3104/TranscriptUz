"""Domain exceptions with user-safe messages."""

from __future__ import annotations


class AppError(Exception):
    """Base class for expected application errors."""

    user_message = "Kutilmagan xatolik yuz berdi. Iltimos, keyinroq qayta urinib ko‘ring."

    def __init__(self, message: str | None = None) -> None:
        super().__init__(message or self.user_message)
        self.detail = message or self.user_message


class InvalidMediaError(AppError):
    user_message = "Fayl formati qo‘llab-quvvatlanmaydi yoki fayl shikastlangan."


class NoAudioStreamError(AppError):
    user_message = "Faylda audio trek topilmadi. Video kadrlari transkripsiya qilinmaydi."


class FileTooLargeError(AppError):
    user_message = "Fayl hajmi ruxsat etilgan limitdan katta."


class DurationTooLongError(AppError):
    user_message = "Audio davomiyligi ruxsat etilgan limitdan uzun."


class MediaProcessingError(AppError):
    user_message = "Media faylni qayta ishlashda xatolik yuz berdi."


class TranscriptionError(AppError):
    user_message = "Transkripsiya jarayonida xatolik yuz berdi."


class GeminiError(TranscriptionError):
    user_message = "Gemini API bilan bog‘lanishda xatolik yuz berdi."


class GeminiQuotaError(GeminiError):
    user_message = "Gemini API kvotasi tugagan. Iltimos, birozdan so‘ng qayta urinib ko‘ring."


class GeminiInvalidResponseError(GeminiError):
    user_message = "Gemini noto‘g‘ri javob qaytardi. Qayta urinib ko‘ring."


class EmptyTranscriptionError(TranscriptionError):
    user_message = "Audioda nutq aniqlanmadi yoki transkripsiya bo‘sh chiqdi."


class TaskCanceledError(AppError):
    user_message = "Vazifa bekor qilindi."


class QueueUnavailableError(AppError):
    user_message = "Navbat xizmati vaqtincha ishlamayapti. Keyinroq qayta urinib ko‘ring."


class DuplicateTaskError(AppError):
    user_message = "Bu fayl allaqachon qayta ishlanmoqda."
