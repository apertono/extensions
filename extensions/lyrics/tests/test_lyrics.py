"""FT-620: lyrics extension — LRCLIB under the `contracts/lyrics-api.md` contract.

Р-A77: lyrics from LRCLIB (open, free, no key), not Musixmatch. Р-A88: this is an "information
source" extension, the core knows nothing about LRCLIB.

LRCLIB here is a fake HTTP server with real response forms: tests do not make network calls. Guarded:
- found / instrumental / not found — three different responses, not a single empty one;
- LRCLIB rules: custom User-Agent, one request at a time, wait as long as asked (429 + Retry-After);
- cache: found lyrics are not requested a second time and survive restart, "not found" is queried again after
  7 days, error is not cached;
- slow LRCLIB does not block the extension longer than the deadline;
- log does not contain artist, title, or lyrics.

What tests do not prove: live lrclib.net (its response time and completeness) — lead checks manually on production
after merge; button and lyrics screen in the app — a separate card.
"""

from __future__ import annotations

import logging
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from lyrics_ext.app import create_app

UA = "Apertonodo-lyrics-test/0.1 (+https://example.test)"
SYNCED = "[00:12.30] Под северным небом\n[00:18.90] гаснут огни"
PLAIN = "Под северным небом\nгаснут огни"

ARTIST, TITLE, ALBUM, LENGTH = "Glass Harbor", "Northern Lights", "Low Tide", 241


class Lrclib:
    """Fake LRCLIB: `/api/get` and `/api/search`, counts requests and concurrency."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, str], str]] = []
        self.in_flight = 0
        self.max_in_flight = 0
        self.delay = 0.0
        self.busy: tuple[int, str | None] | None = None  # (code, Retry-After)
        self._lock = threading.Lock()

    def record(self, path: str, request: Request) -> None:
        self.calls.append(
            (path, dict(request.query_params), request.headers.get("user-agent", ""))
        )

    def app(self) -> FastAPI:
        app = FastAPI()

        def enter() -> None:
            with self._lock:
                self.in_flight += 1
                self.max_in_flight = max(self.max_in_flight, self.in_flight)

        def leave() -> None:
            with self._lock:
                self.in_flight -= 1

        def busy() -> Response | None:
            if self.busy is None:
                return None
            code, after = self.busy
            headers = {"Retry-After": after} if after else {}
            return JSONResponse(
                {"message": "slow down"}, status_code=code, headers=headers
            )

        @app.get("/api/get")
        def get(request: Request) -> Response:
            self.record("get", request)
            enter()
            try:
                time.sleep(self.delay)
                answer = busy()
                if answer is not None:
                    return answer
                q = request.query_params
                if (q.get("artist_name"), q.get("track_name")) == (
                    ARTIST,
                    TITLE,
                ) and abs(int(q.get("duration", "0")) - LENGTH) <= 2:
                    return JSONResponse(_record(1, TITLE, ARTIST, ALBUM, LENGTH))
                if q.get("track_name") == "Intermission":
                    return JSONResponse(
                        _record(2, "Intermission", ARTIST, ALBUM, 95, instrumental=True)
                    )
                return JSONResponse(
                    {
                        "code": 404,
                        "name": "TrackNotFound",
                        "message": "Failed to find specified track",
                    },
                    status_code=404,
                )
            finally:
                leave()

        @app.get("/api/search")
        def search(request: Request) -> Response:
            self.record("search", request)
            enter()
            try:
                time.sleep(self.delay)
                answer = busy()
                if answer is not None:
                    return answer
                q = request.query_params
                if (q.get("artist_name"), q.get("track_name")) != (ARTIST, TITLE):
                    return JSONResponse([])
                # First is a live recording of different length, second is the one needed.
                live = _record(7, TITLE, ARTIST, "Live", 300)
                live["plainLyrics"] = "живая версия"
                live["syncedLyrics"] = None
                return JSONResponse([live, _record(1, TITLE, ARTIST, ALBUM, LENGTH)])
            finally:
                leave()

        return app


def _record(
    rid: int,
    title: str,
    artist: str,
    album: str,
    duration: int,
    *,
    instrumental: bool = False,
) -> dict[str, Any]:
    return {
        "id": rid,
        "trackName": title,
        "artistName": artist,
        "albumName": album,
        "duration": float(duration),
        "instrumental": instrumental,
        "plainLyrics": None if instrumental else PLAIN,
        "syncedLyrics": None if instrumental else SYNCED,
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
        assert time.monotonic() < deadline, "server did not start in 10 s"
        time.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


class Clock:
    def __init__(self) -> None:
        self.now = 1_790_000_000.0

    def __call__(self) -> float:
        return self.now


@contextmanager
def _world(
    tmp_path: Path, lrclib: Lrclib | None = None, clock: Clock | None = None, **kw: Any
) -> Iterator[tuple[Lrclib, str]]:
    lrclib = lrclib or Lrclib()
    kw.setdefault("min_gap_s", 0.0)
    with _serve(lrclib.app()) as upstream:
        app = create_app(
            lrclib_url=upstream,
            data_dir=tmp_path,
            user_agent=UA,
            clock=clock or Clock(),
            **kw,
        )
        with _serve(app) as ext:
            yield lrclib, ext


def _ask(ext: str, **body: Any) -> httpx.Response:
    return httpx.post(f"{ext}/v1/lyrics", json=body, timeout=20)


FULL = {"artist": ARTIST, "title": TITLE, "album": ALBUM, "duration_s": LENGTH}


def test_info_and_health_without_calling_lrclib(tmp_path: Path) -> None:
    with _world(tmp_path) as (lrclib, ext):
        info = httpx.get(f"{ext}/v1/info").json()
        assert info["api"] == 1
        assert info["name"] == "lyrics"
        assert info["kind"] == "info"
        assert "lyrics" in info["features"]
        assert httpx.get(f"{ext}/v1/health").json() == {"ok": True}
        assert lrclib.calls == [], "health does not depend on LRCLIB"


def test_found_with_time_marks_and_lrclib_rules(tmp_path: Path) -> None:
    with _world(tmp_path) as (lrclib, ext):
        r = _ask(ext, **FULL)
        assert r.status_code == 200
        assert r.json() == {
            "found": True,
            "instrumental": False,
            "plain": PLAIN,
            "synced": SYNCED,
        }
        path, query, agent = lrclib.calls[0]
        assert path == "get", "album and duration are known — exact /api/get query"
        assert query == {
            "artist_name": ARTIST,
            "track_name": TITLE,
            "album_name": ALBUM,
            "duration": str(LENGTH),
        }
        assert agent == UA, "LRCLIB asks to identify ourselves in User-Agent"


def test_without_album_search_picks_the_right_length(tmp_path: Path) -> None:
    with _world(tmp_path) as (lrclib, ext):
        r = _ask(ext, artist=ARTIST, title=TITLE, duration_s=LENGTH + 1)
        assert r.json()["plain"] == PLAIN, "live recording of 300 s is not the one"
        assert lrclib.calls[0][0] == "search"
        assert "duration" not in lrclib.calls[0][1]


def test_without_length_search_takes_the_first(tmp_path: Path) -> None:
    with _world(tmp_path) as (_lrclib, ext):
        r = _ask(ext, artist=ARTIST, title=TITLE)
        assert r.json() == {
            "found": True,
            "instrumental": False,
            "plain": "живая версия",
            "synced": None,
        }


def test_instrumental_is_its_own_answer(tmp_path: Path) -> None:
    with _world(tmp_path) as (_lrclib, ext):
        r = _ask(ext, artist=ARTIST, title="Intermission", album=ALBUM, duration_s=95)
        assert r.json() == {
            "found": True,
            "instrumental": True,
            "plain": None,
            "synced": None,
        }


def test_not_found_is_said_and_asked_again_after_a_week(tmp_path: Path) -> None:
    clock = Clock()
    with _world(tmp_path, clock=clock) as (lrclib, ext):
        body = {
            "artist": ARTIST,
            "title": "Unknown Song",
            "album": ALBUM,
            "duration_s": 200,
        }
        assert _ask(ext, **body).json() == {"found": False}
        assert _ask(ext, **body).json() == {"found": False}
        assert len(lrclib.calls) == 1, "'not found' is remembered"
        clock.now += 6 * 86400
        _ask(ext, **body)
        assert len(lrclib.calls) == 1, "still remember after 6 days"
        clock.now += 2 * 86400
        _ask(ext, **body)
        assert len(lrclib.calls) == 2, "queried again after 8 days"


def test_found_is_kept_across_restart_and_spelling(tmp_path: Path) -> None:
    lrclib = Lrclib()
    with _world(tmp_path, lrclib=lrclib) as (_l, ext):
        _ask(ext, **FULL)
    clock = Clock()
    clock.now += 400 * 86400
    with _world(tmp_path, lrclib=lrclib, clock=clock) as (_l, ext):
        again = dict(FULL, artist="  glass   HARBOR ", title="northern lights")
        assert _ask(ext, **again).json()["synced"] == SYNCED
    assert len(lrclib.calls) == 1, (
        "found items are not asked a second time — even after a year or after restart"
    )


@pytest.mark.parametrize(
    ("code", "after", "window"), [(429, "120", 120), (503, None, 60)]
)
def test_waits_as_long_as_asked(
    tmp_path: Path, code: int, after: str | None, window: int
) -> None:
    clock = Clock()
    lrclib = Lrclib()
    with _world(tmp_path, lrclib=lrclib, clock=clock) as (_l, ext):
        lrclib.busy = (code, after)
        r = _ask(ext, **FULL)
        assert r.status_code == 503
        assert r.json() == {"error": "unavailable"}
        lrclib.busy = None
        clock.now += window - 5
        assert _ask(ext, **FULL).status_code == 503
        assert len(lrclib.calls) == 1, "while asked to wait — do not query LRCLIB"
        clock.now += 10
        assert _ask(ext, **FULL).json()["found"] is True, "error was not cached"
        assert len(lrclib.calls) == 2


def test_slow_lrclib_does_not_hang(tmp_path: Path) -> None:
    lrclib = Lrclib()
    lrclib.delay = 3.0
    with _world(tmp_path, lrclib=lrclib, timeout_s=0.5) as (_l, ext):
        started = time.monotonic()
        r = _ask(ext, **FULL)
        assert time.monotonic() - started < 2.5
        assert r.status_code == 503
        lrclib.delay = 0.0
        assert _ask(ext, **FULL).json()["found"] is True, "timeout was not cached"


def test_one_request_at_a_time(tmp_path: Path) -> None:
    lrclib = Lrclib()
    lrclib.delay = 0.15
    with _world(tmp_path, lrclib=lrclib) as (_l, ext):
        titles = [f"Song {i}" for i in range(4)]
        threads = [
            threading.Thread(
                target=_ask,
                args=(ext,),
                kwargs={"artist": ARTIST, "title": t, "duration_s": 200},
            )
            for t in titles
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)
        assert len(lrclib.calls) == 4
        assert lrclib.max_in_flight == 1, "LRCLIB asks for one request at a time"


def test_gap_between_requests(tmp_path: Path) -> None:
    lrclib = Lrclib()
    with _world(tmp_path, lrclib=lrclib, min_gap_s=0.2) as (_l, ext):
        started = time.monotonic()
        for i in range(3):
            _ask(ext, artist=ARTIST, title=f"Song {i}", duration_s=200)
        assert time.monotonic() - started >= 0.4, (
            "at least 200 ms between requests to LRCLIB"
        )


@pytest.mark.parametrize(
    "body",
    [
        {"title": TITLE},
        {"artist": ARTIST},
        {"artist": "", "title": TITLE},
        {"artist": ARTIST, "title": TITLE, "duration_s": 0},
        {"artist": ARTIST, "title": TITLE, "duration_s": 99999},
    ],
)
def test_bad_request(tmp_path: Path, body: dict[str, Any]) -> None:
    with _world(tmp_path) as (lrclib, ext):
        assert _ask(ext, **body).status_code in (400, 422)
        assert lrclib.calls == []


def test_log_has_no_names_or_words(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    lrclib = Lrclib()
    clock = Clock()
    with _world(tmp_path, lrclib=lrclib, clock=clock) as (_l, ext):
        _ask(ext, **FULL)
        _ask(ext, **FULL)
        _ask(ext, artist=ARTIST, title="Unknown Song")
        lrclib.busy = (429, "30")
        _ask(ext, artist=ARTIST, title="Other Song")
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "lyrics found" in text
    assert "lyrics hit" in text
    assert "lyrics not_found" in text
    assert "lyrics unavailable" in text
    for secret in (ARTIST, TITLE, ALBUM, "Unknown Song", "Other Song", "северным"):
        # both as-is and as in request URL (httpx log writes the entire URL)
        for form in (secret, quote_plus(secret), quote(secret)):
            assert form.lower() not in text.lower(), form
