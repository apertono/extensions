"""Lead check FT-770: BitTorrent extension provides album cover (`POST /v1/cover`, `cover` function).

Previously, the core retrieved the cover from the release using its own rqbit (`server/app/catalog_api.py`, `cover_from_release`). With
extensions, the core has no releases — it queries the extension (FT-769). Here: folder release with song and
`cover.jpg`, real rqbit on loopback, response is exactly image bytes.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import libtorrent as lt
from bittorrent_ext.app import create_app
from test_bittorrent import AUDIO, Adapter, _rqbit, _seed, _serve

COVER = b"\xff\xd8\xff\xe0" + bytes(range(256)) * 8 + b"\xff\xd9"


def _folder_torrent(folder: Path) -> bytes:
    storage = lt.file_storage()
    lt.add_files(storage, str(folder))
    builder = lt.create_torrent(storage, 16_384)
    lt.set_piece_hashes(builder, str(folder.parent))
    return lt.bencode(builder.generate())


def _album(tmp_path: Path) -> tuple[Path, bytes]:
    seed_dir = tmp_path / "seed"
    album = seed_dir / "Metallica - Master of Puppets"
    album.mkdir(parents=True)
    (album / "01 Battery.mp3").write_bytes((AUDIO / "tone-220hz-90s.mp3").read_bytes())
    (album / "cover.jpg").write_bytes(COVER)
    return seed_dir, _folder_torrent(album)


def test_info_names_the_cover_feature(tmp_path: Path) -> None:
    seed_dir, torrent = _album(tmp_path)
    with _rqbit(tmp_path / "dl") as (dl_url, _):
        app = create_app(rqbit_url=dl_url, adapters=[Adapter(torrent)], data_dir=tmp_path / "ext")
        with _serve(app) as url:
            features = httpx.get(f"{url}/v1/info", timeout=5).json()["features"]
    assert "cover" in features


def test_cover_is_the_picture_from_the_release(tmp_path: Path) -> None:
    seed_dir, torrent = _album(tmp_path)
    with _rqbit(seed_dir) as (seed_url, seed_peer), _rqbit(tmp_path / "dl") as (dl_url, _):
        _seed(seed_url, seed_dir / "Metallica - Master of Puppets", torrent)
        adapter = Adapter(torrent, artist="Metallica", title="Master of Puppets")
        app = create_app(
            rqbit_url=dl_url, adapters=[adapter], data_dir=tmp_path / "ext", peer=f"127.0.0.1:{seed_peer}"
        )
        with _serve(app) as url:
            got = httpx.post(
                f"{url}/v1/cover", json={"artist": "Metallica", "title": "Master of Puppets"}, timeout=70
            )
    assert got.status_code == 200, got.text
    assert got.headers["content-type"].startswith("image/")
    assert got.content == COVER


def test_no_release_is_not_found(tmp_path: Path) -> None:
    seed_dir, torrent = _album(tmp_path)
    with _rqbit(tmp_path / "dl") as (dl_url, _):
        adapter = Adapter(torrent, artist="Metallica", title="Master of Puppets")
        app = create_app(rqbit_url=dl_url, adapters=[adapter], data_dir=tmp_path / "ext")
        with _serve(app) as url:
            got = httpx.post(f"{url}/v1/cover", json={"artist": "Nobody", "title": "Nothing"}, timeout=70)
    assert got.status_code == 404
    assert got.json() == {"error": "not_found"}
