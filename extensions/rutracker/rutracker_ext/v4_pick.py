from __future__ import annotations

from typing import Any
import asyncpg

from rutracker_ext.matching import pick_edition_candidate


async def select_release(conn: asyncpg.Connection, release_id: str) -> None:
    """Select the best file matching requested edition and version for release_id."""
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS v4_pick_choice (
            release_id text PRIMARY KEY,
            path text,
            version text,
            fingerprint text,
            identity boolean NOT NULL,
            accepted boolean NOT NULL
        )
    """)

    req_row = await conn.fetchrow(
        "SELECT title, artist, edition, version FROM v4_pick_request WHERE release_id = $1",
        release_id,
    )
    if not req_row:
        return

    track: dict[str, Any] = {
        "title": req_row["title"],
        "artist": req_row["artist"],
        "edition": req_row["edition"],
        "version": req_row["version"],
    }

    ed_rows = await conn.fetch("SELECT name, kind FROM v4_pick_edition")
    known_editions = {row["name"]: row["kind"] for row in ed_rows}

    file_rows = await conn.fetch(
        "SELECT path, size, edition, tags, fingerprint FROM v4_pick_file WHERE release_id = $1",
        release_id,
    )
    files = [dict(row) for row in file_rows]

    chosen = pick_edition_candidate(
        track,
        files,
        known_editions,
        requested_edition=track["edition"],
        requested_version=track["version"],
    )

    if chosen is not None:
        await conn.execute("""
            INSERT INTO v4_pick_choice (release_id, path, version, fingerprint, identity, accepted)
            VALUES ($1, $2, $3, $4, $5, $6)
            ON CONFLICT (release_id) DO UPDATE SET
                path = EXCLUDED.path,
                version = EXCLUDED.version,
                fingerprint = EXCLUDED.fingerprint,
                identity = EXCLUDED.identity,
                accepted = EXCLUDED.accepted
        """, release_id, chosen["path"], chosen["version"], chosen["fingerprint"], chosen["identity"], chosen["accepted"])
    else:
        await conn.execute("""
            INSERT INTO v4_pick_choice (release_id, path, version, fingerprint, identity, accepted)
            VALUES ($1, $2, $3, $4, $5, $6)
            ON CONFLICT (release_id) DO UPDATE SET
                path = EXCLUDED.path,
                version = EXCLUDED.version,
                fingerprint = EXCLUDED.fingerprint,
                identity = EXCLUDED.identity,
                accepted = EXCLUDED.accepted
        """, release_id, None, None, None, False, False)


async def remember_verified(
    conn: asyncpg.Connection, song_key: str, fingerprint: str, version: str
) -> None:
    """Store verified fingerprint and version in v4_play_memory without touching user preferences."""
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS v4_play_memory (
            song_key text PRIMARY KEY,
            fingerprint text NOT NULL,
            version text NOT NULL
        )
    """)
    await conn.execute("""
        INSERT INTO v4_play_memory (song_key, fingerprint, version)
        VALUES ($1, $2, $3)
        ON CONFLICT (song_key) DO UPDATE SET
            fingerprint = EXCLUDED.fingerprint,
            version = EXCLUDED.version
    """, song_key, fingerprint, version)
