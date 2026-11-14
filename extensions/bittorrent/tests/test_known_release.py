"""FT-847: a release the engine already holds starts without asking the network again.

Lead check. 13.10, the first evening on the new services: 72 of 82 plays went "by link" and took
seconds, although the engine held 418 earlier releases on disk. A new process of the service has
an empty `files_by_hash`, so for a magnet it asked the swarm for the file list again
(`list_only`) before it ever looked at what the engine already has.

Here the engine downloads the release once (the way the core did before the switch), then a
brand-new service with an empty store of its own is pointed at the same engine. Its index names
the release by a link and the only peer it knows is dead: the swarm is unreachable, the engine
still holds the finished file. Play must be ready, quickly, and say it came from the cache.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import httpx
from bittorrent_ext.app import create_app
from test_bittorrent import (
    DUALITY,
    Adapter,
    _find,
    _prepare,
    _rqbit,
    _seed,
    _serve,
    _torrent_for,
)

DEAD_PEER = "127.0.0.1:1"


class LinkAdapter(Adapter):
    """The same release, named the way a live index names it: by a link, without the file."""

    def __init__(self, torrent: bytes, info_hash: str) -> None:
        super().__init__(torrent)
        self.info_hash = info_hash

    def discover(self, track: dict[str, Any]) -> list[dict[str, Any]]:
        items = super().discover(track)
        for item in items:
            item.pop("torrent")
            item["info_hash"] = self.info_hash
            item["source_locator"] = (
                f"magnet:?xt=urn:btih:{self.info_hash}&tr=http://127.0.0.1:1/announce"
            )
        return items


def test_release_the_engine_holds_is_ready_without_the_swarm(tmp_path: Path) -> None:
    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    (seed_dir / DUALITY.name).write_bytes(DUALITY.read_bytes())
    torrent = _torrent_for(seed_dir / DUALITY.name)

    with _rqbit(tmp_path / "dl") as (dl_url, _):
        with _rqbit(seed_dir) as (seed_url, seed_peer):
            _seed(seed_url, seed_dir, torrent)
            first = create_app(
                rqbit_url=dl_url,
                adapters=[Adapter(torrent)],
                data_dir=tmp_path / "before",
                peer=f"127.0.0.1:{seed_peer}",
            )
            with _serve(first) as url:
                file_id = _find(url)[0]["id"]
                prepared = _prepare(url, file_id)
                assert prepared["state"] == "ready", prepared
                whole = httpx.get(f"{url}/v1/files/{file_id}", timeout=60)
                assert whole.content == DUALITY.read_bytes()

        # The engine names the release itself: that is the hash a live index would carry.
        held = httpx.get(f"{dl_url}/torrents", timeout=10).json()["torrents"][0]["info_hash"]
        # The seeding engine is gone. A new service: empty store, the release named by a link.
        second = create_app(
            rqbit_url=dl_url,
            adapters=[LinkAdapter(torrent, held)],
            data_dir=tmp_path / "after",
            peer=DEAD_PEER,
        )
        with _serve(second) as url:
            file_id = _find(url)[0]["id"]
            began = time.monotonic()
            again = _prepare(url, file_id, seconds=20.0)
            took = time.monotonic() - began
            assert again["state"] == "ready", again
            assert took < 3.0, f"a finished file took {took:.1f} s"
            assert (again.get("stats") or {}).get("via") == "cache", again
            part = httpx.get(f"{url}/v1/files/{file_id}", headers={"Range": "bytes=0-99"}, timeout=30)
            assert part.status_code == 206 and part.content == DUALITY.read_bytes()[:100]
