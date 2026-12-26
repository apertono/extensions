"""W3A-02A: Atomic persistent quarantine of confirmed corrupt files in `bittorrent_ext`."""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import bittorrent_ext.app as app_mod
from bittorrent_ext.app import create_app
from bittorrent_ext.engine import AcquireFailed
from bittorrent_ext.store import Store
from fastapi.responses import Response
from fastapi.testclient import TestClient

HASH = "a" * 40
OTHER_HASH = "b" * 40
TRACK = {"id": "11111111-1111-1111-1111-111111111111", "artist": "Artist", "title": "Song"}
SIBLING_TRACK = {"id": "22222222-2222-2222-2222-222222222222", "artist": "Artist", "title": "Other"}


def _hit(
    *,
    artist: str = "Artist",
    title: str = "Song",
    info_hash: str = HASH,
    file_index: int = 193,
    confidence: float = 0.9,
) -> dict[str, Any]:
    return {
        "adapter": "fake",
        "artist": artist,
        "title": title,
        "info_hash": info_hash,
        "file_index": file_index,
        "source_locator": f"magnet:?xt=urn:btih:{info_hash}",
        "codec_hint": "mp3",
        "confidence": confidence,
    }


def _make_app(
    data_dir: Path,
    *,
    hits: dict[str, list[dict[str, Any]]] | None = None,
    acquire_fn: Any = None,
) -> Any:
    app = create_app(rqbit_url="http://127.0.0.1:9", adapters=[], data_dir=data_dir, sweep_interval_s=0)
    engine = app.state.engine
    table = hits or {}
    served_indices: list[int] = []
    app.state.served_indices = served_indices

    def select_source(track: dict[str, Any]) -> list[dict[str, Any]]:
        return list(table.get(str(track.get("title") or ""), []))

    def acquire_any(track: dict[str, Any], ranked: list[dict[str, Any]], deadline: float, ref: str) -> Any:
        if acquire_fn is not None:
            return acquire_fn(track, ranked, deadline, ref)
        cand = ranked[0]
        idx = cand.get("remembered_file")
        if idx is None:
            idx = 193 if track.get("title") == "Song" else 114
        return (
            {
                "info_hash": cand["info_hash"],
                "file_index": int(idx),
                "file_name": f"{idx}.mp3",
                "file_size": 1234,
                "verified": True,
                "via": "p2p",
            },
            "ready",
        )

    def current_torrent_id(record: dict[str, Any], *, deadline: float | None = None) -> int:
        return 1

    def proxy_stream(
        torrent_id: int | str,
        file_index: int,
        *,
        method: str,
        range_header: str | None,
        on_end: Any = None,
    ) -> Response:
        served_indices.append(int(file_index))
        if on_end:
            on_end(0 if method == "HEAD" else 4, "eof")
        return Response(content=b"" if method == "HEAD" else b"ID3\x03", status_code=200)

    engine.select_source = select_source
    engine.acquire_any = acquire_any
    engine.current_torrent_id = current_torrent_id
    engine.gateway.proxy_stream = proxy_stream
    return app


def _find_one(client: TestClient, track: dict[str, Any] = TRACK) -> str:
    resp = client.post("/v1/find", json={"track": track, "limit": 4})
    assert resp.status_code == 200
    items = resp.json()["items"]
    assert len(items) == 1
    return str(items[0]["id"])


def test_bad_audio_is_temporary_and_never_quarantines(tmp_path: Path) -> None:
    app = _make_app(tmp_path, hits={"Song": [_hit(file_index=193)]})
    with TestClient(app) as client:
        file_id = _find_one(client)
        prep = client.post("/v1/prepare", json={"id": file_id})
        assert prep.status_code == 200
        assert prep.json()["state"] == "ready"
        assert prep.json()["file_version"] == f"{HASH}:193"

        resp = client.post("/v1/failed", json={"id": file_id, "reason": "bad_audio"})
        assert resp.status_code == 204

        rec = app.state.store.get(file_id)
        assert rec is not None
        assert rec["bad"] == 0
        assert rec["bad_file_index"] is None
        assert rec["verified"] == 0
        assert app.state.store.is_bad_file(HASH, 193) is False
        assert file_id not in app.state.ready
        assert client.post("/v1/find", json={"track": TRACK, "limit": 4}).json()["items"]


def test_confirmed_decode_failure_persists_and_blocks_all_endpoints(tmp_path: Path) -> None:
    app = _make_app(tmp_path, hits={"Song": [_hit(file_index=193)]})
    with TestClient(app) as client:
        file_id = _find_one(client)
        prep = client.post("/v1/prepare", json={"id": file_id}).json()
        assert prep["state"] == "ready"
        fv = prep["file_version"]
        assert fv == f"{HASH}:193"

        head = client.head(f"/v1/files/{file_id}")
        assert head.status_code == 200
        assert head.headers["X-Apertono-File-Version"] == f"{HASH}:193"

        get_ok = client.get(f"/v1/files/{file_id}")
        assert get_ok.status_code == 200
        assert get_ok.headers["X-Apertono-File-Version"] == f"{HASH}:193"

        failed = client.post(
            "/v1/failed",
            json={"id": file_id, "reason": "confirmed_decode_failure", "file_version": fv},
        )
        assert failed.status_code == 204
        assert file_id not in app.state.ready

        assert client.post("/v1/find", json={"track": TRACK, "limit": 4}).json()["items"] == []
        assert client.post("/v1/prepare", json={"id": file_id}).json() == {
            "state": "failed",
            "reason": "unavailable",
        }
        assert client.get(f"/v1/files/{file_id}").status_code == 410
        assert client.head(f"/v1/files/{file_id}").status_code == 410

    restarted = Store(tmp_path)
    rec = restarted.get(file_id)
    assert rec is not None
    assert rec["bad"] == 1
    assert rec["verified"] == 0
    assert rec["bad_file_index"] == 193
    assert restarted.is_bad_file(HASH, 193) is True
    assert restarted.is_record_bad(rec) is True


def test_stale_file_version_does_not_corrupt_reselected_file(tmp_path: Path) -> None:
    app = _make_app(tmp_path, hits={"Song": [_hit(file_index=193)]})
    with TestClient(app) as client:
        file_id = _find_one(client)
        prep = client.post("/v1/prepare", json={"id": file_id}).json()
        assert prep["file_version"] == f"{HASH}:193"

        # Simulate re-selection of the same file_id to healthy file_index=114.
        app.state.store.update(file_id, file_index=114, verified=1, bad=0, bad_file_index=None)
        app.state.ready[file_id] = f"{HASH}:114"

        stale = client.post(
            "/v1/failed",
            json={
                "id": file_id,
                "reason": "confirmed_decode_failure",
                "file_version": f"{HASH.upper()}:193",
            },
        )
        assert stale.status_code == 204

        rec = app.state.store.get(file_id)
        assert rec is not None
        assert rec["file_index"] == 114
        assert rec["bad"] == 0
        assert rec["bad_file_index"] is None
        assert rec["verified"] == 1
        assert app.state.store.is_bad_file(HASH, 193) is True
        assert app.state.store.is_bad_file(HASH, 114) is False
        assert file_id in app.state.ready
        assert app.state.engine.recently_failed(HASH) is False

        stream = client.get(f"/v1/files/{file_id}")
        assert stream.status_code == 200
        assert stream.headers["X-Apertono-File-Version"] == f"{HASH}:114"
        assert app.state.served_indices[-1] == 114

        found = client.post("/v1/find", json={"track": TRACK, "limit": 4}).json()["items"]
        assert [item["id"] for item in found] == [file_id]


def test_healthy_sibling_file_same_hash_still_works(tmp_path: Path) -> None:
    app = _make_app(
        tmp_path,
        hits={
            "Song": [_hit(artist="Artist", title="Song", file_index=193)],
            "Other": [_hit(artist="Artist", title="Other", file_index=114)],
        },
    )
    with TestClient(app) as client:
        bad_id = _find_one(client, TRACK)
        good_id = _find_one(client, SIBLING_TRACK)
        assert bad_id != good_id

        assert client.post("/v1/prepare", json={"id": bad_id}).json()["file_version"] == f"{HASH}:193"
        assert client.post("/v1/prepare", json={"id": good_id}).json()["file_version"] == f"{HASH}:114"

        client.post(
            "/v1/failed",
            json={"id": bad_id, "reason": "confirmed_decode_failure", "file_version": f"{HASH}:193"},
        )
        assert client.get(f"/v1/files/{bad_id}").status_code == 410
        assert client.post("/v1/find", json={"track": TRACK, "limit": 4}).json()["items"] == []

        good_found = client.post("/v1/find", json={"track": SIBLING_TRACK, "limit": 4}).json()["items"]
        assert [item["id"] for item in good_found] == [good_id]
        good_resp = client.get(f"/v1/files/{good_id}")
        assert good_resp.status_code == 200
        assert good_resp.headers["X-Apertono-File-Version"] == f"{HASH}:114"


def test_late_job_completion_after_mark_corrupt_does_not_publish_ready(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setattr(app_mod, "PREPARE_WAIT_S", 0.05)
    entered = threading.Event()
    release = threading.Event()
    commit_done = threading.Event()
    commit_results: list[bool] = []

    def slow_acquire(track: dict[str, Any], ranked: list[dict[str, Any]], deadline: float, ref: str) -> Any:
        entered.set()
        assert release.wait(timeout=5)
        return (
            {
                "info_hash": HASH,
                "file_index": 193,
                "file_name": "193.mp3",
                "file_size": 1234,
                "verified": True,
                "via": "p2p",
            },
            "ready",
        )

    app = _make_app(tmp_path, hits={"Song": [_hit(file_index=193)]}, acquire_fn=slow_acquire)
    real_commit = app.state.store.commit_prepared

    def tracked_commit(file_id: str, *, info_hash: str, file_index: int, **fields: Any) -> bool:
        ok = real_commit(file_id, info_hash=info_hash, file_index=file_index, **fields)
        commit_results.append(ok)
        commit_done.set()
        return ok

    app.state.store.commit_prepared = tracked_commit
    with TestClient(app) as client:
        file_id = _find_one(client)
        app.state.store.update(file_id, file_index=193)

        # First /v1/prepare times out into "preparing" so its post-run ready.pop() never runs.
        first = client.post("/v1/prepare", json={"id": file_id})
        assert first.status_code == 200
        assert first.json() == {"state": "preparing"}
        assert entered.wait(timeout=5)

        fail = client.post(
            "/v1/failed",
            json={"id": file_id, "reason": "confirmed_decode_failure", "file_version": f"{HASH}:193"},
        )
        assert fail.status_code == 204
        release.set()
        assert commit_done.wait(timeout=5)

        # Acquiring ready_lock guarantees job() has finished its critical section
        # without any subsequent /v1/prepare cleanup masking a bad write to ready.
        with app.state.ready_lock:
            assert commit_results == [False]
            assert file_id not in app.state.ready

        rec = app.state.store.get(file_id)
        assert rec is not None and rec["bad"] == 1
        assert client.post("/v1/prepare", json={"id": file_id}).json() == {
            "state": "failed",
            "reason": "unavailable",
        }
        assert client.get(f"/v1/files/{file_id}").status_code == 410


def test_two_stores_commit_prepared_respects_concurrent_mark_corrupt(tmp_path: Path) -> None:
    s1 = Store(tmp_path)
    s2 = Store(tmp_path)
    s1.add(
        {
            "id": "fid1",
            "info_hash": HASH,
            "hint_index": 193,
            "file_index": 193,
            "artist": "A",
            "title": "T",
            "fmt": "mp3",
            "quality": "lossy",
        }
    )
    marked = s2.mark_corrupt("fid1", "confirmed_decode_failure", time.time(), file_version=f"{HASH}:193")
    assert marked is not None and marked["bad"] == 1

    committed = s1.commit_prepared("fid1", info_hash=HASH, file_index=193, verified=1, size=999)
    assert committed is False
    rec = s1.get("fid1")
    assert rec is not None
    assert rec["bad"] == 1
    assert rec["verified"] == 0
    assert rec["size"] is None

    s1.add(
        {
            "id": "fid2",
            "info_hash": OTHER_HASH,
            "hint_index": 0,
            "file_index": None,
            "artist": "A",
            "title": "T2",
            "fmt": "mp3",
            "quality": "lossy",
        }
    )
    # Only bad_files entry exists (row itself has bad=0, file_index=None).
    assert s2.mark_corrupt("fid2", "confirmed_decode_failure", time.time(), file_version=f"{OTHER_HASH}:7") is None
    assert s1.commit_prepared("fid2", info_hash=OTHER_HASH, file_index=7, verified=1, size=500) is False
    assert s1.commit_prepared("fid2", info_hash=OTHER_HASH, file_index=8, verified=1, size=500) is True


def test_migrate_legacy_sqlite_schema_idempotent(tmp_path: Path) -> None:
    db_path = tmp_path / "files.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE files ("
        "id TEXT PRIMARY KEY, info_hash TEXT, hint_index INTEGER, file_index INTEGER, "
        "locator TEXT, torrent BLOB, artist TEXT, title TEXT, fmt TEXT, size INTEGER, "
        "quality TEXT, verified INTEGER NOT NULL DEFAULT 0, pinned INTEGER NOT NULL DEFAULT 0)"
    )
    conn.execute(
        "INSERT INTO files (id, info_hash, hint_index, file_index, artist, title, fmt, quality, verified, pinned) "
        "VALUES ('legacy1', ?, 0, 5, 'A', 'T', 'mp3', 'lossy', 1, 0)",
        (HASH,),
    )
    conn.commit()
    conn.close()

    store = Store(tmp_path)
    rec = store.get("legacy1")
    assert rec is not None
    assert rec["bad"] == 0
    assert rec["bad_file_index"] is None
    assert rec["verified"] == 1
    assert store.is_bad_file(HASH, 5) is False

    store.mark_corrupt("legacy1", "confirmed_decode_failure", 123.0, file_version=f"{HASH}:5")
    reopened = Store(tmp_path)
    rec2 = reopened.get("legacy1")
    assert rec2 is not None and rec2["bad"] == 1 and rec2["bad_file_index"] == 5
    assert reopened.is_bad_file(HASH, 5) is True


def test_unquarantine_and_clear_bad(tmp_path: Path) -> None:
    app = _make_app(tmp_path, hits={"Song": [_hit(file_index=193)]})
    with TestClient(app) as client:
        file_id = _find_one(client)
        assert client.post("/v1/prepare", json={"id": file_id}).json()["state"] == "ready"
        client.post(
            "/v1/failed",
            json={"id": file_id, "reason": "confirmed_decode_failure", "file_version": f"{HASH}:193"},
        )
        assert client.get(f"/v1/files/{file_id}").status_code == 410

        # Stale unquarantine for another index leaves (HASH, 193) quarantined.
        assert client.post("/v1/unquarantine", json={"id": file_id, "file_version": f"{HASH}:999"}).status_code == 204
        assert app.state.store.is_bad_file(HASH, 193) is True
        assert app.state.store.get(file_id)["bad"] == 1

        # Matching unquarantine clears both tables synchronously.
        assert client.post("/v1/unquarantine", json={"id": file_id, "file_version": f"{HASH}:193"}).status_code == 204
        rec = app.state.store.get(file_id)
        assert rec is not None and rec["bad"] == 0 and rec["bad_file_index"] is None
        assert app.state.store.is_bad_file(HASH, 193) is False
        assert client.post("/v1/prepare", json={"id": file_id}).json()["state"] == "ready"

        # clear_bad with file_version=None clears using bad_file_index.
        client.post(
            "/v1/failed",
            json={"id": file_id, "reason": "confirmed_decode_failure", "file_version": f"{HASH}:193"},
        )
        assert app.state.store.is_bad_file(HASH, 193) is True
        app.state.store.clear_bad(file_id)
        rec2 = app.state.store.get(file_id)
        assert rec2 is not None and rec2["bad"] == 0 and rec2["bad_file_index"] is None
        assert app.state.store.is_bad_file(HASH, 193) is False


def test_confirmed_decode_failure_missing_row_still_records_bad_files(tmp_path: Path) -> None:
    app = _make_app(tmp_path, hits={"Song": [_hit(file_index=193)]})
    with TestClient(app) as client:
        missing_no_fv = client.post(
            "/v1/failed", json={"id": "missing-id", "reason": "confirmed_decode_failure"}
        )
        assert missing_no_fv.status_code == 404

        missing_with_fv = client.post(
            "/v1/failed",
            json={
                "id": "missing-id",
                "reason": "confirmed_decode_failure",
                "file_version": f"{HASH.upper()}:193",
            },
        )
        assert missing_with_fv.status_code == 204
        assert app.state.store.is_bad_file(HASH, 193) is True
        assert client.post("/v1/find", json={"track": TRACK, "limit": 4}).json()["items"] == []

    assert Store(tmp_path).is_bad_file(HASH, 193) is True


def test_stale_ready_version_rejected_after_other_store_reselects(tmp_path: Path) -> None:
    calls: list[int] = []

    def acquire_fn(track: dict[str, Any], ranked: list[dict[str, Any]], deadline: float, ref: str) -> Any:
        calls.append(len(calls) + 1)
        if len(calls) == 1:
            return (
                {
                    "info_hash": HASH,
                    "file_index": 193,
                    "file_name": "193.mp3",
                    "file_size": 1234,
                    "verified": True,
                    "via": "p2p",
                },
                "ready",
            )
        raise AcquireFailed("unavailable")

    app = _make_app(tmp_path, hits={"Song": [_hit(file_index=193)]}, acquire_fn=acquire_fn)
    other_store = Store(tmp_path)
    with TestClient(app) as client:
        file_id = _find_one(client)
        prep = client.post("/v1/prepare", json={"id": file_id}).json()
        assert prep["state"] == "ready"
        assert prep["file_version"] == f"{HASH}:193"
        assert app.state.ready[file_id] == f"{HASH}:193"

        # Second Store on the same SQLite DB re-selects the ID to healthy file_index=114.
        assert other_store.commit_prepared(
            file_id, info_hash=HASH, file_index=114, verified=1, fmt="mp3", size=1234, quality="lossy"
        )

        # GET and HEAD must NOT treat HASH:193's readiness as readiness for HASH:114.
        assert client.get(f"/v1/files/{file_id}").status_code == 503
        assert client.head(f"/v1/files/{file_id}").status_code == 503
        assert len(calls) == 3
        assert client.post("/v1/prepare", json={"id": file_id}).json() == {
            "state": "failed",
            "reason": "unavailable",
        }
        assert len(calls) == 4
