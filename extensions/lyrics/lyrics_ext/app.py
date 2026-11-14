"""Apertonodo lyrics extension from LRCLIB (FT-620, contracts/lyrics-api.md)."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator

# Silence httpx and httpcore logging: they log the full request URL,
# and the URL contains the song title (docs/logs.md, FT-620).
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

logger = logging.getLogger("lyrics_ext")


def _normalize_str(val: str | None) -> str:
    if not val:
        return ""
    return " ".join(val.strip().split()).lower()


def _normalize_key(
    artist: str,
    title: str,
    album: str | None,
    duration_s: int | None,
) -> str:
    norm_artist = _normalize_str(artist)
    norm_title = _normalize_str(title)
    norm_album = _normalize_str(album)
    dur_str = str(duration_s) if duration_s is not None else ""
    return f"{norm_artist}\x00{norm_title}\x00{norm_album}\x00{dur_str}"


def _parse_retry_after(header_val: str | None) -> int:
    if not header_val:
        return 60
    try:
        val = int(header_val.strip())
        return max(1, val)
    except ValueError:
        return 60


class Storage:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "lyrics.sqlite"
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS lyrics_cache (
                    cache_key TEXT PRIMARY KEY,
                    found INTEGER NOT NULL,
                    instrumental INTEGER NOT NULL,
                    plain TEXT,
                    synced TEXT,
                    expires_at REAL
                )
                """
            )

    def get(self, cache_key: str, current_time: float) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT found, instrumental, plain, synced, expires_at FROM lyrics_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
            if row is None:
                return None
            found = bool(row["found"])
            if found:
                return {
                    "found": True,
                    "instrumental": bool(row["instrumental"]),
                    "plain": row["plain"],
                    "synced": row["synced"],
                }
            expires_at = row["expires_at"]
            if expires_at is not None and current_time >= expires_at:
                return None
            return {"found": False}

    def put_found(
        self,
        cache_key: str,
        instrumental: bool,
        plain: str | None,
        synced: str | None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO lyrics_cache (cache_key, found, instrumental, plain, synced, expires_at)
                VALUES (?, 1, ?, ?, ?, NULL)
                """,
                (cache_key, 1 if instrumental else 0, plain, synced),
            )

    def put_not_found(self, cache_key: str, current_time: float) -> None:
        expires_at = current_time + 7 * 86400.0
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO lyrics_cache (cache_key, found, instrumental, plain, synced, expires_at)
                VALUES (?, 0, 0, NULL, NULL, ?)
                """,
                (cache_key, expires_at),
            )


class LrclibGateway:
    def __init__(
        self,
        base_url: str,
        user_agent: str,
        timeout_s: float = 5.0,
        min_gap_s: float = 0.2,
        proxy: str | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.user_agent = user_agent
        self.timeout_s = timeout_s
        self.min_gap_s = min_gap_s
        self.proxy = proxy
        self._lock: asyncio.Lock | None = None
        self._last_request_time = -1000.0
        self._blocked_until = 0.0

    def _get_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def is_blocked(self, current_time: float) -> bool:
        return current_time < self._blocked_until

    def block_until(self, until: float) -> None:
        self._blocked_until = max(self._blocked_until, until)

    async def get(self, path: str, params: dict[str, str]) -> httpx.Response:
        lock = self._get_lock()
        async with lock:
            if self.min_gap_s > 0:
                elapsed = time.monotonic() - self._last_request_time
                wait_time = self.min_gap_s - elapsed
                if wait_time > 0:
                    await asyncio.sleep(wait_time)
            try:
                async with httpx.AsyncClient(
                    proxy=self.proxy,
                    timeout=self.timeout_s,
                    headers={"User-Agent": self.user_agent},
                ) as client:
                    return await client.get(f"{self.base_url}{path}", params=params)
            finally:
                self._last_request_time = time.monotonic()


class LyricsRequest(BaseModel):
    artist: str
    title: str
    album: str | None = None
    duration_s: int | None = Field(default=None, ge=1, le=3600)

    @field_validator("artist", "title")
    @classmethod
    def validate_non_empty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("must not be empty")
        return v


def create_app(
    *,
    lrclib_url: str,
    data_dir: Path,
    user_agent: str,
    timeout_s: float = 5.0,
    min_gap_s: float = 0.2,
    clock: Callable[[], float] = time.time,
    proxy: str | None = None,
) -> FastAPI:
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    storage = Storage(Path(data_dir))
    gateway = LrclibGateway(
        base_url=lrclib_url,
        user_agent=user_agent,
        timeout_s=timeout_s,
        min_gap_s=min_gap_s,
        proxy=proxy,
    )

    app = FastAPI(title="Apertonodo Lyrics Extension")

    @app.get("/v1/info")
    def info() -> dict[str, Any]:
        return {
            "api": 1,
            "name": "lyrics",
            "version": "0.1.0",
            "kind": "info",
            "features": ["lyrics"],
        }

    @app.get("/v1/health")
    def health() -> dict[str, Any]:
        return {"ok": True}

    @app.post("/v1/lyrics")
    async def get_lyrics(body: LyricsRequest) -> JSONResponse:
        cache_key = _normalize_key(body.artist, body.title, body.album, body.duration_s)
        now = clock()

        # 1. Check cache
        cached = storage.get(cache_key, current_time=now)
        if cached is not None:
            logger.info("lyrics hit")
            return JSONResponse(cached)

        # 2. If LRCLIB asked to wait (429/503), do not go there
        if gateway.is_blocked(now):
            logger.warning("lyrics unavailable")
            return JSONResponse({"error": "unavailable"}, status_code=503)

        # 3. Choose request to LRCLIB
        use_get = bool(
            body.album and body.album.strip() and body.duration_s is not None
        )
        if use_get:
            path = "/api/get"
            params = {
                "artist_name": body.artist,
                "track_name": body.title,
                "album_name": body.album or "",
                "duration": str(body.duration_s),
            }
        else:
            path = "/api/search"
            params = {
                "artist_name": body.artist,
                "track_name": body.title,
            }

        try:
            resp = await gateway.get(path, params)
        except (httpx.TimeoutException, httpx.RequestError):
            logger.warning("lyrics unavailable")
            return JSONResponse({"error": "unavailable"}, status_code=503)

        # Handle 429 and 503 with Retry-After
        if resp.status_code in (429, 503):
            wait_s = _parse_retry_after(resp.headers.get("retry-after"))
            gateway.block_until(clock() + wait_s)
            logger.info("lyrics wait %ds", wait_s)
            logger.warning("lyrics unavailable")
            return JSONResponse({"error": "unavailable"}, status_code=503)

        if resp.status_code >= 500:
            logger.warning("lyrics unavailable")
            return JSONResponse({"error": "unavailable"}, status_code=503)

        if use_get:
            if resp.status_code == 404:
                storage.put_not_found(cache_key, clock())
                logger.info("lyrics not_found")
                return JSONResponse({"found": False})
            if resp.status_code != 200:
                logger.warning("lyrics unavailable")
                return JSONResponse({"error": "unavailable"}, status_code=503)

            try:
                data = resp.json()
            except ValueError:
                logger.warning("lyrics unavailable")
                return JSONResponse({"error": "unavailable"}, status_code=503)

            if not isinstance(data, dict):
                storage.put_not_found(cache_key, clock())
                logger.info("lyrics not_found")
                return JSONResponse({"found": False})

            if data.get("instrumental") is True:
                storage.put_found(cache_key, instrumental=True, plain=None, synced=None)
                logger.info("lyrics found")
                return JSONResponse(
                    {
                        "found": True,
                        "instrumental": True,
                        "plain": None,
                        "synced": None,
                    }
                )

            plain = data.get("plainLyrics")
            synced = data.get("syncedLyrics")
            if plain or synced:
                storage.put_found(
                    cache_key, instrumental=False, plain=plain, synced=synced
                )
                logger.info("lyrics found")
                return JSONResponse(
                    {
                        "found": True,
                        "instrumental": False,
                        "plain": plain,
                        "synced": synced,
                    }
                )

            storage.put_not_found(cache_key, clock())
            logger.info("lyrics not_found")
            return JSONResponse({"found": False})

        else:
            # /api/search
            if resp.status_code == 404:
                storage.put_not_found(cache_key, clock())
                logger.info("lyrics not_found")
                return JSONResponse({"found": False})
            if resp.status_code != 200:
                logger.warning("lyrics unavailable")
                return JSONResponse({"error": "unavailable"}, status_code=503)

            try:
                items = resp.json()
            except ValueError:
                logger.warning("lyrics unavailable")
                return JSONResponse({"error": "unavailable"}, status_code=503)

            if not isinstance(items, list):
                items = []

            for item in items:
                if not isinstance(item, dict):
                    continue
                if body.duration_s is not None:
                    raw_dur = item.get("duration")
                    if raw_dur is None:
                        continue
                    try:
                        if abs(float(raw_dur) - body.duration_s) > 2.0:
                            continue
                    except (ValueError, TypeError):
                        continue

                if item.get("instrumental") is True:
                    storage.put_found(
                        cache_key, instrumental=True, plain=None, synced=None
                    )
                    logger.info("lyrics found")
                    return JSONResponse(
                        {
                            "found": True,
                            "instrumental": True,
                            "plain": None,
                            "synced": None,
                        }
                    )

                plain = item.get("plainLyrics")
                synced = item.get("syncedLyrics")
                if plain or synced:
                    storage.put_found(
                        cache_key, instrumental=False, plain=plain, synced=synced
                    )
                    logger.info("lyrics found")
                    return JSONResponse(
                        {
                            "found": True,
                            "instrumental": False,
                            "plain": plain,
                            "synced": synced,
                        }
                    )

            storage.put_not_found(cache_key, clock())
            logger.info("lyrics not_found")
            return JSONResponse({"found": False})

    return app
