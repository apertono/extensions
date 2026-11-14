"""RuTracker books external API (FT-727, Кн-1b): BitTorrent search and dump loading.

`POST /v1/book_candidates` serves books from the database to the BitTorrent extension.
`load_from` and the `load` command load books from a dump into `book_releases`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import lzma
import os
import re
import sys
from typing import IO, Any

import asyncpg
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from rutracker_ext.book_index import (
    apply_book_schema,
    book_forums,
    foreign_book_forums,
    load_books,
    parse_book_dump,
    search_books,
)
from rutracker_ext.release_index import api_client, fetch_json, magnet_for
from rutracker_ext.schema import own_schema_url

MAX_QUERY = 200
MAX_LIMIT = 50
DEFAULT_LIMIT = 20
BOOK_ID = re.compile(r"[0-9a-fA-F]{40}")


def install_book_routes(app: FastAPI, *, database_url: str) -> None:
    """Register the /v1/book_candidates route in the FastAPI application."""

    @app.post("/v1/book_locator")
    async def book_locator(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse(status_code=400, content={"error": "bad_request"})
        book_id = body.get("id") if isinstance(body, dict) else None
        if not isinstance(book_id, str) or not BOOK_ID.fullmatch(book_id):
            return JSONResponse(status_code=400, content={"error": "bad_request"})
        return JSONResponse({"source_locator": magnet_for(book_id)})

    @app.post("/v1/book_candidates")
    async def book_candidates(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse(status_code=400, content={"error": "bad_request"})

        if not isinstance(body, dict):
            return JSONResponse(status_code=400, content={"error": "bad_request"})

        query = body.get("query")
        if not isinstance(query, str):
            return JSONResponse(status_code=400, content={"error": "bad_request"})

        if not query.strip() or len(query) > MAX_QUERY:
            return JSONResponse(status_code=400, content={"error": "bad_request"})

        limit_val = body.get("limit", DEFAULT_LIMIT)
        if isinstance(limit_val, bool) or not isinstance(limit_val, int):
            return JSONResponse(status_code=400, content={"error": "bad_request"})

        if not (1 <= limit_val <= MAX_LIMIT):
            return JSONResponse(status_code=400, content={"error": "bad_request"})

        try:
            rows = await search_books(database_url, query, limit=limit_val)
        except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError):
            return JSONResponse(status_code=503, content={"error": "unavailable"})

        items = [
            {
                "id": row["id"],
                "title": row["title"],
                "size": row["size"],
                "language": row["language"],
                "popularity": row["popularity"],
            }
            for row in rows
        ]
        return JSONResponse(status_code=200, content={"items": items})


async def load_from(
    database_url: str,
    stream: IO[bytes],
    tree: dict[str, Any],
) -> dict[str, int]:
    """Schema and book loading from a dump stream. Returns the count of books and forums."""
    forums = book_forums(tree)
    foreign = foreign_book_forums(tree)
    await apply_book_schema(database_url)
    loaded = await load_books(database_url, parse_book_dump(stream, forums, foreign))
    return {"loaded": loaded, "forums": len(forums)}


def main(argv: list[str]) -> int:
    """`load [file|-]` — dump audiobooks into the database (xz, '-' from stdin)."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    command = argv[0] if argv else ""
    if command == "load":
        database_url = own_schema_url(os.environ["DATABASE_URL"])
        proxy = os.environ.get("RELEASE_INDEX_PROXY") or None
        source = argv[1] if len(argv) > 1 else "-"
        with api_client(proxy) as client:
            tree = fetch_json(client, "static/cat_forum_tree")["result"]
        if source == "-":
            with lzma.open(sys.stdin.buffer) as stream:
                result = asyncio.run(load_from(database_url, stream, tree))
        else:
            with lzma.open(source, "rb") as stream:
                result = asyncio.run(load_from(database_url, stream, tree))
        print(json.dumps(result))
        return 0
    print(main.__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
