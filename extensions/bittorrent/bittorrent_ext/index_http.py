"""Release index under `contracts/index-api.md` (FT-593): BitTorrent queries RuTracker.

Previously, the custom release list lived in core (`ReleaseIndexAdapter`); now it is
served by a dedicated extension via a concise HTTP contract. The candidate arrives in
the same shape as with the former core adapter — subsequently verified identically
(artist threshold, file selection by title, file tags).
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from bittorrent_ext.rqbit import magnet_info_hash

logger = logging.getLogger("bittorrent_ext")


class HttpIndexAdapter:
    """Release index under `contracts/index-api.md`.

    Calls `POST {url}/v1/candidates` with artist and title. Failure or
    timeout yields an empty result: Dead or slow index must not hold up playback.
    """

    name = "index"

    def __init__(self, url: str, timeout: float = 3.0) -> None:
        self.url = url.rstrip("/")
        self._timeout = timeout

    def discover(self, track: dict[str, Any]) -> list[dict[str, Any]]:
        artist = str(track.get("artist") or "").strip()
        title = str(track.get("title") or "").strip()
        if not artist or not title:
            # Empty artist or title — nothing to query the index for.
            return []
        try:
            response = httpx.post(
                f"{self.url}/v1/candidates",
                json={"artist": artist, "title": title},
                timeout=self._timeout,
            )
            response.raise_for_status()
            items = response.json().get("items") or []
        except (httpx.HTTPError, ValueError, AttributeError) as exc:
            # Only exception class: URL, artist, and title do not go into the log.
            logger.info("index discover failed: %s", type(exc).__name__)
            return []
        return [self._candidate(item) for item in items]

    def _candidate(self, item: dict[str, Any]) -> dict[str, Any]:
        locator = str(item.get("source_locator") or "") or None
        info_hash = magnet_info_hash(locator) if locator else None
        title = str(item.get("title") or "")
        return {
            "adapter": self.name,
            "title": title,
            "artist": "",
            "file_path": title,
            "info_hash": (info_hash or "").casefold(),
            "file_index": 0,
            "size": item.get("size"),
            "codec_hint": None,
            "duration_ms": None,
            "duration_hint": None,
            "tags": {},
            "track_id": None,
            "source_locator": locator,
            "seeders": item.get("seeders"),
            "analog": bool(item.get("analog")),
        }