"""Executor tests FT-770: races between cover and Play (requirement 3).

3. Do not interfere with Play: a release already in rqbit (being played or prepared)
must not be added anew with only_file — skip it. A release added for the cover must
be removed immediately after reading, unless prepare took it in the meantime (in_use).
"""

from __future__ import annotations

from pathlib import Path

import httpx
import libtorrent as lt
from bittorrent_ext.app import create_app
from bittorrent_ext.rqbit import RqbitGateway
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


def test_cover_cleans_up_torrent_after_reading(tmp_path: Path) -> None:
    """Temporary torrent is deleted from rqbit immediately after reading the cover."""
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
            assert got.status_code == 200
            gw = RqbitGateway(dl_url)
            assert len(gw.list_torrents()) == 0


def test_cover_does_not_interfere_with_existing_play(tmp_path: Path) -> None:
    """If release is already in rqbit (playing/preparing), cover skips it and leaves torrent untouched."""
    seed_dir, torrent = _album(tmp_path)
    with _rqbit(seed_dir) as (seed_url, seed_peer), _rqbit(tmp_path / "dl") as (dl_url, _):
        _seed(seed_url, seed_dir / "Metallica - Master of Puppets", torrent)
        adapter = Adapter(torrent, artist="Test Artist", title="Test Tone Long")
        app = create_app(
            rqbit_url=dl_url, adapters=[adapter], data_dir=tmp_path / "ext", peer=f"127.0.0.1:{seed_peer}"
        )
        with _serve(app) as url:
            found = httpx.post(
                f"{url}/v1/find",
                json={"track": {"artist": "Test Artist", "title": "Test Tone Long"}},
            ).json()["items"]
            assert len(found) > 0
            file_id = found[0]["id"]
            prep = httpx.post(f"{url}/v1/prepare", json={"id": file_id})
            assert prep.status_code == 200
            assert prep.json()["state"] == "ready"

            got = httpx.post(
                f"{url}/v1/cover", json={"artist": "Test Artist", "title": "Test Tone Long"}, timeout=70
            )
            assert got.status_code == 404

            gw = RqbitGateway(dl_url)
            assert len(gw.list_torrents()) == 1


def test_empty_artist_or_title_is_bad_request(tmp_path: Path) -> None:
    """POST /v1/cover with empty artist or title returns 400."""
    with _rqbit(tmp_path / "dl") as (dl_url, _):
        app = create_app(rqbit_url=dl_url, adapters=[], data_dir=tmp_path / "ext")
        with _serve(app) as url:
            assert httpx.post(f"{url}/v1/cover", json={"artist": "", "title": "Album"}).status_code == 400
            assert httpx.post(f"{url}/v1/cover", json={"artist": "Artist", "title": " "}).status_code == 400
