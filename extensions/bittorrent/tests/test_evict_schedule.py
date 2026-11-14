"""FT-761: scheduled eviction in BitTorrent extension.

Checks:
1. A failed pass does not stop subsequent ones (thread does not die).
2. The log contains no hashes, paths, or names — only numbers (how many evicted, how many MB)
   and error class name.
"""

from __future__ import annotations

import logging
import re
import threading
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from bittorrent_ext.app import create_app
from bittorrent_ext.store import Store

MB = 1_000_000


def _torrent(n: int, size_mb: int) -> dict[str, Any]:
    return {"id": n, "info_hash": f"{n:040x}", "stats": {"progress_bytes": size_mb * MB}}


class _FlakyGateway:
    def __init__(self, torrents: list[dict[str, Any]]) -> None:
        self.torrents = torrents
        self.calls = 0
        self.deleted: list[Any] = []
        self.second_pass_done = threading.Event()

    def list_torrents(self) -> list[dict[str, Any]]:
        self.calls += 1
        if self.calls == 1:
            # Simulate an error with path and hash that must not leak into the log
            raise RuntimeError("rqbit error at /var/data/rqbit for hash " + "f" * 40)
        return [t for t in self.torrents if t["id"] not in self.deleted]

    def delete(self, torrent_id: Any) -> None:
        self.deleted.append(torrent_id)
        self.second_pass_done.set()


def test_failed_sweep_does_not_stop_subsequent_sweeps(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="bittorrent_ext")

    torrents = [_torrent(1, 600), _torrent(2, 600)]
    fake = _FlakyGateway(torrents)

    app = create_app(
        adapters=[],
        rqbit_url="http://127.0.0.1:9",
        data_dir=tmp_path,
        storage_limit_bytes=500 * MB,
        storage_min_free_bytes=0,
        sweep_interval_s=0.03,
    )
    app.state.engine.gateway = fake
    store: Store = app.state.store
    for t in torrents:
        store.played(t["info_hash"], 10.0)

    with TestClient(app):  # scheduler lives with the server
        # Wait for second (successful) pass to complete
        assert fake.second_pass_done.wait(timeout=3.0), "second sweep pass did not occur"
        assert len(fake.deleted) > 0, "sweep did not evict release after failure"

        # Sweep thread did not die after error
        assert app.state.sweep_thread is not None
        assert app.state.sweep_thread.is_alive()

    # Stop the thread
    app.state.stop_sweep.set()
    app.state.sweep_thread.join(timeout=1.0)
    assert not app.state.sweep_thread.is_alive()

    # Log verification:
    # 1. Failure of first pass recorded (class name only) and successful sweep of second
    assert "sweep failed: RuntimeError" in caplog.text
    assert "sweep: evicted" in caplog.text

    # 2. No release hashes in log
    for t in torrents:
        assert t["info_hash"] not in caplog.text
    assert "f" * 40 not in caplog.text
    assert not any(re.search(r"\b[0-9a-fA-F]{40}\b", r.getMessage()) for r in caplog.records)

    # 3. No paths in log
    assert "/var/data" not in caplog.text
    assert str(tmp_path) not in caplog.text
    assert "rqbit error at" not in caplog.text


def test_sweep_log_contains_only_numbers_and_no_paths_or_hashes(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="bittorrent_ext")

    app = create_app(
        adapters=[],
        rqbit_url="http://127.0.0.1:9",
        data_dir=tmp_path,
        storage_limit_bytes=500 * MB,
        storage_min_free_bytes=0,
        sweep_interval_s=0,  # no background thread
    )
    torrents = [_torrent(1, 600)]
    deleted: list[Any] = []

    class _Gateway:
        def list_torrents(self) -> list[dict[str, Any]]:
            return torrents

        def delete(self, tid: Any) -> None:
            deleted.append(tid)

    app.state.engine.gateway = _Gateway()
    app.state.store.played(torrents[0]["info_hash"], 10.0)

    app.state.sweep()
    assert deleted == [1]

    # Verify string format: numbers only (how many evicted, how many MB)
    assert "sweep: evicted 1 torrents, 600 MB" in caplog.text
    for r in caplog.records:
        msg = r.getMessage()
        if "sweep: evicted" in msg:
            assert torrents[0]["info_hash"] not in msg
            assert "/" not in msg

