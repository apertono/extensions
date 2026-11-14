"""FT-761: space eviction — in the BitTorrent extension, following the core rules (`server/app/main.py` `_evict`).

Without `rqbit`: releases are dicts as returned by `RqbitGateway.list_torrents()` (`id`, `info_hash`,
`stats.progress_bytes`), gateway is a fake with `list_torrents` and `delete`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from bittorrent_ext.app import create_app
from bittorrent_ext.evict import choose
from bittorrent_ext.store import Store

MB = 1_000_000


def _torrent(n: int, size_mb: int) -> dict[str, Any]:
    return {"id": n, "info_hash": f"{n:040x}", "stats": {"progress_bytes": size_mb * MB}}


def _hashes(chosen: list[dict[str, Any]]) -> list[str]:
    return [torrent["info_hash"] for torrent in chosen]


def _choose(torrents: list[dict[str, Any]], **overrides: Any) -> list[dict[str, Any]]:
    args: dict[str, Any] = {
        "played": {},
        "pinned": set(),
        "live": set(),
        "limit_bytes": 1000 * MB,
        "min_free_bytes": 0,
        "free_bytes": 10_000 * MB,
    }
    args.update(overrides)
    return choose(torrents, **args)


def test_under_limit_nothing_goes() -> None:
    torrents = [_torrent(1, 300), _torrent(2, 300)]
    played = {t["info_hash"]: 1.0 for t in torrents}
    assert _choose(torrents, played=played) == []


def test_over_limit_oldest_listened_go_first_until_it_fits() -> None:
    torrents = [_torrent(1, 400), _torrent(2, 400), _torrent(3, 400)]
    played = {torrents[0]["info_hash"]: 30.0, torrents[1]["info_hash"]: 10.0, torrents[2]["info_hash"]: 20.0}
    # 1200 MB with 1000 limit: enough to evict one, the oldest listened — the second.
    assert _hashes(_choose(torrents, played=played)) == [torrents[1]["info_hash"]]


def test_pinned_and_live_never_go_even_if_still_over() -> None:
    torrents = [_torrent(1, 600), _torrent(2, 600), _torrent(3, 600)]
    played = {t["info_hash"]: float(t["id"]) for t in torrents}
    chosen = _choose(
        torrents,
        played=played,
        pinned={torrents[0]["info_hash"]},
        live={torrents[1]["info_hash"]},
    )
    assert _hashes(chosen) == [torrents[2]["info_hash"]]


def test_never_listened_is_not_evicted_by_space() -> None:
    # As in the core: space eviction removes only listened items; unlistened is cleaned by sweep, not this function.
    torrents = [_torrent(1, 900), _torrent(2, 900)]
    played = {torrents[0]["info_hash"]: 5.0}
    assert _hashes(_choose(torrents, played=played)) == [torrents[0]["info_hash"]]


def test_low_free_disk_evicts_even_under_limit() -> None:
    torrents = [_torrent(1, 100), _torrent(2, 100), _torrent(3, 100)]
    played = {t["info_hash"]: float(t["id"]) for t in torrents}
    chosen = _choose(torrents, played=played, min_free_bytes=500 * MB, free_bytes=350 * MB)
    # Missing 150 MB free space: two oldest at 100 MB each.
    assert _hashes(chosen) == [torrents[0]["info_hash"], torrents[1]["info_hash"]]


def test_hash_case_does_not_matter() -> None:
    torrent = _torrent(1, 2000)
    torrent["info_hash"] = torrent["info_hash"].upper()
    played = {torrent["info_hash"].casefold(): 1.0}
    assert _hashes(_choose([torrent], played=played)) == [torrent["info_hash"]]
    assert _choose([torrent], played=played, pinned={torrent["info_hash"].casefold()}) == []


def test_store_remembers_when_a_release_was_played(tmp_path: Path) -> None:
    store = Store(tmp_path)
    store.played("ABC", 42.0)
    store.played("abc", 40.0)  # earlier than recorded — does not roll back
    assert Store(tmp_path).played_at() == {"abc": 42.0}


class _FakeGateway:
    def __init__(self, torrents: list[dict[str, Any]]) -> None:
        self.torrents = torrents
        self.deleted: list[Any] = []

    def list_torrents(self) -> list[dict[str, Any]]:
        return [t for t in self.torrents if t["id"] not in self.deleted]

    def delete(self, torrent_id: Any) -> None:
        self.deleted.append(torrent_id)


def test_app_sweep_evicts_with_its_own_store_and_limits(tmp_path: Path) -> None:
    app = create_app(
        adapters=[],
        rqbit_url="http://127.0.0.1:9",
        data_dir=tmp_path,
        storage_limit_bytes=1000 * MB,
        storage_min_free_bytes=0,
    )
    torrents = [_torrent(1, 600), _torrent(2, 600), _torrent(3, 600)]
    fake = _FakeGateway(torrents)
    app.state.engine.gateway = fake
    store: Store = app.state.store
    store.played(torrents[0]["info_hash"], 10.0)
    store.played(torrents[1]["info_hash"], 20.0)
    store.played(torrents[2]["info_hash"], 30.0)
    store.add({"id": "pinned-file", "info_hash": torrents[0]["info_hash"], "pinned": 1})

    app.state.sweep()

    # 1800 MB with 1000 limit: first is pinned, second (older) is evicted — still 1200 — third evicted.
    assert fake.deleted == [2, 3]


def test_app_sweep_protects_only_the_last_hour(tmp_path: Path) -> None:
    # As in the core (`TOUCH_PROTECT_S`): currently playing is touched less than an hour ago. A release listened
    # long ago is evicted even if prepared by the same process: the extension lives for weeks between deploys.
    import time

    app = create_app(
        adapters=[],
        rqbit_url="http://127.0.0.1:9",
        data_dir=tmp_path,
        storage_limit_bytes=1000 * MB,
        storage_min_free_bytes=0,
    )
    torrents = [_torrent(1, 600), _torrent(2, 600)]
    fake = _FakeGateway(torrents)
    app.state.engine.gateway = fake
    store: Store = app.state.store
    now = time.time()
    store.played(torrents[0]["info_hash"], now - 7200)
    store.played(torrents[1]["info_hash"], now - 60)
    app.state.prepared(torrents[0]["info_hash"], time.monotonic() - 7200)
    app.state.prepared(torrents[1]["info_hash"], time.monotonic() - 7200)

    app.state.sweep()

    # Need to free 200 MB: first listened 2 hours ago — evicted; second playing (1 min ago) — kept.
    assert fake.deleted == [1]
