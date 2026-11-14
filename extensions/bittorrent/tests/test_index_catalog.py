"""FT-751 (FT-594b, part 2): BitTorrent provides catalog export and "has", gluing indexes.

Contract — `contracts/index-api.md`, FT-748 section: export is streamed, indexes in order from `INDEX_URLS`;
`has` — `true` if at least one index returned `true`; if none answered — `503`, not `false` for everything.
Indexes here are mock HTTP servers: real one (RuTracker) is tested in `extensions/rutracker/tests/`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import threading
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from typing import Any

import httpx
import pytest
import uvicorn
from bittorrent_ext.index_catalog import install_index_catalog
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

IRON = {
    "artist": "Iron Harbor",
    "title": "Low Tide",
    "popularity": 9,
    "genre": "heavy-metal",
}
KINO = {"artist": "Кино", "title": "Группа крови", "popularity": 40, "genre": "rock"}
PLAIN = {"artist": "Plain Band", "title": "Plain Album", "popularity": 1}
PAIRS = [
    {"artist": "Iron Harbor", "title": "Northern Lights"},
    {"artist": "Nobody", "title": "Nothing"},
    {"artist": "Кино", "title": "Группа крови"},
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
        assert time.monotonic() < deadline, "server did not start within 10 s"
        time.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def _index(
    lines: list[Any] | None = None,
    hits: Any = None,
    *,
    catalog_status: int = 200,
    has_status: int = 200,
    has_delay_s: float = 0.0,
    pause_after_first_s: float = 0.0,
    break_after_first: bool = False,
    asked: list[Any] | None = None,
) -> FastAPI:
    """Mock index. `lines` — export lines (text string goes as is, dict as JSON)."""
    app = FastAPI()

    @app.get("/v1/catalog", response_model=None)
    async def catalog() -> StreamingResponse | JSONResponse:
        if catalog_status != 200:
            return JSONResponse({"error": "x"}, status_code=catalog_status)

        async def body() -> AsyncIterator[bytes]:
            for n, line in enumerate(lines or []):
                text = (
                    line
                    if isinstance(line, str)
                    else json.dumps(line, ensure_ascii=False)
                )
                yield (text + "\n").encode()
                if n == 0 and pause_after_first_s:
                    await asyncio.sleep(pause_after_first_s)
                if n == 0 and break_after_first:
                    raise RuntimeError("index broke mid-stream")

        return StreamingResponse(body(), media_type="application/x-ndjson")

    @app.post("/v1/has")
    async def has(request: Request) -> JSONResponse:
        if asked is not None:
            asked.append(await request.json())
        await asyncio.sleep(has_delay_s)
        if has_status != 200:
            return JSONResponse({"error": "unavailable"}, status_code=has_status)
        return JSONResponse({"hits": hits})

    return app


def _front(index_urls: list[str], **kwargs: Any) -> FastAPI:
    app = FastAPI()
    install_index_catalog(app, index_urls, **kwargs)
    return app


def _dead() -> str:
    return f"http://127.0.0.1:{_free_port()}"


def _catalog(url: str) -> list[dict[str, Any]]:
    response = httpx.get(f"{url}/v1/catalog", timeout=20)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/x-ndjson")
    return [json.loads(line) for line in response.text.splitlines() if line.strip()]


def _has(url: str, pairs: list[dict[str, str]]) -> httpx.Response:
    return httpx.post(f"{url}/v1/has", json={"pairs": pairs}, timeout=20)


def test_catalog_glues_indexes_in_order() -> None:
    with (
        _serve(_index([IRON, PLAIN])) as first,
        _serve(_index([KINO])) as second,
        _serve(_front([first, second])) as front,
    ):
        assert _catalog(front) == [IRON, PLAIN, KINO], (
            "index lines in order, as is"
        )


def test_catalog_skips_an_index_without_it() -> None:
    with (
        _serve(_index(catalog_status=404)) as without,
        _serve(_index([KINO])) as alive,
        _serve(_front([without, alive])) as front,
    ):
        assert _catalog(front) == [KINO]


@pytest.mark.parametrize("failure", ["dead", "500", "503"])
def test_failed_index_is_503_not_a_short_catalog(failure: str) -> None:
    # Return 1: "200 and fewer lines" core would take as truth and wipe artists of failed index.
    status = 200 if failure == "dead" else int(failure)
    with (
        _serve(_index([KINO])) as alive,
        _serve(_index(catalog_status=status)) as failed,
    ):
        broken = _dead() if failure == "dead" else failed
        with _serve(_front([broken, alive])) as front:
            response = httpx.get(f"{front}/v1/catalog", timeout=20)
    assert response.status_code == 503
    assert response.json() == {"error": "unavailable"}


@pytest.mark.parametrize("how", ["second index fails", "index breaks mid-stream"])
def test_failure_after_first_lines_breaks_the_answer(how: str) -> None:
    # Return 1: lines already sent — response is aborted, not completed as whole.
    if how == "second index fails":
        first, second = _index([IRON]), _index(catalog_status=500)
    else:
        first, second = _index([IRON, KINO], break_after_first=True), _index([PLAIN])
    with (
        _serve(first) as one,
        _serve(second) as two,
        _serve(_front([one, two])) as front,
        pytest.raises(httpx.HTTPError),
    ):
        response = httpx.get(f"{front}/v1/catalog", timeout=20)
        response.raise_for_status()


def test_catalog_drops_lines_that_are_not_objects() -> None:
    lines: list[Any] = ["not json", "[1, 2]", "", IRON, '"text"', KINO]
    with _serve(_index(lines)) as index, _serve(_front([index])) as front:
        assert _catalog(front) == [IRON, KINO], (
            "single corrupted index line does not break export to core"
        )


def test_catalog_is_a_stream_not_collected_first() -> None:
    with (
        _serve(_index([IRON, KINO], pause_after_first_s=3.0)) as index,
        _serve(_front([index])) as front,
    ):
        began = time.monotonic()
        got: list[tuple[float, str]] = []
        with httpx.stream("GET", f"{front}/v1/catalog", timeout=20) as response:
            for line in response.iter_lines():
                if line.strip():
                    got.append((time.monotonic() - began, line))
    assert [json.loads(line) for _, line in got] == [IRON, KINO]
    arrived = got[0][0]
    assert arrived < 2.0, (
        f"first line arrived after {arrived:.1f} s — export was collected as a whole"
    )


def test_catalog_without_indexes_is_404_not_empty() -> None:
    # Lead, 11.10: "200 and empty" core would take as "nothing to play" and wipe catalog.
    with _serve(_front([])) as front:
        assert httpx.get(f"{front}/v1/catalog", timeout=20).status_code == 404


def test_catalog_when_no_index_has_it_is_404_not_empty() -> None:
    with (
        _serve(_index(catalog_status=404)) as first,
        _serve(_index(catalog_status=404)) as second,
        _serve(_front([first, second])) as front,
    ):
        assert httpx.get(f"{front}/v1/catalog", timeout=20).status_code == 404


def test_catalog_with_an_empty_index_is_an_honest_empty() -> None:
    with (
        _serve(_index(catalog_status=404)) as without,
        _serve(_index([])) as empty,
        _serve(_front([without, empty])) as front,
    ):
        assert _catalog(front) == []


def test_has_is_true_when_any_index_says_true() -> None:
    asked_first: list[Any] = []
    asked_second: list[Any] = []
    with (
        _serve(_index(hits=[True, False, False], asked=asked_first)) as first,
        _serve(_index(hits=[False, False, True], asked=asked_second)) as second,
        _serve(_front([first, second])) as front,
    ):
        response = _has(front, PAIRS)
    assert response.status_code == 200
    assert response.json() == {"hits": [True, False, True]}
    assert asked_first == [{"pairs": PAIRS}] and asked_second == [{"pairs": PAIRS}], (
        "to index — same pairs"
    )


def test_has_uses_the_indexes_that_answered() -> None:
    with (
        _serve(_index(has_status=404)) as without,
        _serve(_index(has_status=503)) as busy,
        _serve(_index(hits=[False, True, False])) as alive,
        _serve(_front([without, _dead(), busy, alive])) as front,
    ):
        response = _has(front, PAIRS)
    assert response.status_code == 200
    assert response.json() == {"hits": [False, True, False]}


@pytest.mark.parametrize(
    "hits", [[True, False], [True, False, True, True], {"x": 1}, None, [1, 0, 1]]
)
def test_has_wrong_shaped_answer_counts_as_no_answer(hits: Any) -> None:
    with (
        _serve(_index(hits=hits)) as odd,
        _serve(_index(hits=[False, False, True])) as alive,
        _serve(_front([odd, alive])) as front,
    ):
        assert _has(front, PAIRS).json() == {"hits": [False, False, True]}
    with _serve(_index(hits=hits)) as odd, _serve(_front([odd])) as front:
        response = _has(front, PAIRS)
    assert response.status_code == 503, (
        "malformed response is not a response, not 'no' to everything"
    )


def test_no_index_answered_means_503_not_false() -> None:
    with (
        _serve(_index(has_status=404)) as without,
        _serve(_index(has_status=503)) as busy,
        _serve(_front([without, _dead(), busy])) as front,
    ):
        response = _has(front, PAIRS)
    assert response.status_code == 503
    assert response.json() == {"error": "unavailable"}
    with _serve(_front([])) as front:
        assert _has(front, PAIRS).status_code == 503


@pytest.mark.parametrize("count", [0, 51])
def test_has_limits(count: int) -> None:
    asked: list[Any] = []
    pairs = [{"artist": f"a{n}", "title": f"t{n}"} for n in range(count)]
    with (
        _serve(_index(hits=[True] * count, asked=asked)) as index,
        _serve(_front([index])) as front,
    ):
        response = _has(front, pairs)
    assert response.status_code in (400, 422)
    assert asked == [], "index is not queried if pairs do not match contract"


def test_slow_index_does_not_hold_the_answer() -> None:
    with (
        _serve(_index(hits=[True, True, True], has_delay_s=3.0)) as slow,
        _serve(_index(hits=[True, True, True], has_delay_s=3.0)) as slower,
        _serve(_index(hits=[True, True, True], has_delay_s=3.0)) as slowest,
        _serve(_index(hits=[False, True, False])) as fast,
        _serve(_front([slow, slower, slowest, fast], has_timeout=0.5)) as front,
    ):
        began = time.monotonic()
        response = _has(front, PAIRS)
        took = time.monotonic() - began
    assert response.json() == {"hits": [False, True, False]}
    assert took < 1.2, (
        f"response after {took:.1f} s — indexes queried sequentially or without timeout"
    )


def test_log_has_no_song_words(caplog: pytest.LogCaptureFixture) -> None:
    with (
        caplog.at_level(logging.DEBUG),
        _serve(_index(["not json", IRON], hits=[True, False, False])) as index,
        _serve(_index(catalog_status=500)) as broken,
        _serve(_front([index])) as front,
        _serve(_front([index, _dead()])) as with_dead,
        _serve(_front([broken])) as with_broken,
    ):
        _catalog(front)
        _has(with_dead, PAIRS)
        httpx.get(f"{with_broken}/v1/catalog", timeout=20)
    text = caplog.text
    for word in (
        "Iron Harbor",
        "Low Tide",
        "Northern Lights",
        "Кино",
        "Группа крови",
        "not json",
    ):
        assert word not in text, f"in log: '{word}'"
