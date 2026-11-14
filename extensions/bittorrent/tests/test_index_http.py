"""FT-593: BitTorrent queries release indexes under `contracts/index-api.md`, previously Torznab.

The index here is a fake HTTP server: real one (RuTracker) is tested in `extensions/rutracker/tests/`.
Guarded: index candidate arrives in the same shape as in core's `ReleaseIndexAdapter` today (subsequently
checked identically); fallen index does not crash search; order "indexes, then Torznab" is set by environment.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
import uvicorn
from bittorrent_ext.adapters import TorznabAdapter
from bittorrent_ext.index_http import HttpIndexAdapter
from fastapi import FastAPI, Request

HASH = "ab" * 20
MAGNET = f"magnet:?xt=urn:btih:{HASH}&tr=udp%3A%2F%2Fopentor.net%3A6969"
TITLE = "(Rock) [CD] Glass Harbor - Low Tide - 2004, FLAC (tracks), lossless"
TRACK = {
    "id": "t1",
    "artist": "Glass Harbor",
    "title": "Northern Lights",
    "duration_ms": 240000,
}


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
        assert time.monotonic() < deadline, "index did not start in 10 s"
        time.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def _index(asked: list[dict[str, Any]], *, delay_s: float = 0.0) -> FastAPI:
    app = FastAPI()

    @app.post("/v1/candidates")
    async def candidates(request: Request) -> dict[str, Any]:
        asked.append(await request.json())
        await asyncio.sleep(delay_s)
        return {
            "items": [
                {
                    "title": TITLE,
                    "size": 400_000_000,
                    "seeders": 9,
                    "source_locator": MAGNET,
                    "analog": False,
                }
            ]
        }

    return app


def test_candidate_from_an_index_looks_like_the_core_one() -> None:
    asked: list[dict[str, Any]] = []
    with _serve(_index(asked)) as url:
        found = HttpIndexAdapter(url).discover(TRACK)
    assert asked == [{"artist": "Glass Harbor", "title": "Northern Lights"}], (
        "exactly two fields to the index"
    )
    assert len(found) == 1
    item = found[0]
    assert item["source_locator"] == MAGNET
    assert item["info_hash"] == HASH, "hash is from magnet, lowercase"
    assert (
        item["seeders"] == 9 and item["size"] == 400_000_000 and item["analog"] is False
    )
    assert (
        item["file_index"] == 0
        and item["file_path"] == TITLE
        and item["title"] == TITLE
    )
    assert item["artist"] == "" and item["tags"] == {}
    assert item["adapter"] == "index"


def test_dead_or_slow_index_gives_nothing_and_says_so_without_names(
    caplog: Any,
) -> None:
    with caplog.at_level(logging.INFO):
        began = time.monotonic()
        assert (
            HttpIndexAdapter(f"http://127.0.0.1:{_free_port()}").discover(TRACK) == []
        )
        assert time.monotonic() - began < 3, "dead index stalled search"

        with _serve(_index([], delay_s=3)) as url:
            began = time.monotonic()
            assert HttpIndexAdapter(url, timeout=0.5).discover(TRACK) == []
            assert time.monotonic() - began < 2, (
                "slow index stalled search longer than timeout"
            )
    assert "index" in caplog.text, "index failure is a log line"
    for word in ("Glass", "Harbor", "Northern", "Lights", "Low Tide"):
        assert word not in caplog.text, f"log contains '{word}'"


def test_empty_artist_or_title_does_not_ask_the_index() -> None:
    asked: list[dict[str, Any]] = []
    with _serve(_index(asked)) as url:
        assert HttpIndexAdapter(url).discover({**TRACK, "title": "  "}) == []
    assert asked == []


def test_main_puts_indexes_before_torznab(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    import bittorrent_ext.__main__ as entry

    made: dict[str, Any] = {}

    def fake_create_app(**kwargs: Any) -> object:
        made.update(kwargs)
        return object()

    monkeypatch.setattr(entry, "create_app", fake_create_app)
    monkeypatch.setattr(entry.uvicorn, "run", lambda *args, **kwargs: None)
    monkeypatch.setenv("INDEX_URLS", "http://rutracker:8080, http://other:8080")
    monkeypatch.setenv("TORZNAB_URL", "http://prowlarr:9696/1/api")
    monkeypatch.setenv("EXT_DATA_DIR", str(tmp_path))
    entry.main()

    adapters = made["adapters"]
    assert [type(item) for item in adapters] == [
        HttpIndexAdapter,
        HttpIndexAdapter,
        TorznabAdapter,
    ]
    assert [item.url for item in adapters[:2]] == [
        "http://rutracker:8080",
        "http://other:8080",
    ]

    monkeypatch.delenv("INDEX_URLS")
    monkeypatch.delenv("TORZNAB_URL")
    entry.main()
    assert made["adapters"] == [], "without settings — zero sources, not a fixture"
