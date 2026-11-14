"""FT-761: space-based eviction in the BitTorrent extension (core `_evict` rules)."""

from __future__ import annotations

from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from typing import Any


def _progress_bytes(torrent: dict[str, Any]) -> int:
    stats = torrent.get("stats")
    if isinstance(stats, dict):
        return max(int(stats.get("progress_bytes") or 0), 0)
    return 0


def choose(
    torrents: list[dict[str, Any]],
    *,
    played: Mapping[str, float],
    pinned: AbstractSet[str],
    live: AbstractSet[str],
    limit_bytes: int,
    min_free_bytes: int,
    free_bytes: int,
) -> list[dict[str, Any]]:
    """Select releases for space-based eviction.

    Pure function: no network and no disk.
    Core rules (`server/app/main.py` `_evict`):
    - Must free need = max(total - limit_bytes, min_free_bytes - free_bytes, 0) bytes.
    - Candidates — only played (present in played), not pinned and not live.
    - info_hash case does not matter.
    - Sort by play time: oldest first.
    - Evict until the required amount is freed.
    """
    total = sum(_progress_bytes(t) for t in torrents)
    over = total - limit_bytes
    short = min_free_bytes - free_bytes
    need = max(over, short, 0)
    if need <= 0:
        return []

    played_norm = {str(k).casefold(): float(v) for k, v in played.items()}
    pinned_norm = {str(k).casefold() for k in pinned}
    live_norm = {str(k).casefold() for k in live}

    candidates: list[dict[str, Any]] = []
    for t in torrents:
        raw_hash = t.get("info_hash")
        if raw_hash is None:
            continue
        h = str(raw_hash).casefold()
        if not h:
            continue
        if h not in played_norm:
            continue
        if h in pinned_norm or h in live_norm:
            continue
        candidates.append(t)

    # Oldest first: in ascending order of play time
    candidates.sort(key=lambda t: played_norm[str(t.get("info_hash") or "").casefold()])

    chosen: list[dict[str, Any]] = []
    freed = 0
    for t in candidates:
        if freed >= need:
            break
        chosen.append(t)
        freed += _progress_bytes(t)

    return chosen
