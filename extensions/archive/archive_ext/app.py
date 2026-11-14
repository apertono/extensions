"""Apertonodo Internet Archive music extension (FT-614, P10, contracts/extension-api.md)."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import sqlite3
import unicodedata
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

logger = logging.getLogger("archive_ext")

# Disallow URL output in logs to preserve privacy (docs/logs.md)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

MIME_TYPES = {
    "flac": "audio/flac",
    "mp3": "audio/mpeg",
    "ogg": "audio/ogg",
    "opus": "audio/ogg",
    "m4a": "audio/mp4",
    "wav": "audio/wav",
}

STOPWORDS = frozenset({"the", "a", "an", "song", "track"})


@dataclass(frozen=True)
class StoredItem:
    id: str
    identifier: str
    filename: str
    format: str
    size: int | None
    quality: str


class Storage:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "index.sqlite3"
        self._init_db()

    def _get_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._get_conn() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS items (
                    id TEXT PRIMARY KEY,
                    identifier TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    format TEXT NOT NULL,
                    size INTEGER,
                    quality TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS failed_items (
                    id TEXT PRIMARY KEY
                )
                """
            )

    def save_item(self, item: StoredItem) -> None:
        with self._get_conn() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO items (id, identifier, filename, format, size, quality)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (item.id, item.identifier, item.filename, item.format, item.size, item.quality),
            )

    def get_item(self, item_id: str) -> StoredItem | None:
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT id, identifier, filename, format, size, quality FROM items WHERE id = ?",
                (item_id,),
            ).fetchone()
            if row is None:
                return None
            return StoredItem(
                id=row["id"],
                identifier=row["identifier"],
                filename=row["filename"],
                format=row["format"],
                size=row["size"],
                quality=row["quality"],
            )

    def add_failed(self, item_id: str) -> None:
        with self._get_conn() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO failed_items (id) VALUES (?)",
                (item_id,),
            )

    def is_failed(self, item_id: str) -> bool:
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT 1 FROM failed_items WHERE id = ?",
                (item_id,),
            ).fetchone()
            return row is not None


class Track(BaseModel):
    artist: str
    title: str
    id: str | None = None
    album: str | None = None
    duration_ms: int | None = None
    recording_mbid: str | None = None


class FindBody(BaseModel):
    track: Track
    limit: int = Field(default=4, ge=1, le=10)


class IdBody(BaseModel):
    id: str


class FailedBody(BaseModel):
    id: str
    reason: str


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    text = text.replace("ё", "е")
    text = re.sub(r"['’`]", "", text)
    text = re.sub(r"[^\w\s]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _tokens(text: str) -> set[str]:
    raw = set(_normalize(text).split())
    filtered = raw - STOPWORDS
    return filtered if filtered else raw


def _match_score(want: str, have: str) -> float:
    norm_w = _normalize(want)
    norm_h = _normalize(have)
    if not norm_w or not norm_h:
        return 0.0
    if norm_w == norm_h:
        return 1.0
    tokens_w = _tokens(want)
    tokens_h = _tokens(have)
    if not tokens_w or not tokens_h:
        return 0.0
    inter = len(tokens_w & tokens_h)
    if inter == 0:
        return 0.0
    containment = inter / len(tokens_w)
    jaccard = inter / len(tokens_w | tokens_h)
    return 0.5 * containment + 0.5 * jaccard


def parse_format(raw_format: str, filename: str) -> tuple[str, str] | None:
    rf = raw_format.strip().lower()
    suffix = Path(filename).suffix.lower()
    if rf == "flac" or suffix == ".flac":
        return ("flac", "lossless")
    if "mp3" in rf or suffix == ".mp3":
        return ("mp3", "lossy")
    if "ogg" in rf or "vorbis" in rf or suffix == ".ogg":
        return ("ogg", "lossy")
    if "opus" in rf or suffix == ".opus":
        return ("opus", "lossy")
    if "wav" in rf or suffix == ".wav":
        return ("wav", "lossless")
    if "m4a" in rf or suffix == ".m4a":
        return ("m4a", "lossy")
    return None


def parse_duration_seconds(raw_length: Any) -> float | None:
    if raw_length is None:
        return None
    if isinstance(raw_length, (int, float)):
        return float(raw_length)
    s = str(raw_length).strip()
    if not s:
        return None
    if ":" in s:
        parts = s.split(":")
        try:
            if len(parts) == 2:
                return float(parts[0]) * 60.0 + float(parts[1])
            elif len(parts) == 3:
                return float(parts[0]) * 3600.0 + float(parts[1]) * 60.0 + float(parts[2])
        except ValueError:
            return None
    try:
        return float(s)
    except ValueError:
        return None


def create_app(*, archive_url: str, data_dir: Path) -> FastAPI:
    archive_url = archive_url.rstrip("/")
    storage = Storage(data_dir)

    app = FastAPI(title="Apertonodo Internet Archive Extension")
    app.state.storage = storage

    @app.get("/v1/info")
    def info() -> dict[str, Any]:
        return {
            "api": 1,
            "name": "archive",
            "version": "0.1.0",
            "kind": "music",
            "features": [],
        }

    @app.get("/v1/health")
    def health() -> dict[str, Any]:
        return {"ok": True}

    @app.post("/v1/find")
    async def find(body: FindBody) -> dict[str, Any]:
        artist = body.track.artist.strip()
        title = body.track.title.strip()
        query_str = f"{artist} {title} mediatype:(audio OR etree)"

        docs: list[dict[str, Any]] = []
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                resp = await client.get(
                    f"{archive_url}/advancedsearch.php",
                    params=[
                        ("q", query_str),
                        ("fl[]", "identifier"),
                        ("rows", "20"),
                        ("output", "json"),
                    ],
                )
                if resp.status_code == 200:
                    data = resp.json()
                    docs = data.get("response", {}).get("docs", [])
        except Exception:
            logger.warning("archive search failed")
            return {"items": []}

        if not docs:
            return {"items": []}

        identifiers = [d["identifier"] for d in docs if isinstance(d, dict) and "identifier" in d][:20]

        async def fetch_meta(client: httpx.AsyncClient, ident: str) -> tuple[str, dict[str, Any] | None]:
            try:
                r = await client.get(f"{archive_url}/metadata/{ident}")
                if r.status_code == 200:
                    return (ident, r.json())
            except Exception:
                pass
            return (ident, None)

        meta_results: list[tuple[str, dict[str, Any] | None]] = []
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                tasks = [fetch_meta(client, ident) for ident in identifiers]
                meta_results = await asyncio.gather(*tasks)
        except Exception:
            logger.warning("archive metadata batch failed")

        candidates = []
        for ident, item_data in meta_results:
            if not item_data:
                continue
            metadata = item_data.get("metadata", {})
            files = item_data.get("files", [])

            licenseurl = metadata.get("licenseurl")
            collections = metadata.get("collection", [])
            if isinstance(collections, str):
                collections = [collections]
            is_etree = any(str(c).lower() == "etree" for c in collections) or metadata.get("mediatype") == "etree"
            is_licensed = bool(licenseurl and str(licenseurl).strip()) or is_etree
            if not is_licensed:
                continue

            rec_creator = str(metadata.get("creator") or "")

            for f in files:
                if not isinstance(f, dict):
                    continue
                filename = str(f.get("name") or "")
                fmt_info = parse_format(str(f.get("format") or ""), filename)
                if fmt_info is None:
                    continue
                fmt, quality = fmt_info

                raw_size = f.get("size")
                size: int | None = None
                if raw_size is not None:
                    try:
                        size = int(raw_size)
                    except ValueError:
                        pass

                raw_key = f"{ident}/{filename}"
                file_id = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:32]

                file_creator = str(f.get("creator") or "") or rec_creator
                file_title = str(f.get("title") or "")
                file_stem = Path(filename).stem
                clean_stem = re.sub(r"^\d+[\s._-]+", "", file_stem)

                score_artist = _match_score(artist, file_creator)
                score_title = _match_score(title, file_title)
                stem_score = max(_match_score(title, file_stem), _match_score(title, clean_stem))
                score_title = max(score_title, stem_score)

                if score_title < 0.25:
                    continue

                if score_artist < 0.75 or score_title < 0.75:
                    confidence = round(score_artist * score_title * 0.70, 3)
                elif score_artist == 1.0 and score_title == 1.0:
                    confidence = 0.95
                else:
                    confidence = round(0.75 + 0.18 * score_artist * score_title, 3)

                # FLAC/lossless ranked higher than MP3/lossy of the same song
                if quality != "lossless":
                    confidence = max(0.0, round(confidence - 0.05, 3))

                # Length further than +-10% from duration_ms -> below 0.75
                file_len_s = parse_duration_seconds(f.get("length"))
                if body.track.duration_ms and file_len_s is not None and body.track.duration_ms > 0:
                    track_s = body.track.duration_ms / 1000.0
                    diff = abs(file_len_s - track_s)
                    if diff > 0.10 * track_s:
                        confidence = min(confidence, 0.65)

                # Different artist -> below 0.75
                if score_artist < 0.75:
                    confidence = min(confidence, 0.65)

                # Failure memory
                if storage.is_failed(file_id):
                    confidence = round(confidence / 2, 3)

                if confidence <= 0.0:
                    continue

                stored = StoredItem(
                    id=file_id,
                    identifier=ident,
                    filename=filename,
                    format=fmt,
                    size=size,
                    quality=quality,
                )
                storage.save_item(stored)

                candidates.append({
                    "id": file_id,
                    "confidence": confidence,
                    "format": fmt,
                    "size": size,
                    "quality": quality,
                })

        candidates.sort(
            key=lambda item: (item["confidence"], 1 if item["quality"] == "lossless" else 0),
            reverse=True,
        )
        return {"items": candidates[: body.limit]}

    @app.post("/v1/prepare")
    async def prepare(body: IdBody) -> Response:
        stored = storage.get_item(body.id)
        if stored is None:
            return JSONResponse({"error": "unknown_id"}, status_code=404)

        download_url = f"{archive_url}/download/{stored.identifier}/{stored.filename}"
        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=10.0) as client:
                resp = await client.head(download_url)
                if resp.status_code == 200:
                    size = stored.size
                    if "content-length" in resp.headers:
                        try:
                            size = int(resp.headers["content-length"])
                        except ValueError:
                            pass
                    return JSONResponse({
                        "state": "ready",
                        "format": stored.format,
                        "size": size,
                    })
                elif resp.status_code == 404:
                    return JSONResponse({
                        "state": "failed",
                        "reason": "not_found",
                    })
                else:
                    return JSONResponse({
                        "state": "failed",
                        "reason": "unavailable",
                    })
        except Exception:
            return JSONResponse({
                "state": "failed",
                "reason": "unavailable",
            })

    @app.get("/v1/files/{file_id}")
    async def get_file(file_id: str, request: Request) -> Response:
        stored = storage.get_item(file_id)
        if stored is None:
            return JSONResponse({"error": "unknown_id"}, status_code=404)

        download_url = f"{archive_url}/download/{stored.identifier}/{stored.filename}"
        headers: dict[str, str] = {}
        range_header = request.headers.get("range")
        if range_header:
            headers["Range"] = range_header

        client = httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(30.0, connect=5.0))
        try:
            req = client.build_request("GET", download_url, headers=headers)
            upstream = await client.send(req, stream=True)
        except Exception:
            await client.aclose()
            return Response(status_code=503)

        if upstream.status_code == 503:
            await upstream.aclose()
            await client.aclose()
            return Response(status_code=503)

        if upstream.status_code == 404:
            await upstream.aclose()
            await client.aclose()
            return Response(status_code=404)

        if upstream.status_code == 416:
            content_range = upstream.headers.get("content-range", "*")
            await upstream.aclose()
            await client.aclose()
            return Response(status_code=416, headers={"Content-Range": content_range})

        media_type = MIME_TYPES.get(stored.format, "audio/mpeg")
        resp_headers: dict[str, str] = {
            "Accept-Ranges": "bytes",
            "Cache-Control": "no-store",
        }
        if "content-range" in upstream.headers:
            resp_headers["Content-Range"] = upstream.headers["content-range"]
        if "content-length" in upstream.headers:
            resp_headers["Content-Length"] = upstream.headers["content-length"]

        async def body_stream() -> AsyncIterator[bytes]:
            try:
                async for chunk in upstream.aiter_bytes():
                    yield chunk
            finally:
                await upstream.aclose()
                await client.aclose()

        return StreamingResponse(
            body_stream(),
            status_code=upstream.status_code,
            media_type=media_type,
            headers=resp_headers,
        )

    @app.post("/v1/failed", status_code=204)
    def report_failed(body: FailedBody) -> Response:
        storage.add_failed(body.id)
        return Response(status_code=204)

    return app
