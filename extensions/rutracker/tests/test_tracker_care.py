"""FT-116: the robot is gentle with the tracker.

Owner 14.10: the tracker should get "more good than harm" from us, and a
thousand installs from GitHub must not come at it in one minute. Three rules:

- "slow down" (429, or 503 with Retry-After) stops the whole walk at once; the
  old numbers stay, and the robot keeps away for at least what the tracker asked;
- a server nobody searches does not walk at all; the first search wakes it;
- every install walks at its own hour: the daily threshold has a random shift.

Lead check — do not edit (P-A7).
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import httpx
from fastapi.testclient import TestClient

from rutracker_ext.app import ROBOT_JITTER_S, create_app
from tests.test_rutracker import ALBUM, TREE, _ask, _load, database_url  # noqa: F401  (fixture)


def _forums() -> list[int]:
    from rutracker_ext.release_index import music_forums

    return sorted(music_forums(TREE))


def _busy_api(asked: list[str], status: int = 429, retry_after: str | None = "3600") -> Callable[[], httpx.Client]:
    """The tracker answers "slow down" on the first forum's seeders."""
    first = _forums()[0]

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        asked.append(path)
        if path.endswith("/static/cat_forum_tree"):
            return httpx.Response(200, json={"result": TREE})
        if "/atom/f/" in path:
            return httpx.Response(200, text="<feed xmlns='http://www.w3.org/2005/Atom'/>")
        if path.endswith(f"/static/pvc/f/{first}"):
            headers = {"Retry-After": retry_after} if retry_after else {}
            return httpx.Response(status, headers=headers)
        return httpx.Response(200, json={"result": {}})

    return lambda: httpx.Client(base_url="https://api.example/v1/", transport=httpx.MockTransport(handler))


def _seeder_calls(asked: list[str]) -> list[str]:
    return [p for p in asked if "/static/pvc/f/" in p]


def test_slow_down_stops_the_walk_and_keeps_away(database_url: str) -> None:
    assert len(_forums()) > 1, "the test tree needs several forums to see the stop"
    asked: list[str] = []
    _load(database_url, ALBUM)
    app = create_app(database_url=database_url, api=_busy_api(asked), check_every_s=0.1)
    with TestClient(app) as client:
        _ask(client, "Glass Harbor", "Northern Lights")  # someone searched — the robot may walk
        deadline = time.monotonic() + 10
        while not _seeder_calls(asked):
            assert time.monotonic() < deadline, "the robot never walked"
            time.sleep(0.1)
        time.sleep(1.5)
        assert len(_seeder_calls(asked)) == 1, (
            f"after 429 the robot went on to other forums or came back: {_seeder_calls(asked)}"
        )
        assert _ask(client, "Glass Harbor", "Northern Lights")[0]["seeders"] is None, (
            "an interrupted walk must not overwrite the numbers"
        )


def test_busy_without_retry_after_also_stops(database_url: str) -> None:
    asked: list[str] = []
    _load(database_url, ALBUM)
    app = create_app(
        database_url=database_url,
        api=_busy_api(asked, status=503, retry_after=None),
        check_every_s=0.1,
    )
    with TestClient(app) as client:
        _ask(client, "Glass Harbor", "Northern Lights")  # someone searched — the robot may walk
        deadline = time.monotonic() + 10
        while not _seeder_calls(asked):
            assert time.monotonic() < deadline, "the robot never walked"
            time.sleep(0.1)
        time.sleep(1.5)
        assert len(_seeder_calls(asked)) == 1, _seeder_calls(asked)


def _quiet_api(asked: list[str]) -> Callable[[], httpx.Client]:
    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        if request.url.path.endswith("/static/cat_forum_tree"):
            return httpx.Response(200, json={"result": TREE})
        if "/atom/f/" in request.url.path:
            return httpx.Response(200, text="<feed xmlns='http://www.w3.org/2005/Atom'/>")
        return httpx.Response(200, json={"result": {}})

    return lambda: httpx.Client(base_url="https://api.example/v1/", transport=httpx.MockTransport(handler))


def test_idle_server_does_not_walk_until_someone_searches(database_url: str) -> None:
    asked: list[str] = []
    _load(database_url, ALBUM)
    app = create_app(
        database_url=database_url,
        api=_quiet_api(asked),
        check_every_s=0.1,
        idle_after_s=60.0,
    )
    with TestClient(app) as client:
        time.sleep(1.0)
        assert asked == [], "nobody searched — the robot must not walk the tracker"
        _ask(client, "Glass Harbor", "Northern Lights")
        deadline = time.monotonic() + 10
        while not _seeder_calls(asked):
            assert time.monotonic() < deadline, "a search did not wake the robot"
            time.sleep(0.1)


def test_book_search_is_activity_too(database_url: str) -> None:
    asked: list[str] = []
    _load(database_url, ALBUM)
    app = create_app(
        database_url=database_url,
        api=_quiet_api(asked),
        check_every_s=0.1,
        idle_after_s=60.0,
    )
    with TestClient(app) as client:
        time.sleep(0.5)
        assert asked == []
        client.post("/v1/book_candidates", json={"query": "война и мир"})
        deadline = time.monotonic() + 10
        while not _seeder_calls(asked):
            assert time.monotonic() < deadline, "a book search did not wake the robot"
            time.sleep(0.1)


def test_every_install_walks_at_its_own_hour(database_url: str) -> None:
    shifts: set[Any] = set()
    for _ in range(12):
        app = create_app(database_url=database_url, api=_quiet_api([]))
        shift = app.state.robot_jitter_s
        assert 0 <= shift <= ROBOT_JITTER_S
        shifts.add(round(shift))
    assert ROBOT_JITTER_S >= 3 * 3600, "the spread must cover hours, not seconds"
    assert len(shifts) > 6, f"installs share the same hour: {sorted(shifts)}"
