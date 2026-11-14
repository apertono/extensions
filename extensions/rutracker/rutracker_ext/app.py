"""RuTracker extension implementing `contracts/index-api.md` (FT-593, P8).

The releases list (`releases`), seeder crawler, and the core's `ReleaseIndexAdapter`
were moved here without rewriting (migration, not a rewrite). Externally —
a compact contract: `POST /v1/candidates` is queried by the BitTorrent extension, and
the seeder crawler runs on its own timer (previously woken by pressing Play in the core).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import random
import time
from collections.abc import Callable
from typing import Any

import httpx
from fastapi import FastAPI, Request
from pydantic import BaseModel

from rutracker_ext.book_routes import install_book_routes
from rutracker_ext.catalog_routes import install_catalog_routes
from rutracker_ext.release_index import (
    ANALOG_FORUMS,
    SEEDERS_REFRESH_S,
    TrackerBusy,
    api_client,
    magnet_for,
    refresh_daily,
    search,
    seeders_age_s,
)
from rutracker_ext.schema import apply_schema

logger = logging.getLogger("rutracker_ext")

# FT-116: be gentle with the tracker.
# Each install walks at its own hour: the daily threshold gets a random shift.
ROBOT_JITTER_S = 6 * 3600.0
# A server nobody searched for a week does not walk; the first search wakes it.
IDLE_AFTER_S = 7 * 24 * 3600.0
# "Slow down" without Retry-After: keep away this long; with it — at least this.
BUSY_PAUSE_S = 6 * 3600.0
# Searches are what make the walk worth it; the catalogue export for the core is not.
_ACTIVITY_PATHS = frozenset({"/v1/candidates", "/v1/book_candidates"})


class RobotState:
    """When someone last searched and until when the tracker asked us to keep away."""

    def __init__(self, jitter_s: float) -> None:
        self.jitter_s = jitter_s
        # A fresh start is not a search: the robot waits for the first one.
        self.last_used = float("-inf")
        self.quiet_until = 0.0


class CandidateBody(BaseModel):
    """Contract request: exactly two fields, both required."""

    artist: str
    title: str


def _items(rows: Any) -> list[dict[str, Any]]:
    """Candidates in `contracts/index-api.md` format, best first."""
    return [
        {
            "title": row["title"],
            "size": row["size_bytes"],
            "seeders": row["seeders"],
            "source_locator": magnet_for(row["info_hash"]),
            "analog": row["forum_id"] in ANALOG_FORUMS,
        }
        for row in rows
    ]


async def _apply_schema(database_url: str) -> None:
    await apply_schema(database_url)


def _walk_safely(
    database_url: str,
    api: Callable[[], httpx.Client],
    state: RobotState,
    idle_after_s: float,
) -> None:
    """Single robot pass: same as `_refresh_daily_safely` in the core.

    Index is empty (`seeders_age_s` → None) — nowhere to go. Seeders fresher than
    `SEEDERS_REFRESH_S` plus this install's shift — no second walk today. Nobody
    searched for `idle_after_s` — no walk at all. The tracker asked to slow down —
    keep away until the time it named. Otherwise `refresh_daily`: feed, then seeders.
    """
    now = time.monotonic()
    if now < state.quiet_until or now - state.last_used > idle_after_s:
        return
    try:
        age = asyncio.run(seeders_age_s(database_url))
        if age is None or age < SEEDERS_REFRESH_S + state.jitter_s:
            return
        with api() as client:
            asyncio.run(refresh_daily(database_url, client))
    except TrackerBusy as exc:
        pause = max(exc.retry_after_s or 0.0, BUSY_PAUSE_S)
        state.quiet_until = time.monotonic() + pause
        logger.warning("release robot: tracker asked to slow down, next try in %d s", int(pause))
    except Exception as exc:  # noqa: BLE001
        # No song names, releases, magnets, or hashes — only error class.
        logger.warning("release robot failed: %s", type(exc).__name__)


async def _robot(
    database_url: str,
    api: Callable[[], httpx.Client],
    every_s: float,
    stop: asyncio.Event,
    state: RobotState,
    idle_after_s: float,
) -> None:
    while True:
        try:
            await asyncio.wait_for(stop.wait(), timeout=every_s)
            return
        except TimeoutError:
            pass
        await asyncio.to_thread(_walk_safely, database_url, api, state, idle_after_s)


def create_app(
    *,
    database_url: str,
    api: Callable[[], httpx.Client] | None = None,
    check_every_s: float = 3600.0,
    idle_after_s: float = IDLE_AFTER_S,
) -> FastAPI:
    """Extension: release list implementing the contract and seeder crawler on a timer."""
    def default_client() -> httpx.Client:
        return api_client(os.environ.get("RELEASE_INDEX_PROXY") or None)

    make_client: Callable[[], httpx.Client] = api or default_client
    state = RobotState(jitter_s=random.uniform(0.0, ROBOT_JITTER_S))

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI):
        await _apply_schema(database_url)
        stop = asyncio.Event()
        task = asyncio.create_task(
            _robot(database_url, make_client, check_every_s, stop, state, idle_after_s)
        )
        try:
            yield
        finally:
            stop.set()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    app = FastAPI(title="Apertono RuTracker extension", lifespan=lifespan)
    app.state.robot_jitter_s = state.jitter_s

    @app.middleware("http")
    async def _note_activity(request: Request, call_next):  # type: ignore[no-untyped-def]
        if request.url.path in _ACTIVITY_PATHS:
            state.last_used = time.monotonic()
        return await call_next(request)
    install_book_routes(app, database_url=database_url)
    install_catalog_routes(app, database_url=database_url)

    @app.get("/v1/health")
    def health() -> dict[str, bool]:
        return {"ok": True}

    @app.post("/v1/candidates")
    async def candidates(body: CandidateBody) -> dict[str, list[dict[str, Any]]]:
        if not body.artist.strip() or not body.title.strip():
            return {"items": []}
        try:
            rows = await search(database_url, body.artist, body.title)
        except Exception as exc:  # noqa: BLE001
            # Own database is unavailable — empty response, matching the core adapter.
            logger.info("candidates failed: %s", type(exc).__name__)
            return {"items": []}
        return {"items": _items(rows)}

    return app