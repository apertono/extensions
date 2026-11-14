"""Apertonodo folder music extension (FT-590, P8, contracts/extension-api.md)."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field
from tinytag import TinyTag

logger = logging.getLogger("folder_ext")

AUDIO_EXTENSIONS = {
    ".mp3": "mp3",
    ".flac": "flac",
    ".ogg": "ogg",
    ".opus": "opus",
    ".m4a": "m4a",
    ".wav": "wav",
}

AUDIO_MIME_TYPES = {
    ".mp3": "audio/mpeg",
    ".flac": "audio/flac",
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
    ".m4a": "audio/mp4",
    ".wav": "audio/wav",
}


@dataclass(frozen=True)
class AudioFile:
    id: str
    path: Path
    rel_path: str
    artist: str
    title: str
    album: str | None
    format: str
    size: int
    quality: str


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


class PinBody(BaseModel):
    id: str
    pinned: bool


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    text = text.replace("ё", "е")
    text = re.sub(r"['’`]", "", text)
    text = re.sub(r"[^\w\s]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _match_score(want: str, have: str) -> float:
    norm_w = _normalize(want)
    norm_h = _normalize(have)
    if not norm_w or not norm_h:
        return 0.0
    if norm_w == norm_h:
        return 1.0
    tokens_w = set(norm_w.split())
    tokens_h = set(norm_h.split())
    if not tokens_w or not tokens_h:
        return 0.0
    inter = len(tokens_w & tokens_h)
    if inter == 0:
        return 0.0
    containment = inter / len(tokens_w)
    jaccard = inter / len(tokens_w | tokens_h)
    return 0.5 * containment + 0.5 * jaccard


def _scan_folder(music_dir: Path) -> dict[str, AudioFile]:
    files: dict[str, AudioFile] = {}
    if not music_dir.exists():
        return files

    music_dir = music_dir.resolve()
    for root, dirs, filenames in os.walk(music_dir):
        # Recursively, except hidden folders (name starts with a dot)
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for fname in filenames:
            if fname.startswith("."):
                continue
            path = Path(root) / fname
            suffix = path.suffix.lower()
            if suffix not in AUDIO_EXTENSIONS:
                continue
            if not path.is_file():
                continue

            rel_path = path.relative_to(music_dir).as_posix()
            file_id = hashlib.sha256(rel_path.encode("utf-8")).hexdigest()[:32]

            artist: str | None = None
            title: str | None = None
            album: str | None = None

            try:
                tag = TinyTag.get(path)
                if tag.artist and tag.artist.strip():
                    artist = tag.artist.strip()
                if tag.title and tag.title.strip():
                    title = tag.title.strip()
                if tag.album and tag.album.strip():
                    album = tag.album.strip()
            except Exception:
                pass

            if not (artist and title):
                stem = path.stem
                if " - " in stem:
                    p_artist, _, p_title = stem.partition(" - ")
                    p_artist = p_artist.strip()
                    p_title = p_title.strip()
                    if p_artist and p_title:
                        artist = artist or p_artist
                        title = title or p_title

            if not (artist and title):
                continue

            fmt = AUDIO_EXTENSIONS[suffix]
            quality = "lossless" if fmt in ("flac", "wav") else "lossy"
            try:
                size = path.stat().st_size
            except OSError:
                continue

            files[file_id] = AudioFile(
                id=file_id,
                path=path,
                rel_path=rel_path,
                artist=artist,
                title=title,
                album=album,
                format=fmt,
                size=size,
                quality=quality,
            )

    return files


def create_app(music_dir: Path) -> FastAPI:
    files = _scan_folder(music_dir)
    failed: set[str] = set()
    pins: set[str] = set()

    # Logs only with counters (docs/logs.md)
    logger.info("indexed files: %d", len(files))

    app = FastAPI(title="Apertonodo Folder Extension")
    app.state.files = files
    app.state.failed = failed
    app.state.pins = pins

    @app.get("/v1/info")
    def info() -> dict[str, Any]:
        return {
            "api": 1,
            "name": "folder",
            "version": "0.1.0",
            "kind": "music",
            "features": ["catalog", "pins"],
        }

    @app.get("/v1/health")
    def health() -> dict[str, Any]:
        return {"ok": True}

    @app.post("/v1/find")
    def find(body: FindBody) -> dict[str, Any]:
        items = []
        for file_id, entry in files.items():
            score_a = _match_score(body.track.artist, entry.artist)
            score_t = _match_score(body.track.title, entry.title)

            if score_a == 0.0 or score_t == 0.0:
                continue

            if score_a < 0.75 or score_t < 0.75:
                confidence = round(score_a * score_t * 0.70, 3)
            elif score_a == 1.0 and score_t == 1.0:
                confidence = 0.95
            else:
                confidence = round(0.75 + 0.18 * score_a * score_t, 3)

            if file_id in failed:
                confidence = round(confidence / 2, 3)

            if confidence <= 0.0:
                continue

            items.append({
                "id": file_id,
                "confidence": confidence,
                "format": entry.format,
                "size": entry.size,
                "quality": entry.quality,
            })

        items.sort(key=lambda item: item["confidence"], reverse=True)
        return {"items": items[: body.limit]}

    @app.post("/v1/prepare")
    def prepare(body: IdBody) -> Response:
        entry = files.get(body.id)
        if entry is None or not entry.path.is_file():
            return JSONResponse({"error": "unknown_id"}, status_code=404)
        return JSONResponse({
            "state": "ready",
            "format": entry.format,
            "size": entry.size,
        })

    @app.get("/v1/files/{file_id}")
    def get_file(file_id: str, request: Request) -> Response:
        del request
        entry = files.get(file_id)
        if entry is None or not entry.path.is_file():
            return JSONResponse({"error": "unknown_id"}, status_code=404)
        media_type = AUDIO_MIME_TYPES.get(entry.path.suffix.lower(), "audio/mpeg")
        headers = {
            "Accept-Ranges": "bytes",
            "Cache-Control": "no-store",
        }
        return FileResponse(entry.path, media_type=media_type, headers=headers)

    @app.post("/v1/failed", status_code=204)
    def report_failed(body: FailedBody) -> Response:
        failed.add(body.id)
        return Response(status_code=204)

    @app.post("/v1/pins", status_code=204)
    def pin(body: PinBody) -> Response:
        if body.pinned:
            pins.add(body.id)
        else:
            pins.discard(body.id)
        return Response(status_code=204)

    @app.get("/v1/catalog")
    def catalog() -> Response:
        lines = []
        for entry in files.values():
            item: dict[str, Any] = {
                "artist": entry.artist,
                "title": entry.title,
                "popularity": 1,
            }
            if entry.album:
                item["album"] = entry.album
            lines.append(json.dumps(item, ensure_ascii=False))
        body = "\n".join(lines) + ("\n" if lines else "")
        return Response(body, media_type="application/x-ndjson")

    return app
