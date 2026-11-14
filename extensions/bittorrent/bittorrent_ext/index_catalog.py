"""Combining catalog export and "has" checks across release indexes (FT-751, FT-594b).

Under `contracts/index-api.md`:
- `GET /v1/catalog`: streamed application/x-ndjson, queries indexes sequentially,
  yields lines as they arrive, skipping non-JSON objects. An index with 404 is skipped;
  no catalog in any index (or no indexes) — 404, not "200 and empty".
  Index unavailable or answered non-200 — 503 before first line, after that stream aborts.
- `POST /v1/has`: queries all indexes concurrently with has_timeout,
  returns true if at least one index returned true. If none answered — 503.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Sequence

import httpx
from fastapi import FastAPI, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, StrictStr

logger = logging.getLogger("bittorrent_ext")


class IndexCatalogError(Exception):
    """Catalog index is unavailable or responded with an error."""


class Pair(BaseModel):
    artist: StrictStr
    title: StrictStr


class HasBody(BaseModel):
    pairs: list[Pair] = Field(min_length=1, max_length=50)


async def _empty_stream() -> AsyncIterator[bytes]:
    if False:
        yield b""


def install_index_catalog(
    app: FastAPI,
    index_urls: Sequence[str] | list[str],
    *,
    has_timeout: float = 2.0,
) -> None:
    urls = list(index_urls)

    @app.get("/v1/catalog", response_model=None)
    async def catalog() -> Response:
        answered: list[str] = []  # indexes that responded with 200

        async def generate_catalog() -> AsyncIterator[bytes]:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(connect=5.0, read=None, write=5.0, pool=None)
            ) as client:
                for base_url in urls:
                    target = f"{base_url.rstrip('/')}/v1/catalog"
                    try:
                        async with client.stream("GET", target) as resp:
                            if resp.status_code == 404:
                                logger.info(
                                    "catalog index status: %d", resp.status_code
                                )
                                continue
                            if resp.status_code != 200:
                                logger.info(
                                    "catalog index status: %d", resp.status_code
                                )
                                raise IndexCatalogError(f"status_{resp.status_code}")
                            answered.append(base_url)
                            async for raw_line in resp.aiter_lines():
                                line = raw_line.strip()
                                if not line:
                                    continue
                                try:
                                    obj = json.loads(line)
                                except (json.JSONDecodeError, ValueError):
                                    continue
                                if not isinstance(obj, dict):
                                    continue
                                yield (line + "\n").encode("utf-8")
                    except IndexCatalogError:
                        raise
                    except (httpx.HTTPError, Exception) as exc:
                        logger.info("catalog index error: %s", type(exc).__name__)
                        raise IndexCatalogError(type(exc).__name__) from exc

        gen = generate_catalog()
        try:
            first_chunk = await anext(gen)
        except StopAsyncIteration:
            first_chunk = None
        except IndexCatalogError:
            return JSONResponse({"error": "unavailable"}, status_code=503)

        if first_chunk is None:
            if not answered:
                # "Empty" would be taken by core as "nothing to play" and erase the catalog.
                return JSONResponse({"error": "not_found"}, status_code=404)
            return StreamingResponse(_empty_stream(), media_type="application/x-ndjson")

        async def stream_with_first() -> AsyncIterator[bytes]:
            yield first_chunk
            async for chunk in gen:
                yield chunk

        return StreamingResponse(stream_with_first(), media_type="application/x-ndjson")

    @app.post("/v1/has")
    async def has(body: HasBody) -> JSONResponse:
        if not urls:
            return JSONResponse({"error": "unavailable"}, status_code=503)

        expected_count = len(body.pairs)
        payload = {
            "pairs": [{"artist": p.artist, "title": p.title} for p in body.pairs]
        }

        async def _ask_index(
            client: httpx.AsyncClient, base_url: str
        ) -> list[bool] | None:
            target = f"{base_url.rstrip('/')}/v1/has"
            try:
                async with asyncio.timeout(has_timeout):
                    resp = await client.post(
                        target,
                        json=payload,
                        timeout=has_timeout,
                    )
                    if resp.status_code != 200:
                        logger.info("has index status: %d", resp.status_code)
                        return None
                    data = resp.json()
                    if not isinstance(data, dict):
                        return None
                    hits = data.get("hits")
                    if not isinstance(hits, list) or len(hits) != expected_count:
                        return None
                    if not all(type(x) is bool for x in hits):
                        return None
                    return hits
            except TimeoutError:
                logger.info("has index error: TimeoutError")
                return None
            except (httpx.HTTPError, Exception) as exc:  # noqa: BLE001
                logger.info("has index error: %s", type(exc).__name__)
                return None

        async with httpx.AsyncClient() as client:
            results = await asyncio.gather(*(_ask_index(client, url) for url in urls))

        valid_hits = [r for r in results if isinstance(r, list)]
        if not valid_hits:
            return JSONResponse({"error": "unavailable"}, status_code=503)

        combined = [any(h[i] for h in valid_hits) for i in range(expected_count)]
        return JSONResponse({"hits": combined})
