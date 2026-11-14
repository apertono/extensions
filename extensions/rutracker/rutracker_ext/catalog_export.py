"""Catalog export and the "does RuTracker have it" check (FT-750, FT-594b)."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Sequence
from typing import Any

import asyncpg

from rutracker_ext.genres import GENRE_BY_FORUM
from rutracker_ext.names import first_artist, norm
from rutracker_ext.release_index import UNPLAYABLE

logger = logging.getLogger("music_stream")

LEADING_TAGS = re.compile(r"^\s*(?:(?:\([^)]*\)|\[[^\]]*\])\s*)+")
TRAILING_TAGS = re.compile(r"(?:\s*(?:\([^)]*\)|\[[^\]]*\]))+\s*$")
ARTIST_SEP = re.compile(r"\s+[-–—]\s+")
YEAR_FIRST = re.compile(r"^\d{4}\b")
NOT_ARTISTS = frozenset(
    {
        "va",
        "v a",
        "various",
        "various artists",
        "сборник",
        "сборники",
        "разные исполнители",
    }
)
MAX_ARTIST_CHARS = 80

BUILD_SQL = """
SELECT r.forum_id, r.title, s.seeders
FROM releases r JOIN release_seeders s ON s.topic_id = r.topic_id
WHERE s.seeders > 0 AND r.title_norm !~ $1
"""

PLAYABLE_PAIRS_SQL = """
SELECT EXISTS (
    SELECT 1 FROM releases r JOIN release_seeders s ON s.topic_id = r.topic_id
    WHERE s.seeders > 0
      AND to_tsvector('simple', r.title_norm) @@ phraseto_tsquery('simple', p.artist)
      AND (to_tsvector('simple', r.title_norm) @@ phraseto_tsquery('simple', p.title)
           OR to_tsvector('simple', r.tracks_norm) @@ phraseto_tsquery('simple', p.title)
           OR (p.bare <> '' AND to_tsvector('simple', r.tracks_norm) @@ phraseto_tsquery('simple', p.bare)))
      AND r.title_norm !~ $3
) AS hit
FROM unnest($1::text[], $2::text[], $4::text[]) WITH ORDINALITY AS p(artist, title, bare, n)
ORDER BY p.n
"""

DESCRIPTOR = re.compile(
    r"\s*[\(\[](?:interlude|intro|outro|skit|(?:feat\.?|ft\.?|featuring|with)\s[^\)\]]*)[\)\]]",
    re.IGNORECASE,
)


def bare_title(title: str) -> str:
    """Title without a parenthesised note; empty if there are no parentheses or one word is left."""
    bare = DESCRIPTOR.sub("", title)
    if bare == title:
        return ""
    phrase = norm(bare)
    return phrase if len(phrase.split()) >= 2 else ""


def artist_and_album(title: str) -> tuple[str, str] | None:
    """Artist and album from a release title by the core rule (artist_of)."""
    parts = ARTIST_SEP.split(LEADING_TAGS.sub("", title))
    if len(parts) < 2 or (len(parts) == 2 and YEAR_FIRST.match(parts[1].strip())):
        return None
    name = TRAILING_TAGS.sub("", parts[0]).strip(" .,:;/")
    key = norm(name)
    if not key or key in NOT_ARTISTS or len(name) > MAX_ARTIST_CHARS:
        return None
    if len(parts) >= 3 and YEAR_FIRST.match(parts[1].strip()):
        album_raw = parts[2]
    else:
        album_raw = parts[1]
    album_clean = LEADING_TAGS.sub("", album_raw)
    album_clean = TRAILING_TAGS.sub("", album_clean).strip(" .,:;/")
    if not album_clean:
        album_clean = name
    return (name, album_clean)


async def export_lines(
    database_url: str | asyncpg.Connection,
) -> AsyncIterator[dict[str, Any]]:
    """Asynchronous stream of catalog rows from live releases."""
    if isinstance(database_url, str):
        conn = await asyncpg.connect(database_url, timeout=2.0)
        own_conn = True
    else:
        conn = database_url
        own_conn = False
    try:
        async with conn.transaction():
            async for forum_id, title, seeders in conn.cursor(
                BUILD_SQL, UNPLAYABLE, prefetch=1000
            ):
                parsed = artist_and_album(title)
                if parsed is None:
                    continue
                artist, album = parsed
                genre = GENRE_BY_FORUM.get(forum_id)
                item: dict[str, Any] = {
                    "artist": artist,
                    "title": album,
                    "album": album,
                    "popularity": int(seeders),
                }
                if genre is not None:
                    item["genre"] = genre
                yield item
    finally:
        if own_conn and not conn.is_closed():
            await conn.close()


def _extract_pair(pair: Any) -> tuple[str, str]:
    if isinstance(pair, dict):
        return str(pair.get("artist") or ""), str(pair.get("title") or "")
    if hasattr(pair, "artist") and hasattr(pair, "title"):
        return str(pair.artist or ""), str(pair.title or "")
    if isinstance(pair, (list, tuple)) and len(pair) >= 2:
        return str(pair[0] or ""), str(pair[1] or "")
    return "", ""


async def has(database_url: str, pairs: Sequence[Any]) -> list[bool]:
    """Check a batch of "artist - title" pairs for presence in one request."""
    if not pairs:
        return []
    parsed = [_extract_pair(p) for p in pairs]
    artists = [first_artist(artist) for artist, _ in parsed]
    titles = [norm(title) for _, title in parsed]
    bares = [bare_title(title) for _, title in parsed]

    conn = None
    try:
        async with asyncio.timeout(2.0):
            conn = await asyncpg.connect(database_url, timeout=2.0, command_timeout=2.0)
            rows = await conn.fetch(
                PLAYABLE_PAIRS_SQL, artists, titles, UNPLAYABLE, bares
            )
    finally:
        if conn is not None and not conn.is_closed():
            await conn.close()

    return [
        bool(artist) and bool(title) and bool(row["hit"])
        for artist, title, row in zip(artists, titles, rows, strict=True)
    ]
