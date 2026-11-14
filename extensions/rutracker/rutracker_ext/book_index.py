"""Audiobooks in our own release list of RuTracker (FT-722, Кн-1b, Р-A99, Р-A105).

The "Audiobooks" forum (category 33) is loaded from the same dump as music, but into
its own table `book_releases`: music search does not see it, book search does not see music.
The language of a book comes from the forum: "in foreign languages" -> by the words of the title, otherwise
`ru`. Search returns only what can be played: with seeders and within 5 MiB...20 GiB.

Titles, hashes and query text are not written to the log.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Iterator
from typing import IO, Any

import asyncpg

from .names import norm

BOOK_CATEGORY = "33"
DELETED = "[УДАЛЕНО]"
MIN_SIZE = 5 * 1024 * 1024
MAX_SIZE = 20 * 1024 * 1024 * 1024
COLUMNS = (
    "topic_id",
    "info_hash",
    "forum_id",
    "size_bytes",
    "title",
    "title_norm",
    "language",
)

# A language word - as a whole word and without foreign meanings ("нем" without a dot is "о нем",
# "исп." is a performer, "ИТ" is computer science, "Вранглер" is not "англ"). `ENG` -
# only in capitals: lowercase "eng" occurs in German text. If there are words of several
# languages, the first in this list wins.
LANGUAGE_WORDS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("en", re.compile(r"\bENG\b|\b(?i:english)\b|\b(?i:англ)", re.UNICODE)),
    ("de", re.compile(r"\b(?i:deutsch|german|нем\.|немецк)", re.UNICODE)),
    ("fr", re.compile(r"\b(?i:fran[cç]ais|french|француз)", re.UNICODE)),
    ("es", re.compile(r"\b(?i:espa[nñ]ol|spanish|испанск)", re.UNICODE)),
    ("it", re.compile(r"\b(?i:italiano|italian|итальян)", re.UNICODE)),
    ("uk", re.compile(r"\b(?i:українськ|украинск|ukrainian)", re.UNICODE)),
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS book_releases (
    topic_id bigint PRIMARY KEY,
    info_hash text NOT NULL,
    forum_id integer NOT NULL,
    size_bytes bigint,
    title text NOT NULL,
    title_norm text NOT NULL,
    language text
);
CREATE INDEX IF NOT EXISTS book_releases_title_fts
    ON book_releases USING gin (to_tsvector('simple', title_norm));
CREATE TABLE IF NOT EXISTS release_seeders (
    topic_id bigint PRIMARY KEY,
    seeders integer NOT NULL,
    checked_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE release_seeders ADD COLUMN IF NOT EXISTS info_hash text;
"""

SEARCH_SQL = """
SELECT b.info_hash AS id, b.title, b.size_bytes AS size, b.language, s.seeders AS popularity
FROM book_releases b
LEFT JOIN release_seeders s ON s.topic_id = b.topic_id
WHERE to_tsvector('simple', b.title_norm) @@ plainto_tsquery('simple', $1)
  AND COALESCE(s.seeders, 1) > 0
  AND (b.size_bytes IS NULL OR b.size_bytes BETWEEN $3 AND $4)
ORDER BY s.seeders DESC NULLS LAST, b.topic_id
LIMIT $2
"""


def _subtree(
    tree: dict[str, Any], category: str, only: set[int] | None = None
) -> set[int]:
    forums: set[int] = set()
    for parent, children in (tree.get("tree", {}).get(category) or {}).items():
        if only is None or int(parent) in only:
            forums.add(int(parent))
            forums.update(int(child) for child in children)
    return forums


def book_forums(tree: dict[str, Any]) -> set[int]:
    """Numbers of the audiobook forums (category 33) with subforums."""
    return _subtree(tree, BOOK_CATEGORY)


def foreign_book_forums(tree: dict[str, Any]) -> set[int]:
    """Audiobook forums 'in foreign languages' with subforums."""
    names = tree.get("f", {})
    foreign = {
        int(parent)
        for parent in (tree.get("tree", {}).get(BOOK_CATEGORY) or {})
        if "иностран" in str(names.get(str(parent), "")).casefold()
    }
    return _subtree(tree, BOOK_CATEGORY, foreign)


def book_language(title: str, foreign: bool) -> str | None:
    """`ru` for a non-foreign forum; otherwise a code by the words of the title, or None."""
    if not foreign:
        return "ru"
    for code, pattern in LANGUAGE_WORDS:
        if pattern.search(title):
            return code
    return None


def parse_book_dump(
    stream: IO[bytes], forums: set[int], foreign: set[int]
) -> Iterator[tuple[Any, ...]]:
    """Rows for `book_releases` from the dump XML, only from the `forums` forums."""
    seen: set[int] = set()
    for _event, element in ET.iterparse(stream, events=("end",)):
        if element.tag != "torrent" or element.get("id") is None:
            continue
        forum = element.find("forum")
        torrent = element.find("torrent")
        forum_id = int(forum.get("id") or 0) if forum is not None else 0
        info_hash = (torrent.get("hash") or "") if torrent is not None else ""
        topic_id = int(element.get("id") or 0)
        title = (element.findtext("title") or "").strip()
        if (
            forum_id in forums
            and info_hash
            and topic_id not in seen
            and not title.startswith(DELETED)
        ):
            seen.add(topic_id)
            size = element.get("size") or ""
            yield (
                topic_id,
                info_hash.casefold(),
                forum_id,
                int(size) if size.isdigit() else None,
                title,
                norm(title),
                book_language(title, forum_id in foreign),
            )
        element.clear()


async def apply_book_schema(database_url: str) -> None:
    conn = await asyncpg.connect(database_url)
    try:
        await conn.execute(SCHEMA)
    finally:
        await conn.close()


async def load_books(
    database_url: str, rows: Iterable[tuple[Any, ...]], batch: int = 20000
) -> int:
    """Replace the whole book list in one transaction. Returns the number of rows."""
    conn = await asyncpg.connect(database_url)
    try:
        total = 0
        async with conn.transaction():
            await conn.execute("TRUNCATE book_releases")
            chunk: list[tuple[Any, ...]] = []
            for row in rows:
                chunk.append(row)
                if len(chunk) >= batch:
                    await conn.copy_records_to_table(
                        "book_releases", records=chunk, columns=COLUMNS
                    )
                    total += len(chunk)
                    chunk = []
            if chunk:
                await conn.copy_records_to_table(
                    "book_releases", records=chunk, columns=COLUMNS
                )
                total += len(chunk)
        return total
    finally:
        await conn.close()


async def search_books(
    database_url: str, query: str, limit: int = 20
) -> list[dict[str, Any]]:
    """Books that have all the query words, first those with more seeders."""
    words = norm(query)
    if len(words.replace(" ", "")) < 2:
        return []
    conn = await asyncpg.connect(database_url)
    try:
        rows = await conn.fetch(SEARCH_SQL, words, limit, MIN_SIZE, MAX_SIZE)
    finally:
        await conn.close()
    return [dict(row) for row in rows]
