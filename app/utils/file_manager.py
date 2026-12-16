"""Safe temporary file handling.

Every task gets an isolated directory named after its UUID.  Uploaded files
receive sanitised basenames, and all paths are checked to stay inside the
storage root (defence against path traversal).
"""

from __future__ import annotations

import asyncio
import re
import shutil
import time
from pathlib import Path

from app.core.exceptions import InvalidMediaError
from app.core.logging import get_logger

logger = get_logger(__name__)

_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")
_SAFE_TASK_ID = re.compile(r"[^A-Za-z0-9_-]+")


class FileManager:
    def __init__(self, root: Path) -> None:
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ paths
    @staticmethod
    def sanitize_filename(filename: str | None, fallback: str = "audio") -> str:
        name = Path(filename or fallback).name
        name = _SAFE_NAME.sub("_", name).strip("._") or fallback
        if len(name) > 120:
            stem = Path(name).stem[:80]
            suffix = Path(name).suffix[:16]
            name = f"{stem}{suffix}"
        return name

    @staticmethod
    def extension(filename: str | None) -> str:
        if not filename:
            return ""
        return Path(Path(filename).name).suffix.lower().lstrip(".")

    def task_dir(self, task_id: str) -> Path:
        safe_id = _SAFE_TASK_ID.sub("_", task_id)
        if not safe_id or safe_id != task_id:
            raise InvalidMediaError("Xavfsiz bo‘lmagan vazifa ID.")
        path = (self.root / safe_id).resolve()
        self._assert_inside_root(path)
        return path

    def create_task_dir(self, task_id: str) -> Path:
        path = self.task_dir(task_id)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def assert_safe_path(self, path: Path) -> Path:
        resolved = Path(path).resolve()
        self._assert_inside_root(resolved)
        if resolved.exists() and not resolved.is_file():
            raise InvalidMediaError("Fayl topilmadi yoki u fayl emas.")
        return resolved

    def _assert_inside_root(self, path: Path) -> None:
        try:
            path.relative_to(self.root)
        except ValueError as exc:
            raise InvalidMediaError("Xavfsiz bo‘lmagan fayl yo‘li.") from exc

    async def write_text(self, task_id: str, filename: str, text: str) -> Path:
        """Write a UTF-8 text file inside the task directory (never elsewhere)."""
        directory = self.create_task_dir(task_id)
        path = (directory / self.sanitize_filename(filename, "transkripsiya.txt")).resolve()
        self._assert_inside_root(path)

        def _write() -> None:
            path.write_text(text, encoding="utf-8")

        await asyncio.to_thread(_write)
        return path

    # ---------------------------------------------------------------- cleanup
    async def cleanup_task_dir(self, task_id: str) -> None:
        path = self.task_dir(task_id)

        def _remove() -> None:
            shutil.rmtree(path, ignore_errors=True)

        await asyncio.to_thread(_remove)
        logger.debug("task_dir_cleaned", extra={"task_id": task_id})

    async def cleanup_stale(self, ttl_hours: int) -> int:
        """Remove directories left behind by crashed or abandoned tasks."""
        cutoff = time.time() - ttl_hours * 3600
        removed = 0

        def _scan_and_remove() -> int:
            count = 0
            if not self.root.exists():
                return 0
            for entry in self.root.iterdir():
                try:
                    if not entry.is_dir():
                        continue
                    if entry.stat().st_mtime < cutoff:
                        shutil.rmtree(entry, ignore_errors=True)
                        count += 1
                except OSError:
                    continue
            return count

        removed = await asyncio.to_thread(_scan_and_remove)
        if removed:
            logger.info("stale_temp_dirs_removed", extra={"count": removed})
        return removed
