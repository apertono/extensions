from __future__ import annotations

import base64
import binascii
import logging
import os
import urllib.parse
from collections.abc import Callable, Iterator
from pathlib import Path, PurePosixPath
from typing import Any

import httpx
from fastapi.responses import StreamingResponse

logger = logging.getLogger("music_stream")

_PASS_HEADERS = ("content-type", "content-length", "content-range", "accept-ranges")
# How long to wait for subsequent bytes from rqbit before considering the release
# stalled. The phone aborts reading earlier — ExoPlayer waits 8 seconds and
# re-requests on its own with a new range request — so keeping the connection
# with rqbit longer is unnecessary: no one is reading it anymore anyway.
READ_TIMEOUT_S = 20.0


class StreamAborted(Exception):
    """The release aborted in the middle of the response, and the reason is already logged.

    Headers have already been sent by this point, so the response cannot be finished cleanly:
    the phone would mistake a truncated song for a complete one. The only option is to abort
    the connection, and uvicorn drops it only when the app raises an exception — printing
    a Traceback in the process. For this exception, `log_config` hides the Traceback:
    the reason is already in the `stream …: source stalled` line, and `soak_report.sh`
    counts each Traceback as a server crash.
    """


def magnet_info_hash(locator: str) -> str | None:
    """info_hash from magnet, without network calls.

    BitTorrent v1 allows both hex and base32 in `xt=urn:btih:`; rqbit always
    returns hex, so base32 is converted to hex. Non-magnet yields None.
    """
    if not locator.casefold().startswith("magnet:"):
        return None
    query = urllib.parse.urlparse(locator).query
    for value in urllib.parse.parse_qs(query).get("xt", []):
        prefix = "urn:btih:"
        if not value.casefold().startswith(prefix):
            continue
        raw = value[len(prefix) :]
        if len(raw) == 40:
            try:
                int(raw, 16)
            except ValueError:
                continue
            return raw.casefold()
        if len(raw) == 32:
            try:
                return base64.b32decode(raw.upper()).hex()
            except (binascii.Error, ValueError):
                continue
    return None



class RqbitGateway:
    def __init__(
        self,
        base_url: str,
        timeout: float = 10.0,
        transport: httpx.BaseTransport | None = None,
        *,
        data_root: str | Path | None = None,
        data_mount: str | Path | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._timeout = timeout
        self.data_root = PurePosixPath(data_root or os.environ.get("RQBIT_DATA_ROOT", "/data"))
        self.data_mount = Path(data_mount or os.environ.get("RQBIT_DATA_MOUNT", "/data/rqbit"))
        # transport is supplied by tests: mock rqbit without network.
        self._transport = transport
        self._client = httpx.Client(base_url=self.base_url, timeout=timeout, transport=transport)

    def close(self) -> None:
        self._client.close()

    def create_from_folder(self, folder: str) -> dict:
        response = self._client.post(
            "/torrents/create",
            content=folder.encode(),
            headers={"content-type": "text/plain"},
        )
        response.raise_for_status()
        torrents = self._client.get("/torrents").json().get("torrents") or []
        if not torrents:
            raise RuntimeError("rqbit create produced no torrent")
        return torrents[-1]

    def torrent_file(self, torrent_id: int | str) -> bytes:
        response = self._client.get(f"/torrents/{torrent_id}/metadata")
        response.raise_for_status()
        return response.content

    def list_files(
        self,
        source: str | bytes,
        *,
        peers: list[str] | None = None,
        timeout: float = 12.0,
    ) -> list[dict[str, Any]]:
        """File list of a release without downloading a single byte.

        `list_only` parses metadata and does not add the torrent. Measurement on live
        RuTracker releases: a list of 194 files arrived in 1.3 s, nothing was written
        to disk. This is precisely what allows selecting the needed file before starting
        the download, rather than downloading the entire album to play one track.

        For magnet, metadata is fetched from peers, hence its own timeout: a dead
        release must end in rejection rather than a half-minute wait. And for the same
        reason, `peers` are needed here: without DHT and a tracker, a magnet cannot
        be resolved at all, which is exactly how our test setup works.
        """
        body = source.strip().encode() if isinstance(source, str) else bytes(source)
        params = {"list_only": "true"}
        if peers:
            params["initial_peers"] = ",".join(peers)
        response = self._client.post(
            "/torrents", content=body, params=params, timeout=timeout
        )
        response.raise_for_status()
        details = response.json().get("details") or {}
        files = []
        for index, item in enumerate(details.get("files") or []):
            name = str(item.get("name") or "/".join(item.get("components") or []))
            files.append(
                {"index": index, "name": name, "length": int(item.get("length") or 0)}
            )
        return files

    def _ensure_included(self, torrent_id: int | str, only_file: int) -> None:
        """Add a file to the download list of an already added torrent.

        A second track from the same album maps to the exact same torrent, which only has
        the first file marked. rqbit does not pull unmarked files, and the stream
        would stall forever instead of playing the second song.
        """
        wanted = {int(only_file)}
        # Cannot append without the list of already marked files: update_only_files
        # replaces the entire selection, and a single-file request would deselect
        # the song currently playing in another session of the same album.
        response = self._client.get(f"/torrents/{torrent_id}")
        response.raise_for_status()
        details = response.json()
        for index, item in enumerate(details.get("files") or []):
            padding = bool((item.get("attributes") or {}).get("padding"))
            if item.get("included") and not padding:
                wanted.add(index)
        updated = self._client.post(
            f"/torrents/{torrent_id}/update_only_files",
            json={"only_files": sorted(wanted)},
        )
        updated.raise_for_status()

    def list_torrents(self) -> list[dict]:
        """All releases at once with `stats`: how many bytes each currently holds on disk."""
        response = self._client.get("/torrents", params={"with_stats": "true"})
        response.raise_for_status()
        return list(response.json().get("torrents") or [])

    def delete(self, torrent_id: int | str) -> None:
        """Forget torrent and delete its files from disk."""
        response = self._client.post(f"/torrents/{torrent_id}/delete")
        response.raise_for_status()

    def stats(self, torrent_id: int | str) -> dict:
        response = self._client.get(f"/torrents/{torrent_id}/stats/v1")
        response.raise_for_status()
        return response.json()

    def file_path(self, torrent_id: int | str, file_index: int) -> Path | None:
        """Map rqbit's volume path to ours, never following it outside the mount."""
        if file_index < 0:
            return None
        try:
            response = self._client.get(f"/torrents/{torrent_id}")
            response.raise_for_status()
            details = response.json()
            folder = PurePosixPath(details["output_folder"]).relative_to(self.data_root)
            components = details["files"][file_index]["components"]
            if not isinstance(components, list) or not components or not all(
                isinstance(part, str) and part not in ("", ".", "..") and "/" not in part
                for part in components
            ):
                return None
            mount = self.data_mount.resolve()
            path = (mount / folder / Path(*components)).resolve()
            return path if path.is_relative_to(mount) else None
        except (httpx.HTTPError, OSError, ValueError, RuntimeError, KeyError, IndexError, TypeError):
            return None

    def add_peers(self, torrent_id: int | str, peers: list[str]) -> None:
        if not peers:
            return
        response = self._client.post(
            f"/torrents/{torrent_id}/add_peers",
            content="\n".join(peers).encode(),
        )
        response.raise_for_status()

    def held(self, info_hash: str) -> dict[str, Any] | None:
        """A release that is already held in rqbit: its number and file list - without going to the network.

        `list_only` by magnet takes metadata from the seeders every time, even when the release
        is fully downloaded (13.10: 72 of 82 runs went "by link" with 418 releases on disk).
        """
        found = self._existing(info_hash)
        if found is None:
            return None
        response = self._client.get(f"/torrents/{found['id']}")
        response.raise_for_status()
        files = []
        for index, item in enumerate(response.json().get("files") or []):
            name = str(item.get("name") or "/".join(item.get("components") or []))
            files.append({"index": index, "name": name, "length": int(item.get("length") or 0)})
        return {"id": found["id"], "files": files} if files else None

    def _existing(self, info_hash: str) -> dict | None:
        wanted = info_hash.casefold()
        for item in self._client.get("/torrents").json().get("torrents") or []:
            if str(item.get("info_hash", "")).casefold() == wanted:
                return item
        return None

    def _add(
        self,
        body: bytes,
        *,
        info_hash: str | None,
        output_folder: str | None,
        peers: list[str] | None,
        only_file: int | None = None,
    ) -> dict:
        """The single addition path: rqbit accepts .torrent bytes,
        magnet, and http(s) link via the same POST /torrents.

        `info_hash` is known in advance only for magnet — it is embedded in the
        link itself. For others, `list_only` provides it, which costs a single parse
        for bytes and http links. For magnet, `list_only` cannot be used like this:
        rqbit would search for metadata among peers that do not yet exist, and the
        request would hang for the full timeout.

        An already added torrent is returned as is — repeated Play of the same
        track does not create a second download or a second directory on disk.
        """
        if info_hash is None:
            listed = self._client.post("/torrents", content=body, params={"list_only": "true"})
            listed.raise_for_status()
            info_hash = listed.json()["details"]["info_hash"]
        found = self._existing(info_hash)
        if found is not None:
            if only_file is not None:
                self._ensure_included(found["id"], only_file)
            self.add_peers(found["id"], peers or [])
            return found
        params: dict[str, str] = {"overwrite": "true"}
        if only_file is not None:
            # Download one file, not the release. The "Metallica" remaster has 194 files
            # taking 16 GB: without this, a single track would cost the entire album
            # and fill up server disk space.
            params["only_files"] = str(only_file)
        if output_folder:
            params["output_folder"] = output_folder
        if peers:
            # For magnet, this is the only way to obtain metadata at all:
            # without DHT and trackers, peers must already be known at addition time.
            params["initial_peers"] = ",".join(peers)
        added = self._client.post("/torrents", content=body, params=params)
        added.raise_for_status()
        payload = added.json()
        details = payload.get("details") or {}
        torrent_id = payload.get("id")
        if torrent_id is None:
            torrent_id = details.get("id")
        if torrent_id is None:
            raise RuntimeError("rqbit add returned no id")
        result = {"id": torrent_id, **details}
        self.add_peers(torrent_id, peers or [])
        return result

    def add_torrent(
        self,
        torrent: bytes,
        *,
        output_folder: str | None = None,
        peers: list[str] | None = None,
        only_file: int | None = None,
    ) -> dict:
        return self._add(
            torrent,
            info_hash=None,
            output_folder=output_folder,
            peers=peers,
            only_file=only_file,
        )

    def add_source(
        self,
        locator: str,
        *,
        output_folder: str | None = None,
        peers: list[str] | None = None,
        only_file: int | None = None,
    ) -> dict:
        """magnet: or http(s) URL to .torrent."""
        text = locator.strip()
        return self._add(
            text.encode(),
            info_hash=magnet_info_hash(text),
            output_folder=output_folder,
            peers=peers,
            only_file=only_file,
        )

    def ensure_source(
        self,
        locator: str,
        info_hash: str | None,
        *,
        output_folder: str | None = None,
        peers: list[str] | None = None,
        only_file: int | None = None,
    ) -> dict:
        """Return torrent, re-adding it if rqbit no longer knows it.

        The ID stored in the session cannot be trusted: rqbit hands them out
        sequentially from zero, and after restart the same number belongs to another
        torrent. Verification relies on `info_hash` — the only immutable identifier.
        Without it (http URL where hash is not yet known), ordinary addition remains:
        rqbit will return the already added torrent on its own.
        """
        if info_hash:
            found = self._existing(info_hash)
            if found is not None:
                if only_file is not None:
                    self._ensure_included(found["id"], only_file)
                return found
        return self.add_source(
            locator, output_folder=output_folder, peers=peers, only_file=only_file
        )

    def read_range(
        self,
        torrent_id: int | str,
        file_index: int,
        *,
        start: int,
        end: int,
        timeout: float = 20.0,
    ) -> bytes:
        headers = {"Range": f"bytes={start}-{end}"}
        with httpx.Client(timeout=timeout, transport=self._transport) as client:
            response = client.get(
                f"{self.base_url}/torrents/{torrent_id}/stream/{file_index}",
                headers=headers,
            )
            response.raise_for_status()
            return response.content

    def _open(
        self,
        torrent_id: int | str,
        file_index: int,
        *,
        method: str,
        headers: dict[str, str],
        read_timeout: float,
    ) -> tuple[httpx.Client, httpx.Response]:
        client = httpx.Client(
            timeout=httpx.Timeout(read_timeout, connect=5.0), transport=self._transport
        )
        url = f"{self.base_url}/torrents/{torrent_id}/stream/{file_index}"
        try:
            request = client.build_request(method.upper(), url, headers=headers)
            response = client.send(request, stream=True)
        except Exception:
            client.close()
            raise
        return client, response

    def proxy_stream(
        self,
        torrent_id: int | str,
        file_index: int,
        *,
        method: str,
        range_header: str | None,
        on_end: Callable[[int, str], None] | None = None,
    ) -> StreamingResponse:
        """Serve file to client as a stream, with Range.

        Previously, fallback release iteration within a single response lived here. In production,
        it did not help but caused harm: a fallback release was added with file index zero
        (for indexer candidates it is always zero, but there can be a multi-gigabyte disk image),
        on each audio stutter the server queried Prowlarr again, while the phone aborts
        reading after 8 seconds of silence — before the chain could switch.
        Now an abort honestly reaches the phone, which displays "Failed — retry",
        and the retry takes a different release: the stalled one is remembered and goes last next time.

        `on_end(bytes_sent, reason)` is called once when the response finishes:
        complete, client gone, source stalled, source error, or source
        answered <code>. Without this line, the log could not show whether audio arrived
        at all — only that the stream had started.
        """
        headers = {"Range": range_header} if range_header else {}
        client, response = self._open(
            torrent_id,
            file_index,
            method=method,
            headers=headers,
            read_timeout=READ_TIMEOUT_S,
        )
        chunks = response.iter_bytes()
        first = b""
        if method.upper() != "HEAD":
            # First chunk is read before headers. A release silent from the very
            # beginning would otherwise be sent to the phone as 206 without a single byte,
            # the response dropping after 20 seconds with Cloudflare returning 520.
            # Now it is an exception here, and `stream` returns 503.
            try:
                first = next(chunks, b"")
            except BaseException:
                response.close()
                client.close()
                raise

        def body() -> Iterator[bytes]:
            sent = 0
            # rqbit error code is forwarded to phone as is (416 on seeking past
            # end of file is a valid response), but in the log it is not "complete".
            status = response.status_code
            reason = "complete" if status < 400 else f"source answered {status}"
            try:
                if method.upper() == "HEAD":
                    return
                if first:
                    sent += len(first)
                    yield first
                for chunk in chunks:
                    sent += len(chunk)
                    yield chunk
            except GeneratorExit:
                reason = "client gone"
                raise
            except httpx.TimeoutException as exc:
                reason = "source stalled"
                raise StreamAborted(reason) from exc
            except Exception as exc:
                reason = "source error"
                raise StreamAborted(reason) from exc
            finally:
                response.close()
                client.close()
                if on_end is not None:
                    on_end(sent, reason)

        out = {key: response.headers[key] for key in _PASS_HEADERS if key in response.headers}
        out["Cache-Control"] = "no-store"
        return StreamingResponse(
            body(),
            status_code=response.status_code,
            headers=out,
            media_type=out.get("content-type", "audio/mpeg"),
        )
