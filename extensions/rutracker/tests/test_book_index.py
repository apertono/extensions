"""Audiobooks in RuTracker's release list (FT-722, Кн-1b, Р-A99, Р-A105).

Lead check. The "Audiobooks" section (category 33) loads from the same dump
as music, but into its own `book_releases` table: music search does not see it,
book search does not see music. Book language is determined by section: "in foreign languages" →
by words in the title, otherwise `ru` (Р-A105 item 5). Search returns only playable
items: without seeders (`0`) and outside 5 MiB…20 GiB — excluded.
"""

from __future__ import annotations

import asyncio
import io
import logging
import lzma
import uuid
from collections.abc import Iterator
from urllib.parse import urlsplit

import asyncpg
import pytest
from rutracker_ext.book_index import (
    apply_book_schema,
    book_forums,
    book_language,
    foreign_book_forums,
    load_books,
    parse_book_dump,
    search_books,
)
from rutracker_ext.release_index import load, music_forums, parse_dump, search

ROCK = 1702
FICTION, FICTION_SUB, FOREIGN, FOREIGN_SUB = 2387, 2388, 2389, 2390
TREE = {
    "c": {"22": "Рок-музыка", "33": "Аудиокниги"},
    "f": {
        str(ROCK): "Рок",
        str(FICTION): "Художественная литература",
        str(FICTION_SUB): "Русская проза",
        str(FOREIGN): "Аудиокниги на иностранных языках",
        str(FOREIGN_SUB): "Fiction",
    },
    "tree": {
        "22": {str(ROCK): []},
        "33": {str(FICTION): [FICTION_SUB], str(FOREIGN): [FOREIGN_SUB]},
    },
}
MIB = 1024 * 1024
GIB = 1024 * MIB


def _torrent(
    topic: int, forum: int, title: str, size: int = 500 * MIB, content: str = ""
) -> str:
    return f"""<torrent id="{topic}" registred_at="2021.04.25 04:36:00" unixts="1619314560" size="{size}">
 <title>{title}</title>
 <torrent hash="{topic:040X}" tracker_id="1"/>
 <forum id="{forum}"><![CDATA[раздел]]></forum>
 <content>{content}</content>
</torrent>"""


WAR = _torrent(
    201,
    FICTION,
    "Толстой Лев - Война и мир [Иван Петров, 2011, 128 kbps, MP3]",
    3 * GIB,
)
WAR_SUB = _torrent(
    202,
    FICTION_SUB,
    "Толстой Лев - Война и мир. Том 2 [Анна Сидорова, 2015, MP3]",
    900 * MIB,
)
DUNE = _torrent(
    203, FOREIGN_SUB, "Herbert Frank - Dune [Scott Brick, 2007, ENG, MP3]", 1 * GIB
)
TINY = _torrent(204, FICTION, "Чехов Антон - Каштанка [Чтец, 2010, MP3]", 4 * MIB)
HUGE = _torrent(
    205, FICTION, "Толстой Лев - Война и мир, полное собрание [FLAC]", 21 * GIB
)
ROCK_ALBUM = _torrent(
    101, ROCK, "(Rock) [CD] Война и мир - Live - 2004, FLAC", 400 * MIB
)


def _dump(*torrents: str) -> io.BytesIO:
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n<torrents>\n'
        + "\n".join(torrents)
        + "\n</torrents>"
    )
    return io.BytesIO(lzma.compress(xml.encode()))


def _rows(*torrents: str) -> list[tuple]:
    with lzma.open(_dump(*torrents)) as stream:
        return list(
            parse_book_dump(stream, book_forums(TREE), foreign_book_forums(TREE))
        )


def _admin_url() -> str:
    import os

    return (
        os.environ.get("RUTRACKER_TEST_DATABASE_URL")
        or os.environ.get("DATABASE_URL")
        or "postgresql://music@127.0.0.1:55432/postgres"
    )


@pytest.fixture
def database_url() -> Iterator[str]:
    admin = _admin_url()
    name = f"rutracker_books_{uuid.uuid4().hex[:12]}"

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


def _load_books(url: str, *torrents: str) -> None:
    async def run() -> None:
        await apply_book_schema(url)
        await load_books(url, _rows(*torrents))

    asyncio.run(run())


def _seeders(url: str, counts: dict[int, int]) -> None:
    async def run() -> None:
        conn = await asyncpg.connect(url)
        try:
            for topic, seeders in counts.items():
                await conn.execute(
                    "INSERT INTO release_seeders (topic_id, seeders) VALUES ($1, $2) "
                    "ON CONFLICT (topic_id) DO UPDATE SET seeders = EXCLUDED.seeders",
                    topic,
                    seeders,
                )
        finally:
            await conn.close()

    asyncio.run(run())


def _find(url: str, query: str, limit: int = 20) -> list[dict]:
    return asyncio.run(search_books(url, query, limit))


# --- sections and language ---------------------------------------------------


def test_book_forums_are_category_33_with_children() -> None:
    assert book_forums(TREE) == {FICTION, FICTION_SUB, FOREIGN, FOREIGN_SUB}
    assert ROCK not in book_forums(TREE)
    assert book_forums({"tree": {}}) == set()


def test_foreign_forums_by_name_with_children() -> None:
    assert foreign_book_forums(TREE) == {FOREIGN, FOREIGN_SUB}


def test_music_forums_do_not_take_books() -> None:
    assert not (music_forums(TREE) & book_forums(TREE))


@pytest.mark.parametrize(
    ("title", "foreign", "language"),
    [
        ("Толстой Лев - Война и мир [ENG]", False, "ru"),
        ("Herbert Frank - Dune [Scott Brick, 2007, ENG, MP3]", True, "en"),
        ("Orwell George - 1984 (English) [MP3]", True, "en"),
        ("Кафка Франц - Процесс [нем., MP3]", True, "de"),
        ("Kafka Franz - Der Process [Deutsch, MP3]", True, "de"),
        ("Hugo Victor - Les Misérables [Français, MP3]", True, "fr"),
        ("Cervantes - Don Quijote [Español, MP3]", True, "es"),
        ("Eco Umberto - Il nome della rosa [Italiano]", True, "it"),
        ("Шевченко - Кобзар [українською, MP3]", True, "uk"),
        ("Somebody - Something [MP3]", True, None),
        # Blind Gemini 1 (FT-722): language word must be a whole word and not an unintended match.
        ("Pratchett Terry - Mort (исп. Nigel Planer) [MP3]", True, None),
        ("Smith - Вранглер и джанглы [MP3]", True, None),
        ("Архитектура ИТ-систем [MP3]", True, None),
        ("Воспоминания о нем [MP3]", True, None),
        ("Zweig Stefan - Schachnovelle (eng befreundet) [Deutsch, MP3]", True, "de"),
        ("Dickens - Oliver Twist [англ., MP3]", True, "en"),
    ],
)
def test_language_from_forum_and_title(
    title: str, foreign: bool, language: str | None
) -> None:
    assert book_language(title, foreign) == language


# --- dump parsing ------------------------------------------------------------


def test_dump_takes_only_books_with_language() -> None:
    rows = _rows(WAR, DUNE, ROCK_ALBUM)
    by_topic = {row[0]: row for row in rows}
    assert set(by_topic) == {201, 203}
    _topic, info_hash, forum_id, size, title, title_norm, language = by_topic[201]
    assert info_hash == f"{201:040X}".casefold()
    assert forum_id == FICTION and size == 3 * GIB
    assert title.startswith("Толстой Лев - Война и мир")
    assert "война" in title_norm and language == "ru"
    assert by_topic[203][6] == "en"


def test_dump_skips_deleted_duplicate_and_hashless() -> None:
    deleted = _torrent(206, FICTION, "[УДАЛЕНО] Толстой Лев - Анна Каренина")
    no_hash = WAR.replace(f'hash="{201:040X}"', 'hash=""').replace(
        'id="201"', 'id="207"'
    )
    rows = _rows(WAR, WAR, deleted, no_hash)
    assert [row[0] for row in rows] == [201]


def test_dump_size_may_be_unknown() -> None:
    unknown = WAR.replace(f'size="{3 * GIB}"', 'size=""')
    assert _rows(unknown)[0][3] is None


# --- search ------------------------------------------------------------------


def test_book_is_found_with_language_and_popularity(database_url: str) -> None:
    _load_books(database_url, WAR, WAR_SUB, DUNE)
    _seeders(database_url, {201: 40, 202: 3})
    items = _find(database_url, "война и мир")
    assert [item["id"] for item in items] == [
        f"{201:040X}".casefold(),
        f"{202:040X}".casefold(),
    ]
    first = items[0]
    assert set(first) == {"id", "title", "size", "language", "popularity"}
    assert (
        first["popularity"] == 40
        and first["language"] == "ru"
        and first["size"] == 3 * GIB
    )
    english = _find(database_url, "dune")
    assert [(item["id"], item["language"]) for item in english] == [
        (f"{203:040X}".casefold(), "en")
    ]


def test_unknown_seeders_stay_after_known(database_url: str) -> None:
    _load_books(database_url, WAR, WAR_SUB)
    _seeders(database_url, {202: 1})
    items = _find(database_url, "толстой")
    assert [item["id"][-3:] for item in items] == [
        "0ca",
        "0c9",
    ]  # 202 (1 seed), then 201 (unknown)
    assert items[1]["popularity"] is None


def test_nobody_seeding_is_not_returned(database_url: str) -> None:
    _load_books(database_url, WAR, WAR_SUB)
    _seeders(database_url, {201: 0, 202: 2})
    assert [item["id"][-3:] for item in _find(database_url, "война")] == ["0ca"]


def test_too_small_and_too_big_are_not_returned(database_url: str) -> None:
    _load_books(database_url, TINY, HUGE, WAR)
    found = {item["id"][-3:] for item in _find(database_url, "толстой")} | {
        item["id"][-3:] for item in _find(database_url, "каштанка")
    }
    assert found == {"0c9"}


def test_limit_short_query_and_nothing(database_url: str) -> None:
    _load_books(database_url, WAR, WAR_SUB)
    assert len(_find(database_url, "война", limit=1)) == 1
    assert _find(database_url, "в") == []
    assert (
        _find(database_url, "и") == []
    )  # single letter is not a query, even though 'и' is in the title
    assert _find(database_url, "   ") == []
    assert _find(database_url, "несуществующая книга") == []


def test_books_and_music_do_not_mix(database_url: str) -> None:
    async def music() -> list:
        with lzma.open(_dump(ROCK_ALBUM, WAR)) as stream:
            await load(database_url, parse_dump(stream, music_forums(TREE)))
        return await search(database_url, "Война и мир", "Live")

    _load_books(database_url, WAR, ROCK_ALBUM)
    assert [row["topic_id"] for row in asyncio.run(music())] == [101]
    assert {item["id"][-3:] for item in _find(database_url, "война и мир")} == {"0c9"}


def test_reload_replaces_the_list(database_url: str) -> None:
    _load_books(database_url, WAR)
    _load_books(database_url, DUNE)
    assert _find(database_url, "война") == []
    assert len(_find(database_url, "dune")) == 1


def test_schema_twice_is_fine(database_url: str) -> None:
    asyncio.run(apply_book_schema(database_url))
    asyncio.run(apply_book_schema(database_url))
    _load_books(database_url, WAR)
    assert len(_find(database_url, "война")) == 1


def test_log_has_no_book_words(
    database_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    _load_books(database_url, WAR, DUNE)
    _find(database_url, "война и мир")
    text = caplog.text.casefold()
    for word in ("война", "толстой", "dune", "herbert", f"{201:040x}"):
        assert word not in text
