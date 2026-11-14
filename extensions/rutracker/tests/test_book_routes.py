"""RuTracker books external API (FT-727, Кн-1b): BitTorrent search and dump loading.

Lead check. `POST /v1/book_candidates` serves books from its release list (FT-722)
to the component fetching bytes — the BitTorrent extension. Returns exactly the fields
needed downstream: `id` (release hash), `title`, `size`, `language`, `popularity`; neither
forum nor topic ID. Invalid request — 400, broken database — 503, query text
is never written to logs. `load_from` loads books from the dump completely.
"""

from __future__ import annotations

import asyncio
import logging
import lzma
import uuid
from collections.abc import Iterator
from urllib.parse import urlsplit

import asyncpg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from rutracker_ext.book_routes import (
    MAX_LIMIT,
    MAX_QUERY,
    install_book_routes,
    load_from,
)
from test_book_index import (
    DUNE,
    HUGE,
    ROCK_ALBUM,
    TREE,
    WAR,
    WAR_SUB,
    _admin_url,
    _dump,
    _find,
    _load_books,
    _seeders,
)

FIELDS = {"id", "title", "size", "language", "popularity"}


@pytest.fixture
def database_url() -> Iterator[str]:
    admin = _admin_url()
    name = f"rutracker_bookroutes_{uuid.uuid4().hex[:12]}"

    async def run(sql: str) -> None:
        conn = await asyncpg.connect(admin)
        try:
            await conn.execute(sql)
        finally:
            await conn.close()

    asyncio.run(run(f'CREATE DATABASE "{name}"'))
    try:
        yield urlsplit(admin)._replace(path=f"/{name}").geturl()
    finally:
        asyncio.run(run(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))


def _client(url: str) -> TestClient:
    app = FastAPI()
    install_book_routes(app, database_url=url)
    return TestClient(app)


def _ask(url: str, body: object) -> tuple[int, dict]:
    response = _client(url).post("/v1/book_candidates", json=body)
    return response.status_code, response.json()


# --- search ------------------------------------------------------------------


def test_found_books_with_exactly_the_needed_fields(database_url: str) -> None:
    _load_books(database_url, WAR, WAR_SUB, DUNE)
    _seeders(database_url, {201: 40, 202: 3})
    status, body = _ask(database_url, {"query": "война и мир", "limit": 10})
    assert status == 200
    items = body["items"]
    assert [item["id"] for item in items] == [f"{201:040x}", f"{202:040x}"]
    assert items[0]["title"].startswith("Толстой Лев - Война и мир")
    assert all(set(item) == FIELDS for item in items)
    first = items[0]
    assert first["id"] == f"{201:040x}"
    assert first["size"] == 3 * 1024**3
    assert first["language"] == "ru"
    assert first["popularity"] == 40
    assert items[1]["popularity"] == 3


def test_same_answer_as_the_list(database_url: str) -> None:
    _load_books(database_url, WAR, WAR_SUB, DUNE)
    _seeders(database_url, {201: 40, 202: 3, 203: 7})
    for query in ("толстой", "dune", "война"):
        _, body = _ask(database_url, {"query": query, "limit": 20})
        assert [item["id"] for item in body["items"]] == [
            item["id"] for item in _find(database_url, query)
        ]


def test_foreign_book_language(database_url: str) -> None:
    _load_books(database_url, DUNE)
    _, body = _ask(database_url, {"query": "dune"})
    assert [item["language"] for item in body["items"]] == ["en"]


def test_limit_default_and_cap(database_url: str) -> None:
    _load_books(database_url, WAR, WAR_SUB)
    _, body = _ask(database_url, {"query": "война", "limit": 1})
    assert len(body["items"]) == 1
    _, body = _ask(database_url, {"query": "война"})
    assert len(body["items"]) == 2
    assert MAX_LIMIT == 50 and MAX_QUERY == 200


def test_nothing_found_is_empty(database_url: str) -> None:
    _load_books(database_url, WAR)
    assert _ask(database_url, {"query": "несуществующая книга"}) == (200, {"items": []})
    assert _ask(database_url, {"query": "в"}) == (200, {"items": []})


def test_music_and_unplayable_are_not_offered(database_url: str) -> None:
    _load_books(database_url, WAR, HUGE, ROCK_ALBUM)
    _, body = _ask(database_url, {"query": "война и мир"})
    assert [item["id"] for item in body["items"]] == [f"{201:040x}"]


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"query": ""},
        {"query": "   "},
        {"query": 5},
        {"query": "x" * 201},
        {"query": "война", "limit": 0},
        {"query": "война", "limit": 51},
        {"query": "война", "limit": True},
        {"query": "война", "limit": "5"},
        ["война"],
    ],
)
def test_bad_request_is_400(database_url: str, body: object) -> None:
    _load_books(database_url, WAR)
    status, answer = _ask(database_url, body)
    assert status == 400
    assert answer == {"error": "bad_request"}


def test_not_json_is_400(database_url: str) -> None:
    response = _client(database_url).post(
        "/v1/book_candidates",
        content=b"{not json",
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 400


def test_longest_query_is_allowed(database_url: str) -> None:
    _load_books(database_url, WAR)
    assert _ask(database_url, {"query": "в" * 200, "limit": 50})[0] == 200


def test_broken_database_is_503() -> None:
    status, body = _ask("postgresql://music@127.0.0.1:1/nowhere", {"query": "война"})
    assert status == 503
    assert body == {"error": "unavailable"}


def test_query_and_titles_never_logged(
    database_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    _load_books(database_url, WAR)
    caplog.set_level(logging.DEBUG)
    _ask(database_url, {"query": "война и мир"})
    _ask("postgresql://music@127.0.0.1:1/nowhere", {"query": "секретный запрос"})
    text = caplog.text.casefold()
    for word in ("война", "толстой", "секретный", f"{201:040x}"):
        assert word not in text


# --- dump loading ------------------------------------------------------------


def test_load_takes_books_only_and_reports(database_url: str) -> None:
    with lzma.open(_dump(WAR, WAR_SUB, DUNE, ROCK_ALBUM)) as stream:
        result = asyncio.run(load_from(database_url, stream, TREE))
    assert result == {"loaded": 3, "forums": 4}
    _seeders(database_url, {201: 1, 202: 1, 203: 1})
    assert len(_find(database_url, "толстой")) == 2
    assert _find(database_url, "live") == []


def test_load_on_an_empty_database_makes_the_table(database_url: str) -> None:
    with lzma.open(_dump(WAR)) as stream:
        assert asyncio.run(load_from(database_url, stream, TREE))["loaded"] == 1


def test_load_replaces_the_list(database_url: str) -> None:
    with lzma.open(_dump(WAR, WAR_SUB)) as stream:
        asyncio.run(load_from(database_url, stream, TREE))
    with lzma.open(_dump(DUNE)) as stream:
        assert asyncio.run(load_from(database_url, stream, TREE))["loaded"] == 1
    assert _find(database_url, "толстой") == []
