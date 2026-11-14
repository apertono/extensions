"""FT-728 (Кн-1b, half 2): BitTorrent provides books to core per `contracts/extension-api.md`.

Dedicated `kind: books` app in BitTorrent package: search queries RuTracker (`POST /v1/book_candidates`,
FT-727), gets files and bytes from rqbit. Index here is mock HTTP server, rqbit — mock gateway:
real rqbit runs `test_bittorrent.py`. Guarded: contract responses, book id — torrent hash only,
"preparing" without waiting inside the call, single torrent parse per book, unknown id — 404, nothing extra in log.
"""

from __future__ import annotations

import logging
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
import uvicorn
from bittorrent_ext.books import create_books_app
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from fastapi.testclient import TestClient

HASH = "ab" * 20
OTHER = "cd" * 20
TITLE = "Толстой Лев - Война и мир [Иванов Иван, 2011, 128 kbps, MP3]"
FILES = [
    {"index": 0, "name": "Book/01 Глава первая.mp3", "length": 52428800},
    {"index": 1, "name": "Book/02 Глава вторая.mp3", "length": 41943040},
    {"index": 2, "name": "Book/cover.jpg", "length": 120000},
    {"index": 3, "name": "Book/empty.mp3", "length": 0},
]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextmanager
def _serve(app: Any) -> Iterator[str]:
    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "index did not start within 10 s"
        time.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


class Index:
    """Mock RuTracker: records queries, returns specified."""

    def __init__(
        self, items: list[dict[str, Any]] | None = None, status: int = 200
    ) -> None:
        self.items = items if items is not None else []
        self.status = status
        self.calls: list[dict[str, Any]] = []
        self.app = FastAPI()

        @self.app.post("/v1/book_candidates")
        async def candidates(request: Request) -> Response:
            self.calls.append(await request.json())
            if self.status != 200:
                return JSONResponse({"error": "unavailable"}, status_code=self.status)
            return JSONResponse({"items": self.items})


class Gateway:
    """Mock rqbit: file list by hash, torrent id 7, bytes — `abc`."""

    def __init__(self) -> None:
        self.files: dict[str, Any] = {HASH: FILES, OTHER: FILES}
        self.gate: threading.Event | None = None
        self.listed: list[str] = []
        self.ensured: list[tuple[str, str | None]] = []
        self.streams: list[tuple[Any, int, str, str | None]] = []
        self.stream_error: Exception | None = None
        self.lock = threading.Lock()

    def list_files(
        self, source: Any, *, peers: Any = None, timeout: float = 12.0
    ) -> list[dict[str, Any]]:
        text = source.decode() if isinstance(source, bytes) else str(source)
        with self.lock:
            self.listed.append(text)
        if self.gate is not None:
            assert self.gate.wait(10), "gateway was never released"
        info_hash = text.split("btih:", 1)[1][:40].lower()
        result = self.files.get(info_hash)
        if isinstance(result, Exception):
            raise result
        if result is None:
            raise RuntimeError("no such torrent")
        return [dict(item) for item in result]

    def ensure_source(
        self, locator: str, info_hash: str | None, **kwargs: Any
    ) -> dict[str, Any]:
        with self.lock:
            self.ensured.append((locator, info_hash))
        return {"id": 7, "info_hash": info_hash}

    def proxy_stream(
        self,
        torrent_id: Any,
        file_index: int,
        *,
        method: str,
        range_header: str | None,
        on_end: Any = None,
    ) -> Response:
        if self.stream_error is not None:
            raise self.stream_error
        self.streams.append((torrent_id, file_index, method, range_header))
        if on_end is not None:
            on_end(3, "complete")
        return Response(content=b"abc", status_code=206 if range_header else 200)


@pytest.fixture
def index() -> Index:
    return Index(
        [
            {
                "id": HASH,
                "title": TITLE,
                "size": 94371840,
                "language": None,
                "popularity": 12,
            },
            {
                "id": OTHER,
                "title": "Book two",
                "size": None,
                "language": "en",
                "popularity": None,
            },
        ]
    )


@pytest.fixture
def gateway() -> Gateway:
    return Gateway()


@contextmanager
def _client(
    index: Index, gateway: Gateway, wait_s: float = 2.0
) -> Iterator[TestClient]:
    with _serve(index.app) as url:
        app = create_books_app(index_url=url, gateway=gateway, wait_s=wait_s)
        with TestClient(app) as client:
            yield client


def _ready(client: TestClient, book_id: str = HASH) -> dict[str, Any]:
    deadline = time.monotonic() + 10
    while True:
        body = client.post("/v1/books/files", json={"id": book_id}).json()
        if body["state"] != "preparing":
            return body
        assert time.monotonic() < deadline, "book was never prepared"
        time.sleep(0.05)


# --- info and health ---------------------------------------------------------------------------------------


def test_info_says_books_without_features(index: Index, gateway: Gateway) -> None:
    with _client(index, gateway) as client:
        body = client.get("/v1/info").json()
    assert body["api"] == 1
    assert body["kind"] == "books"
    assert body["features"] == []
    assert isinstance(body["name"], str) and body["name"]
    assert isinstance(body["version"], str) and body["version"]


def test_health_ok(index: Index, gateway: Gateway) -> None:
    with _client(index, gateway) as client:
        response = client.get("/v1/health")
    assert response.status_code == 200
    assert response.json() == {"ok": True}


def test_no_music_endpoints(index: Index, gateway: Gateway) -> None:
    with _client(index, gateway) as client:
        assert (
            client.post(
                "/v1/find", json={"track": {"artist": "a", "title": "b"}}
            ).status_code
            == 404
        )
        assert client.post("/v1/prepare", json={"id": HASH}).status_code == 404


# --- search ------------------------------------------------------------------------------------------------


def test_find_asks_index_and_maps_items(index: Index, gateway: Gateway) -> None:
    with _client(index, gateway) as client:
        response = client.post(
            "/v1/books/find", json={"query": "война и мир", "limit": 5}
        )
    assert response.status_code == 200
    assert index.calls == [{"query": "война и мир", "limit": 5}]
    items = response.json()["items"]
    assert items == [
        {
            "id": HASH,
            "title": TITLE,
            "author": "",
            "narrator": "",
            "year": None,
            "size": 94371840,
            "language": None,
            "popularity": 12,
        },
        {
            "id": OTHER,
            "title": "Book two",
            "author": "",
            "narrator": "",
            "year": None,
            "size": None,
            "language": "en",
            "popularity": None,
        },
    ]


def test_find_default_limit_is_twenty(index: Index, gateway: Gateway) -> None:
    with _client(index, gateway) as client:
        client.post("/v1/books/find", json={"query": "война"})
    assert index.calls == [{"query": "война", "limit": 20}]


def test_find_id_is_lowercase_hash(gateway: Gateway) -> None:
    index = Index(
        [
            {
                "id": HASH.upper(),
                "title": "Книга",
                "size": 6000000,
                "language": "ru",
                "popularity": 3,
            }
        ]
    )
    with _client(index, gateway) as client:
        items = client.post("/v1/books/find", json={"query": "книга"}).json()["items"]
    assert [item["id"] for item in items] == [HASH]


@pytest.mark.parametrize(
    "bad",
    [
        {"id": "not-a-hash", "title": "Плохой номер"},
        {"id": "ab" * 19, "title": "Короткий хеш"},
        {"id": "zz" * 20, "title": "Не шестнадцатеричный"},
        {"id": HASH, "title": ""},
        {"id": HASH},
        {"title": "Без номера"},
        "строка вместо книги",
    ],
)
def test_find_drops_broken_items(gateway: Gateway, bad: Any) -> None:
    good = {
        "id": OTHER,
        "title": "Хорошая",
        "size": 6000000,
        "language": "ru",
        "popularity": 2,
    }
    index = Index([bad, good])
    with _client(index, gateway) as client:
        response = client.post("/v1/books/find", json={"query": "книга"})
    assert response.status_code == 200
    assert [item["id"] for item in response.json()["items"]] == [OTHER]


def test_find_cleans_bad_fields(gateway: Gateway) -> None:
    index = Index(
        [
            {
                "id": HASH,
                "title": "Книга",
                "size": -5,
                "language": "russian",
                "popularity": 0,
            },
            {
                "id": OTHER,
                "title": "Книга 2",
                "size": True,
                "language": "EN",
                "popularity": "12",
            },
        ]
    )
    with _client(index, gateway) as client:
        items = client.post("/v1/books/find", json={"query": "книга"}).json()["items"]
    for item in items:
        assert item["size"] is None
        assert item["language"] is None
        assert item["popularity"] is None


def test_find_keeps_at_most_limit(gateway: Gateway) -> None:
    many = [
        {
            "id": f"{n:040x}",
            "title": f"Книга {n}",
            "size": 6000000,
            "language": "ru",
            "popularity": 1,
        }
        for n in range(1, 9)
    ]
    index = Index(many)
    with _client(index, gateway) as client:
        items = client.post(
            "/v1/books/find", json={"query": "книга", "limit": 3}
        ).json()["items"]
    assert len(items) == 3
    assert [item["id"] for item in items] == [f"{n:040x}" for n in range(1, 4)]


def test_find_drops_duplicate_ids(gateway: Gateway) -> None:
    index = Index(
        [
            {
                "id": HASH,
                "title": "Первая",
                "size": 6000000,
                "language": "ru",
                "popularity": 5,
            },
            {
                "id": HASH,
                "title": "Повтор",
                "size": 6000000,
                "language": "ru",
                "popularity": 4,
            },
        ]
    )
    with _client(index, gateway) as client:
        items = client.post("/v1/books/find", json={"query": "книга"}).json()["items"]
    assert [item["title"] for item in items] == ["Первая"]


@pytest.mark.parametrize(
    "body",
    [
        {"query": "я"},
        {"query": "  "},
        {"query": "x" * 201},
        {"query": 42},
        {"limit": 5},
        {"query": "война", "limit": 0},
        {"query": "война", "limit": 51},
        {"query": "война", "limit": True},
        {"query": "война", "limit": "5"},
        ["война"],
    ],
)
def test_find_rejects_bad_request(index: Index, gateway: Gateway, body: Any) -> None:
    with _client(index, gateway) as client:
        response = client.post("/v1/books/find", json=body)
    assert response.status_code in (400, 422)
    assert index.calls == []


def test_find_rejects_non_json(index: Index, gateway: Gateway) -> None:
    with _client(index, gateway) as client:
        response = client.post(
            "/v1/books/find",
            content=b"{not json",
            headers={"content-type": "application/json"},
        )
    assert response.status_code in (400, 422)


def test_find_index_failure_is_503(gateway: Gateway) -> None:
    index = Index(status=503)
    with _client(index, gateway) as client:
        response = client.post("/v1/books/find", json={"query": "война"})
    assert response.status_code == 503
    assert response.json() == {"error": "unavailable"}


def test_find_index_down_is_503(gateway: Gateway) -> None:
    app = create_books_app(
        index_url=f"http://127.0.0.1:{_free_port()}", gateway=gateway, wait_s=2.0
    )
    with TestClient(app) as client:
        response = client.post("/v1/books/find", json={"query": "война"})
    assert response.status_code == 503
    assert response.json() == {"error": "unavailable"}


def test_find_index_garbage_is_503(gateway: Gateway) -> None:
    index = Index()
    index.items = "не список"  # type: ignore[assignment]
    with _client(index, gateway) as client:
        response = client.post("/v1/books/find", json={"query": "война"})
    assert response.status_code == 503


# --- book files ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("foreign", ["not-a-hash", "ab" * 19, "zz" * 20, ""])
def test_files_foreign_id_is_404(index: Index, gateway: Gateway, foreign: str) -> None:
    with _client(index, gateway) as client:
        response = client.post("/v1/books/files", json={"id": foreign})
    assert response.status_code == 404
    assert response.json() == {"error": "unknown_id"}
    assert gateway.listed == []


def test_files_ready_lists_every_file_with_size(index: Index, gateway: Gateway) -> None:
    with _client(index, gateway) as client:
        body = _ready(client)
    assert body["state"] == "ready"
    assert body["files"] == [
        {"index": 0, "name": "Book/01 Глава первая.mp3", "size": 52428800},
        {"index": 1, "name": "Book/02 Глава вторая.mp3", "size": 41943040},
        {"index": 2, "name": "Book/cover.jpg", "size": 120000},
    ]


def test_files_magnet_carries_only_the_hash(index: Index, gateway: Gateway) -> None:
    with _client(index, gateway) as client:
        _ready(client)
    assert gateway.listed
    for source in gateway.listed:
        assert source.startswith(f"magnet:?xt=urn:btih:{HASH}")
        assert "dn=" not in source
    assert gateway.ensured, "ready without added torrent: cannot serve bytes"
    locator, info_hash = gateway.ensured[0]
    assert locator.startswith(f"magnet:?xt=urn:btih:{HASH}")
    assert info_hash == HASH


def test_files_accepts_uppercase_id(index: Index, gateway: Gateway) -> None:
    with _client(index, gateway) as client:
        body = _ready(client, HASH.upper())
    assert body["state"] == "ready"


def test_files_no_audio_is_failed(index: Index, gateway: Gateway) -> None:
    gateway.files[HASH] = [{"index": 0, "name": "scan.pdf", "length": 900000}]
    with _client(index, gateway) as client:
        body = _ready(client)
    assert body["state"] == "failed"
    assert body["reason"] == "no_audio"
    assert body["files"] == []


@pytest.mark.parametrize(
    "name", ["a.MP3", "b.m4b", "c.m4a", "d.aac", "e.ogg", "f.opus", "g.flac"]
)
def test_files_any_contract_audio_counts(
    index: Index, gateway: Gateway, name: str
) -> None:
    gateway.files[HASH] = [{"index": 0, "name": name, "length": 900000}]
    with _client(index, gateway) as client:
        body = _ready(client)
    assert body["state"] == "ready"


def test_files_source_error_is_failed_unavailable(
    index: Index, gateway: Gateway
) -> None:
    gateway.files[HASH] = RuntimeError("peers gone")
    with _client(index, gateway) as client:
        body = _ready(client)
    assert body["state"] == "failed"
    assert body["reason"] == "unavailable"


def test_files_after_failure_asks_again(index: Index, gateway: Gateway) -> None:
    gateway.files[HASH] = RuntimeError("peers gone")
    with _client(index, gateway) as client:
        assert _ready(client)["state"] == "failed"
        gateway.files[HASH] = FILES
        assert _ready(client)["state"] == "ready"
    assert len(gateway.listed) == 2


def test_files_slow_source_is_preparing_then_ready(
    index: Index, gateway: Gateway
) -> None:
    gateway.gate = threading.Event()
    with _client(index, gateway, wait_s=0.2) as client:
        started = time.monotonic()
        body = client.post("/v1/books/files", json={"id": HASH}).json()
        assert time.monotonic() - started < 3, "call waits for torrent internally"
        assert body == {"state": "preparing", "files": []}
        assert (
            client.post("/v1/books/files", json={"id": HASH}).json()["state"]
            == "preparing"
        )
        gateway.gate.set()
        assert _ready(client)["state"] == "ready"
    assert len(gateway.listed) == 1, "repeated call parsed torrent a second time"


def test_files_parallel_calls_list_once(index: Index, gateway: Gateway) -> None:
    gateway.gate = threading.Event()
    with _client(index, gateway, wait_s=0.1) as client:
        threads = [
            threading.Thread(
                target=lambda: client.post("/v1/books/files", json={"id": HASH})
            )
            for _ in range(8)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        gateway.gate.set()
        assert _ready(client)["state"] == "ready"
    assert len(gateway.listed) == 1


def test_files_ready_is_idempotent(index: Index, gateway: Gateway) -> None:
    with _client(index, gateway) as client:
        first = _ready(client)
        second = client.post("/v1/books/files", json={"id": HASH}).json()
    assert first == second
    assert len(gateway.listed) == 1


def test_files_bad_body_is_400(index: Index, gateway: Gateway) -> None:
    with _client(index, gateway) as client:
        assert client.post("/v1/books/files", json={}).status_code in (400, 422)
        assert client.post("/v1/books/files", json={"id": 5}).status_code in (400, 422)


# --- bytes ------------------------------------------------------------------------------------------------


def test_file_unknown_book_is_404(index: Index, gateway: Gateway) -> None:
    with _client(index, gateway) as client:
        response = client.get(f"/v1/books/file/{HASH}/0")
    assert response.status_code == 404
    assert response.json() == {"error": "unknown_id"}
    assert gateway.streams == []


def test_file_foreign_id_is_404(index: Index, gateway: Gateway) -> None:
    with _client(index, gateway) as client:
        assert client.get("/v1/books/file/not-a-hash/0").status_code == 404


@pytest.mark.parametrize("bad", ["3", "4", "99", "-1", "x"])
def test_file_unknown_index_is_404(index: Index, gateway: Gateway, bad: str) -> None:
    with _client(index, gateway) as client:
        _ready(client)
        response = client.get(f"/v1/books/file/{HASH}/{bad}")
    assert response.status_code == 404
    assert gateway.streams == []


def test_file_streams_through_rqbit_with_range(index: Index, gateway: Gateway) -> None:
    with _client(index, gateway) as client:
        _ready(client)
        response = client.get(
            f"/v1/books/file/{HASH}/1", headers={"Range": "bytes=10-20"}
        )
    assert response.status_code == 206
    assert response.content == b"abc"
    assert gateway.streams == [(7, 1, "GET", "bytes=10-20")]


def test_file_without_range_is_200(index: Index, gateway: Gateway) -> None:
    with _client(index, gateway) as client:
        _ready(client)
        response = client.get(f"/v1/books/file/{HASH}/0")
    assert response.status_code == 200
    assert gateway.streams == [(7, 0, "GET", None)]


def test_file_source_error_is_503(index: Index, gateway: Gateway) -> None:
    gateway.stream_error = RuntimeError("rqbit gone")
    with _client(index, gateway) as client:
        _ready(client)
        response = client.get(f"/v1/books/file/{HASH}/0")
    assert response.status_code == 503
    assert response.json() == {"error": "unavailable"}


def test_file_while_preparing_is_404(index: Index, gateway: Gateway) -> None:
    gateway.gate = threading.Event()
    with _client(index, gateway, wait_s=0.1) as client:
        client.post("/v1/books/files", json={"id": HASH})
        started = time.monotonic()
        response = client.get(f"/v1/books/file/{HASH}/0")
        spent = time.monotonic() - started
        gateway.gate.set()
    assert response.status_code == 404
    assert spent < 3, "book bytes wait for torrent parsing instead of honest 404"


# --- failed -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("reason", ["no_audio", "stalled", "bad_audio"])
def test_failed_forgets_book(index: Index, gateway: Gateway, reason: str) -> None:
    with _client(index, gateway) as client:
        _ready(client)
        response = client.post("/v1/failed", json={"id": HASH, "reason": reason})
        assert response.status_code == 204
        assert client.get(f"/v1/books/file/{HASH}/0").status_code == 404
        assert _ready(client)["state"] == "ready"
    assert len(gateway.listed) == 2


def test_failed_unknown_book_is_404(index: Index, gateway: Gateway) -> None:
    with _client(index, gateway) as client:
        response = client.post("/v1/failed", json={"id": HASH, "reason": "stalled"})
    assert response.status_code == 404


def test_failed_bad_reason_is_400(index: Index, gateway: Gateway) -> None:
    with _client(index, gateway) as client:
        _ready(client)
        response = client.post("/v1/failed", json={"id": HASH, "reason": "boring"})
    assert response.status_code in (400, 422)


# --- log --------------------------------------------------------------------------------------------------


def test_log_has_no_query_title_hash_or_names(
    index: Index, gateway: Gateway, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    gateway.files[OTHER] = RuntimeError("peers gone")
    with _client(index, gateway) as client:
        client.post("/v1/books/find", json={"query": "секретный запрос"})
        _ready(client)
        _ready(client, OTHER)
        client.get(f"/v1/books/file/{HASH}/0", headers={"Range": "bytes=0-1"})
        client.post("/v1/failed", json={"id": HASH, "reason": "stalled"})
    # Only extension log: httpx test client lines with request path do not belong to it.
    text = "\n".join(
        r.getMessage() for r in caplog.records if r.name.startswith("bittorrent_ext")
    ).lower()
    assert text, "extension writes nothing at all — guard is empty"
    for secret in ("секретный", "толстой", "глава", "book/", HASH, OTHER, "btih"):
        assert secret.lower() not in text, secret


# Return 1 (blind Gemini 2): rqbit torrent id after restart belongs to another torrent,
# book byte headers — same as music, gateway failure after parsing is not 500.


def test_file_asks_rqbit_for_current_torrent(index: Index, gateway: Gateway) -> None:
    with _client(index, gateway) as client:
        _ready(client)
        gateway.ensure_source = lambda locator, info_hash, **kw: {"id": 42}  # type: ignore[method-assign]
        response = client.get(f"/v1/books/file/{HASH}/0")
    assert response.status_code == 200
    assert gateway.streams == [(42, 0, "GET", None)]


def test_file_rqbit_lost_is_503(index: Index, gateway: Gateway) -> None:
    with _client(index, gateway) as client:
        _ready(client)

        def lost(locator: str, info_hash: str | None, **kw: Any) -> dict[str, Any]:
            raise RuntimeError("rqbit down")

        gateway.ensure_source = lost  # type: ignore[method-assign]
        response = client.get(f"/v1/books/file/{HASH}/0")
    assert response.status_code == 503
    assert gateway.streams == []


def test_file_headers_are_audio_and_ranges(index: Index, gateway: Gateway) -> None:
    with _client(index, gateway) as client:
        _ready(client)
        response = client.get(f"/v1/books/file/{HASH}/0")
    assert response.headers["accept-ranges"] == "bytes"
    assert response.headers["content-type"].startswith("audio/")


def test_files_bad_rqbit_answer_is_failed_not_500(
    index: Index, gateway: Gateway
) -> None:
    gateway.ensure_source = lambda locator, info_hash, **kw: {}  # type: ignore[method-assign]
    with _client(index, gateway) as client:
        response = client.post("/v1/books/files", json={"id": HASH})
        deadline = time.monotonic() + 10
        while (
            response.json().get("state") == "preparing" and time.monotonic() < deadline
        ):
            time.sleep(0.05)
            response = client.post("/v1/books/files", json={"id": HASH})
    assert response.status_code == 200
    assert response.json()["state"] == "failed"
