"""FT-595/FT-598: after `p8_move.py apply` the tables live in schema `rutracker`.

The extension must find them there. Without `search_path` it would not: its own
`schema.sql` would quietly create empty copies in `public`, and every search
would answer "nothing" on switchover day.
"""

from __future__ import annotations

import asyncio
import inspect
import uuid
from collections.abc import Iterator
from urllib.parse import urlsplit

import asyncpg
import pytest

from rutracker_ext.schema import apply_schema, own_schema_url
from test_book_index import _admin_url


@pytest.fixture
def database_url() -> Iterator[str]:
    admin = _admin_url()
    name = f"rutracker_schema_{uuid.uuid4().hex[:12]}"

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


async def _fetch(url: str, sql: str) -> list[asyncpg.Record]:
    conn = await asyncpg.connect(url)
    try:
        return await conn.fetch(sql)
    finally:
        await conn.close()


async def _move_to_own_schema(url: str) -> None:
    conn = await asyncpg.connect(url)
    try:
        await conn.execute(
            "INSERT INTO releases (topic_id, info_hash, forum_id, title, title_norm) "
            "VALUES (1, $1, 1, $2, $2)",
            "0" * 40,
            "probe",
        )
        await conn.execute("CREATE SCHEMA rutracker")
        await conn.execute("ALTER TABLE public.releases SET SCHEMA rutracker")
        await conn.execute("ALTER TABLE public.release_seeders SET SCHEMA rutracker")
    finally:
        await conn.close()


def test_url_gets_the_schema_and_keeps_its_own_parameters() -> None:
    plain = own_schema_url("postgresql://u:p@db:5432/music")
    assert plain == "postgresql://u:p@db:5432/music?search_path=rutracker%2Cpublic"
    kept = own_schema_url("postgresql://u:p@db:5432/music?sslmode=disable")
    assert "sslmode=disable" in kept
    assert "search_path=rutracker%2Cpublic" in kept
    assert own_schema_url(plain) == plain


def test_moved_tables_are_found_and_no_empty_copies_appear(database_url: str) -> None:
    # The autouse fixture has already installed the tables into `public`.
    asyncio.run(_move_to_own_schema(database_url))
    url = own_schema_url(database_url)

    asyncio.run(apply_schema(url))  # what the extension does on every start

    rows = asyncio.run(_fetch(url, "SELECT title FROM releases"))
    assert [r["title"] for r in rows] == ["probe"]
    where = asyncio.run(
        _fetch(
            database_url,
            "SELECT table_schema FROM information_schema.tables "
            "WHERE table_name IN ('releases', 'release_seeders') ORDER BY 1",
        )
    )
    assert [r["table_schema"] for r in where] == ["rutracker", "rutracker"]


def test_before_the_move_tables_in_public_still_work(database_url: str) -> None:
    url = own_schema_url(database_url)
    asyncio.run(apply_schema(url))
    assert asyncio.run(_fetch(url, "SELECT count(*) AS n FROM releases"))[0]["n"] == 0


def test_every_entry_point_uses_its_own_schema() -> None:
    # The service and the three command-line tools (book dump, release dump and
    # seeders, link build) each read DATABASE_URL themselves.
    import rutracker_ext.__main__ as entry
    from rutracker_ext import book_routes, release_index, v4_link

    for main in (entry.main, book_routes.main, release_index.main, v4_link.main):
        source = inspect.getsource(main)
        assert "own_schema_url(" in source, main.__module__
        assert source.count("DATABASE_URL\"]") == source.count("own_schema_url(os.environ"), main.__module__
