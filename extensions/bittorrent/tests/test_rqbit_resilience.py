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
        f"{192}.{168}.{1}.{211}:4240",  # private
        f"{10}.{0}.{0}.{5}:6881",  # private
        f"{172}.{16}.{0}.{1}:6881",  # private
        "169.254.1.1:6881",  # link-local
        "224.0.0.1:6881",  # multicast
        "0.0.0.0:6881",  # unspecified
        "[2001:4860:4860::8888]:51413",  # global IPv6
        "[2001:4860:4860::8888%eth0]:51413",  # IPv6 scope ID rejected
        "[fe80::1%en0]:51413",  # IPv6 link-local + scope ID rejected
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

    # Even if loser held the same torrent/hash as winner, atomic release prevents deletion.
    eng._register_candidate_torrent(race, loser, 42, VALID_HASH)
    eng._release_candidate_torrent(race, loser, "t #2", keep=False, deadline=time.monotonic() + 5.0)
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
                            f"{192}.{168}.{1}.{50}:4240",  # private -> dropped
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
            # Prepare Track 1, open an active HTTP stream on Track 1, and concurrently prepare Track 2.
            r1 = _prepare(url, id1, 60.0)
            assert r1["state"] == "ready", r1
            streamed_t1 = bytearray()
            with httpx.stream("GET", f"{url}/v1/files/{id1}", timeout=30) as resp1:
                assert resp1.status_code == 200
                it = resp1.iter_bytes(chunk_size=16384)
                streamed_t1.extend(next(it))
                r2 = _prepare(url, id2, 60.0)
                assert r2["state"] == "ready", r2
                for chunk in it:
                    streamed_t1.extend(chunk)
            assert bytes(streamed_t1) == f1_bytes
            b2 = httpx.get(f"{url}/v1/files/{id2}", timeout=30)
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


def test_file_lock_concurrent_mutual_exclusion_and_cleanup() -> None:
    gw = RqbitGateway("http://rqbit.test", transport=httpx.MockTransport(lambda req: httpx.Response(200)))
    active = 0
    max_active = 0
    guard = threading.Lock()

    def worker() -> None:
        nonlocal active, max_active
        for _ in range(5):
            with gw._file_lock(VALID_HASH):
                with guard:
                    active += 1
                    max_active = max(max_active, active)
                time.sleep(0.002)
                with guard:
                    active -= 1

    with ThreadPoolExecutor(max_workers=12) as pool:
        futs = [pool.submit(worker) for _ in range(12)]
        for f in futs:
            f.result()

    assert max_active == 1
    assert gw._selection_locks == {}


def test_read_range_enforces_wall_clock_deadline_on_slow_body() -> None:
    class SlowStream(httpx.SyncByteStream):
        def __iter__(self):
            for _ in range(20):
                time.sleep(0.05)
                yield b"x" * 1024

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(206, stream=SlowStream())

    gw = RqbitGateway("http://rqbit.test", transport=httpx.MockTransport(handler))
    t0 = time.monotonic()
    with pytest.raises(httpx.ReadTimeout):
        gw.read_range(1, 0, start=0, end=20479, timeout=5.0, deadline=t0 + 0.15)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.5


def test_probe_does_not_mask_disk_500_even_when_initializing_and_preserves_init_500(tmp_path: Path) -> None:
    stream_calls = 0

    def disk_err_handler(request: httpx.Request) -> httpx.Response:
        nonlocal stream_calls
        if request.url.path == "/torrents/1/stream/0":
            stream_calls += 1
            return httpx.Response(500, text="disk I/O error")
        if request.url.path == "/torrents/1/stats/v1":
            return httpx.Response(200, json={"state": "initializing", "total_bytes": 0})
        return httpx.Response(404)

    eng = Engine(RqbitGateway("http://rqbit.test", transport=httpx.MockTransport(disk_err_handler)), [], tmp_path)
    verdict = eng._probe({"artist": "A", "title": "B"}, 1, 0, time.monotonic() + 2.0)
    assert verdict == "HTTP 500 (torrent initializing)"
    assert stream_calls == 1

    def stuck_init_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/torrents/2/stream/0":
            return httpx.Response(500, text="torrent initializing")
        if request.url.path == "/torrents/2/stats/v1":
            return httpx.Response(200, json={"state": "initializing", "total_bytes": 0})
        return httpx.Response(404)

    eng2 = Engine(
        RqbitGateway("http://rqbit.test", transport=httpx.MockTransport(stuck_init_handler)),
        [],
        tmp_path,
        metadata_timeout_s=0.15,
    )
    verdict2 = eng2._probe({"artist": "A", "title": "B"}, 2, 0, time.monotonic() + 0.25)
    assert verdict2 == "HTTP 500 (torrent initializing)"


def test_found_branch_add_peers_retries_after_not_live_500() -> None:
    peer_attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal peer_attempts
        if request.url.path == "/torrents" and request.method == "GET":
            return httpx.Response(200, json={"torrents": [{"id": 9, "info_hash": VALID_HASH}]})
        if request.url.path == "/torrents/9" and request.method == "GET":
            return httpx.Response(
                200,
                json={"id": 9, "info_hash": VALID_HASH, "files": [{"name": "01.mp3", "length": 1000, "included": True}]},
            )
        if request.url.path == "/torrents/9/add_peers" and request.method == "POST":
            peer_attempts += 1
            if peer_attempts < 3:
                return httpx.Response(500, json={"human_readable": "torrent is not live"})
            return httpx.Response(200, json={"added": 1})
        return httpx.Response(404)

    gw = RqbitGateway("http://rqbit.test", transport=httpx.MockTransport(handler))
    res = gw.add_source(MAGNET, peers=["93.184.216.34:6881"], only_file=0, deadline=time.monotonic() + 5.0)
    assert res["id"] == 9
    assert peer_attempts == 3


def test_atomic_ownership_prevents_cross_play_delete_and_cancel_skips_mark_failed(tmp_path: Path) -> None:
    deletes: list[Any] = []
    delete_timeouts: list[float | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/delete"):
            deletes.append(request.url.path)
            delete_timeouts.append(request.extensions.get("timeout", {}).get("read"))
            return httpx.Response(200)
        return httpx.Response(404)

    eng = Engine(RqbitGateway("http://rqbit.test", transport=httpx.MockTransport(handler)), [], tmp_path)
    race1: dict[str, Any] = {"lock": threading.Lock(), "stop": False, "kept": None, "tries": []}
    race2: dict[str, Any] = {"lock": threading.Lock(), "stop": False, "kept": None, "tries": []}
    m1: dict[str, Any] = {}
    m2: dict[str, Any] = {}

    eng._register_candidate_torrent(race1, m1, 77, VALID_HASH)
    eng._register_candidate_torrent(race2, m2, 77, VALID_HASH)
    # Play #2 fails while Play #1 still holds torrent 77: must NOT delete.
    eng._release_candidate_torrent(race2, m2, "p2", keep=False, deadline=time.monotonic() + 5.0)
    assert deletes == []
    # Play #1 wins and keeps torrent 77: still must NOT delete.
    eng._release_candidate_torrent(race1, m1, "p1", keep=True, deadline=time.monotonic() + 5.0)
    assert deletes == []

    # Separate unshared torrent 88 drops with bounded timeout when released without keep.
    race3: dict[str, Any] = {"lock": threading.Lock(), "stop": False, "kept": None, "tries": []}
    m3: dict[str, Any] = {}
    eng._register_candidate_torrent(race3, m3, 88, "b" * 40)
    eng._release_candidate_torrent(race3, m3, "p3", keep=False, deadline=time.monotonic() + 10.0)
    deadline_wait = time.monotonic() + 2.0
    while not deletes and time.monotonic() < deadline_wait:
        time.sleep(0.01)
    assert deletes == ["/torrents/88/delete"]
    assert delete_timeouts[0] is not None and delete_timeouts[0] <= 2.1

    # Cancelled stop_check inside _acquire aborts before touching rqbit and does not mark_failed.
    mutated = False

    def spy_add(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal mutated
        mutated = True
        return {"id": 99}

    eng.gateway.add_source = spy_add  # type: ignore[method-assign]
    cand = {"source_locator": MAGNET, "info_hash": VALID_HASH}
    race_stop: dict[str, Any] = {"lock": threading.Lock(), "stop": True, "kept": None, "tries": []}
    mine_stop: dict[str, Any] = {"began": time.monotonic()}
    res = eng._attempt(cand, {"artist": "A", "title": "B"}, time.monotonic() + 5.0, "stop", race_stop, mine_stop)
    assert res is None
    assert not mutated
    assert not eng.recently_failed(MAGNET)


def test_read_range_enforces_wall_clock_deadline_on_slow_http_500_body() -> None:
    class SlowErrorStream(httpx.SyncByteStream):
        def __iter__(self):
            for _ in range(20):
                time.sleep(0.05)
                yield b"torrent initializing..."

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, stream=SlowErrorStream())

    gw = RqbitGateway("http://rqbit.test", transport=httpx.MockTransport(handler))
    t0 = time.monotonic()
    with pytest.raises(httpx.ReadTimeout):
        gw.read_range(1, 0, start=0, end=1023, timeout=5.0, deadline=t0 + 0.15)
    assert time.monotonic() - t0 < 0.5


def test_expired_deadline_returns_immediately_and_still_cleans_up_torrent(tmp_path: Path) -> None:
    deleted = threading.Event()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/delete"):
            time.sleep(0.15)
            deleted.set()
            return httpx.Response(200)
        return httpx.Response(404)

    eng = Engine(RqbitGateway("http://rqbit.test", transport=httpx.MockTransport(handler)), [], tmp_path)
    race: dict[str, Any] = {"lock": threading.Lock(), "stop": False, "kept": None, "tries": []}
    mine: dict[str, Any] = {}
    eng._register_candidate_torrent(race, mine, 91, "c" * 40)

    t0 = time.monotonic()
    # Playback deadline already expired: release must return immediately without blocking Play,
    # yet background cleanup still deletes the rejected torrent.
    eng._release_candidate_torrent(race, mine, "expired", keep=False, deadline=t0 - 0.1)
    assert time.monotonic() - t0 < 0.08
    assert deleted.wait(timeout=2.0)


def test_read_range_stops_reading_http_500_after_4096_bytes() -> None:
    chunks_yielded = 0

    class HugePrefixThenStall(httpx.SyncByteStream):
        def __iter__(self):
            nonlocal chunks_yielded
            chunks_yielded += 1
            yield b"E" * 4096
            chunks_yielded += 1
            time.sleep(2.0)
            yield b"never-read"

    gw = RqbitGateway("http://rqbit.test", transport=httpx.MockTransport(lambda req: httpx.Response(500, stream=HugePrefixThenStall())))
    t0 = time.monotonic()
    with pytest.raises(httpx.HTTPStatusError):
        gw.read_range(1, 0, start=0, end=1023, timeout=5.0, deadline=t0 + 5.0)
    assert time.monotonic() - t0 < 0.5
    assert chunks_yielded == 1


def test_concurrent_play_at_delete_boundary_and_busy_lock_nonblocking(tmp_path: Path) -> None:
    deletes: list[str] = []
    delete_done = threading.Event()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/delete"):
            deletes.append(request.url.path)
            delete_done.set()
            return httpx.Response(200)
        return httpx.Response(404)

    eng = Engine(RqbitGateway("http://rqbit.test", transport=httpx.MockTransport(handler)), [], tmp_path)
    race1: dict[str, Any] = {"lock": threading.Lock(), "stop": False, "kept": None, "tries": []}
    race2: dict[str, Any] = {"lock": threading.Lock(), "stop": False, "kept": None, "tries": []}
    m1: dict[str, Any] = {}
    m2: dict[str, Any] = {}
    h = "d" * 40

    # 1. Real _register_candidate_torrent by Play #2 prevents deletion when Play #1 drops.
    eng._register_candidate_torrent(race1, m1, 92, h)
    eng._register_candidate_torrent(race2, m2, 92, h)
    eng._release_candidate_torrent(race1, m1, "p1", keep=False, deadline=time.monotonic() + 5.0)
    time.sleep(0.05)
    assert deletes == []

    # 2. Non-expired deadline + busy lifecycle lock: _drop returns immediately without blocking Play,
    #    deduplicates repeated drops, and deletes once lock is released.
    t0 = time.monotonic()
    with eng._torrent_lifecycle_lock(92, h):
        eng._release_candidate_torrent(race2, m2, "p2", keep=False, deadline=t0 + 5.0)
        # Duplicate drop request for same release is deduplicated.
        eng._drop(92, h, "dup", deadline=t0 + 5.0)
        assert time.monotonic() - t0 < 0.1
    assert delete_done.wait(timeout=2.0)
    assert deletes == ["/torrents/92/delete"]


def test_drop_recheck_never_loses_final_cleanup_after_worker_observes_active_owner(tmp_path: Path) -> None:
    """Deterministic event-driven proof (no sleep): if the last active owner releases and calls _drop()
    in the exact window after a worker saw it held and exited the lifecycle lock, the worker loops
    via _recheck_drops and executes exactly one DELETE."""
    deletes: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/delete"):
            deletes.append(request.url.path)
            return httpx.Response(200)
        return httpx.Response(404)

    eng = Engine(RqbitGateway("http://rqbit.test", transport=httpx.MockTransport(handler)), [], tmp_path)
    race1: dict[str, Any] = {"lock": threading.Lock(), "stop": False, "kept": None, "tries": []}
    race2: dict[str, Any] = {"lock": threading.Lock(), "stop": False, "kept": None, "tries": []}
    m1: dict[str, Any] = {}
    m2: dict[str, Any] = {}
    h = "e" * 40

    first_exit_paused = threading.Event()
    resume_first_exit = threading.Event()
    lock_calls = 0
    orig_lock = eng._torrent_lifecycle_lock

    from contextlib import contextmanager

    @contextmanager
    def instrumented_lock(tid: Any, ih: str):
        nonlocal lock_calls
        lock_calls += 1
        call_no = lock_calls
        with orig_lock(tid, ih):
            yield
        # Call #3 is worker #1 exiting the lifecycle lock after seeing Play #2 still active.
        if call_no == 3:
            first_exit_paused.set()
            assert resume_first_exit.wait(timeout=3.0)

    eng._torrent_lifecycle_lock = instrumented_lock  # type: ignore[method-assign]

    # Call #1 and #2: real registrations by Play #1 and Play #2.
    eng._register_candidate_torrent(race1, m1, 93, h)
    eng._register_candidate_torrent(race2, m2, 93, h)
    # Trigger worker while Play #2 still holds the torrent; worker runs call #3, sees held=True,
    # exits lifecycle lock, and pauses right before the final _active_lock check.
    eng._drop(93, h, "race-w1")
    assert first_exit_paused.wait(timeout=3.0)

    # While worker #1 is paused before discarding _pending_drops, Play #1 and Play #2 release
    # and the final release calls _drop() (recorded into _recheck_drops).
    eng._release_candidate_torrent(race1, m1, "p1", keep=False, deadline=time.monotonic() + 5.0)
    eng._release_candidate_torrent(race2, m2, "p2", keep=False, deadline=time.monotonic() + 5.0)

    # Resume worker #1 -> must detect _recheck_drops, re-enter lifecycle lock, and DELETE exactly once.
    resume_first_exit.set()
    eng._drop_pool.shutdown(wait=True)
    assert deletes == ["/torrents/93/delete"]
    assert eng._pending_drops == set()
    assert eng._recheck_drops == set()
