from __future__ import annotations

import base64
import binascii
import ipaddress
import logging
import os
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterator
from contextlib import contextmanager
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
MAX_SEEN_PEERS = 32
_ENSURE_INIT_RETRIES = 5
_ENSURE_INIT_SLEEP_S = 0.2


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


def parse_public_peers(raw: Any, *, limit: int = MAX_SEEN_PEERS) -> list[str]:
    """Validate and normalize untrusted `seen_peers` from rqbit into public `ip:port` strings.

    Accepts only numeric IPv4 `a.b.c.d:port` and IPv6 `[addr]:port` with a valid port and a
    globally routable address (`is_global` and not multicast). Private, loopback, link-local,
    multicast, unspecified, and malformed entries are dropped.
    """
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        text = item.strip()
        if not text:
            continue
        if text.startswith("["):
            host, sep, port_str = text[1:].partition("]:")
            if not sep:
                continue
        else:
            if text.count(":") != 1:
                continue
            host, port_str = text.split(":", 1)
        if "%" in host:
            continue
        try:
            port = int(port_str)
            if not (1 <= port <= 65535):
                continue
            addr = ipaddress.ip_address(host)
        except ValueError:
            continue
        if not addr.is_global or addr.is_multicast:
            continue
        normalized = f"[{addr}]:{port}" if addr.version == 6 else f"{addr}:{port}"
        if normalized in seen:
            continue
        seen.add(normalized)
        out.append(normalized)
        if len(out) >= limit:
            break
    return out


_RQBIT_INIT_MARKERS = (
    "torrent is not live",
    "torrent initializing",
    "torrent is initializing",
    "can't update initializing torrent",
    "initializing torrent",
)


def is_initializing_http_error(exc: httpx.HTTPStatusError) -> bool:
    if exc.response.status_code != 500:
        return False
    body = (exc.response.text or "").casefold()
    return any(marker in body for marker in _RQBIT_INIT_MARKERS)


def _is_initializing_response(response: httpx.Response) -> bool:
    if response.status_code != 500:
        return False
    body = (response.text or "").casefold()
    return any(marker in body for marker in _RQBIT_INIT_MARKERS)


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
        self._selection_locks_guard = threading.Lock()
        self._selection_locks: dict[str, list[Any]] = {}

    def close(self) -> None:
        self._client.close()

    @contextmanager
    def _file_lock(self, key: str, *, deadline: float | None = None) -> Iterator[None]:
        with self._selection_locks_guard:
            entry = self._selection_locks.get(key)
            if entry is None:
                entry = [threading.Lock(), 0]
                self._selection_locks[key] = entry
            entry[1] += 1
            lock: threading.Lock = entry[0]
        acquired = False
        try:
            if deadline is not None:
                wait_s = deadline - time.monotonic()
                if wait_s <= 0 or not lock.acquire(timeout=wait_s):
                    raise httpx.ReadTimeout("deadline exceeded waiting for selection lock")
            else:
                lock.acquire()
            acquired = True
            yield
        finally:
            if acquired:
                lock.release()
            with self._selection_locks_guard:
                entry[1] -= 1
                if entry[1] <= 0 and self._selection_locks.get(key) is entry:
                    del self._selection_locks[key]

    def _timeout_for(self, deadline: float | None, *, cap: float | None = None) -> float:
        """Compute bounded httpx timeout from an optional monotonic deadline.

        Never returns `None` (in httpx `timeout=None` disables timeouts completely).
        Raises `httpx.ReadTimeout` immediately when the deadline has already expired.
        """
        if deadline is None:
            return min(self._timeout, cap) if cap is not None else self._timeout
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise httpx.ReadTimeout("deadline exceeded")
        return min(remaining, cap) if cap is not None else remaining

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

    @staticmethod
    def _parse_list_payload(payload: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
        details = payload.get("details") or {}
        files = []
        for index, item in enumerate(details.get("files") or []):
            name = str(item.get("name") or "/".join(item.get("components") or []))
            files.append(
                {"index": index, "name": name, "length": int(item.get("length") or 0)}
            )
        seen_peers = parse_public_peers(payload.get("seen_peers"))
        return files, seen_peers

    def list_files_with_peers(
        self,
        source: str | bytes,
        *,
        peers: list[str] | None = None,
        timeout: float = 12.0,
        deadline: float | None = None,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """File list of a release plus public `seen_peers` without downloading a single byte."""
        body = source.strip().encode() if isinstance(source, str) else bytes(source)
        params = {"list_only": "true"}
        if peers:
            params["initial_peers"] = ",".join(peers)
        effective_timeout = (
            self._timeout_for(deadline, cap=timeout) if deadline is not None else timeout
        )
        response = self._client.post(
            "/torrents", content=body, params=params, timeout=effective_timeout
        )
        response.raise_for_status()
        return self._parse_list_payload(response.json())

    def list_files(
        self,
        source: str | bytes,
        *,
        peers: list[str] | None = None,
        timeout: float = 12.0,
        deadline: float | None = None,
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
        files, _ = self.list_files_with_peers(
            source, peers=peers, timeout=timeout, deadline=deadline
        )
        return files

    def _ensure_included(
        self,
        torrent_id: int | str,
        only_file: int,
        *,
        lock_key: str | None = None,
        deadline: float | None = None,
    ) -> None:
        """Add a file to the download list of an already added torrent.

        A second track from the same album maps to the exact same torrent, which only has
        the first file marked. rqbit does not pull unmarked files, and the stream
        would stall forever instead of playing the second song.

        Serialized per torrent so two concurrent Plays do not read the same stale selection
        and overwrite each other's file. Skips POST when the target file is already included.
        """
        key = (lock_key or f"id:{torrent_id}").casefold()
        with self._file_lock(key, deadline=deadline):
            target = int(only_file)
            limit_at = deadline if deadline is not None else time.monotonic() + self._timeout
            while True:
                try:
                    response = self._client.get(
                        f"/torrents/{torrent_id}",
                        timeout=self._timeout_for(deadline),
                    )
                    response.raise_for_status()
                    details = response.json()
                    files = details.get("files") or []
                    already_included = (
                        0 <= target < len(files) and bool(files[target].get("included"))
                    )
                    if already_included:
                        return
                    wanted = {target}
                    for index, item in enumerate(files):
                        padding = bool((item.get("attributes") or {}).get("padding"))
                        if item.get("included") and not padding:
                            wanted.add(index)
                    updated = self._client.post(
                        f"/torrents/{torrent_id}/update_only_files",
                        json={"only_files": sorted(wanted)},
                        timeout=self._timeout_for(deadline),
                    )
                    updated.raise_for_status()
                    return
                except httpx.HTTPStatusError as exc:
                    rem = limit_at - time.monotonic()
                    if not is_initializing_http_error(exc) or rem <= 0.05:
                        raise
                    time.sleep(min(_ENSURE_INIT_SLEEP_S, rem))

    def list_torrents(self) -> list[dict]:
        """All releases at once with `stats`: how many bytes each currently holds on disk."""
        response = self._client.get("/torrents", params={"with_stats": "true"})
        response.raise_for_status()
        return list(response.json().get("torrents") or [])

    def delete(self, torrent_id: int | str, *, deadline: float | None = None) -> None:
        """Forget torrent and delete its files from disk."""
        response = self._client.post(
            f"/torrents/{torrent_id}/delete",
            timeout=self._timeout_for(deadline, cap=5.0),
        )
        response.raise_for_status()

    def stats(self, torrent_id: int | str, *, deadline: float | None = None) -> dict:
        response = self._client.get(
            f"/torrents/{torrent_id}/stats/v1",
            timeout=self._timeout_for(deadline),
        )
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

    def add_peers(
        self,
        torrent_id: int | str,
        peers: list[str],
        *,
        deadline: float | None = None,
        retry_on_init: bool = False,
    ) -> None:
        if not peers:
            return
        payload = "\n".join(peers).encode()
        retry_until = (
            min(deadline, time.monotonic() + 2.0)
            if deadline is not None
            else time.monotonic() + 2.0
        )
        while True:
            response = self._client.post(
                f"/torrents/{torrent_id}/add_peers",
                content=payload,
                timeout=self._timeout_for(deadline),
            )
            if _is_initializing_response(response):
                if not retry_on_init:
                    return
                rem = retry_until - time.monotonic()
                if rem <= 0.05:
                    return
                time.sleep(min(_ENSURE_INIT_SLEEP_S, rem))
                continue
            response.raise_for_status()
            return

    def held(self, info_hash: str, *, deadline: float | None = None) -> dict[str, Any] | None:
        """A release that is already held in rqbit: its number and file list - without going to the network.

        `list_only` by magnet takes metadata from the seeders every time, even when the release
        is fully downloaded (13.10: 72 of 82 runs went "by link" with 418 releases on disk).
        """
        found = self._existing(info_hash, deadline=deadline)
        if found is None:
            return None
        response = self._client.get(
            f"/torrents/{found['id']}",
            timeout=self._timeout_for(deadline),
        )
        response.raise_for_status()
        files = []
        for index, item in enumerate(response.json().get("files") or []):
            name = str(item.get("name") or "/".join(item.get("components") or []))
            files.append({"index": index, "name": name, "length": int(item.get("length") or 0)})
        return {"id": found["id"], "files": files} if files else None

    def _existing(self, info_hash: str, *, deadline: float | None = None) -> dict | None:
        wanted = info_hash.casefold()
        response = self._client.get("/torrents", timeout=self._timeout_for(deadline))
        response.raise_for_status()
        for item in response.json().get("torrents") or []:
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
        deadline: float | None = None,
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
            listed = self._client.post(
                "/torrents",
                content=body,
                params={"list_only": "true"},
                timeout=self._timeout_for(deadline),
            )
            listed.raise_for_status()
            info_hash = listed.json()["details"]["info_hash"]
        found = self._existing(info_hash, deadline=deadline)
        if found is not None:
            if only_file is not None:
                self._ensure_included(
                    found["id"], only_file, lock_key=info_hash, deadline=deadline
                )
            self.add_peers(found["id"], peers or [], deadline=deadline, retry_on_init=True)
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
        try:
            added = self._client.post(
                "/torrents",
                content=body,
                params=params,
                timeout=self._timeout_for(deadline),
            )
            added.raise_for_status()
            payload = added.json()
        except httpx.TimeoutException:
            # Ambiguous POST timeout: rqbit may have finished adding the torrent right at the cutoff.
            if info_hash and (deadline is None or deadline - time.monotonic() >= 0.5):
                recovered = self._existing(info_hash, deadline=deadline)
                if recovered is not None:
                    if only_file is not None:
                        self._ensure_included(
                            recovered["id"], only_file, lock_key=info_hash, deadline=deadline
                        )
                    self.add_peers(
                        recovered["id"], peers or [], deadline=deadline, retry_on_init=True
                    )
                    return recovered
            raise
        details = payload.get("details") or {}
        torrent_id = payload.get("id")
        if torrent_id is None:
            torrent_id = details.get("id")
        if torrent_id is None:
            raise RuntimeError("rqbit add returned no id")
        effective_hash = str(details.get("info_hash") or info_hash or "").casefold() or None
        result = {"id": torrent_id, **details}
        # In rqbit 9.0.1, a concurrent POST for an already managed release returns HTTP 200
        # with the existing id without merging `only_files`. Check the returned file list first:
        # if `only_file` is already marked included, no extra GET/POST is needed; otherwise converge under lock.
        returned_files = details.get("files") or []
        already_selected = (
            only_file is not None
            and 0 <= int(only_file) < len(returned_files)
            and bool(returned_files[int(only_file)].get("included"))
        )
        if only_file is not None and not already_selected:
            self._ensure_included(
                torrent_id, only_file, lock_key=effective_hash, deadline=deadline
            )
        # Peers were already passed via `initial_peers` on POST /torrents; only call add_peers
        # when converging an already-managed torrent (best-effort, ignores 500 "not live").
        if not already_selected and peers:
            self.add_peers(torrent_id, peers, deadline=deadline)
        return result

    def add_torrent(
        self,
        torrent: bytes,
        *,
        output_folder: str | None = None,
        peers: list[str] | None = None,
        only_file: int | None = None,
        deadline: float | None = None,
    ) -> dict:
        return self._add(
            torrent,
            info_hash=None,
            output_folder=output_folder,
            peers=peers,
            only_file=only_file,
            deadline=deadline,
        )

    def add_source(
        self,
        locator: str,
        *,
        output_folder: str | None = None,
        peers: list[str] | None = None,
        only_file: int | None = None,
        deadline: float | None = None,
    ) -> dict:
        """magnet: or http(s) URL to .torrent."""
        text = locator.strip()
        return self._add(
            text.encode(),
            info_hash=magnet_info_hash(text),
            output_folder=output_folder,
            peers=peers,
            only_file=only_file,
            deadline=deadline,
        )

    def ensure_source(
        self,
        locator: str,
        info_hash: str | None,
        *,
        output_folder: str | None = None,
        peers: list[str] | None = None,
        only_file: int | None = None,
        deadline: float | None = None,
    ) -> dict:
        """Return torrent, re-adding it if rqbit no longer knows it.

        The ID stored in the session cannot be trusted: rqbit hands them out
        sequentially from zero, and after restart the same number belongs to another
        torrent. Verification relies on `info_hash` — the only immutable identifier.
        Without it (http URL where hash is not yet known), ordinary addition remains:
        rqbit will return the already added torrent on its own.
        """
        if info_hash:
            found = self._existing(info_hash, deadline=deadline)
            if found is not None:
                if only_file is not None:
                    self._ensure_included(
                        found["id"], only_file, lock_key=info_hash, deadline=deadline
                    )
                return found
        return self.add_source(
            locator,
            output_folder=output_folder,
            peers=peers,
            only_file=only_file,
            deadline=deadline,
        )

    def read_range(
        self,
        torrent_id: int | str,
        file_index: int,
        *,
        start: int,
        end: int,
        timeout: float = 20.0,
        deadline: float | None = None,
    ) -> bytes:
        effective_deadline = (
            min(deadline, time.monotonic() + timeout)
            if deadline is not None
            else time.monotonic() + timeout
        )
        rem = effective_deadline - time.monotonic()
        if rem <= 0:
            raise httpx.ReadTimeout("deadline exceeded")
        headers = {"Range": f"bytes={start}-{end}"}
        with (
            httpx.Client(timeout=rem, transport=self._transport) as client,
            client.stream(
                "GET",
                f"{self.base_url}/torrents/{torrent_id}/stream/{file_index}",
                headers=headers,
            ) as response,
        ):
                if response.status_code >= 400:
                    err_chunks: list[bytes] = []
                    err_len = 0
                    for chunk in response.iter_bytes():
                        if time.monotonic() >= effective_deadline:
                            raise httpx.ReadTimeout("deadline exceeded")
                        if err_len < 4096:
                            err_chunks.append(chunk[: 4096 - err_len])
                            err_len += len(err_chunks[-1])
                        if err_len >= 4096:
                            break
                    response._content = b"".join(err_chunks)
                    response.raise_for_status()
                chunks: list[bytes] = []
                for chunk in response.iter_bytes():
                    if time.monotonic() >= effective_deadline:
                        raise httpx.ReadTimeout("deadline exceeded")
                    chunks.append(chunk)
                return b"".join(chunks)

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
