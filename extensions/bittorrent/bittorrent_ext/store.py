"""ID -> release and pins: a single SQLite file in `data_dir` (not the core database)."""

from __future__ import annotations

import contextlib
import sqlite3
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

_COLUMNS = (
    "id", "info_hash", "hint_index", "file_index", "locator", "torrent", "artist", "title",
    "fmt", "size", "quality", "verified", "pinned", "bad", "bad_file_index",
)


def make_file_version(info_hash: str | None, file_index: int | None) -> str | None:
    h = str(info_hash or "").strip().casefold()
    if not h or file_index is None:
        return None
    return f"{h}:{int(file_index)}"


def parse_file_version(file_version: str | None) -> tuple[str, int] | None:
    if not file_version or ":" not in file_version:
        return None
    raw_hash, raw_idx = file_version.rsplit(":", 1)
    h = raw_hash.strip().casefold()
    if not h:
        return None
    try:
        idx = int(raw_idx)
    except (TypeError, ValueError):
        return None
    if idx < 0:
        return None
    return h, idx


class Store:
    def __init__(self, data_dir: Path) -> None:
        data_dir.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(
            data_dir / "files.sqlite3", timeout=10.0, isolation_level=None, check_same_thread=False
        )
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock, self._tx():
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS files ("
                "id TEXT PRIMARY KEY, info_hash TEXT, hint_index INTEGER, file_index INTEGER, "
                "locator TEXT, torrent BLOB, artist TEXT, title TEXT, fmt TEXT, size INTEGER, "
                "quality TEXT, verified INTEGER NOT NULL DEFAULT 0, pinned INTEGER NOT NULL DEFAULT 0, "
                "bad INTEGER NOT NULL DEFAULT 0, bad_file_index INTEGER)"
            )
            existing = {str(row["name"]) for row in self._db.execute("PRAGMA table_info(files)").fetchall()}
            if "bad" not in existing:
                self._db.execute("ALTER TABLE files ADD COLUMN bad INTEGER NOT NULL DEFAULT 0")
            if "bad_file_index" not in existing:
                self._db.execute("ALTER TABLE files ADD COLUMN bad_file_index INTEGER")
            self._db.execute("CREATE INDEX IF NOT EXISTS files_hash ON files (info_hash)")
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS played ("
                "info_hash TEXT PRIMARY KEY, played_at REAL NOT NULL)"
            )
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS bad_files ("
                "info_hash TEXT NOT NULL, file_index INTEGER NOT NULL, "
                "reason TEXT NOT NULL, marked_at REAL NOT NULL, "
                "PRIMARY KEY (info_hash, file_index))"
            )

    @contextlib.contextmanager
    def _tx(self) -> Iterator[None]:
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise
        else:
            if self._db.in_transaction:
                self._db.execute("COMMIT")

    def get(self, file_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()
        return dict(row) if row else None

    def add(self, record: dict[str, Any]) -> None:
        """New record; an already known ID is not overwritten (file, verification, and pin remain)."""
        values = {name: record.get(name) for name in _COLUMNS}
        values["verified"] = values["verified"] or 0
        values["pinned"] = values["pinned"] or 0
        values["bad"] = values["bad"] or 0
        with self._lock, self._tx():
            self._db.execute(
                f"INSERT OR IGNORE INTO files ({', '.join(_COLUMNS)}) "  # noqa: S608
                f"VALUES ({', '.join('?' for _ in _COLUMNS)})",
                tuple(values[name] for name in _COLUMNS),
            )

    def update(self, file_id: str, **fields: Any) -> None:
        names = [name for name in fields if name in _COLUMNS and name != "id"]
        if not names:
            return
        with self._lock, self._tx():
            self._db.execute(
                f"UPDATE files SET {', '.join(f'{name} = ?' for name in names)} WHERE id = ?",  # noqa: S608
                (*(fields[name] for name in names), file_id),
            )

    def is_bad_file(self, info_hash: str | None, file_index: int | None) -> bool:
        h = str(info_hash or "").strip().casefold()
        if not h or file_index is None:
            return False
        try:
            idx = int(file_index)
        except (TypeError, ValueError):
            return False
        with self._lock:
            row = self._db.execute(
                "SELECT 1 FROM bad_files WHERE info_hash = ? AND file_index = ? LIMIT 1",
                (h, idx),
            ).fetchone()
        return row is not None

    def is_record_bad(self, record: dict[str, Any]) -> bool:
        if int(record.get("bad") or 0) == 1:
            return True
        return self.is_bad_file(record.get("info_hash"), record.get("file_index"))

    def mark_corrupt(
        self, file_id: str, reason: str, when: float, *, file_version: str | None = None
    ) -> dict[str, Any] | None:
        parsed = parse_file_version(file_version) if file_version is not None else None
        if file_version is not None and parsed is None:
            return None
        when_float = float(when)
        with self._lock, self._tx():
            row = self._db.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()
            if parsed is not None:
                target_hash, target_idx = parsed
                self._db.execute(
                    "INSERT INTO bad_files (info_hash, file_index, reason, marked_at) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(info_hash, file_index) DO UPDATE SET "
                    "reason = excluded.reason, marked_at = excluded.marked_at",
                    (target_hash, target_idx, reason, when_float),
                )
                if row is None:
                    return None
                row_hash = str(row["info_hash"] or "").casefold()
                row_idx = int(row["file_index"]) if row["file_index"] is not None else None
                if row_hash != target_hash or row_idx != target_idx:
                    return None
                self._db.execute(
                    "UPDATE files SET bad = 1, verified = 0, bad_file_index = ? WHERE id = ?",
                    (target_idx, file_id),
                )
                updated = self._db.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()
                return dict(updated) if updated else None
            if row is None:
                return None
            row_hash = str(row["info_hash"] or "").casefold()
            row_idx = int(row["file_index"]) if row["file_index"] is not None else None
            if row_hash and row_idx is not None:
                self._db.execute(
                    "INSERT INTO bad_files (info_hash, file_index, reason, marked_at) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(info_hash, file_index) DO UPDATE SET "
                    "reason = excluded.reason, marked_at = excluded.marked_at",
                    (row_hash, row_idx, reason, when_float),
                )
            self._db.execute(
                "UPDATE files SET bad = 1, verified = 0, bad_file_index = ? WHERE id = ?",
                (row_idx, file_id),
            )
            updated = self._db.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()
            return dict(updated) if updated else None

    def commit_prepared(self, file_id: str, *, info_hash: str, file_index: int, **fields: Any) -> bool:
        h = str(info_hash or "").casefold()
        idx = int(file_index)
        update_fields = {
            name: fields[name]
            for name in fields
            if name in _COLUMNS and name not in {"id", "bad", "bad_file_index"}
        }
        update_fields["info_hash"] = h
        update_fields["file_index"] = idx
        names = list(update_fields)
        with self._lock, self._tx():
            row = self._db.execute("SELECT bad FROM files WHERE id = ?", (file_id,)).fetchone()
            if row is None or int(row["bad"] or 0) != 0:
                return False
            bad_row = self._db.execute(
                "SELECT 1 FROM bad_files WHERE info_hash = ? AND file_index = ? LIMIT 1",
                (h, idx),
            ).fetchone()
            if bad_row is not None:
                return False
            cursor = self._db.execute(
                f"UPDATE files SET {', '.join(f'{name} = ?' for name in names)} WHERE id = ? AND bad = 0",  # noqa: S608
                (*(update_fields[name] for name in names), file_id),
            )
            return cursor.rowcount > 0

    def clear_bad(self, file_id: str, *, file_version: str | None = None) -> None:
        parsed = parse_file_version(file_version) if file_version is not None else None
        if file_version is not None and parsed is None:
            return
        with self._lock, self._tx():
            row = self._db.execute(
                "SELECT info_hash, file_index, bad_file_index FROM files WHERE id = ?", (file_id,)
            ).fetchone()
            if parsed is not None:
                target_hash, target_idx = parsed
                self._db.execute(
                    "DELETE FROM bad_files WHERE info_hash = ? AND file_index = ?",
                    (target_hash, target_idx),
                )
                if row is not None:
                    row_hash = str(row["info_hash"] or "").casefold()
                    row_bad_idx = int(row["bad_file_index"]) if row["bad_file_index"] is not None else None
                    row_idx = int(row["file_index"]) if row["file_index"] is not None else None
                    if row_hash == target_hash and target_idx in {row_bad_idx, row_idx}:
                        self._db.execute(
                            "UPDATE files SET bad = 0, bad_file_index = NULL WHERE id = ?", (file_id,)
                        )
                return
            if row is None:
                return
            row_hash = str(row["info_hash"] or "").casefold()
            target_idx = (
                int(row["bad_file_index"])
                if row["bad_file_index"] is not None
                else (int(row["file_index"]) if row["file_index"] is not None else None)
            )
            if row_hash and target_idx is not None:
                self._db.execute(
                    "DELETE FROM bad_files WHERE info_hash = ? AND file_index = ?",
                    (row_hash, target_idx),
                )
            self._db.execute("UPDATE files SET bad = 0, bad_file_index = NULL WHERE id = ?", (file_id,))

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
        with self._lock, self._tx():
            self._db.execute(
                "INSERT INTO played (info_hash, played_at) VALUES (?, ?) "
                "ON CONFLICT(info_hash) DO UPDATE SET played_at = MAX(played.played_at, excluded.played_at)",
                (h, when_float),
            )

    def played_at(self) -> dict[str, float]:
        with self._lock:
            rows = self._db.execute("SELECT info_hash, played_at FROM played").fetchall()
        return {str(row["info_hash"]).casefold(): float(row["played_at"]) for row in rows}

