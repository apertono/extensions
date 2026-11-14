"""FT-761 review tests: confirmation of defects found on branch wt/FT-761.

Tests verify:
1. Eviction of release being streamed right now (longer than 1 hour):
   played mark is not updated during streaming, active streams not protected,
   allowing eviction of playing torrent contrary to contract.
2. Eviction of release currently in prepare process:
   release is already in gateway, but prepared_at not updated yet, and old played time > 1 hour.
3. Clearing ready after eviction:
   after deleting torrent from gateway, ready is not reset, prepare falsely answers
   ready, and files gives error instead of re-downloading.
4. Lack of locking on sweep:
   concurrent sweep calls delete the same torrent_id twice.
5. Leak of scheduler thread on create_app:
   in tests create_app starts background thread sweep_thread that never stops.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from bittorrent_ext.app import create_app
from bittorrent_ext.store import Store
from fastapi.testclient import TestClient

MB = 1_000_000


def _torrent(n: int, size_mb: int) -> dict[str, Any]:
    return {"id": n, "info_hash": f"{n:040x}", "stats": {"progress_bytes": size_mb * MB}}


class _MockGateway:
    def __init__(self, torrents: list[dict[str, Any]]) -> None:
        self.torrents = list(torrents)
        self.deleted: list[Any] = []
        self._lock = threading.Lock()

    def list_torrents(self) -> list[dict[str, Any]]:
        with self._lock:
            return [t for t in self.torrents if t["id"] not in self.deleted]

    def delete(self, torrent_id: Any) -> None:
        with self._lock:
            self.deleted.append(torrent_id)


def test_currently_streaming_release_not_evicted_even_after_one_hour(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Release being streamed right now is not evicted, even if stream lasts over an hour (book).

    Rewritten by lead: original version had no open stream, only old timestamps — while long-listened
    release without stream must indeed be evicted (`test_evict.py`). Here the stream is real:
    `GET /v1/files` is open, `on_end` not called yet; after it the release is evicted.
    """
    app = create_app(
        adapters=[],
        rqbit_url="http://127.0.0.1:9",
        data_dir=tmp_path,
        storage_limit_bytes=500 * MB,
        storage_min_free_bytes=0,
        sweep_interval_s=0,
    )
    torrents = [_torrent(1, 600)]
    fake = _MockGateway(torrents)
    ends: list[Any] = []

    def proxy_stream(torrent_id: Any, file_index: int, **kwargs: Any) -> Any:
        from fastapi import Response

        ends.append(kwargs["on_end"])
        return Response(b"ID3")

    fake.ensure_source = lambda *args, **kwargs: {"id": 1}  # type: ignore[attr-defined]
    fake.proxy_stream = proxy_stream  # type: ignore[attr-defined]
    app.state.engine.gateway = fake
    store: Store = app.state.store
    info_hash = torrents[0]["info_hash"]
    store.add({
        "id": "book-1", "info_hash": info_hash, "locator": f"magnet:?xt=urn:btih:{info_hash}",
        "artist": "A", "title": "T", "fmt": "mp3", "size": 1000, "file_index": 0, "verified": 1,
    })
    app.state.engine.acquire_any = MagicMock(
        return_value=({"file_index": 0, "info_hash": info_hash, "file_name": "a.mp3"}, "ready")
    )

    client = TestClient(app)
    assert client.get("/v1/files/book-1").status_code == 200
    assert len(ends) == 1  # stream is open, end has not occurred yet

    # More than an hour passed since stream start and prep. Listened mark only increases, so
    # we advance time rather than mark.
    real_time = time.time
    monkeypatch.setattr(time, "time", lambda: real_time() + 3700)
    app.state.prepared(info_hash, time.monotonic() - 3700)

    app.state.sweep()
    assert 1 not in fake.deleted, "release currently playing was evicted"

    ends[0](600 * MB, "complete")
    app.state.sweep()
    assert fake.deleted == [1], "after stream ends long-listened release is evicted"


def test_torrent_currently_being_prepared_not_evicted(tmp_path: Path) -> None:
    """Defect: release currently being prepared (prepare not finished) is evicted.

    If release was listened earlier (> 1 hour ago), it is in played. During prepare torrent
    is already added to gateway, but prepared_at is updated only after acquire_any finishes.
    Sweep() triggering during prepare deletes torrent being prepared.
    """
    app = create_app(
        adapters=[],
        rqbit_url="http://127.0.0.1:9",
        data_dir=tmp_path,
        storage_limit_bytes=500 * MB,
        storage_min_free_bytes=0,
        sweep_interval_s=0,
    )
    torrents = [_torrent(1, 600)]
    fake = _MockGateway(torrents)
    app.state.engine.gateway = fake
    store: Store = app.state.store
    info_hash = torrents[0]["info_hash"]

    file_id = "test-prep-1"
    store.add({
        "id": file_id,
        "info_hash": info_hash,
        "locator": f"magnet:?xt=urn:btih:{info_hash}",
        "artist": "Artist",
        "title": "Title",
        "fmt": "mp3",
        "size": 1000,
        "file_index": 0,
        "verified": 1,
    })
    store.played(info_hash, time.time() - 7200)

    # Simulate pending/in-progress preparation: acquire_any is running right now
    in_acquire = threading.Event()
    finish_acquire = threading.Event()

    def _slow_acquire(*args: Any, **kwargs: Any) -> tuple[dict[str, Any], str]:
        in_acquire.set()
        finish_acquire.wait(timeout=2.0)
        return ({"file_index": 0, "info_hash": info_hash, "file_name": "a.mp3"}, "ready")

    app.state.engine.acquire_any = _slow_acquire

    client = TestClient(app)
    # Start prepare in a separate thread
    t = threading.Thread(target=lambda: client.post("/v1/prepare", json={"id": file_id}))
    t.start()

    try:
        assert in_acquire.wait(timeout=1.0), "prepare did not enter acquire phase"
        # During active preparation, sweep() is triggered
        app.state.sweep()
        assert 1 not in fake.deleted, "torrent in preparation was deleted by eviction"
    finally:
        finish_acquire.set()
        t.join(timeout=1.0)


def test_evicted_torrent_is_cleared_from_ready_and_reacquired(tmp_path: Path) -> None:
    """Bug: after torrent deletion ready is not cleared; prepare falsely responds ready and files fails.

    After torrent eviction, id remains in ready. On next Play prepare responds ready
    instead of re-downloading, and files attempts to stream non-existent torrent.
    """
    app = create_app(
        adapters=[],
        rqbit_url="http://127.0.0.1:9",
        data_dir=tmp_path,
        storage_limit_bytes=500 * MB,
        storage_min_free_bytes=0,
        sweep_interval_s=0,
    )
    torrents = [_torrent(1, 600)]
    fake = _MockGateway(torrents)
    app.state.engine.gateway = fake
    store: Store = app.state.store
    info_hash = torrents[0]["info_hash"]

    file_id = "test-file-1"
    store.add({
        "id": file_id,
        "info_hash": info_hash,
        "locator": f"magnet:?xt=urn:btih:{info_hash}",
        "artist": "Artist",
        "title": "Title",
        "fmt": "mp3",
        "size": 1000,
        "file_index": 0,
        "verified": 1,
    })

    # Simulate that file was prepared in this process
    acquire_mock = MagicMock(return_value=({"file_index": 0, "info_hash": info_hash, "file_name": "a.mp3"}, "ready"))
    app.state.engine.acquire_any = acquire_mock

    client = TestClient(app)
    resp = client.post("/v1/prepare", json={"id": file_id})
    assert resp.status_code == 200
    assert resp.json()["state"] == "ready"
    assert acquire_mock.call_count == 1

    # 2 hours passed since preparation and playback
    store.played(info_hash, time.time() - 7200)
    app.state.prepared(info_hash, time.monotonic() - 7200)

    # Eviction removes torrent from gateway
    app.state.sweep()
    assert 1 in fake.deleted

    # User clicks Play again: prepare must re-trigger download (acquire_any),
    # not return stale ready from memory
    acquire_mock.reset_mock()
    resp2 = client.post("/v1/prepare", json={"id": file_id})
    assert resp2.status_code == 200

    # If ready is not cleared, acquire_any is not called at all, and extension lies that file is ready
    assert acquire_mock.call_count > 0, "prepare did not restart download after eviction"


def test_concurrent_sweeps_do_not_double_delete(tmp_path: Path) -> None:
    """Bug: two concurrent sweep() calls delete the same torrent twice (no locking)."""
    app = create_app(
        adapters=[],
        rqbit_url="http://127.0.0.1:9",
        data_dir=tmp_path,
        storage_limit_bytes=500 * MB,
        storage_min_free_bytes=0,
        sweep_interval_s=0,
    )
    torrents = [_torrent(1, 600)]
    deleted_calls: list[int] = []
    lock = threading.Lock()

    class _RacyGateway:
        def list_torrents(self) -> list[dict[str, Any]]:
            # Delay so both threads have time to read list before deletion
            time.sleep(0.02)
            with lock:
                return [t for t in torrents if t["id"] not in deleted_calls]

        def delete(self, tid: Any) -> None:
            time.sleep(0.01)
            with lock:
                deleted_calls.append(tid)

    app.state.engine.gateway = _RacyGateway()
    app.state.store.played(torrents[0]["info_hash"], 10.0)

    t1 = threading.Thread(target=app.state.sweep)
    t2 = threading.Thread(target=app.state.sweep)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert deleted_calls.count(1) == 1, f"torrent was deleted {deleted_calls.count(1)} time(s) instead of once"


def test_sweep_thread_not_leaked_on_create_app(tmp_path: Path) -> None:
    """Bug: schedule thread starts in each create_app in tests and is not stopped.

    When create_app() is called without parameters, background thread sweep_thread starts,
    which lives for the entire process lifetime and leaks in tests.
    """
    app = create_app(
        adapters=[],
        rqbit_url="http://127.0.0.1:9",
        data_dir=tmp_path,
    )
    thread = getattr(app.state, "sweep_thread", None)
    try:
        # When creating application in tests, background thread should not remain active
        assert thread is None or not thread.is_alive(), "create_app left running background thread"
    finally:
        if hasattr(app.state, "stop_sweep") and app.state.stop_sweep is not None:
            app.state.stop_sweep.set()
        if thread is not None:
            thread.join(timeout=0.5)
