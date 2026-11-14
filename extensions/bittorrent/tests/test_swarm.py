"""FT-787 (И1б): extension tells the core what the swarm was like when the file became ready.

Stage measurement (FT-786) shows that preparation took, say, eight seconds — but not why. The reason
lives in the extension: how many seeders were connected, at what speed it downloaded, how much of the file already existed, and
how the release was added. `ready` in `/v1/prepare` receives an optional `stats` block of four
values; the core stores them as numbers in `play_timing`. Names, seeder addresses, and release IDs are absent from the block.

What tests do not prove: figures of real swarms (here one seeder on loopback) and whether they can be used to
select a source — this is decided after a week of measurements.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import httpx
from test_bittorrent import DUALITY, _find, _prepare, _serve, _world

LIVE = {
    "state": "live",
    "file_progress": [0, 131072],
    "progress_bytes": 131072,
    "total_bytes": 2_000_000,
    "finished": False,
    "live": {
        "snapshot": {
            "peer_stats": {"queued": 4, "connecting": 1, "live": 3, "seen": 9, "dead": 1, "not_needed": 0, "steals": 0}
        },
        "download_speed": {"mbps": 0.5, "human_readable": "0.50 MiB/s"},
    },
}


def test_snapshot_reads_peers_speed_and_share_of_the_file() -> None:
    from bittorrent_ext.swarm import snapshot

    assert snapshot(LIVE, file_index=1, file_size=524288) == {"peers": 3, "speed_bps": 524288, "have_pct": 25}


def test_snapshot_of_a_finished_or_silent_torrent() -> None:
    from bittorrent_ext.swarm import snapshot

    done = {"state": "paused", "file_progress": [1000], "progress_bytes": 1000, "total_bytes": 1000, "finished": True}
    assert snapshot(done, file_index=0, file_size=1000) == {"peers": 0, "speed_bps": 0, "have_pct": 100}
    # Never exceeds 100; unknown size or out-of-range file index — fraction is unknown, not zero.
    assert snapshot({**LIVE, "file_progress": [0, 999999]}, file_index=1, file_size=524288)["have_pct"] == 100
    assert snapshot(LIVE, file_index=7, file_size=524288)["have_pct"] is None
    assert snapshot(LIVE, file_index=1, file_size=0)["have_pct"] is None


def test_snapshot_survives_any_answer() -> None:
    from bittorrent_ext.swarm import snapshot

    for junk in (None, [], "live", {}, {"live": None}, {"live": {"snapshot": "x", "download_speed": []}},
                 {"file_progress": "all", "live": {"download_speed": {"mbps": "fast"}}}):
        got = snapshot(junk, file_index=0, file_size=10)
        assert got is None or set(got) == {"peers", "speed_bps", "have_pct"}, junk
        if got:
            assert all(value is None or (isinstance(value, int) and value >= 0) for value in got.values()), got


def test_ready_carries_stats_and_a_later_play_is_from_cache(tmp_path: Path, caplog: Any) -> None:
    # Slow seeder and 200 KB file: at readiness time, download is still ongoing. On fast loopback, a 65 KB
    # file arrives completely in milliseconds, and rqbit honestly reports "no connected peers" (executor measurement 12.10).
    media = tmp_path / "padded.mp3"
    raw = DUALITY.read_bytes()
    media.write_bytes((raw * (200_000 // len(raw) + 1))[:200_000])
    with (
        caplog.at_level(logging.INFO),
        _world(tmp_path, media, bps=20_000, file_name="Slipknot - Duality.mp3") as world,
        _serve(world["make"](world["data_dir"])) as url,
    ):
        item = _find(url)[0]
        first = _prepare(url, item["id"])
        again = _prepare(url, item["id"])
        with httpx.stream("GET", f"{url}/v1/files/{item['id']}", timeout=60) as response:
            assert b"".join(response.iter_bytes()) == media.read_bytes()
        later = _prepare(url, item["id"])

    assert first["state"] == "ready" and later["state"] == "ready"
    stats = first["stats"]
    assert set(stats) == {"peers", "speed_bps", "have_pct", "via"}, stats
    # Test source returns ready release file, not a link.
    assert stats["via"] == "file"
    assert isinstance(stats["peers"], int) and stats["peers"] >= 1, "seeder is connected while file is in flight"
    assert isinstance(stats["speed_bps"], int) and stats["speed_bps"] >= 0
    assert isinstance(stats["have_pct"], int) and 0 <= stats["have_pct"] < 100
    # Polling the same preparation while file is not complete: snapshot unchanged, method does not turn into "already had".
    assert again["stats"] == stats, again
    # File is now fully present at extension: next Play does not wait for swarm.
    assert later["stats"]["via"] == "cache" and later["stats"]["have_pct"] == 100, later
    for word in ("speed_bps", "have_pct"):  # "peers" is in the rqbit query URL — not a measurement
        assert word not in caplog.text, "measurement goes to core in response, not to extension log"


def test_stats_never_break_prepare(tmp_path: Path, monkeypatch: Any) -> None:
    import bittorrent_ext.app as ext_app

    def broken(*args: Any, **kwargs: Any) -> dict:
        raise RuntimeError("snapshot is down")

    with _world(tmp_path, DUALITY) as world, _serve(world["make"](world["data_dir"])) as url:
        monkeypatch.setattr(ext_app, "snapshot", broken)
        item = _find(url)[0]
        ready = _prepare(url, item["id"])
        whole = httpx.get(f"{url}/v1/files/{item['id']}", timeout=60)
    assert ready["state"] == "ready", ready
    assert ready.get("stats") in (None, {"via": "file"}), ready
    assert whole.status_code == 200 and whole.content == DUALITY.read_bytes()
