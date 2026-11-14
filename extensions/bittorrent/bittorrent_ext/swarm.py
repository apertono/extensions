"""Swarm at the moment of file readiness: three numbers from rqbit `stats/v1` response (FT-787)."""

from __future__ import annotations

from typing import Any


def _get(source: Any, *path: str) -> Any:
    for key in path:
        if not isinstance(source, dict):
            return None
        source = source.get(key)
    return source


def _count(value: Any) -> int | None:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0 else None


def snapshot(stats: Any, *, file_index: int, file_size: int) -> dict[str, int | None] | None:
    """Connected peers, bytes per second, and percentage of target file; not a dict — `None`, no errors."""
    if not isinstance(stats, dict):
        return None
    live = stats.get("live")
    if isinstance(live, dict):
        peers = _count(_get(live, "snapshot", "peer_stats", "live"))
        mbps = _get(live, "download_speed", "mbps")
        speed = _count(mbps * 1024 * 1024) if isinstance(mbps, (int, float)) and not isinstance(mbps, bool) else None
    else:
        peers, speed = 0, 0
    have = None
    progress = stats.get("file_progress")
    if isinstance(progress, list) and 0 <= file_index < len(progress) and file_size > 0:
        done = _count(progress[file_index])
        if done is not None:
            have = min(100, done * 100 // file_size)
    return {"peers": peers, "speed_bps": speed, "have_pct": have}
