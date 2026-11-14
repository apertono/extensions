"""ID -> release and pins: a single SQLite file in `data_dir` (not the core database)."""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Any

_COLUMNS = (
    "id", "info_hash", "hint_index", "file_index", "locator", "torrent", "artist", "title",
    "fmt", "size", "quality", "verified", "pinned",
)


class Store:
    def __init__(self, data_dir: Path) -> None:
        data_dir.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(data_dir / "files.sqlite3", check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock, self._db:
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS files ("
                "id TEXT PRIMARY KEY, info_hash TEXT, hint_index INTEGER, file_index INTEGER, "
                "locator TEXT, torrent BLOB, artist TEXT, title TEXT, fmt TEXT, size INTEGER, "
                "quality TEXT, verified INTEGER NOT NULL DEFAULT 0, pinned INTEGER NOT NULL DEFAULT 0)"
            )
            self._db.execute("CREATE INDEX IF NOT EXISTS files_hash ON files (info_hash)")
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS played ("
                "info_hash TEXT PRIMARY KEY, played_at REAL NOT NULL)"
            )

    def get(self, file_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()
        return dict(row) if row else None

    def add(self, record: dict[str, Any]) -> None:
        """New record; an already known ID is not overwritten (file, verification, and pin remain)."""
        values = {name: record.get(name) for name in _COLUMNS}
        values["verified"] = values["verified"] or 0
        values["pinned"] = values["pinned"] or 0
        with self._lock, self._db:
            self._db.execute(
                f"INSERT OR IGNORE INTO files ({', '.join(_COLUMNS)}) "  # noqa: S608
                f"VALUES ({', '.join('?' for _ in _COLUMNS)})",
                tuple(values[name] for name in _COLUMNS),
            )

    def update(self, file_id: str, **fields: Any) -> None:
        names = [name for name in fields if name in _COLUMNS and name != "id"]
        if not names:
            return
        with self._lock, self._db:
            self._db.execute(
                f"UPDATE files SET {', '.join(f'{name} = ?' for name in names)} WHERE id = ?",  # noqa: S608
                (*(fields[name] for name in names), file_id),
            )

    def pinned_hash(self, info_hash: str) -> bool:
        with self._lock:
            row = self._db.execute(
                "SELECT 1 FROM files WHERE info_hash = ? AND pinned = 1 LIMIT 1", (info_hash,)
            ).fetchone()
        return row is not None

    def pinned_hashes(self) -> set[str]:
        with self._lock:
            rows = self._db.execute("SELECT DISTINCT info_hash FROM files WHERE pinned = 1").fetchall()
        return {str(row["info_hash"]).casefold() for row in rows if row["info_hash"]}

    def played(self, info_hash: str, when: float) -> None:
        h = str(info_hash or "").casefold()
        if not h:
            return
        when_float = float(when)
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO played (info_hash, played_at) VALUES (?, ?) "
                "ON CONFLICT(info_hash) DO UPDATE SET played_at = MAX(played.played_at, excluded.played_at)",
                (h, when_float),
            )

    def played_at(self) -> dict[str, float]:
        with self._lock:
            rows = self._db.execute("SELECT info_hash, played_at FROM played").fetchall()
        return {str(row["info_hash"]).casefold(): float(row["played_at"]) for row in rows}

