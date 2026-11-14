"""FT-593: RuTracker extension — its own release list and seeder crawler as a standalone process.

Currently the release list (`releases`), seeder/feed crawler, and `ReleaseIndexAdapter` live in the core
(`server/app/release_index.py`), with the crawler woken by pressing Play. After this card, the same lives in
`extensions/rutracker/`: code moved without rewriting, externally — `POST /v1/candidates` per
`contracts/index-api.md` (queried by the BitTorrent extension), crawler runs by itself on a timer.

Database is real PostgreSQL (dedicated ephemeral database per test). Synthetic dump, real format — the same
fixtures as in `server/tests/test_release_index.py`. Tracker network is mocked with `httpx.MockTransport`.

What the tests do not prove: loading production dump (1.7 GB) and live tracker API via proxy — that is
`scripts/live_source_check.sh` after switching (FT-598); moving tables to their own schema — FT-595.
"""

from __future__ import annotations

import asyncio
import io
import logging
import lzma
import os
import re
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import asyncpg
import httpx
import pytest
from fastapi.testclient import TestClient
from rutracker_ext.app import create_app
from rutracker_ext.release_index import load, magnet_for, music_forums, parse_dump

EXT = Path(__file__).resolve().parents[1]
ROOT = EXT.parents[1]

ROCK, POP, TALK = 1702, 1703, 1704
TREE = {"c": {}, "f": {}, "tree": {"22": {str(ROCK): [POP, TALK]}}}
ATOM = "http://www.w3.org/2005/Atom"
EMPTY_FEED = f'<?xml version="1.0" encoding="UTF-8"?>\n<feed xmlns="{ATOM}">\n</feed>'


def _torrent(
    topic: int, forum: int, title: str, tracks: list[str], size: int = 1000
) -> str:
    lines = "\n".join(f"{n:02d}. {name} [04:00]" for n, name in enumerate(tracks, 1))
    return f"""<torrent id="{topic}" registred_at="2021.04.25 04:36:00" unixts="1619314560" size="{size}">
 <title>{title}</title>
 <torrent hash="{topic:040X}" tracker_id="1"/>
 <forum id="{forum}"><![CDATA[раздел]]></forum>
 <content>[b]Треклист[/b]:
{lines}
</content>
</torrent>"""


ALBUM = _torrent(
    101,
    ROCK,
    "(Rock) [CD] Glass Harbor - Low Tide - 2004, FLAC (tracks), lossless",
    ["Northern Lights", "Paper Crown", "Low Tide"],
    size=400_000_000,
)


def _dump(*torrents: str) -> io.BytesIO:
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n<torrents>\n'
        + "\n".join(torrents)
        + "\n</torrents>"
    )
    return io.BytesIO(lzma.compress(xml.encode()))


def _api(
    seeders: dict[int, dict[str, list]], asked: list[str]
) -> Callable[[], httpx.Client]:
    """Tracker API: forum tree, feed, seeders — matching the core's daily pass."""

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        asked.append(path)
        if path.endswith("/static/cat_forum_tree"):
            return httpx.Response(200, json={"result": TREE})
        if "/atom/f/" in path:
            return httpx.Response(200, text=EMPTY_FEED)
        if "/static/pvc/f/" in path:
            forum = int(path.rsplit("/", 1)[-1])
            if forum == TALK:
                return httpx.Response(404)
            return httpx.Response(200, json={"result": seeders.get(forum, {})})
        return httpx.Response(404)

    return lambda: httpx.Client(
        base_url="https://api.example/v1/", transport=httpx.MockTransport(handler)
    )


def _admin_url() -> str:
    return (
        os.environ.get("RUTRACKER_TEST_DATABASE_URL")
        or os.environ.get("DATABASE_URL")
        or "postgresql://music@127.0.0.1:55432/postgres"
    )


@pytest.fixture
def database_url() -> Iterator[str]:
    """Ephemeral database per test: extension applies its tables to an empty database by itself."""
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


def _load(url: str, *torrents: str) -> None:
    async def run() -> None:
        with lzma.open(_dump(*torrents)) as stream:
            await load(url, parse_dump(stream, music_forums(TREE)))

    asyncio.run(run())


def _ask(client: TestClient, artist: str, title: str) -> list[dict[str, Any]]:
    answer = client.post("/v1/candidates", json={"artist": artist, "title": title})
    assert answer.status_code == 200, answer.text
    return answer.json()["items"]


def test_tables_appear_on_an_empty_database_and_start_twice(database_url: str) -> None:
    for _ in range(2):
        with TestClient(
            create_app(database_url=database_url, api=_api({}, []))
        ) as client:
            assert client.get("/v1/health").json() == {"ok": True}
            assert _ask(client, "Glass Harbor", "Northern Lights") == []


def test_song_is_found_by_the_tracklist(database_url: str) -> None:
    with TestClient(create_app(database_url=database_url, api=_api({}, []))) as client:
        _load(database_url, ALBUM)
        items = _ask(client, "Glass Harbor", "Northern Lights")
        assert len(items) == 1, items
        assert set(items[0]) == {"title", "size", "seeders", "source_locator", "analog"}
        assert items[0]["source_locator"] == magnet_for(f"{101:040x}")
        assert "Low Tide" in items[0]["title"] and items[0]["size"] == 400_000_000
        assert items[0]["analog"] is False

        assert _ask(client, "Nobody", "Nothing") == []
        assert _ask(client, "Glass Harbor", " ") == [], (
            "empty title — empty response, not an error"
        )
        assert (
            client.post("/v1/candidates", json={"artist": "Glass Harbor"}).status_code
            == 422
        )


def test_robot_fills_seeders_by_itself(database_url: str) -> None:
    """Previously the crawler was woken by pressing Play in the core; in the extension it runs on a timer."""
    asked: list[str] = []
    _load(database_url, ALBUM)
    app = create_app(
        database_url=database_url,
        api=_api({ROCK: {"101": [2, 7]}}, asked),
        check_every_s=0.2,
    )
    with TestClient(app) as client:
        deadline = time.monotonic() + 15
        while _ask(client, "Glass Harbor", "Northern Lights")[0]["seeders"] != 7:
            assert time.monotonic() < deadline, (
                f"robot did not update seeders in 15 s; queried: {asked[:5]}"
            )
            time.sleep(0.2)
        assert any("/atom/f/" in path for path in asked), (
            "daily pass — feed, then seeders"
        )
        calls = len(asked)
        time.sleep(1.0)
        assert len(asked) == calls, (
            "seeders are fresh — second pass not needed (once a day, like in core)"
        )


def test_robot_does_not_walk_an_empty_list(database_url: str) -> None:
    asked: list[str] = []
    with TestClient(
        create_app(database_url=database_url, api=_api({}, asked), check_every_s=0.1)
    ):
        time.sleep(1.0)
    assert asked == [], "list is empty — dump not loaded yet, no reason to hit tracker"


def test_log_has_no_song_words(database_url: str, caplog: Any) -> None:
    _load(database_url, ALBUM)
    with (
        caplog.at_level(logging.DEBUG),
        TestClient(create_app(database_url=database_url, api=_api({}, []))) as client,
    ):
        _ask(client, "Glass Harbor", "Northern Lights")
        client.post(
            "/v1/candidates", json={"artist": "Glass Harbor", "title": "Paper Crown"}
        )
    for word in (
        "Glass",
        "Harbor",
        "Northern",
        "Paper Crown",
        "Low Tide",
        "magnet",
        f"{101:040x}",
    ):
        assert word not in caplog.text, f"in log: '{word}'"


def test_extension_does_not_import_the_core() -> None:
    for path in (EXT / "rutracker_ext").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"^\s*(from|import) app\b", text, re.MULTILINE), path


def test_package_and_entry_point() -> None:
    assert 'name = "rutracker_ext"' in (EXT / "pyproject.toml").read_text(
        encoding="utf-8"
    )
    entry = (EXT / "rutracker_ext" / "__main__.py").read_text(encoding="utf-8")
    for variable in ("DATABASE_URL", "RELEASE_INDEX_PROXY"):
        assert variable in entry, f"{variable} — extension setting"
    assert "python" in (EXT / "Dockerfile").read_text(encoding="utf-8")
