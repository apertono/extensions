"""FT-590: extension «my music folder» (P8, `plan/p8-core.md`; contract `contracts/extension-api.md`).

The first extension that is not a peer-to-peer source: it plays files from a folder the listener already has.
Contract of this card:
- `folder_ext.app.create_app(music_dir: Path) -> FastAPI` — the whole extension; in the container the folder
  comes from `MUSIC_DIR`;
- passes `scripts/extension_check.py` (all rules) on a real HTTP server;
- artist and title come from tags; without tags — from the file name `Artist - Title.ext`;
- only audio (`.mp3 .flac .ogg .opus .m4a .wav`) is offered; covers, text and hidden folders are not;
- the folder is read-only: after any requests nothing in it is created, changed or removed;
- the same file keeps the same id in a new process (pins and memory in the core rely on it);
- an id never reaches a file outside the folder.
"""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient
from folder_ext.app import create_app

ROOT = Path(__file__).resolve().parents[3]
AUDIO = ROOT / "contracts" / "fixtures" / "audio"
CHECK = ROOT / "scripts" / "extension_check.py"


@pytest.fixture
def music(tmp_path: Path) -> Path:
    root = tmp_path / "music"
    (root / "Rock").mkdir(parents=True)
    # Tags say Test Artist — the name says nothing: the title must come from the tags.
    shutil.copy(AUDIO / "tone-220hz-90s.mp3", root / "Rock" / "track01.mp3")
    # No tags at all — only the file name knows the artist and title.
    shutil.copy(AUDIO / "tone-440hz-4s.mp3", root / "Slipknot - Duality.mp3")
    (root / "Rock" / "cover.jpg").write_bytes(b"\xff\xd8\xff\xe0 not audio")
    (root / "notes.txt").write_text("Slipknot - Duality\n", encoding="utf-8")
    (root / ".hidden").mkdir()
    shutil.copy(AUDIO / "tone-440hz-4s.mp3", root / ".hidden" / "Slipknot - Duality.mp3")
    return root


def _snapshot(root: Path) -> dict[str, tuple[int, int]]:
    return {
        str(path.relative_to(root)): (path.stat().st_size, path.stat().st_mtime_ns)
        for path in sorted(root.rglob("*"))
    }


@contextmanager
def _serve(root: Path) -> Iterator[str]:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(root), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        assert time.monotonic() < deadline, "the extension did not start in 15 s"
        time.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def _find(client: TestClient, artist: str, title: str) -> list[dict]:
    response = client.post("/v1/find", json={"track": {"artist": artist, "title": title}, "limit": 4})
    assert response.status_code == 200, response.text
    return response.json()["items"]


def test_passes_the_contract_on_a_real_server(music: Path) -> None:
    with _serve(music) as url:
        result = subprocess.run(
            [sys.executable, str(CHECK), "--url", url, "--artist", "Test Artist", "--title", "Test Tone Long"],
            capture_output=True,
            text=True,
            timeout=200,  # extension_check.py waits up to 180 s for prepare (FT-884)
        )
    assert result.returncode == 0, result.stdout + result.stderr


def test_name_is_folder(music: Path) -> None:
    with TestClient(create_app(music)) as client:
        assert client.get("/v1/info").json()["name"] == "folder"


def test_tags_win_over_a_faceless_file_name(music: Path) -> None:
    with TestClient(create_app(music)) as client:
        items = _find(client, "Test Artist", "Test Tone Long")
        assert items and items[0]["confidence"] >= 0.75, items


def test_file_name_is_enough_without_tags(music: Path) -> None:
    with TestClient(create_app(music)) as client:
        items = _find(client, "Slipknot", "Duality")
        assert items and items[0]["confidence"] >= 0.75, items
        assert len([item for item in items if item["confidence"] >= 0.75]) == 1, "a hidden folder was scanned"


def test_only_audio_is_offered(music: Path) -> None:
    with TestClient(create_app(music)) as client:
        lines = [json.loads(line) for line in client.get("/v1/catalog").text.splitlines() if line.strip()]
    pairs = sorted((line["artist"], line["title"]) for line in lines)
    assert pairs == [("Slipknot", "Duality"), ("Test Artist", "Test Tone Long")], pairs


def test_the_folder_stays_untouched(music: Path) -> None:
    before = _snapshot(music)
    with TestClient(create_app(music)) as client:
        for artist, title in (("Test Artist", "Test Tone Long"), ("Slipknot", "Duality")):
            for item in _find(client, artist, title):
                client.post("/v1/prepare", json={"id": item["id"]})
                client.get(f"/v1/files/{item['id']}", headers={"Range": "bytes=0-99"})
                client.post("/v1/pins", json={"id": item["id"], "pinned": True})
                client.post("/v1/failed", json={"id": item["id"], "reason": "wrong_track"})
        client.get("/v1/catalog")
    assert _snapshot(music) == before, "the extension wrote into the listener's folder"


def test_same_file_same_id_in_a_new_process(music: Path) -> None:
    with TestClient(create_app(music)) as first:
        one = _find(first, "Test Artist", "Test Tone Long")[0]["id"]
    with TestClient(create_app(music)) as second:
        two = _find(second, "Test Artist", "Test Tone Long")[0]["id"]
    assert one == two


@pytest.mark.parametrize("probe", ["..%2F..%2Fnotes.txt", "%2E%2E", "notes.txt", "Rock%2Fcover.jpg"])
def test_an_id_never_reaches_other_files(music: Path, probe: str) -> None:
    with TestClient(create_app(music)) as client:
        assert client.get(f"/v1/files/{probe}").status_code == 404
