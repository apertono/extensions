"""RuTracker extension schema (FT-593): tables for moved modules.

`schema.sql` is assembled from `server/migrations/` with `IF NOT EXISTS`: applied
on an empty database, but on production (tables already exist) does not change anything.
The extension applies it itself on application start (`app.create_app`); tests use the same call.
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

import asyncpg

SQL = Path(__file__).with_name("schema.sql")
# After `scripts/p8_move.py apply`, tables live in the `rutracker` schema; before that and
# on an empty database — in `public`. PostgreSQL ignores non-existent schemas in search_path.
SEARCH_PATH = "rutracker,public"


def own_schema_url(database_url: str) -> str:
    """Database URL where queries without schema names check `rutracker` first.

    asyncpg passes unknown URL parameters to the server as session settings.
    Without this, after table relocation `schema.sql` would silently create empty copies in `public`.
    """
    parts = urlsplit(database_url)
    query = [(k, v) for k, v in parse_qsl(parts.query) if k != "search_path"]
    query.append(("search_path", SEARCH_PATH))
    return parts._replace(query=urlencode(query)).geturl()


async def apply_schema(database_url: str) -> None:
    conn = await asyncpg.connect(database_url)
    try:
        await conn.execute(SQL.read_text(encoding="utf-8"))
    finally:
        await conn.close()