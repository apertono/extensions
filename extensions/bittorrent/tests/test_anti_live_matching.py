"""Anti-live filtering, discography container stripping, and remembered_file re-verification."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest
from bittorrent_ext.app import create_app
from bittorrent_ext.engine import Engine
from bittorrent_ext.matching import (
    _effective_subpath,
    _has_derivative_marker,
    choose_audio_file,
    other_version,
)
from bittorrent_ext.store import Store
from fastapi.testclient import TestClient

PANTERA_TRACK = {"artist": "Pantera", "title": "Walk"}
PANTERA_LIVE_TRACK = {"artist": "Pantera", "title": "Walk (Live)"}
LIVE_BAND_TRACK = {"artist": "Live", "title": "Lightning Crashes"}

PANTERA_FILES = [
    {"index": 114, "name": "Albums/1992 - Vulgar Display Of Power (AMCY-378)/03 - Walk.mp3", "length": 5_200_000},
    {"index": 193, "name": "Albums/1997 - Official Live 101 Proof (AMCY-2309)/02 - Walk.mp3", "length": 5_100_000},
    {"index": 693, "name": "Singles & EP's/2001 - Extreme Steel Plus (PRCD 1658)/06 - Walk (Live version).mp3", "length": 4_900_000},
]


def _f(index: int, name: str, length: int = 5_000_000) -> dict[str, Any]:
    return {"index": index, "name": name, "length": length}


class _FakeGateway:
    def __init__(self, files: list[dict[str, Any]], info_hash: str) -> None:
        self.files = files
        self.info_hash = info_hash
        self.added_files: list[int | None] = []

    def held(self, info_hash: str, *, deadline: float | None = None) -> dict[str, Any] | None:
        return None

    def list_files(self, source: Any, *, peers: list[str] | None = None, timeout: float = 10.0) -> list[dict[str, Any]]:
        return self.files

    def add_source(
        self,
        source: str,
        *,
        output_folder: str,
        peers: list[str] | None = None,
        only_file: int | None = None,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        self.added_files.append(only_file)
        return {"id": 1, "info_hash": self.info_hash}

    def delete(self, torrent_id: Any, *, delete_files: bool = False, deadline: float | None = None) -> None:
        return None

    def stats(self, torrent_id: Any) -> dict[str, Any]:
        return {}


def _patch_engine(engine: Engine, gw: _FakeGateway) -> list[int]:
    engine.gateway = gw
    probed: list[int] = []
    engine._metadata_ready = lambda *args, **kwargs: True  # type: ignore[method-assign]

    def fake_probe(track: dict[str, Any], torrent_id: Any, file_index: int, deadline: float, name: str = "", **kw: Any) -> str:
        probed.append(file_index)
        return "ok"

    engine._probe = fake_probe  # type: ignore[method-assign]
    return probed


def _make_engine(tmp_path: Path, files: list[dict[str, Any]], info_hash: str) -> tuple[Engine, _FakeGateway, list[int]]:
    gw = _FakeGateway(files, info_hash)
    engine = Engine(gateway=gw, adapters=[], output_dir=tmp_path, list_timeout_s=5.0)
    return engine, gw, _patch_engine(engine, gw)


def test_pantera_relative_paths_pick_studio_over_live() -> None:
    assert _effective_subpath(PANTERA_FILES, PANTERA_FILES[0]["name"]) == PANTERA_FILES[0]["name"]
    assert other_version(PANTERA_FILES, 114, PANTERA_TRACK) is False
    assert other_version(PANTERA_FILES, 193, PANTERA_TRACK) is True
    assert other_version(PANTERA_FILES, 693, PANTERA_TRACK) is True
    assert choose_audio_file(PANTERA_FILES, PANTERA_TRACK) == 114


def test_explicit_live_query_allows_live() -> None:
    assert other_version(PANTERA_FILES, 693, PANTERA_LIVE_TRACK) is False
    assert choose_audio_file(PANTERA_FILES, PANTERA_LIVE_TRACK) in (193, 693)

    folder_only = [
        _f(0, "Live/1997/CD1/Walk.mp3"),
        _f(1, "Live/1997/CD1/Outro.mp3"),
    ]
    assert other_version(folder_only, 0, PANTERA_LIVE_TRACK) is False
    assert choose_audio_file(folder_only, PANTERA_LIVE_TRACK) == 0


@pytest.mark.parametrize(
    ("title", "filename"),
    [
        ("Walk (On Stage)", "Walk (On Stage).mp3"),
        ("Walk (In Concert)", "Walk (In Concert).mp3"),
        ("Walk (Monsters of Rock)", "Walk (Monsters of Rock).mp3"),
    ],
)
def test_explicit_phrase_marker_allows_requested_version(title: str, filename: str) -> None:
    track = {"artist": "Pantera", "title": title}
    files = [_f(0, filename)]
    assert other_version(files, 0, track) is False
    assert choose_audio_file(files, track) == 0


@pytest.mark.parametrize(
    "other_file",
    ["Walk (101 Proof).mp3", "Walk (Live).mp3"],
)
def test_explicit_phrase_marker_rejects_unrequested_marker(other_file: str) -> None:
    track = {"artist": "Pantera", "title": "Walk (On Stage)"}
    files = [_f(0, other_file)]
    assert other_version(files, 0, track) is True
    assert choose_audio_file(files, track) is None


@pytest.mark.parametrize(
    "files",
    [
        [_f(0, "Live/1997/CD1/Walk.mp3")],
        [_f(0, "Live/1997/CD1/Walk.mp3"), _f(1, "Live/1997/CD1/Cowboys.mp3")],
        [_f(0, "Bootlegs/Donington 94/Walk.mp3")],
        [_f(0, "Bootlegs/Donington 94/Walk.mp3"), _f(1, "Bootlegs/Donington 94/Outro.mp3")],
        [_f(0, "Live Collection/1997/CD1/Walk.mp3"), _f(1, "Live Collection/1997/CD1/Outro.mp3")],
        [_f(0, "Complete Bootlegs/1997/CD1/Walk.mp3"), _f(1, "Complete Bootlegs/1997/CD1/Outro.mp3")],
        [_f(0, "Discography On Stage/1997/CD1/Walk.mp3"), _f(1, "Discography On Stage/1997/CD1/Outro.mp3")],
        [_f(0, "Walk (Live version).mp3")],
    ],
)
def test_live_and_bootleg_containers_are_not_stripped_and_rejected(files: list[dict[str, Any]]) -> None:
    assert _effective_subpath(files, files[0]["name"]) == files[0]["name"]
    assert other_version(files, 0, PANTERA_TRACK) is True
    assert choose_audio_file(files, PANTERA_TRACK) is None


def test_mixed_studio_live_discography_strips_only_top_container() -> None:
    files = [
        _f(0, "Discography [Studio + Live]/Albums/1992/03 - Walk.mp3"),
        _f(1, "Discography [Studio + Live]/Live/1997/03 - Walk.mp3"),
    ]
    assert _effective_subpath(files, files[0]["name"]) == "Albums/1992/03 - Walk.mp3"
    assert _effective_subpath(files, files[1]["name"]) == "Live/1997/03 - Walk.mp3"
    assert other_version(files, 0, PANTERA_TRACK) is False
    assert other_version(files, 1, PANTERA_TRACK) is True
    assert choose_audio_file(files, PANTERA_TRACK) == 0


def test_discography_container_without_markers_strips_top_folder() -> None:
    files = [
        _f(0, "Pantera Discography/Albums/1992/03 - Walk.mp3"),
        _f(1, "Pantera Discography/Albums/1994/05 - Becoming.mp3"),
    ]
    assert _effective_subpath(files, files[0]["name"]) == "Albums/1992/03 - Walk.mp3"
    assert choose_audio_file(files, PANTERA_TRACK) == 0


def test_band_named_live_allows_artist_folder_but_rejects_live_suffix() -> None:
    files = [
        _f(0, "Live - Throwing Copper/03 - Lightning Crashes.mp3"),
        _f(1, "Live - Throwing Copper/03 - Lightning Crashes (Live version).mp3"),
        _f(2, "Live - Throwing Copper/03 - Lightning Crashes [Live 1997].mp3"),
        _f(3, "Live - Throwing Copper/03 - Lightning Crashes - Live.mp3"),
        _f(4, "Live - Throwing Copper/03 - Lightning Crashes - Live (Remastered).mp3"),
    ]
    assert other_version(files, 0, LIVE_BAND_TRACK) is False
    for idx in (1, 2, 3, 4):
        assert other_version(files, idx, LIVE_BAND_TRACK) is True
    assert choose_audio_file(files, LIVE_BAND_TRACK) == 0


@pytest.mark.parametrize(
    "path",
    [
        "Live - Throwing Copper/Live/1997/03 - Lightning Crashes.mp3",
        "Live/1997/03 - Lightning Crashes.mp3",
        "Live - 1997/03 - Lightning Crashes.mp3",
        "Live - Throwing Copper/1997 - Live at Paradiso/03 - Lightning Crashes.mp3",
        "Live - Throwing Copper (Live)/03 - Lightning Crashes.mp3",
        "Live - Official Live/03 - Lightning Crashes.mp3",
    ],
)
def test_band_named_live_still_rejects_concert_folders(path: str) -> None:
    files = [_f(0, path)]
    assert other_version(files, 0, LIVE_BAND_TRACK) is True
    assert choose_audio_file(files, LIVE_BAND_TRACK) is None


def test_single_file_legal_fixture_passes() -> None:
    files = [_f(0, "legal.mp3", length=120_000)]
    track = {"artist": "Fixture", "title": "Track"}
    assert other_version(files, 0, track) is False
    assert choose_audio_file(files, track) == 0


@pytest.mark.parametrize(
    "text",
    [
        "live",
        "Concert",
        "concerts",
        "bootleg",
        "bootlegs",
        "unplugged",
        "soundboard",
        "demo",
        "remix",
        "acoustic",
        "лайв",
        "концерт",
        "концерты",
        "бутлег",
        "бутлеги",
        "101 Proof",
        "Monsters of Rock",
        "Live at Donington",
        "Live in Moscow",
        "Live from Tokyo",
        "In Concert",
        "On Stage",
    ],
)
def test_has_derivative_marker_covers_words_and_phrases(text: str) -> None:
    assert _has_derivative_marker(text) is True


def test_engine_reselects_and_probes_stale_or_missing_remembered_file(tmp_path: Path) -> None:
    info_hash = "b" * 40
    magnet = f"magnet:?xt=urn:btih:{info_hash}"
    file_id = "pantera-walk"
    data_dir = tmp_path / "data"
    out_dir = tmp_path / "rqbit"

    # Seed files.sqlite3 with stale live remembered_file=693 (verified=1).
    seed = Store(data_dir)
    seed.add(
        {
            "id": file_id,
            "info_hash": info_hash,
            "hint_index": 693,
            "file_index": 693,
            "locator": magnet,
            "artist": PANTERA_TRACK["artist"],
            "title": PANTERA_TRACK["title"],
            "fmt": "mp3",
            "size": 4_900_000,
            "quality": "lossy",
            "verified": 1,
        }
    )

    # Cold start: /v1/prepare reselects 693 -> 114, probes 114, and persists file_index=114, verified=1.
    gw1 = _FakeGateway(PANTERA_FILES, info_hash)
    app1 = create_app(
        data_dir=data_dir,
        rqbit_url="http://127.0.0.1:9",
        adapters=[],
        output_dir=out_dir,
        sweep_interval_s=0,
    )
    probed1 = _patch_engine(app1.state.engine, gw1)
    with TestClient(app1) as client1:
        r1 = client1.post("/v1/prepare", json={"id": file_id})
    assert r1.status_code == 200
    assert r1.json()["state"] == "ready"
    assert probed1 == [114]
    assert gw1.added_files == [114]
    saved = app1.state.store.get(file_id)
    assert saved is not None
    assert saved["file_index"] == 114
    assert saved["verified"] == 1

    # Fresh app restart: reads persisted 114/verified=1 from files.sqlite3, skips _probe().
    gw2 = _FakeGateway(PANTERA_FILES, info_hash)
    app2 = create_app(
        data_dir=data_dir,
        rqbit_url="http://127.0.0.1:9",
        adapters=[],
        output_dir=out_dir,
        sweep_interval_s=0,
    )
    probed2 = _patch_engine(app2.state.engine, gw2)
    with TestClient(app2) as client2:
        r2 = client2.post("/v1/prepare", json={"id": file_id})
    assert r2.status_code == 200
    assert r2.json()["state"] == "ready"
    assert probed2 == []
    assert gw2.added_files == [114]
    reloaded = app2.state.store.get(file_id)
    assert reloaded is not None
    assert reloaded["file_index"] == 114
    assert reloaded["verified"] == 1

    # Missing remembered_file=999 -> reselected to 114 and re-probed.
    engine3, gw3, probed3 = _make_engine(tmp_path / "missing", PANTERA_FILES, info_hash)
    missing_candidate = {
        "adapter": "memory",
        "info_hash": info_hash,
        "source_locator": magnet,
        "remembered_file": 999,
        "verified": True,
    }
    extra3, _ = engine3._attempt(
        missing_candidate,
        PANTERA_TRACK,
        time.monotonic() + 10.0,
        "t3",
        {"stop": False, "tries": [], "lock": __import__("threading").Lock(), "kept": None},
        {"began": time.monotonic()},
    )
    assert extra3["file_index"] == 114
    assert extra3["reselected"] is True
    assert extra3["verified"] is True
    assert probed3 == [114]
    assert gw3.added_files == [114]


def test_engine_reselects_remembered_live_to_no_audio_when_only_live_exists(tmp_path: Path) -> None:
    info_hash = "c" * 40
    magnet = f"magnet:?xt=urn:btih:{info_hash}"
    only_live = [_f(0, "Live/1997/CD1/Walk.mp3")]
    engine, _, probed = _make_engine(tmp_path, only_live, info_hash)
    race = {"stop": False, "tries": [], "lock": __import__("threading").Lock(), "kept": None}
    mine: dict[str, Any] = {"began": time.monotonic()}
    res = engine._attempt(
        {"adapter": "memory", "info_hash": info_hash, "source_locator": magnet, "remembered_file": 0, "verified": True},
        PANTERA_TRACK,
        time.monotonic() + 10.0,
        "t4",
        race,
        mine,
    )
    assert res is None
    assert mine["reason"] == "no_audio"
    assert probed == []
