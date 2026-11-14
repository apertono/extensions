"""BitTorrent audiobooks under `contracts/extension-api.md` ("Book endpoints", FT-728).

Separate `kind: books` app: search queries the RuTracker index
(`POST /v1/book_candidates`), retrieves file list and bytes from rqbit. Book ID
exposed externally is only the release hash.
"""

from __future__ import annotations

import logging
import re
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, StrictInt, StrictStr, field_validator

from bittorrent_ext.media import audio_type

logger = logging.getLogger("bittorrent_ext")

VERSION = "0.1.0"
INDEX_TIMEOUT_S = 8.0
AUDIO = {"mp3", "m4a", "m4b", "aac", "ogg", "opus", "flac"}
HASH_RE = re.compile(r"[0-9a-fA-F]{40}")
LANG_RE = re.compile(r"[a-z]{2}")
# How many books are parsed concurrently: a thread pool rather than a thread per call.
PARSE_WORKERS = 4


class FindBody(BaseModel):
    query: StrictStr
    limit: StrictInt = 20

    @field_validator("query")
    @classmethod
    def _query_len(cls, value: str) -> str:
        if not 2 <= len(value.strip()) or len(value) > 200:
            raise ValueError("query must be 2-200 characters")
        return value

    @field_validator("limit")
    @classmethod
    def _limit_range(cls, value: int) -> int:
        if not 1 <= value <= 50:
            raise ValueError("limit must be 1-50")
        return value


class IdBody(BaseModel):
    id: StrictStr


class FailedBody(BaseModel):
    id: StrictStr
    reason: StrictStr

    @field_validator("reason")
    @classmethod
    def _reason(cls, value: str) -> str:
        if value not in {"no_audio", "stalled", "bad_audio"}:
            raise ValueError("unknown reason")
        return value


def _unknown() -> JSONResponse:
    return JSONResponse({"error": "unknown_id"}, status_code=404)


def _unavailable() -> JSONResponse:
    return JSONResponse({"error": "unavailable"}, status_code=503)


def _number(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def _book_id(value: Any) -> str | None:
    if isinstance(value, str) and HASH_RE.fullmatch(value):
        return value.lower()
    return None


def _item(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    book_id = _book_id(raw.get("id"))
    title = raw.get("title")
    if book_id is None or not isinstance(title, str) or not title.strip():
        return None
    language = raw.get("language")
    return {
        "id": book_id,
        "title": title,
        "author": "",
        "narrator": "",
        "year": None,
        "size": _number(raw.get("size")),
        "language": language
        if isinstance(language, str) and LANG_RE.fullmatch(language)
        else None,
        "popularity": _number(raw.get("popularity")),
    }


def create_books_app(
    *,
    index_url: str,
    gateway: Any,
    wait_s: float = 2.0,
    peers: list[str] | None = None,
) -> FastAPI:
    base = index_url.rstrip("/")
    pool = ThreadPoolExecutor(max_workers=PARSE_WORKERS)
    lock = threading.Lock()
    jobs: dict[str, Future[dict[str, Any]]] = {}

    def locator(book_id: str) -> str:
        # The index knows the tracker addresses; a bare hash leaves the engine with DHT alone.
        try:
            response = httpx.post(
                f"{base}/v1/book_locator", json={"id": book_id}, timeout=INDEX_TIMEOUT_S
            )
            response.raise_for_status()
            link = response.json()["source_locator"]
            if isinstance(link, str) and link.startswith("magnet:?"):
                return link
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            logger.info("books locator failed: %s", type(exc).__name__)
        return f"magnet:?xt=urn:btih:{book_id}"

    def parse(book_id: str) -> dict[str, Any]:
        magnet = locator(book_id)
        try:
            listed = gateway.list_files(magnet, peers=peers)
            files = [
                {
                    "index": int(f["index"]),
                    "name": str(f["name"]),
                    "size": int(f["length"]),
                }
                for f in listed
                if int(f.get("length") or 0) > 0
            ]
            if not any(f["name"].rpartition(".")[2].casefold() in AUDIO for f in files):
                logger.info("books files failed: no_audio")
                return {"state": "failed", "reason": "no_audio", "files": []}
            gateway.ensure_source(magnet, book_id, peers=peers)["id"]
        except Exception as exc:  # noqa: BLE001
            logger.info("books files failed: %s", type(exc).__name__)
            return {"state": "failed", "reason": "unavailable", "files": []}
        return {"state": "ready", "files": files, "locator": magnet}

    app = FastAPI(title="Apertonodo BitTorrent books extension")

    @app.get("/v1/info")
    def info() -> dict[str, Any]:
        return {
            "api": 1,
            "name": "bittorrent-books",
            "version": VERSION,
            "kind": "books",
            "features": [],
        }

    @app.get("/v1/health")
    def health() -> dict[str, Any]:
        return {"ok": True}

    @app.post("/v1/books/find")
    def find(body: FindBody) -> Response:
        try:
            response = httpx.post(
                f"{base}/v1/book_candidates",
                json={"query": body.query, "limit": body.limit},
                timeout=INDEX_TIMEOUT_S,
            )
            items = (
                response.json().get("items") if response.status_code == 200 else None
            )
        except (httpx.HTTPError, ValueError, AttributeError) as exc:
            logger.info("books find failed: %s", type(exc).__name__)
            return _unavailable()
        if not isinstance(items, list):
            logger.info("books find failed: bad index answer")
            return _unavailable()
        result: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw in items:
            item = _item(raw)
            if item is None or item["id"] in seen:
                continue
            seen.add(item["id"])
            result.append(item)
        return JSONResponse({"items": result[: body.limit]})

    @app.post("/v1/books/files")
    def files(body: IdBody) -> Response:
        book_id = _book_id(body.id)
        if book_id is None:
            return _unknown()
        with lock:
            future = jobs.get(book_id)
            if future is None:
                future = jobs[book_id] = pool.submit(parse, book_id)
        try:
            result = future.result(timeout=wait_s)
        except FutureTimeout:
            return JSONResponse({"state": "preparing", "files": []})
        if result["state"] == "failed":
            with lock:
                if jobs.get(book_id) is future:
                    del jobs[book_id]
            return JSONResponse(
                {"state": "failed", "reason": result["reason"], "files": []}
            )
        return JSONResponse({"state": "ready", "files": result["files"]})

    @app.api_route("/v1/books/file/{book}/{index}", methods=["GET", "HEAD"])
    def file(book: str, index: str, request: Request) -> Response:
        book_id = _book_id(book)
        future = jobs.get(book_id) if book_id else None
        if future is None or not future.done() or future.exception() is not None:
            return _unknown()
        result = future.result()
        if result["state"] != "ready" or not (index.isascii() and index.isdigit()):
            return _unknown()
        number = int(index)
        names = {f["index"]: f["name"] for f in result["files"]}
        if number not in names:
            return _unknown()

        def ended(sent: int, reason: str) -> None:
            logger.info("books stream: %d bytes, %s", sent, reason)

        try:
            torrent = gateway.ensure_source(
                result["locator"], book_id, peers=peers
            )["id"]
            response = gateway.proxy_stream(
                torrent,
                number,
                method=request.method,
                range_header=request.headers.get("range"),
                on_end=ended,
            )
        except Exception as exc:  # noqa: BLE001
            logger.info("books stream failed: %s", type(exc).__name__)
            return _unavailable()
        response.headers["content-type"] = audio_type(names[number])
        response.headers["accept-ranges"] = "bytes"
        return response

    @app.post("/v1/failed", status_code=204)
    def failed(body: FailedBody) -> Response:
        book_id = _book_id(body.id)
        with lock:
            known = book_id is not None and book_id in jobs
            if known:
                del jobs[book_id]  # type: ignore[arg-type]
        if not known:
            return _unknown()
        logger.info("books reported failed: %s", body.reason)
        return Response(status_code=204)

    return app
