"""FT-613: BitTorrent extension — current release pipeline (`rqbit`, file selection, tag verification) under
`contracts/extension-api.md`.

Code is moved from `server/app` without rewriting; here we verify that under the contract it behaves as
in the core today:
- passes `scripts/extension_check.py` with real `rqbit` (seeder and leecher are two `rqbit` processes on
  loopback, without DHT or trackers, like in `server/tests/test_rqbit.py`);
- initial bytes stream while the release is still downloading: streaming during download, not "download first, then serve";
- file ID is opaque (does not leak release hash) and survives extension restart;
- a file with mismatched tags does not play, even if the release names it the requested song;
- extension does not import the core and writes no titles, artists, or hashes to the log.

Requires `.tools/rqbit` (`scripts/ensure_rqbit.sh`) and `libtorrent` (to create test torrents).
"""

from __future__ import annotations

import logging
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
import libtorrent as lt
import pytest
import uvicorn
from bittorrent_ext.app import create_app
from bittorrent_ext.rqbit import RqbitGateway

ROOT = Path(__file__).resolve().parents[3]
EXT = Path(__file__).resolve().parents[1]
RQBIT = ROOT / ".tools" / "rqbit"
AUDIO = ROOT / "contracts" / "fixtures" / "audio"
DUALITY = AUDIO / "tone-440hz-4s.mp3"
TONE_LONG = AUDIO / "tone-220hz-90s.mp3"
ID = re.compile(r"[A-Za-z0-9._~-]{1,200}")
TRACK = {"id": "33333333-3333-3333-3333-333333333333", "artist": "Slipknot", "title": "Duality"}


# ------------------------------------------------------------ rqbit and torrents


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_http(url: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            httpx.get(url, timeout=0.4).raise_for_status()
            return
        except Exception:  # noqa: BLE001
            time.sleep(0.1)
    raise AssertionError(f"rqbit did not start in {timeout:.0f} s (seeder/engine process): {url}")


@contextmanager
def _rqbit(data_dir: Path) -> Iterator[tuple[str, int]]:
    """rqbit process on loopback: (HTTP API URL, peer port)."""
    assert RQBIT.is_file(), "missing .tools/rqbit — bash scripts/ensure_rqbit.sh"
    data_dir.mkdir(parents=True, exist_ok=True)
    http_port, peer_port = _free_port(), _free_port()
    cmd = [
        str(RQBIT), "--http-api-listen-addr", f"127.0.0.1:{http_port}", "--listen-port", str(peer_port),
        "--listen-ip", "127.0.0.1", "--disable-dht", "--disable-lsd", "--disable-trackers",
        "--disable-upnp-port-forward", "--http-api-allow-create", "--disable-dht-persistence",
        "server", "start", "--disable-persistence", str(data_dir),
    ]  # fmt: skip
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        _wait_http(f"http://127.0.0.1:{http_port}/")
        yield f"http://127.0.0.1:{http_port}", peer_port
    finally:
        proc.kill()
        proc.wait(timeout=5)


def _torrent_for(path: Path, piece_length: int = 16_384) -> bytes:
    storage = lt.file_storage()
    lt.add_files(storage, str(path))
    builder = lt.create_torrent(storage, piece_length)
    lt.set_piece_hashes(builder, str(path.parent))
    return lt.bencode(builder.generate())


def _info_hash(torrent: bytes) -> str:
    return str(lt.torrent_info(lt.bdecode(torrent)).info_hash()).casefold()


def _seed(seed_url: str, folder: Path, torrent: bytes) -> None:
    gateway = RqbitGateway(seed_url)
    added = gateway.add_torrent(torrent, output_folder=str(folder))
    # FT-879: the budget is a ceiling, not a wait: the loop leaves as soon as the seeder is finished.
    deadline = time.monotonic() + 60
    stats: dict[str, Any] = {}
    while not (stats := gateway.stats(added["id"])).get("finished"):
        assert time.monotonic() < deadline, f"seeder did not verify file in 60 s, last stats: {stats}"
        time.sleep(0.1)


class _Throttle:
    """Throttled channel to seeder: otherwise loopback completes download before first bytes."""

    def __init__(self, port: int, bps: int) -> None:
        self.port_to, self.bps, self.stop = port, bps, False
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = int(self.sock.getsockname()[1])
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self) -> None:
        self.stop = True
        self.sock.close()

    def _accept(self) -> None:
        while not self.stop:
            try:
                client, _ = self.sock.accept()
            except OSError:
                return
            upstream = socket.create_connection(("127.0.0.1", self.port_to), timeout=5)
            threading.Thread(target=self._relay, args=(client, upstream, False), daemon=True).start()
            threading.Thread(target=self._relay, args=(upstream, client, True), daemon=True).start()

    def _relay(self, src: socket.socket, dst: socket.socket, slow: bool) -> None:
        try:
            while not self.stop:
                data = src.recv(2048)
                if not data:
                    return
                dst.sendall(data)
                if slow:
                    time.sleep(len(data) / self.bps)
        except OSError:
            return


class Adapter:
    """Release source matching current core format (`SourceAdapter.discover`): single release named after song."""

    name = "legal_fixture"

    def __init__(self, torrent: bytes, *, artist: str = "Slipknot", title: str = "Duality") -> None:
        self.torrent, self.artist, self.title = torrent, artist, title

    def discover(self, track: dict[str, Any]) -> list[dict[str, Any]]:
        if track["title"].casefold() != self.title.casefold():
            return []
        return [
            {
                "adapter": self.name,
                "title": self.title,
                "artist": self.artist,
                "file_path": "",
                "info_hash": _info_hash(self.torrent),
                "file_index": 0,
                "size": None,
                "codec_hint": "mp3",
                "duration_ms": None,
                "duration_hint": None,
                "tags": {"artist": self.artist, "title": self.title},
                "track_id": track.get("id"),
                "torrent": self.torrent,
            }
        ]


@contextmanager
def _serve(app: Any) -> Iterator[str]:
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    while not server.started:
        assert time.monotonic() < deadline, "extension did not start in 30 s"
        time.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@contextmanager
def _world(tmp_path: Path, media: Path, *, bps: int | None = None, **adapter: str) -> Iterator[dict[str, Any]]:
    """Seeding rqbit with `media` file, downloading rqbit of extension, and extension itself."""
    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    name = adapter.pop("file_name", media.name)
    (seed_dir / name).write_bytes(media.read_bytes())
    torrent = _torrent_for(seed_dir / name)
    with _rqbit(seed_dir) as (seed_url, seed_peer), _rqbit(tmp_path / "dl") as (dl_url, _):
        _seed(seed_url, seed_dir, torrent)
        throttle = _Throttle(seed_peer, bps) if bps else None
        peer = f"127.0.0.1:{throttle.port if throttle else seed_peer}"
        try:
            yield {
                "torrent": torrent,
                "make": lambda data_dir: create_app(
                    rqbit_url=dl_url, adapters=[Adapter(torrent, **adapter)], data_dir=data_dir, peer=peer
                ),
                "data_dir": tmp_path / "ext",
            }
        finally:
            if throttle:
                throttle.close()


def _find(url: str, track: dict[str, Any] = TRACK) -> list[dict[str, Any]]:
    answer = httpx.post(f"{url}/v1/find", json={"track": track, "limit": 4}, timeout=15)
    assert answer.status_code == 200, answer.text
    return answer.json()["items"]


def _prepare(url: str, file_id: str, seconds: float = 180.0) -> dict[str, Any]:
    """Ask until the service gives a final answer: `ready`, or `failed` with a real reason.

    FT-854 raised the budget from 20 to 60 s, FT-879 finds the rest: on a busy runner the extension itself
    gives up on a step (metadata 4 s, probe, `bittorrent_ext/engine.py`) and answers `failed/unavailable`
    although the seeder is fine — and core retries such a Play. So `preparing` and `failed/unavailable`
    are "not yet" and are asked again; any other `failed` (`wrong_track`, ...) is final and returned as is:
    tests of a wrong track wait for exactly that. The ceiling is only a ceiling (the loop leaves on the first
    final answer); if it is reached the test fails and says what did not happen.
    """
    deadline = time.monotonic() + seconds
    seen: list[str] = []
    while True:
        answer = httpx.post(f"{url}/v1/prepare", json={"id": file_id}, timeout=15)
        assert answer.status_code == 200, answer.text
        body = answer.json()
        pending = body["state"] == "preparing" or (body["state"] == "failed" and body.get("reason") == "unavailable")
        if not pending:
            return body
        if not seen or seen[-1] != str(body):
            seen.append(str(body))
        assert time.monotonic() < deadline, (
            f"seeder/engine did not reach a final answer in {seconds:.0f} s "
            f"(still {body}); distinct answers in order: {seen}"
        )
        time.sleep(0.2)


# ------------------------------------------------------------ tests


def test_contract_on_a_real_engine(tmp_path: Path, caplog: Any) -> None:
    with (
        caplog.at_level(logging.INFO),
        _world(tmp_path, DUALITY) as world,
        _serve(world["make"](world["data_dir"])) as url,
    ):
        # FT-879: warm up first, so the check measures the contract, not engine speed; once the release is
        # prepared, its own `prepare` answers `ready` at once (same process, same id).
        _prepare(url, _find(url)[0]["id"])
        check = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "extension_check.py"), "--url", url,
              "--artist", "Slipknot", "--title", "Duality"],
            capture_output=True, text=True, timeout=200, check=False,
        )  # fmt: skip
        item = _find(url)[0]
        ready = _prepare(url, item["id"])
        whole = httpx.get(f"{url}/v1/files/{item['id']}", timeout=60)
    assert check.returncode == 0, check.stdout + check.stderr
    assert ready["state"] == "ready", ready
    assert whole.status_code == 200 and whole.content == DUALITY.read_bytes()
    assert whole.headers["content-type"].startswith("audio/mpeg")
    for word in ("Duality", "Slipknot", _info_hash(world["torrent"]), "magnet:"):
        assert word.casefold() not in caplog.text.casefold(), f"in extension log: '{word}'"


def test_first_bytes_arrive_before_the_torrent_completes(tmp_path: Path) -> None:
    media = tmp_path / "padded.mp3"
    raw = DUALITY.read_bytes()
    media.write_bytes((raw * (200_000 // len(raw) + 1))[:200_000])
    with (
        _world(tmp_path, media, bps=10_000, file_name="Slipknot - Duality.mp3") as world,
        _serve(world["make"](world["data_dir"])) as url,
    ):
        item = _find(url)[0]
        started = time.monotonic()
        assert _prepare(url, item["id"])["state"] == "ready"
        first = httpx.get(f"{url}/v1/files/{item['id']}", headers={"Range": "bytes=0-1023"}, timeout=30)
        took = time.monotonic() - started
        with httpx.stream("GET", f"{url}/v1/files/{item['id']}", timeout=60) as response:
            whole = b"".join(response.iter_bytes())
        total = time.monotonic() - started
    assert first.status_code == 206, first.text
    assert first.headers["content-range"] == f"bytes 0-1023/{len(media.read_bytes())}"
    assert first.content == media.read_bytes()[:1024]
    assert whole == media.read_bytes()
    assert total > 10, "torrent arrived too quickly — test verified nothing"
    assert took < total / 2, f"first kilobyte in {took:.1f} s of {total:.1f}: extension waits for entire file"


def test_ids_are_opaque_and_survive_a_restart(tmp_path: Path) -> None:
    with _world(tmp_path, DUALITY) as world:
        with _serve(world["make"](world["data_dir"])) as url:
            first = _find(url)[0]["id"]
        assert ID.fullmatch(first), first
        info_hash = _info_hash(world["torrent"])
        for leak in (info_hash, info_hash[:16], "magnet"):
            assert leak not in first.casefold(), f"id reveals source: {first}"
        # New extension process: core remembers id (pins, Opus copies) and asks for it without find.
        with _serve(world["make"](world["data_dir"])) as url:
            prepared = _prepare(url, first)
            assert prepared["state"] == "ready", prepared
            part = httpx.get(f"{url}/v1/files/{first}", headers={"Range": "bytes=0-99"}, timeout=30)
            assert part.status_code == 206 and part.content == DUALITY.read_bytes()[:100]
            assert _find(url)[0]["id"] == first, "same file — same id"
            unknown = httpx.post(f"{url}/v1/prepare", json={"id": "never-issued"}, timeout=15)
            assert unknown.status_code == 404


def test_file_with_other_tags_does_not_play(tmp_path: Path) -> None:
    """Release names file 'Slipknot - Duality', but inside is another song with its own tags (`tags_contradict`)."""
    with (
        _world(tmp_path, TONE_LONG, file_name="Slipknot - Duality.mp3") as world,
        _serve(world["make"](world["data_dir"])) as url,
    ):
        items = _find(url)
        states = [_prepare(url, item["id"]) for item in items if item["confidence"] >= 0.75]
    assert states, f"no candidate with confidence >= 0.75 to check: {items}"
    assert all(state["state"] == "failed" and state.get("reason") == "wrong_track" for state in states), states


def test_extension_does_not_import_the_core() -> None:
    for path in (EXT / "bittorrent_ext").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"^\s*(from|import)\s+app(\.|\s|$)", text, re.MULTILINE), f"{path.name} imports core"


def test_pyproject_pins_its_engine_client() -> None:
    text = (EXT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'name = "bittorrent_ext"' in text
    assert "libtorrent==2.1.1" in text, "tests build torrent using the same libtorrent as core"


@pytest.mark.parametrize("variable", ["TORZNAB_URL", "RQBIT_URL"])
def test_main_reads_source_settings_from_environment(variable: str) -> None:
    text = (EXT / "bittorrent_ext" / "__main__.py").read_text(encoding="utf-8")
    assert variable in text, f"{variable} is an extension setting, not core"
