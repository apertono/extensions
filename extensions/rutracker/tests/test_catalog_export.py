"""Export "what you have" and "do you have" check for RuTracker (FT-750, FT-594b).

The core builds the catalogue and "playable" flags from its releases table (`server/app/catalog.py`: `BUILD_SQL`,
`PLAYABLE_PAIRS_SQL`). After P8 the table lives in the extension, and the extension provides answers via the index contract
(`contracts/index-api.md`, FT-748): line — active release, `genre` — word from `contracts/genres.txt`.
"""

from __future__ import annotations

import asyncio
import io
import json
import lzma
import os
import time
import tracemalloc
import uuid
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import urlsplit
from xml.sax.saxutils import escape

import asyncpg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from rutracker_ext.catalog_routes import install_catalog_routes
from rutracker_ext.release_index import load, music_forums, parse_dump

ROOT = Path(__file__).resolve().parents[3]
GENRE_WORDS = {
    line
    for line in (ROOT / "contracts" / "genres.txt").read_text("utf-8").splitlines()
    if line and not line.startswith("#")
}

METAL, RUSROCK, NO_GENRE = 1726, 737, 2000
TREE = {"c": {}, "f": {}, "tree": {"22": {str(METAL): [RUSROCK, NO_GENRE]}}}


def _torrent(topic: int, forum: int, title: str, tracks: list[str]) -> str:
    lines = escape(
        "\n".join(f"{n:02d}. {name} [04:00]" for n, name in enumerate(tracks, 1))
    )
    return f"""<torrent id="{topic}" registred_at="2021.04.25 04:36:00" unixts="1619314560" size="1000">
 <title>{escape(title)}</title>
 <torrent hash="{topic:040X}" tracker_id="1"/>
 <forum id="{forum}"><![CDATA[раздел]]></forum>
 <content>[b]Треклист[/b]:
{lines}
</content>
</torrent>"""


IRON = _torrent(
    1,
    METAL,
    "(Heavy Metal) [CD] Iron Harbor - Low Tide - 2004, FLAC (tracks), lossless",
    ["Northern Lights", "Paper Crown (Interlude)"],
)
IRON_MP3 = _torrent(
    2, METAL, "Iron Harbor - Low Tide (2004) [MP3]", ["Northern Lights"]
)
KINO = _torrent(
    3,
    RUSROCK,
    "(Рок) Кино - Группа крови - 1988, FLAC",
    ["Группа крови", "Закрой за мной дверь"],
)
DEAD = _torrent(4, METAL, "Dead Harbor - Silence - 2001, MP3", ["Quiet"])
VA = _torrent(5, METAL, "VA - Metal Hits - 2010, MP3", ["Some Song"])
NOGENRE = _torrent(6, NO_GENRE, "Plain Band - Plain Album - 2012, MP3", ["Plain Song"])
IMAGE = _torrent(
    7, METAL, "Ape Band - Ape Album - 2003, APE (image+.cue)", ["Ape Song"]
)
QUOTE = _torrent(
    8, METAL, "O'Brien & 100% - Odd Album - 2015, MP3", ["Don't Stop 100%"]
)

SEEDERS = {1: 9, 2: 3, 3: 40, 4: 0, 5: 7, 6: 2, 7: 5, 8: 1}


def _admin_url() -> str:
    return (
        os.environ.get("RUTRACKER_TEST_DATABASE_URL")
        or os.environ.get("DATABASE_URL")
        or "postgresql://music@127.0.0.1:55432/postgres"
    )


@pytest.fixture
def database_url() -> Iterator[str]:
    admin = _admin_url()
    name = f"rutracker_ext_{uuid.uuid4().hex[:12]}"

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


def _fill(url: str, torrents: list[str], seeders: dict[int, int]) -> None:
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n<torrents>\n'
        + "\n".join(torrents)
        + "\n</torrents>"
    )

    async def run() -> None:
        with lzma.open(io.BytesIO(lzma.compress(xml.encode()))) as stream:
            await load(url, parse_dump(stream, music_forums(TREE)))
        conn = await asyncpg.connect(url)
        try:
            await conn.executemany(
                "INSERT INTO release_seeders (topic_id, seeders) VALUES ($1, $2) "
                "ON CONFLICT (topic_id) DO UPDATE SET seeders = EXCLUDED.seeders",
                list(seeders.items()),
            )
        finally:
            await conn.close()

    asyncio.run(run())


def _client(url: str) -> TestClient:
    app = FastAPI()
    install_catalog_routes(app, database_url=url)
    return TestClient(app)


def _catalog(url: str) -> list[dict[str, object]]:
    response = _client(url).get("/v1/catalog")
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("application/x-ndjson")
    return [json.loads(line) for line in response.text.splitlines() if line.strip()]


def _has(url: str, pairs: list[dict[str, str]]) -> tuple[int, object]:
    response = _client(url).post("/v1/has", json={"pairs": pairs})
    return response.status_code, response.json()


ALL = [IRON, IRON_MP3, KINO, DEAD, VA, NOGENRE, IMAGE, QUOTE]


# --- export ------------------------------------------------------------------


def test_empty_index_gives_an_empty_stream(database_url: str) -> None:
    _fill(database_url, [], {})
    assert _catalog(database_url) == []


def test_a_line_per_live_release_with_artist_album_and_seeders(
    database_url: str,
) -> None:
    _fill(database_url, ALL, SEEDERS)
    lines = _catalog(database_url)
    iron = sorted(
        (line for line in lines if line["artist"] == "Iron Harbor"),
        key=lambda line: -int(line["popularity"]),
    )
    assert [(line["title"], line["popularity"]) for line in iron] == [
        ("Low Tide", 9),
        ("Low Tide", 3),
    ]
    kino = [line for line in lines if line["artist"] == "Кино"]
    assert [(line["title"], line["popularity"]) for line in kino] == [
        ("Группа крови", 40)
    ]
    for line in lines:
        assert set(line) <= {"artist", "title", "album", "popularity", "genre"}
        assert isinstance(line["popularity"], int) and line["popularity"] >= 0


def test_dead_compilation_and_unplayable_releases_are_not_exported(
    database_url: str,
) -> None:
    _fill(database_url, ALL, SEEDERS)
    artists = {line["artist"] for line in _catalog(database_url)}
    assert "Dead Harbor" not in artists, "release without seeders is not playable"
    assert not {"VA", "Va"} & artists, "compilation is not an artist"
    assert "Ape Band" not in artists, "disc image is not playable"


def test_genre_is_a_contract_word_or_absent(database_url: str) -> None:
    _fill(database_url, ALL, SEEDERS)
    by_artist = {line["artist"]: line for line in _catalog(database_url)}
    assert by_artist["Iron Harbor"]["genre"] == "heavy-metal"
    assert by_artist["Кино"]["genre"] == "russian-rock"
    assert "genre" not in by_artist["Plain Band"], "forum without genre — line without genre"
    for line in by_artist.values():
        assert line.get("genre", "heavy-metal") in GENRE_WORDS


def test_export_streams_without_collecting_everything(database_url: str) -> None:
    many = [
        _torrent(1000 + n, METAL, f"Band {n} - Album {n} - 2001, MP3", [f"Song {n}"])
        for n in range(20_000)
    ]
    _fill(database_url, many, {1000 + n: 1 for n in range(20_000)})
    tracemalloc.start()
    try:
        count = 0
        with _client(database_url).stream("GET", "/v1/catalog") as response:
            assert response.status_code == 200
            for line in response.iter_lines():
                if line.strip():
                    count += 1
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert count == 20_000
    assert peak < 40 * 1024 * 1024, (
        f"peak memory {peak // 1024 // 1024} MB — export is collected as a whole"
    )


# --- "has" check -------------------------------------------------------------


def test_has_answers_each_pair_in_order(database_url: str) -> None:
    _fill(database_url, ALL, SEEDERS)
    status, body = _has(
        database_url,
        [
            {"artist": "Iron Harbor", "title": "Northern Lights"},
            {"artist": "Nobody", "title": "Nothing"},
            {"artist": "Кино", "title": "Закрой за мной дверь"},
            {"artist": "Dead Harbor", "title": "Quiet"},
            {"artist": "Iron Harbor", "title": "Northern Lights"},
        ],
    )
    assert status == 200, body
    assert body == {"hits": [True, False, True, False, True]}


def test_has_follows_the_core_rule(database_url: str) -> None:
    """Same rule as core's `PLAYABLE_PAIRS_SQL`: release title or tracklist, parenthetical notes."""
    _fill(database_url, ALL, SEEDERS)
    status, body = _has(
        database_url,
        [
            {"artist": "Iron Harbor", "title": "Low Tide"},
            {"artist": "Iron Harbor", "title": "Paper Crown"},
            {"artist": "Iron Harbor", "title": "Paper Crown (with Someone) Interlude"},
            {"artist": "Ape Band", "title": "Ape Song"},
            {"artist": "Iron Harbor", "title": "Group Blood"},
        ],
    )
    assert status == 200, body
    assert body == {"hits": [True, True, True, False, False]}


def test_has_survives_quotes_and_percent(database_url: str) -> None:
    _fill(database_url, ALL, SEEDERS)
    status, body = _has(
        database_url,
        [
            {"artist": "O'Brien & 100%", "title": "Don't Stop 100%"},
            {"artist": "%", "title": "%"},
            {"artist": "'", "title": "'; DROP TABLE releases; --"},
        ],
    )
    assert status == 200, body
    assert body == {"hits": [True, False, False]}
    assert _has(database_url, [{"artist": "Кино", "title": "Группа крови"}])[1] == {
        "hits": [True]
    }


def test_has_empty_names_are_false(database_url: str) -> None:
    _fill(database_url, ALL, SEEDERS)
    status, body = _has(
        database_url,
        [
            {"artist": "", "title": "Northern Lights"},
            {"artist": "Iron Harbor", "title": "  "},
        ],
    )
    assert status == 200, body
    assert body == {"hits": [False, False]}


def test_has_limits(database_url: str) -> None:
    _fill(database_url, [], {})
    assert _has(database_url, [])[0] in (400, 422)
    assert _has(database_url, [{"artist": "a", "title": "b"}] * 51)[0] in (400, 422)
    status, body = _has(database_url, [{"artist": "a", "title": "b"}] * 50)
    assert status == 200 and body == {"hits": [False] * 50}


def test_fifty_pairs_answer_within_two_seconds(database_url: str) -> None:
    many = [
        _torrent(
            1000 + n,
            METAL,
            f"Band {n} - Album {n} - 2001, MP3",
            [f"Song {n}", f"Other {n}"],
        )
        for n in range(5_000)
    ]
    _fill(database_url, many, {1000 + n: 1 for n in range(5_000)})
    pairs = [{"artist": f"Band {n * 97}", "title": f"Song {n * 97}"} for n in range(50)]
    client = _client(database_url)
    import time

    began = time.monotonic()
    response = client.post("/v1/has", json={"pairs": pairs})
    spent = time.monotonic() - began
    assert response.status_code == 200
    assert response.json() == {"hits": [True] * 50}
    assert spent < 2.0, f"{spent:.2f} s"


def test_database_down_means_503_not_false(database_url: str) -> None:
    app = FastAPI()
    install_catalog_routes(app, database_url="postgresql://music@127.0.0.1:9/nowhere")
    response = TestClient(app).post(
        "/v1/has", json={"pairs": [{"artist": "a", "title": "b"}]}
    )
    assert response.status_code == 503
    assert response.json() == {"error": "unavailable"}


def test_database_down_catalog_is_503_not_an_empty_success() -> None:
    # Bounce 1: "200 and empty" would be taken by core as "nothing to play" and erase the catalogue.
    app = FastAPI()
    install_catalog_routes(app, database_url="postgresql://music@127.0.0.1:9/nowhere")
    response = TestClient(app, raise_server_exceptions=False).get("/v1/catalog")
    assert response.status_code == 503
    assert response.json() == {"error": "unavailable"}


def test_has_gives_up_within_its_two_seconds(database_url: str) -> None:
    # Bounce 1: releases table busy (dump loading) — 503 response on time, not an endless wait.
    _fill(database_url, ALL, SEEDERS)

    async def run() -> tuple[int, float]:
        holder = await asyncpg.connect(database_url)
        try:
            async with holder.transaction():
                await holder.execute("LOCK TABLE releases IN ACCESS EXCLUSIVE MODE")
                began = time.monotonic()
                asked = asyncio.ensure_future(
                    asyncio.to_thread(
                        _has,
                        database_url,
                        [{"artist": "Кино", "title": "Группа крови"}],
                    )
                )
                # Lock is held for 6 s: a hung response will wait for it and show its duration rather than hang the run.
                await asyncio.wait({asked}, timeout=6)
            status, _ = await asked
            return status, time.monotonic() - began
        finally:
            await holder.close()

    status, took = asyncio.run(run())
    assert status == 503
    assert took < 4, f"response after {took:.1f} s"


# --- extension boundary ------------------------------------------------------


def test_genre_map_lives_in_the_extension_and_uses_contract_words() -> None:
    from rutracker_ext import genres

    assert genres.GENRE_BY_FORUM, "tracker forums are extension knowledge"
    assert set(genres.GENRE_BY_FORUM.values()) <= GENRE_WORDS
    assert genres.GENRE_BY_FORUM[METAL] == "heavy-metal"


def test_log_has_no_song_words(
    database_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    _fill(database_url, ALL, SEEDERS)
    with caplog.at_level("DEBUG"):
        _catalog(database_url)
        _has(database_url, [{"artist": "Iron Harbor", "title": "Northern Lights"}])
    text = caplog.text.casefold()
    for word in ("iron harbor", "northern lights", "кино", "low tide"):
        assert word not in text, f"in log: '{word}'"
