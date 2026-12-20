"""Size-capped LRU disk cache for photo thumbnails."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import threading
import time


class LRUDiskCache:
    """Thread-safe, size-capped LRU cache storing thumbnail bytes on disk."""

    def __init__(self, directory: Path, max_bytes: int) -> None:
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self._max_bytes = max(1, int(max_bytes))
        self._lock = threading.Lock()
        self._enforce_cap_locked()

    @property
    def max_bytes(self) -> int:
        with self._lock:
            return self._max_bytes

    def set_max_bytes(self, max_bytes: int) -> None:
        with self._lock:
            self._max_bytes = max(1, int(max_bytes))
            self._enforce_cap_locked()

    def _path_for(self, key: str) -> Path:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return self.directory / f"{digest}.bin"

    def get(self, key: str) -> bytes | None:
        path = self._path_for(key)
        with self._lock:
            if not path.is_file():
                return None
            try:
                data = path.read_bytes()
            except OSError:
                return None
            now = time.time()
            try:
                os.utime(path, (now, now))
            except OSError:
                pass
            return data

    def put(self, key: str, data: bytes) -> None:
        if not data:
            return
        with self._lock:
            if len(data) > self._max_bytes:
                return
            path = self._path_for(key)
            tmp = path.with_suffix(f".{threading.get_ident()}.tmp")
            try:
                tmp.write_bytes(data)
                os.replace(tmp, path)
                now = time.time()
                os.utime(path, (now, now))
            except OSError:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                return
            self._enforce_cap_locked()

    def current_size_bytes(self) -> int:
        with self._lock:
            total = 0
            for entry in self._iter_entries_locked():
                total += entry[1]
            return total

    def clear(self) -> None:
        with self._lock:
            try:
                for entry in os.scandir(self.directory):
                    if entry.is_file():
                        try:
                            os.unlink(entry.path)
                        except OSError:
                            pass
            except OSError:
                pass

    def _iter_entries_locked(self) -> list[tuple[float, int, str]]:
        """Return (mtime, size, path) for all committed cache files."""
        entries: list[tuple[float, int, str]] = []
        try:
            with os.scandir(self.directory) as it:
                for entry in it:
                    if not entry.name.endswith(".bin") or not entry.is_file():
                        continue
                    try:
                        st = entry.stat()
                    except OSError:
                        continue
                    entries.append((st.st_mtime, st.st_size, entry.path))
        except OSError:
            return []
        return entries

    def _enforce_cap_locked(self) -> None:
        entries = self._iter_entries_locked()
        total = sum(size for _, size, _ in entries)
        if total <= self._max_bytes:
            return
        # Evict oldest mtime first until strictly under cap.
        entries.sort(key=lambda item: item[0])
        for _, size, entry_path in entries:
            if total <= self._max_bytes:
                break
            try:
                os.unlink(entry_path)
                total -= size
            except OSError:
                pass
