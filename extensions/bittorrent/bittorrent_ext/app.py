"""BitTorrent extension under `contracts/extension-api.md` (FT-613, P8)."""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import shutil
import threading
import time
from collections.abc import AsyncIterator
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from bittorrent_ext.adapters import sanitize_magnet
from bittorrent_ext.canonical import normalize_text
from bittorrent_ext.cover import fetch_cover
from bittorrent_ext.engine import AcquireFailed, Engine
from bittorrent_ext.evict import choose
from bittorrent_ext.matching import analog, hires
from bittorrent_ext.media import audio_type
from bittorrent_ext.rqbit import RqbitGateway, magnet_info_hash
from bittorrent_ext.swarm import snapshot

logger = logging.getLogger("bittorrent_ext")

VERSION = "0.1.0"
GB = 1_000_000_000
SWEEP_INTERVAL_S = 600.0
# Considered playing if prepared or listened to less than an hour ago (core `TOUCH_PROTECT_S`).
TOUCH_PROTECT_S = 3600.0


def _env_float(name: str, default: float) -> float:
    val = os.environ.get(name)
    if val is None or not val.strip():
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default

# How long prepare waits for readiness before answering "preparing" (core polls it on its own).
PREPARE_WAIT_S = 8.0
# How long files/{id} waits for the file start if not prepared yet (contract: up to 30 s).
FILES_WAIT_S = 30.0
FORMATS = {"mp3": "mp3", "flac": "flac", "ogg": "ogg", "opus": "opus", "m4a": "m4a", "aac": "m4a", "mp4": "m4a", "wav": "wav"}
LOSSLESS = {"flac", "wav"}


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
    file_version: str | None = None


class UnquarantineBody(BaseModel):
    id: str
    file_version: str | None = None


class PinBody(BaseModel):
    id: str
    pinned: bool


class CoverBody(BaseModel):
    artist: str
    title: str


def _unknown() -> JSONResponse:
    return JSONResponse({"error": "unknown_id"}, status_code=404)


def _unavailable() -> JSONResponse:
    return JSONResponse({"error": "unavailable"}, status_code=503)


def _format_hint(hit: dict[str, Any]) -> str:
    hint = str(hit.get("codec_hint") or "").casefold()
    if hint in FORMATS:
        return FORMATS[hint]
    text = f"{hit.get('title') or ''} {hit.get('file_path') or ''}".casefold()
    return "flac" if "flac" in text else "mp3"


def _quality(hit: dict[str, Any], fmt: str) -> str:
    if analog(hit):
        return "analog"
    if hires(hit):
        return "hires"
    return "lossless" if fmt in LOSSLESS else "lossy"


def _track_key(track: dict[str, Any]) -> str:
    return f"{normalize_text(str(track['artist']))}|{normalize_text(str(track['title']))}"


def create_app(
    *,
    rqbit_url: str,
    adapters: list[Any],
    data_dir: Path,
    peer: str | None = None,
    output_dir: Path | None = None,
    storage_limit_bytes: int | None = None,
    storage_min_free_bytes: int | None = None,
    sweep_interval_s: float | None = None,
    index_urls: list[str] | None = None,
) -> FastAPI:
    from bittorrent_ext.index_catalog import install_index_catalog
    from bittorrent_ext.store import Store, make_file_version

    if storage_limit_bytes is None:
        storage_limit_bytes = int(_env_float("STORAGE_LIMIT_GB", 300.0) * GB)
    if storage_min_free_bytes is None:
        storage_min_free_bytes = int(_env_float("STORAGE_MIN_FREE_GB", 20.0) * GB)
    if sweep_interval_s is None:
        sweep_interval_s = _env_float("SWEEP_INTERVAL_S", SWEEP_INTERVAL_S)

    data_dir = Path(data_dir)
    store = Store(data_dir)
    gateway = RqbitGateway(rqbit_url)
    ready: dict[str, str] = {}  # ID -> file_version (info_hash:file_index): prepared in this process
    ready_lock = threading.Lock()
    prepared_at: dict[str, float] = {}  # info_hash -> when prepared (monotonic): protection against eviction

    def _ready_hash(value: str) -> str:
        return value.rsplit(":", 1)[0].casefold() if ":" in value else value.casefold()

    def _is_ready_for(file_id: str, record: dict[str, Any]) -> bool:
        fv = make_file_version(record.get("info_hash"), record.get("file_index"))
        return fv is not None and ready.get(file_id) == fv

    def prepared(info_hash: str, when: float) -> None:
        if info_hash:
            prepared_at[info_hash.casefold()] = when
    swarms: dict[str, dict[str, Any]] = {}  # ID -> swarm at readiness (response `stats` block)
    delivered: set[str] = set()  # IDs whose snapshot has already been sent in the `ready` response
    raw_locators: dict[str, str] = {}  # ID -> indexer URL: contains key, does not go to disk
    jobs: dict[str, Future[tuple[str, str | None]]] = {}
    lock = threading.Lock()
    counter = iter(range(1, 1 << 62))
    pool = ThreadPoolExecutor(max_workers=8)

    def in_use(info_hash: str) -> bool:
        target = info_hash.casefold()
        with ready_lock:
            active = any(_ready_hash(value) == target for value in ready.values())
        return active or store.pinned_hash(info_hash)

    engine = Engine(
        gateway,
        adapters,
        output_dir or Path(os.environ.get("RQBIT_OUTPUT") or data_dir / "rqbit"),
        peer,
        in_use=in_use,
    )

    streams: dict[str, int] = {}  # info_hash -> how many streams are currently being served
    streams_lock = threading.Lock()
    sweep_lock = threading.Lock()

    def stream_started(info_hash: str) -> None:
        with streams_lock:
            streams[info_hash] = streams.get(info_hash, 0) + 1

    def stream_ended(info_hash: str) -> None:
        with streams_lock:
            left = streams.get(info_hash, 0) - 1
            if left > 0:
                streams[info_hash] = left
            else:
                streams.pop(info_hash, None)

    def sweep() -> list[dict[str, Any]]:
        """Single eviction pass. Two passes do not run concurrently: second waits for first and sees its result."""
        with sweep_lock:
            return _sweep_once()

    def _sweep_once() -> list[dict[str, Any]]:
        dest = engine.output_dir
        dest.mkdir(parents=True, exist_ok=True)
        try:
            free_bytes = shutil.disk_usage(dest).free
        except OSError:
            free_bytes = 0
        rqbit = engine.gateway
        torrents = rqbit.list_torrents()
        played = store.played_at()
        pinned = store.pinned_hashes()
        mono, wall = time.monotonic(), time.time()
        live = {h for h, at in prepared_at.items() if mono - at < TOUCH_PROTECT_S}
        live |= {h for h, at in played.items() if wall - at < TOUCH_PROTECT_S}
        with streams_lock:
            live |= set(streams)
        chosen = choose(
            torrents,
            played=played,
            pinned=pinned,
            live=live,
            limit_bytes=app.state.storage_limit_bytes,
            min_free_bytes=app.state.storage_min_free_bytes,
            free_bytes=free_bytes,
        )
        for torrent in chosen:
            rqbit.delete(torrent["id"])
            gone = str(torrent.get("info_hash") or "").casefold()
            prepared_at.pop(gone, None)
            # ID is "not ready" again: subsequent Play will re-download the release instead of answering "ready" from memory.
            with ready_lock:
                for file_id in [key for key, value in ready.items() if _ready_hash(value) == gone]:
                    ready.pop(file_id, None)
        if chosen:
            freed_bytes = sum(int((t.get("stats") or {}).get("progress_bytes") or 0) for t in chosen)
            logger.info("sweep: evicted %d torrents, %d MB", len(chosen), freed_bytes // 1_000_000)
        return chosen

    def _sweep_safely() -> None:
        try:
            app.state.sweep()
        except Exception as exc:  # noqa: BLE001
            logger.warning("sweep failed: %s", type(exc).__name__)

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        # Scheduler lives with the server, not with create_app: tests without lifespan do not get a thread.
        stop = threading.Event()
        thread: threading.Thread | None = None
        if sweep_interval_s is not None and sweep_interval_s > 0:

            def _sweep_worker() -> None:
                while not stop.wait(sweep_interval_s):
                    _sweep_safely()

            thread = threading.Thread(target=_sweep_worker, name="bittorrent-evict-sweep", daemon=True)
            thread.start()
        _app.state.stop_sweep = stop
        _app.state.sweep_thread = thread
        try:
            yield
        finally:
            stop.set()

    app = FastAPI(title="Apertonodo BitTorrent extension", lifespan=lifespan)
    if index_urls:
        install_index_catalog(app, index_urls)
    app.state.store = store
    app.state.engine = engine
    app.state.ready = ready
    app.state.ready_lock = ready_lock
    app.state.storage_limit_bytes = storage_limit_bytes
    app.state.storage_min_free_bytes = storage_min_free_bytes
    app.state.sweep = sweep
    app.state.prepared = prepared
    app.state.sweep_safely = _sweep_safely
    app.state.stop_sweep = None
    app.state.sweep_thread = None

    def keys_of(record: dict[str, Any]) -> list[str | None]:
        return [raw_locators.get(record["id"]), record.get("locator"), record.get("info_hash")]

    def swarm_of(info_hash: str, file_index: Any, file_size: Any, torrent_id: Any = None) -> dict[str, Any] | None:
        """Swarm snapshot by release ID or its info_hash; any rqbit failure yields `None`."""
        try:
            if torrent_id is None:
                found = gateway._existing(info_hash) if info_hash else None
                torrent_id = found["id"] if found else None
            if torrent_id is None or file_index is None:
                return None
            return snapshot(gateway.stats(torrent_id), file_index=int(file_index), file_size=int(file_size or 0))
        except Exception:  # noqa: BLE001
            return None

    def job(file_id: str) -> tuple[str, str | None]:
        record = store.get(file_id)
        if record is None:
            return "failed", "not_found"
        if store.is_record_bad(record):
            return "failed", "unavailable"
        if record.get("info_hash"):
            # Being prepared right now: release is already in rqbit, do not hand it to eviction.
            prepared(str(record["info_hash"]), time.monotonic())
        track = {"artist": record["artist"], "title": record["title"]}
        before = swarm_of(str(record.get("info_hash") or ""), record.get("file_index"), record.get("size"))
        cached = bool(before and before["have_pct"] == 100)
        candidate = engine.candidate_for(record, track, raw_locators.get(file_id))
        ref = f"prepare {next(counter)}"
        started = time.monotonic()
        try:
            extra, _ = engine.acquire_any(track, [candidate], started + engine.playback_budget_s, ref)
        except AcquireFailed as exc:
            logger.info("%s: failed: %s", ref, exc.reason)
            return "failed", exc.reason
        except Exception as exc:  # noqa: BLE001
            logger.warning("%s: failed: %s", ref, type(exc).__name__)
            return "failed", "unavailable"
        name = str(extra.get("file_name") or "")
        suffix = name.rsplit(".", 1)[-1].casefold() if "." in name else ""
        fmt = FORMATS.get(suffix, record.get("fmt") or "mp3")
        info_hash = str(extra.get("info_hash") or record.get("info_hash") or "").casefold()
        file_index = int(extra["file_index"])
        fields: dict[str, Any] = {
            "verified": 1 if extra.get("verified") else 0,
            "fmt": fmt,
            "size": int(extra.get("file_size") or 0) or record.get("size"),
            "quality": "lossless" if fmt in LOSSLESS and record.get("quality") == "lossy" else record.get("quality"),
        }
        if extra.get("source_locator"):
            fields["locator"] = extra["source_locator"]
        now = swarm_of(info_hash, file_index, fields["size"], extra.get("rqbit_id")) or {}
        with ready_lock:
            fv = make_file_version(info_hash, file_index)
            if fv is None or not store.commit_prepared(file_id, info_hash=info_hash, file_index=file_index, **fields):
                ready.pop(file_id, None)
                return "failed", "unavailable"
            ready[file_id] = fv
            prepared(info_hash, time.monotonic())
            delivered.discard(file_id)
            swarms[file_id] = {**now, "via": "cache" if cached else extra.get("via")}
        return "ready", None

    def ready_answer(record: dict[str, Any]) -> JSONResponse:
        """`ready` with swarm: first response after preparation carries its snapshot, later ones — fresh if file is complete."""
        file_id = record["id"]
        answer: dict[str, Any] = {"state": "ready", "format": record["fmt"], "size": record["size"]}
        fv = make_file_version(record.get("info_hash"), record.get("file_index"))
        if fv:
            answer["file_version"] = fv
        if file_id in delivered:
            fresh = swarm_of(str(record.get("info_hash") or ""), record.get("file_index"), record.get("size"))
            if fresh and fresh["have_pct"] == 100:
                swarms[file_id] = {**fresh, "via": "cache"}
        delivered.add(file_id)
        if swarms.get(file_id):
            answer["stats"] = swarms[file_id]
        return JSONResponse(answer)

    def run(file_id: str, seconds: float) -> tuple[str, str | None]:
        """ID preparation: one per ID, other calls wait for it."""
        with lock:
            future = jobs.get(file_id)
            if future is None:
                future = jobs[file_id] = pool.submit(job, file_id)
        try:
            result = future.result(timeout=seconds)
        except TimeoutError:
            return "preparing", None
        with lock:
            if jobs.get(file_id) is future:
                del jobs[file_id]
        return result

    @app.get("/v1/info")
    def info() -> dict[str, Any]:
        # The list of what can be played comes from the indexes; Torznab alone has none.
        features = ["catalog", "has", "pins", "cover"] if index_urls else ["pins", "cover"]
        return {"api": 1, "name": "bittorrent", "version": VERSION, "kind": "music", "features": features}

    @app.get("/v1/health")
    def health() -> Response:
        try:
            httpx.get(f"{gateway.base_url}/", timeout=2).raise_for_status()
        except httpx.HTTPError:
            return JSONResponse({"ok": False, "reason": "engine"}, status_code=503)
        return JSONResponse({"ok": True})

    @app.post("/v1/find")
    def find(body: FindBody) -> dict[str, Any]:
        track = body.track.model_dump(exclude_none=True)
        try:
            hits = engine.select_source(track)
        except Exception as exc:  # noqa: BLE001
            logger.warning("find failed: %s", type(exc).__name__)
            hits = []
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for hit in hits:
            locator = hit.get("source_locator") or None
            payload = hit.get("torrent") if isinstance(hit.get("torrent"), (bytes, bytearray)) else None
            if not (locator or payload):
                continue
            info_hash = str(hit.get("info_hash") or (magnet_info_hash(locator) if locator else "") or "").casefold()
            source = info_hash or hashlib.sha256(str(locator).encode()).hexdigest()
            hint = int(hit.get("file_index") or 0)
            # ID is opaque: no release hash in it. Song is included because the file within
            # the release is chosen by it (album serves different files to different songs).
            file_id = hashlib.sha256(f"{source}:{hint}:{_track_key(track)}".encode()).hexdigest()[:32]
            if file_id in seen:
                continue
            seen.add(file_id)
            existing = store.get(file_id)
            if existing is not None:
                if store.is_record_bad(existing) or (
                    existing.get("file_index") is None and store.is_bad_file(info_hash, hint)
                ):
                    continue
            elif store.is_bad_file(info_hash, hint):
                continue
            fmt = _format_hint(hit)
            store.add(
                {
                    "id": file_id,
                    "info_hash": info_hash,
                    "hint_index": hint,
                    "locator": (sanitize_magnet(locator) if locator.startswith("magnet:") else None) if locator else None,
                    "torrent": bytes(payload) if payload else None,
                    "artist": track["artist"],
                    "title": track["title"],
                    "fmt": fmt,
                    "size": None,
                    "quality": _quality(hit, fmt),
                }
            )
            if locator:
                raw_locators[file_id] = str(locator)
            record = store.get(file_id) or {}
            if store.is_record_bad(record):
                continue
            confidence = float(hit.get("confidence") or 0.0)
            if any(engine.recently_failed(key) for key in keys_of({"id": file_id, **record})):
                confidence *= 0.5
            items.append(
                {
                    "id": file_id,
                    "confidence": round(confidence, 4),
                    "format": record.get("fmt") or fmt,
                    "size": record.get("size"),
                    "quality": record.get("quality") or "lossy",
                }
            )
        items.sort(key=lambda item: item["confidence"], reverse=True)
        return {"items": items[: body.limit]}

    @app.post("/v1/prepare")
    def prepare(body: IdBody) -> Response:
        with ready_lock:
            record = store.get(body.id)
            if record is None:
                return _unknown()
            if store.is_record_bad(record):
                ready.pop(body.id, None)
                return JSONResponse({"state": "failed", "reason": "unavailable"})
            already_ready = _is_ready_for(body.id, record)
        if already_ready:
            return ready_answer(record)
        state, reason = run(body.id, PREPARE_WAIT_S)
        if state == "preparing":
            return JSONResponse({"state": "preparing"})
        if state == "failed":
            return JSONResponse({"state": "failed", "reason": reason})
        with ready_lock:
            fresh = store.get(body.id)
            if fresh is None:
                ready.pop(body.id, None)
                return _unknown()
            if store.is_record_bad(fresh):
                ready.pop(body.id, None)
                return JSONResponse({"state": "failed", "reason": "unavailable"})
            if not _is_ready_for(body.id, fresh):
                return JSONResponse({"state": "failed", "reason": "unavailable"})
        return ready_answer(fresh)

    @app.api_route("/v1/files/{file_id}", methods=["GET", "HEAD"])
    def files(file_id: str, request: Request) -> Response:
        with ready_lock:
            record = store.get(file_id)
            if record is None:
                return _unknown()
            if store.is_record_bad(record):
                ready.pop(file_id, None)
                return JSONResponse({"error": "gone"}, status_code=410)
            is_ready = _is_ready_for(file_id, record)
        if not is_ready:
            state, _ = run(file_id, FILES_WAIT_S)
            with ready_lock:
                record = store.get(file_id)
                if record is None:
                    return _unknown()
                if store.is_record_bad(record):
                    ready.pop(file_id, None)
                    return JSONResponse({"error": "gone"}, status_code=410)
                if state != "ready" or not _is_ready_for(file_id, record):
                    return _unavailable()
        torrent_id = engine.current_torrent_id(record)
        if torrent_id is None:
            return _unavailable()
        ref = f"stream {next(counter)}"
        playing = str(record.get("info_hash") or "").casefold() if request.method == "GET" else ""
        if playing:
            stream_started(playing)

        def ended(sent: int, reason: str) -> None:
            if playing:
                stream_ended(playing)
            logger.info("%s: %d bytes, %s", ref, sent, reason)

        try:
            response = engine.gateway.proxy_stream(
                torrent_id,
                int(record["file_index"]),
                method=request.method,
                range_header=request.headers.get("range"),
                on_end=ended,
            )
        except Exception as exc:  # noqa: BLE001
            if playing:
                stream_ended(playing)
            logger.info("%s: source unavailable: %s", ref, type(exc).__name__)
            return _unavailable()
        if request.method == "GET" and record.get("info_hash"):
            store.played(str(record["info_hash"]), time.time())
        response.headers["content-type"] = audio_type(f"x.{record['fmt']}")
        response.headers["accept-ranges"] = "bytes"
        fv = make_file_version(record.get("info_hash"), record.get("file_index"))
        if fv:
            response.headers["X-Apertono-File-Version"] = fv
        return response

    @app.post("/v1/failed", status_code=204)
    def failed(body: FailedBody) -> Response:
        if body.reason == "confirmed_decode_failure":
            with ready_lock:
                if body.file_version is None and store.get(body.id) is None:
                    return _unknown()
                matched = store.mark_corrupt(
                    body.id, body.reason, time.time(), file_version=body.file_version
                )
                if matched is not None:
                    ready.pop(body.id, None)
                    engine.mark_failed(*keys_of(matched))
            logger.info("reported failed: %s", body.reason)
            return Response(status_code=204)
        with ready_lock:
            record = store.get(body.id)
            if record is None:
                return _unknown()
            engine.mark_failed(*keys_of(record))
            ready.pop(body.id, None)
            store.update(body.id, verified=0)
        logger.info("reported failed: %s", body.reason)
        return Response(status_code=204)

    @app.post("/v1/unquarantine", status_code=204)
    def unquarantine(body: UnquarantineBody) -> Response:
        with ready_lock:
            store.clear_bad(body.id, file_version=body.file_version)
        return Response(status_code=204)

    @app.post("/v1/pins", status_code=204)
    def pins(body: PinBody) -> Response:
        if store.get(body.id) is None:
            return _unknown()
        store.update(body.id, pinned=1 if body.pinned else 0)
        return Response(status_code=204)

    @app.post("/v1/cover")
    def cover(body: CoverBody) -> Response:
        if not (body.artist and body.artist.strip() and body.title and body.title.strip()):
            return JSONResponse({"error": "bad_request"}, status_code=400)
        try:
            result = fetch_cover(engine, body.artist.strip(), body.title.strip(), in_use=in_use)
        except Exception:  # noqa: BLE001
            return _unavailable()
        if result is None:
            return JSONResponse({"error": "not_found"}, status_code=404)
        blob, media_type = result
        return Response(content=blob, media_type=media_type)

    return app
