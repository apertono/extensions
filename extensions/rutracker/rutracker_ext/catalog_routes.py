"""RuTracker catalogue HTTP routes: GET /v1/catalog and POST /v1/has (FT-750)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator

import asyncpg
from fastapi import FastAPI, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from rutracker_ext.catalog_export import export_lines, has


class Pair(BaseModel):
    artist: str
    title: str


class HasRequest(BaseModel):
    pairs: list[Pair] = Field(min_length=1, max_length=50)


def install_catalog_routes(app: FastAPI, *, database_url: str) -> None:
    """Install the /v1/catalog and /v1/has routes onto the given FastAPI app."""

    @app.get("/v1/catalog")
    async def catalog() -> Response:
        try:
            conn = await asyncpg.connect(database_url, timeout=2.0)
        except (
            asyncpg.PostgresError,
            asyncpg.InterfaceError,
            OSError,
            TimeoutError,
        ):
            return JSONResponse(status_code=503, content={"error": "unavailable"})

        async def stream() -> AsyncIterator[str]:
            try:
                async for item in export_lines(conn):
                    yield json.dumps(item, ensure_ascii=False) + "\n"
            finally:
                if not conn.is_closed():
                    await conn.close()

        return StreamingResponse(stream(), media_type="application/x-ndjson")

    @app.post("/v1/has")
    async def has_route(body: HasRequest) -> Response:
        try:
            hits = await has(
                database_url,
                [{"artist": p.artist, "title": p.title} for p in body.pairs],
            )
            return JSONResponse({"hits": hits})
        except (
            asyncpg.PostgresError,
            asyncpg.InterfaceError,
            OSError,
            TimeoutError,
        ):
            return JSONResponse(status_code=503, content={"error": "unavailable"})
