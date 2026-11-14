"""FT-614: Internet Archive extension — openly licensed music under the `contracts/extension-api.md` contract.

Gate P8–P10: the core plays from its own folder and Internet Archive without a source extension (Р-A88). The extension
searches for a song in the archive (`advancedsearch.php`), picks a file inside the item (`metadata/<item>`), serves bytes
straight through with Range (`download/<item>/<file>`, the archive responds with a redirect to its node).

The archive here is a fake HTTP server with real response formats: tests make no network calls. Guarded:
- the entire contract (`scripts/extension_check.py`);
- only openly licensed material is played: an item without `licenseurl` and not from Live Music Archive (`etree`) is
  not served at all;
- wrong artist and significantly different duration do not pass the 0.75 threshold;
- IDs are opaque and survive restart; log without titles and item names.

What tests do not prove: live archive.org (its limits and response time) — `extension_check.py` on production after
FT-597; search quality on real data — measured in a separate card.
"""

from __future__ import annotations

import logging
import os
import random
import re
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from archive_ext.app import create_app
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

EXT = Path(__file__).resolve().parents[1]
ROOT = EXT.parents[1]
CHECK = ROOT / "scripts" / "extension_check.py"

rng = random.Random(614)
FLAC = b"fLaC" + bytes(rng.getrandbits(8) for _ in range(300_000))
MP3 = b"ID3" + bytes(rng.getrandbits(8) for _ in range(120_000))

ITEMS: dict[str, dict[str, Any]] = {
    # Open license, artist and song match what is requested.
    "glassharbor_lowtide_2004": {
        "metadata": {
            "identifier": "glassharbor_lowtide_2004",
            "title": "Low Tide",
            "creator": "Glass Harbor",
            "licenseurl": "https://creativecommons.org/licenses/by-sa/4.0/",
            "collection": ["netlabels"],
            "mediatype": "audio",
        },
        "files": [
            {
                "name": "01 Northern Lights.flac",
                "format": "Flac",
                "size": str(len(FLAC)),
                "length": "241.3",
                "title": "Northern Lights",
                "creator": "Glass Harbor",
                "track": "1",
                "source": "original",
            },
            {
                "name": "01 Northern Lights.mp3",
                "format": "VBR MP3",
                "size": str(len(MP3)),
                "length": "241.30",
                "title": "Northern Lights",
                "creator": "Glass Harbor",
                "track": "1",
                "source": "derivative",
            },
            {
                "name": "02 Paper Crown.flac",
                "format": "Flac",
                "size": str(len(FLAC)),
                "length": "199.0",
                "title": "Paper Crown",
                "creator": "Glass Harbor",
                "track": "2",
                "source": "original",
            },
            {
                "name": "cover.jpg",
                "format": "JPEG",
                "size": "1000",
                "source": "original",
            },
        ],
    },
    # Same song, but without license and not from Live Music Archive — do not serve.
    "glassharbor_rip_unlicensed": {
        "metadata": {
            "identifier": "glassharbor_rip_unlicensed",
            "title": "Low Tide (rip)",
            "creator": "Glass Harbor",
            "collection": ["opensource_audio"],
            "mediatype": "audio",
        },
        "files": [
            {
                "name": "northern.mp3",
                "format": "VBR MP3",
                "size": str(len(MP3)),
                "length": "241.0",
                "title": "Northern Lights",
                "creator": "Glass Harbor",
                "source": "original",
            },
        ],
    },
    # Live Music Archive concert: no license in field, but collection is authorized by the band.
    "gh2005-07-01": {
        "metadata": {
            "identifier": "gh2005-07-01",
            "title": "Glass Harbor Live at the Pier",
            "creator": "Glass Harbor",
            "collection": ["GlassHarbor", "etree"],
            "mediatype": "etree",
        },
        "files": [
            {
                "name": "gh2005-07-01d1t05.mp3",
                "format": "VBR MP3",
                "size": str(len(MP3)),
                "length": "05:40",
                "title": "Paper Crown",
                "creator": "Glass Harbor",
                "track": "05",
                "source": "derivative",
            },
        ],
    },
    # Different artist with song of the same title.
    "velvetorchard_northern": {
        "metadata": {
            "identifier": "velvetorchard_northern",
            "title": "Northern Lights",
            "creator": "Velvet Orchard",
            "licenseurl": "http://creativecommons.org/publicdomain/zero/1.0/",
            "collection": ["netlabels"],
            "mediatype": "audio",
        },
        "files": [
            {
                "name": "northern.flac",
                "format": "Flac",
                "size": str(len(FLAC)),
                "length": "241.0",
                "title": "Northern Lights",
                "creator": "Velvet Orchard",
                "source": "original",
            },
        ],
    },
}
CONTENT = {".flac": FLAC, ".mp3": MP3}

TRACK = {
    "id": "t1",
    "artist": "Glass Harbor",
    "title": "Northern Lights",
    "duration_ms": 241_000,
}


class Archive:
    """Fake archive.org: search, metadata, download with node redirect and Range."""

    def __init__(self) -> None:
        self.up = True
        self.asked: list[str] = []
        self.served: list[str] = []

    def app(self) -> FastAPI:
        app = FastAPI()

        @app.get("/advancedsearch.php")
        def search(request: Request) -> Response:
            self.asked.append("search")
            if not self.up:
                return Response(status_code=503)
            q = request.query_params.get("q", "").casefold()
            docs = [
                {"identifier": key}
                for key, item in ITEMS.items()
                if all(
                    word in q for word in item["metadata"]["creator"].casefold().split()
                )
            ]
            return JSONResponse(
                {
                    "responseHeader": {"status": 0},
                    "response": {"numFound": len(docs), "docs": docs},
                }
            )

        @app.get("/metadata/{identifier}")
        def metadata(identifier: str) -> Response:
            self.asked.append("metadata")
            if not self.up:
                return Response(status_code=503)
            return JSONResponse(ITEMS.get(identifier, {}))

        @app.api_route("/download/{identifier}/{name:path}", methods=["GET", "HEAD"])
        def download(identifier: str, name: str) -> Response:
            return RedirectResponse(f"/node/items/{identifier}/{name}", status_code=302)

        @app.api_route("/node/items/{identifier}/{name:path}", methods=["GET", "HEAD"])
        def node(identifier: str, name: str, request: Request) -> Response:
            self.asked.append("bytes")
            self.served.append(identifier)
            if not self.up:
                return Response(status_code=503)
            files = {
                entry["name"] for entry in ITEMS.get(identifier, {}).get("files", [])
            }
            if name not in files:
                return Response(status_code=404)
            body = CONTENT[Path(name).suffix]
            kind = "audio/flac" if name.endswith(".flac") else "audio/mpeg"
            match = re.fullmatch(r"bytes=(\d+)-(\d*)", request.headers.get("range", ""))
            if match is None:
                return Response(
                    body, media_type=kind, headers={"Accept-Ranges": "bytes"}
                )
            start = int(match.group(1))
            if start >= len(body):
                return Response(
                    status_code=416, headers={"Content-Range": f"bytes */{len(body)}"}
                )
            end = min(int(match.group(2) or len(body) - 1), len(body) - 1)
            return Response(
                body[start : end + 1],
                status_code=206,
                media_type=kind,
                headers={
                    "Accept-Ranges": "bytes",
                    "Content-Range": f"bytes {start}-{end}/{len(body)}",
                },
            )

        return app


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextmanager
def _serve(app: Any) -> Iterator[str]:
    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "server did not start in 10 s"
        time.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@contextmanager
def _world(tmp_path: Path) -> Iterator[tuple[Archive, str, Path]]:
    archive = Archive()
    with _serve(archive.app()) as ia_url:
        yield archive, ia_url, tmp_path / "data"


def _find(
    url: str, track: dict[str, Any] = TRACK, limit: int = 4
) -> list[dict[str, Any]]:
    answer = httpx.post(
        f"{url}/v1/find", json={"track": track, "limit": limit}, timeout=15
    )
    assert answer.status_code == 200, answer.text
    return answer.json()["items"]


def test_contract(tmp_path: Path) -> None:
    with (
        _world(tmp_path) as (_, ia_url, data),
        _serve(create_app(archive_url=ia_url, data_dir=data)) as url,
    ):
        check = subprocess.run(
            [sys.executable, str(CHECK), "--url", url, "--artist", "Glass Harbor", "--title", "Northern Lights"],
            capture_output=True, text=True, timeout=200, check=False,
        )  # fmt: skip
    assert check.returncode == 0, check.stdout + check.stderr


def test_finds_the_licensed_file_and_streams_it_through(tmp_path: Path) -> None:
    with (
        _world(tmp_path) as (_, ia_url, data),
        _serve(create_app(archive_url=ia_url, data_dir=data)) as url,
    ):
        items = _find(url)
        assert items, "song with open license not found"
        best = items[0]
        assert (
            best["confidence"] >= 0.75
            and best["format"] == "flac"
            and best["quality"] == "lossless"
        )
        assert best["size"] == len(FLAC)
        assert all(item["confidence"] >= 0.75 for item in items[:2])
        assert {item["format"] for item in items} <= {"flac", "mp3"}

        ready = httpx.post(
            f"{url}/v1/prepare", json={"id": best["id"]}, timeout=15
        ).json()
        assert ready == {"state": "ready", "format": "flac", "size": len(FLAC)}, ready

        whole = httpx.get(f"{url}/v1/files/{best['id']}", timeout=15)
        assert whole.status_code == 200 and whole.content == FLAC
        assert whole.headers["content-type"].startswith("audio/flac")
        part = httpx.get(
            f"{url}/v1/files/{best['id']}",
            headers={"Range": "bytes=1000-1999"},
            timeout=15,
        )
        assert part.status_code == 206 and part.content == FLAC[1000:2000]
        assert part.headers["content-range"] == f"bytes 1000-1999/{len(FLAC)}"
        past = httpx.get(
            f"{url}/v1/files/{best['id']}",
            headers={"Range": f"bytes={len(FLAC) + 5}-"},
            timeout=15,
        )
        assert past.status_code == 416


def test_unlicensed_items_never_play(tmp_path: Path) -> None:
    with (
        _world(tmp_path) as (archive, ia_url, data),
        _serve(create_app(archive_url=ia_url, data_dir=data)) as url,
    ):
        items = _find(url, limit=10)
        assert items
        for item in items:
            httpx.post(f"{url}/v1/prepare", json={"id": item["id"]}, timeout=15)
            httpx.get(
                f"{url}/v1/files/{item['id']}",
                headers={"Range": "bytes=0-3"},
                timeout=15,
            )
    assert archive.served, "bytes came from the archive"
    assert "glassharbor_rip_unlicensed" not in archive.served, (
        "served an item without an open license"
    )


def test_live_music_archive_concert_is_allowed(tmp_path: Path) -> None:
    track = {
        "id": "t2",
        "artist": "Glass Harbor",
        "title": "Paper Crown",
        "duration_ms": 340_000,
    }
    with (
        _world(tmp_path) as (_, ia_url, data),
        _serve(create_app(archive_url=ia_url, data_dir=data)) as url,
    ):
        items = _find(url, track, limit=10)
    assert any(
        item["confidence"] >= 0.75 and item["format"] == "mp3" for item in items
    ), "etree concert (5:40, as requested) not found"


def test_other_artist_or_other_length_does_not_pass(tmp_path: Path) -> None:
    with (
        _world(tmp_path) as (_, ia_url, data),
        _serve(create_app(archive_url=ia_url, data_dir=data)) as url,
    ):
        other = _find(
            url,
            {
                "id": "t3",
                "artist": "Velvet Orchard",
                "title": "Northern Lights",
                "duration_ms": 241_000,
            },
        )
        assert other and other[0]["confidence"] >= 0.75, "matching artist is found"
        glass_ids = {item["id"] for item in _find(url)}
        assert not glass_ids & {item["id"] for item in other}, (
            "Velvet Orchard and Glass Harbor are different files"
        )

        long = _find(url, {**TRACK, "duration_ms": 600_000})
        assert all(item["confidence"] < 0.75 for item in long), (
            "recording 3x longer is not the one"
        )


def test_ids_are_opaque_and_survive_a_restart(tmp_path: Path) -> None:
    with _world(tmp_path) as (_, ia_url, data):
        with _serve(create_app(archive_url=ia_url, data_dir=data)) as url:
            first = _find(url)[0]["id"]
        for word in ("glassharbor", "lowtide", "northern", "flac", "lights"):
            assert word not in first.casefold(), f"id contains '{word}'"
        with _serve(create_app(archive_url=ia_url, data_dir=data)) as url:
            again = httpx.post(f"{url}/v1/prepare", json={"id": first}, timeout=15)
            assert again.status_code == 200 and again.json()["state"] == "ready", (
                "previous process id was forgotten"
            )
            assert httpx.get(f"{url}/v1/files/{first}", timeout=15).content == FLAC
            assert (
                httpx.post(
                    f"{url}/v1/prepare", json={"id": "never-issued"}, timeout=15
                ).status_code
                == 404
            )


def test_archive_down_gives_nothing_quickly_and_quietly(
    tmp_path: Path, caplog: Any
) -> None:
    with (
        caplog.at_level(logging.INFO),
        _world(tmp_path) as (archive, ia_url, data),
        _serve(create_app(archive_url=ia_url, data_dir=data)) as url,
    ):
        file_id = _find(url)[0]["id"]
        archive.up = False
        began = time.monotonic()
        down = _find(url)
        assert all(item["id"] == file_id for item in down), (
            "without archive — empty or what we already know"
        )
        assert time.monotonic() - began < 10
        assert httpx.get(f"{url}/v1/files/{file_id}", timeout=15).status_code == 503
    for word in ("Glass", "Harbor", "Northern", "glassharbor", "Lights", ".flac"):
        assert word not in caplog.text, f"log contains '{word}'"


def test_extension_does_not_import_the_core() -> None:
    for path in (EXT / "archive_ext").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"^\s*(from|import) app\b", text, re.MULTILINE), path


def test_package_and_entry_point() -> None:
    assert 'name = "archive_ext"' in (EXT / "pyproject.toml").read_text(
        encoding="utf-8"
    )
    entry = (EXT / "archive_ext" / "__main__.py").read_text(encoding="utf-8")
    for variable in ("ARCHIVE_URL", "EXT_DATA_DIR"):
        assert variable in entry, f"{variable} is an extension setting"
    assert os.path.exists(EXT / "Dockerfile")
