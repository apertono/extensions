"""Tests for rqbit resilience fixes: monotonic deadline, seen_peers, AlreadyManaged/selection lock,
initializing-state probe retries, cancellation safety, and live two-file album concurrency.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest
from bittorrent_ext.app import create_app
from bittorrent_ext.engine import Engine
from bittorrent_ext.rqbit import RqbitGateway, parse_public_peers
from test_bittorrent import (
    DUALITY,
    _find,
    _info_hash,
    _prepare,
    _rqbit,
    _seed,
    _serve,
    _torrent_for,
)

VALID_HASH = "a" * 40
MAGNET = f"magnet:?xt=urn:btih:{VALID_HASH}&tr=http://tracker.example/ann"


def test_parse_public_peers_filters_private_multicast_invalid_and_normalizes() -> None:
    raw = [
        "93.184.216.34:6881",
        "93.184.216.34:6881",  # duplicate
        "127.0.0.1:4240",  # loopback
        ".".join(["192", "168", "1", "211"]) + ":4240",  # private
        ".".join(["10", "0", "0", "5"]) + ":6881",  # private
        ".".join(["172", "16", "0", "1"]) + ":6881",  # private
        "169.254.1.1:6881",  # link-local
        "224.0.0.1:6881",  # multicast
        "0.0.0.0:6881",  # unspecified
        "[2001:4860:4860::8888]:51413",  # global IPv6
        "[2001:4860:4860:0:0:0:0:8888]:51413",  # same IPv6 non-canonical -> deduped
        "[fe80::1]:51413",  # IPv6 link-local
        "[ff02::1]:51413",  # IPv6 multicast
        "not-an-ip:6881",
        "93.184.216.35:0",
        "93.184.216.35:70000",
        "93.184.216.35",
        "",
        None,
    ]
    assert parse_public_peers(raw) == ["93.184.216.34:6881", "[2001:4860:4860::8888]:51413"]
    many = [f"93.184.216.{i}:6881" for i in range(1, 50)]
    assert len(parse_public_peers(many, limit=10)) == 10


def test_deadline_bounds_every_rqbit_io_and_never_passes_none() -> None:
    seen_timeouts: list[Any] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_timeouts.append(request.extensions.get("timeout"))
        if request.url.path == "/torrents" and request.method == "GET":
            return httpx.Response(200, json={"torrents": []})
        if request.url.path == "/torrents" and request.method == "POST":
            return httpx.Response(
                200,
                json={
                    "id": 7,
                    "details": {
                        "id": 7,
                        "info_hash": VALID_HASH,
                        "files": [{"name": "01.mp3", "length": 1000, "included": True}],
                    },
                },
            )
        if request.url.path == "/torrents/7" and request.method == "GET":
            return httpx.Response(
                200,
                json={"id": 7, "files": [{"name": "01.mp3", "length": 1000, "included": True}]},
            )
        return httpx.Response(404)

    gw = RqbitGateway("http://rqbit.test", timeout=9.0, transport=httpx.MockTransport(handler))
    # Expired deadline must fail immediately without performing I/O.
    with pytest.raises(httpx.ReadTimeout):
        gw.add_source(MAGNET, only_file=0, deadline=time.monotonic() - 0.1)
    assert seen_timeouts == []

    # Active deadline passes finite numeric timeouts (never None).
    gw.add_source(MAGNET, only_file=0, deadline=time.monotonic() + 15.0)
    assert seen_timeouts, "expected HTTP calls"
    for t in seen_timeouts:
        assert isinstance(t, dict) and t.get("read") is not None and 0 < float(t["read"]) <= 15.0

    # Without deadline, default timeout is preserved (never None).
    seen_timeouts.clear()
    gw._existing(VALID_HASH)
    assert seen_timeouts and float(seen_timeouts[0]["read"]) == pytest.approx(9.0)


def test_already_managed_and_concurrent_selection_preserves_both_files() -> None:
    """Two concurrent add_source calls for different files of the same release must serialize
    selection updates, handle transient 500 initializing, skip redundant POST, and keep both files."""
    state_lock = threading.Lock()
    managed = False
    included: set[int] = set()
    update_posts: list[list[int]] = []
    init_fail_once = {"done": False}
    barrier = threading.Barrier(2)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal managed
        path = request.url.path
        if path == "/torrents" and request.method == "GET":
            with state_lock:
                torrents = [{"id": 1, "info_hash": VALID_HASH}] if managed else []
            return httpx.Response(200, json={"torrents": torrents})
        if path == "/torrents" and request.method == "POST":
            # Force both workers through POST concurrently (simulating AlreadyManaged race).
            try:
                barrier.wait(timeout=2.0)
            except threading.BrokenBarrierError:
                pass
            with state_lock:
                if not managed:
                    managed = True
                    only = int(request.url.params.get("only_files", "0"))
                    included.add(only)
                # Second concurrent POST returns 200 with id=1 without merging only_files (rqbit 9.0.1).
            return httpx.Response(
                200,
                json={
                    "id": 1,
                    "details": {
                        "id": 1,
                        "info_hash": VALID_HASH,
                        "files": [
                            {"name": "01.mp3", "length": 1000},
                            {"name": "02.mp3", "length": 1000},
                        ],
                    },
                },
            )
        if path == "/torrents/1" and request.method == "GET":
            with state_lock:
                files = [
                    {"name": "01.mp3", "length": 1000, "included": 0 in included},
                    {"name": "02.mp3", "length": 1000, "included": 1 in included},
                ]
            return httpx.Response(200, json={"id": 1, "files": files})
        if path == "/torrents/1/update_only_files" and request.method == "POST":
            with state_lock:
                if not init_fail_once["done"]:
                    init_fail_once["done"] = True
                    return httpx.Response(500, text="torrent is initializing")
                body = json.loads(request.content.decode())
                wanted = list(body["only_files"])
                update_posts.append(wanted)
                included.clear()
                included.update(wanted)
            return httpx.Response(200, json={})
        return httpx.Response(404)

    gw = RqbitGateway("http://rqbit.test", transport=httpx.MockTransport(handler))
    deadline = time.monotonic() + 10.0
    with ThreadPoolExecutor(max_workers=2) as pool:
        f0 = pool.submit(gw.add_source, MAGNET, only_file=0, deadline=deadline)
        f1 = pool.submit(gw.add_source, MAGNET, only_file=1, deadline=deadline)
        r0, r1 = f0.result(), f1.result()
    assert r0["id"] == 1 and r1["id"] == 1
    assert included == {0, 1}, f"lost a file during concurrent Play: {included}"
    # Exactly one successful update_only_files POST was needed (the already-included file skipped POST).
    assert update_posts == [[0, 1]], update_posts


def test_ambiguous_post_timeout_recovers_existing_torrent() -> None:
    posted = {"count": 0}
    included: set[int] = set()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/torrents" and request.method == "GET":
            torrents = [{"id": 9, "info_hash": VALID_HASH}] if posted["count"] > 0 else []
            return httpx.Response(200, json={"torrents": torrents})
        if request.url.path == "/torrents" and request.method == "POST":
            posted["count"] += 1
            raise httpx.ReadTimeout("timed out after rqbit accepted")
        if request.url.path == "/torrents/9" and request.method == "GET":
            return httpx.Response(
                200,
                json={"id": 9, "files": [{"name": "01.mp3", "length": 1000, "included": 0 in included}]},
            )
        if request.url.path == "/torrents/9/update_only_files":
            included.update(json.loads(request.content.decode())["only_files"])
            return httpx.Response(200, json={})
        return httpx.Response(404)

    gw = RqbitGateway("http://rqbit.test", transport=httpx.MockTransport(handler))
    res = gw.add_source(MAGNET, only_file=0, deadline=time.monotonic() + 5.0)
    assert res["id"] == 9
    assert 0 in included


def test_metadata_ready_waits_for_live_and_fails_fast_on_error_or_stop(tmp_path: Path) -> None:
    states = iter([
        {"total_bytes": 1000, "state": "initializing"},
        {"total_bytes": 1000, "state": "initializing"},
        {"total_bytes": 1000, "state": "live"},
    ])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/stats/v1"):
            return httpx.Response(200, json=next(states))
        return httpx.Response(404)

    gw = RqbitGateway("http://rqbit.test", transport=httpx.MockTransport(handler))
    engine = Engine(gw, [], tmp_path, metadata_timeout_s=3.0)
    assert engine._metadata_ready(1, time.monotonic() + 3.0) is True

    # Fail fast on `error` state.
    err_calls = 0

    def err_handler(request: httpx.Request) -> httpx.Response:
        nonlocal err_calls
        err_calls += 1
        return httpx.Response(200, json={"total_bytes": 1000, "state": "error"})

    gw_err = RqbitGateway("http://rqbit.test", transport=httpx.MockTransport(err_handler))
    eng_err = Engine(gw_err, [], tmp_path, metadata_timeout_s=5.0)
    assert eng_err._metadata_ready(1, time.monotonic() + 5.0) is False
    assert err_calls == 1

    # Immediate exit on stop_check.
    stop_calls = 0

    def slow_handler(request: httpx.Request) -> httpx.Response:
        nonlocal stop_calls
        stop_calls += 1
        return httpx.Response(200, json={"total_bytes": 1000, "state": "initializing"})

    gw_stop = RqbitGateway("http://rqbit.test", transport=httpx.MockTransport(slow_handler))
    eng_stop = Engine(gw_stop, [], tmp_path, metadata_timeout_s=5.0)
    assert eng_stop._metadata_ready(1, time.monotonic() + 5.0, stop_check=lambda: True) is False
    assert stop_calls == 0


def test_probe_retries_initializing_and_reverse_race_without_masking_other_500(tmp_path: Path) -> None:
    audio = DUALITY.read_bytes()[:4096]
    track = {"artist": "Slipknot", "title": "Duality"}

    # 1. Direct initializing -> transitions to live -> succeeds.
    calls = {"stream": 0, "stats": 0}

    def direct_handler(request: httpx.Request) -> httpx.Response:
        if "/stream/" in request.url.path:
            calls["stream"] += 1
            if calls["stream"] == 1:
                return httpx.Response(500, text="torrent initializing")
            return httpx.Response(206, content=audio)
        if request.url.path.endswith("/stats/v1"):
            calls["stats"] += 1
            state = "initializing" if calls["stats"] == 1 else "live"
            return httpx.Response(200, json={"total_bytes": len(audio), "state": state})
        return httpx.Response(404)

    eng = Engine(RqbitGateway("http://rqbit.test", transport=httpx.MockTransport(direct_handler)), [], tmp_path)
    assert eng._probe(track, 1, 0, time.monotonic() + 5.0) == "ok"
    assert calls["stream"] == 2

    # 2. Reverse race: stream returns 500 "torrent initializing", but stats() already sees "live".
    rev = {"stream": 0}

    def reverse_handler(request: httpx.Request) -> httpx.Response:
        if "/stream/" in request.url.path:
            rev["stream"] += 1
            if rev["stream"] == 1:
                return httpx.Response(500, text="torrent is initializing")
            return httpx.Response(206, content=audio)
        if request.url.path.endswith("/stats/v1"):
            return httpx.Response(200, json={"total_bytes": len(audio), "state": "live"})
        return httpx.Response(404)

    eng_rev = Engine(RqbitGateway("http://rqbit.test", transport=httpx.MockTransport(reverse_handler)), [], tmp_path)
    assert eng_rev._probe(track, 1, 0, time.monotonic() + 5.0) == "ok"
    assert rev["stream"] == 2

    # 3. Non-initializing HTTP 500 is NOT retried and reports real state.
    non_init = {"stream": 0}

    def hard_500_handler(request: httpx.Request) -> httpx.Response:
        if "/stream/" in request.url.path:
            non_init["stream"] += 1
            return httpx.Response(500, text="disk I/O error")
        if request.url.path.endswith("/stats/v1"):
            return httpx.Response(200, json={"total_bytes": len(audio), "state": "live"})
        return httpx.Response(404)

    eng_500 = Engine(RqbitGateway("http://rqbit.test", transport=httpx.MockTransport(hard_500_handler)), [], tmp_path)
    assert eng_500._probe(track, 1, 0, time.monotonic() + 5.0) == "HTTP 500 (torrent live)"
    assert non_init["stream"] == 1


def test_cancellation_does_not_mark_failed_or_drop_winner_same_hash(tmp_path: Path) -> None:
    deleted: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/delete"):
            deleted.append(request.url.path)
            return httpx.Response(200, json={})
        return httpx.Response(200, json={"total_bytes": 1000, "state": "initializing"})

    eng = Engine(RqbitGateway("http://rqbit.test", transport=httpx.MockTransport(handler)), [], tmp_path)
    winner = {"torrent": (42, VALID_HASH)}
    loser: dict[str, Any] = {"number": 2, "tag": "t #2", "began": time.monotonic()}
    race: dict[str, Any] = {
        "lock": threading.Lock(),
        "stop": True,
        "kept": winner["torrent"],
        "tries": [winner, loser],
    }

    # Pre-stopped race: _attempt exits immediately without mark_failed.
    assert eng._attempt({"source_locator": MAGNET}, {"title": "X"}, time.monotonic() + 5.0, "t #2", race, loser) is None
    assert not eng.recently_failed(MAGNET)

    # Even if loser held the same torrent/hash as winner, _can_drop_in_race prevents deletion.
    assert eng._can_drop_in_race(race, loser, 42, VALID_HASH) is False
    assert deleted == []


def test_acquire_passes_seen_peers_with_fixed_priority_and_no_log_leak(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    captured_initial_peers: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/torrents" and request.method == "GET":
            return httpx.Response(200, json={"torrents": []})
        if request.url.path == "/torrents" and request.method == "POST":
            if request.url.params.get("list_only") == "true":
                return httpx.Response(
                    200,
                    json={
                        "details": {
                            "info_hash": VALID_HASH,
                            "files": [{"name": "Slipknot - Duality.mp3", "length": 5_000_000}],
                        },
                        "seen_peers": [
                            ".".join(["192", "168", "1", "50"]) + ":4240",  # private -> dropped
                            "93.184.216.77:6881",  # global -> kept
                        ],
                    },
                )
            captured_initial_peers.append(request.url.params.get("initial_peers", ""))
            return httpx.Response(
                200,
                json={
                    "id": 3,
                    "details": {
                        "id": 3,
                        "info_hash": VALID_HASH,
                        "files": [{"name": "Slipknot - Duality.mp3", "length": 5_000_000, "included": True}],
                    },
                },
            )
        if request.url.path == "/torrents/3" and request.method == "GET":
            return httpx.Response(
                200,
                json={"id": 3, "files": [{"name": "Slipknot - Duality.mp3", "length": 5_000_000, "included": True}]},
            )
        if request.url.path == "/torrents/3/add_peers":
            return httpx.Response(200, json={})
        return httpx.Response(404)

    gw = RqbitGateway("http://rqbit.test", transport=httpx.MockTransport(handler))
    eng = Engine(gw, [], tmp_path, peer="127.0.0.1:4240")
    caplog.set_level(logging.INFO, logger="bittorrent_ext")
    extra, _ = eng._acquire(
        {"source_locator": MAGNET, "info_hash": VALID_HASH},
        {"artist": "Slipknot", "title": "Duality"},
        time.monotonic() + 10.0,
        "p #1",
    )
    assert extra["rqbit_id"] == 3
    assert captured_initial_peers == ["127.0.0.1:4240,93.184.216.77:6881"]
    assert "" not in eng.peers_by_hash
    for forbidden in (VALID_HASH, "magnet:", "93.184.216.77"):
        assert forbidden not in caplog.text


def test_concurrent_two_tracks_same_album_on_real_rqbit(tmp_path: Path) -> None:
    """Acceptance test on real rqbit: two simultaneous Plays of different tracks from the same
    two-file album keep both files included and both stream clean audio."""
    album_dir = tmp_path / "seed" / "Album"
    album_dir.mkdir(parents=True)
    f1_bytes = DUALITY.read_bytes()
    f2_bytes = DUALITY.read_bytes() + b'\x00' * 1024
    (album_dir / "01 - Track One.mp3").write_bytes(f1_bytes)
    (album_dir / "02 - Track Two.mp3").write_bytes(f2_bytes)
    torrent = _torrent_for(album_dir)
    ih = _info_hash(torrent)

    class TwoTrackAdapter:
        name = "album_fixture"

        def discover(self, track: dict[str, Any]) -> list[dict[str, Any]]:
            return [
                {
                    "adapter": self.name,
                    "title": track["title"],
                    "artist": track["artist"],
                    "file_path": "",
                    "info_hash": ih,
                    "file_index": 0,
                    "size": None,
                    "codec_hint": "mp3",
                    "duration_ms": None,
                    "duration_hint": None,
                    "tags": {"artist": track["artist"], "title": track["title"]},
                    "track_id": track.get("id"),
                    "torrent": torrent,
                }
            ]

    with _rqbit(tmp_path / "seed") as (seed_url, seed_peer), _rqbit(tmp_path / "dl") as (dl_url, _):
        _seed(seed_url, album_dir, torrent)
        app = create_app(
            rqbit_url=dl_url,
            adapters=[TwoTrackAdapter()],
            data_dir=tmp_path / "ext",
            peer=f"127.0.0.1:{seed_peer}",
        )
        with _serve(app) as url:
            t1 = {"id": "11111111-1111-4111-8111-111111111111", "artist": "Artist", "title": "Track One"}
            t2 = {"id": "22222222-2222-4222-8222-222222222222", "artist": "Artist", "title": "Track Two"}
            id1 = _find(url, t1)[0]["id"]
            id2 = _find(url, t2)[0]["id"]
            with ThreadPoolExecutor(max_workers=2) as pool:
                p1 = pool.submit(_prepare, url, id1, 60.0)
                p2 = pool.submit(_prepare, url, id2, 60.0)
                r1, r2 = p1.result(), p2.result()
            assert r1["state"] == "ready" and r2["state"] == "ready", (r1, r2)
            b1 = httpx.get(f"{url}/v1/files/{id1}", timeout=30)
            b2 = httpx.get(f"{url}/v1/files/{id2}", timeout=30)
            assert b1.status_code == 200 and b1.content == f1_bytes
            assert b2.status_code == 200 and b2.content == f2_bytes
            # Verify in rqbit directly that BOTH files remain included.
            tid = httpx.get(f"{dl_url}/torrents", timeout=5).json()["torrents"][0]["id"]
            files = httpx.get(f"{dl_url}/torrents/{tid}", timeout=5).json()["files"]
            assert all(bool(f.get("included")) for f in files if not (f.get("attributes") or {}).get("padding")), files


def test_add_peers_ignores_500_not_live_and_fresh_post_skips_redundant_calls() -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.url.path == "/torrents" and request.method == "GET":
            return httpx.Response(200, json={"torrents": []})
        if request.url.path == "/torrents" and request.method == "POST":
            return httpx.Response(
                200,
                json={
                    "id": 5,
                    "details": {
                        "id": 5,
                        "info_hash": VALID_HASH,
                        "files": [{"name": "01.mp3", "length": 1000, "included": True}],
                    },
                },
            )
        if request.url.path == "/torrents/5/add_peers":
            return httpx.Response(500, json={"human_readable": "torrent is not live"})
        return httpx.Response(404)

    gw = RqbitGateway("http://rqbit.test", transport=httpx.MockTransport(handler))
    res = gw.add_source(MAGNET, peers=["93.184.216.34:6881"], only_file=0, deadline=time.monotonic() + 5.0)
    assert res["id"] == 5
    # Fresh POST with included=True skipped GET /torrents/5, update_only_files, and redundant add_peers.
    assert calls == [("GET", "/torrents"), ("POST", "/torrents")]
    # Explicit add_peers on an initializing torrent tolerates HTTP 500 "torrent is not live".
    gw.add_peers(5, ["93.184.216.34:6881"], deadline=time.monotonic() + 5.0)
