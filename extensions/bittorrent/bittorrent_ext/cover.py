"""Album cover in the BitTorrent extension (`POST /v1/cover`, FT-770)."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

from bittorrent_ext.adapters import resolve_locator
from bittorrent_ext.engine import Engine
from bittorrent_ext.rqbit import RqbitGateway, magnet_info_hash

logger = logging.getLogger("bittorrent_ext")

COVER_NAMES = ("cover", "folder", "front")
COVER_EXT = ("jpg", "jpeg", "png")
COVER_MAX_BYTES = 5_000_000
COVER_TOTAL_BUDGET_S = 60.0
COVER_READ_TIMEOUT_S = 20.0
RESOLVE_TIMEOUT_S = 10.0
LIST_TIMEOUT_S = 12.0

JPEG, PNG = b"\xff\xd8\xff", b"\x89PNG"


def pick_cover(files: list[dict[str, Any]]) -> dict[str, Any] | None:
    """cover.jpg / folder.jpg (and front.jpg) closest to the release root."""
    found = []
    for item in files:
        path = str(item.get("name") or "").replace("\\", "/")
        stem, _, ext = path.rsplit("/", 1)[-1].lower().rpartition(".")
        if stem in COVER_NAMES and ext in COVER_EXT and 0 < int(item.get("length") or 0) <= COVER_MAX_BYTES:
            found.append((path.count("/"), COVER_NAMES.index(stem), item))
    return min(found, key=lambda row: row[:2])[2] if found else None


def image_media_type(blob: bytes, filename: str) -> str:
    if blob.startswith(JPEG):
        return "image/jpeg"
    if blob.startswith(PNG):
        return "image/png"
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    return "image/png" if ext == "png" else "image/jpeg"


def list_files_with_hash(
    gateway: RqbitGateway,
    source: str | bytes,
    *,
    peers: list[str] | None = None,
    timeout: float = 12.0,
) -> tuple[str, list[dict[str, Any]]]:
    """File list and info_hash from rqbit via list_only."""
    body = source.strip().encode() if isinstance(source, str) else bytes(source)
    params = {"list_only": "true"}
    if peers:
        params["initial_peers"] = ",".join(peers)
    response = gateway._client.post("/torrents", content=body, params=params, timeout=timeout)
    response.raise_for_status()
    details = response.json().get("details") or {}
    info_hash = str(details.get("info_hash") or "").casefold()
    files = []
    for index, item in enumerate(details.get("files") or []):
        name = str(item.get("name") or "/".join(item.get("components") or []))
        files.append({"index": index, "name": name, "length": int(item.get("length") or 0)})
    return info_hash, files


def read_whole(gateway: RqbitGateway, torrent_id: Any, picked: dict[str, Any], budget_s: float) -> bytes | None:
    """Entire file; rqbit may return 500 right after adding — wait."""
    length = int(picked["length"])
    if length <= 0:
        return None
    file_index = int(picked["index"])
    until = time.monotonic() + budget_s
    while time.monotonic() < until:
        remaining = until - time.monotonic()
        if remaining <= 0:
            break
        timeout = min(COVER_READ_TIMEOUT_S, max(0.5, remaining))
        try:
            blob = gateway.read_range(
                torrent_id, file_index, start=0, end=length - 1, timeout=timeout
            )
        except Exception:  # noqa: BLE001
            time.sleep(0.5)
            continue
        if len(blob) == length and blob.startswith((JPEG, PNG)):
            return blob
        time.sleep(0.5)
    return None


def fetch_cover(
    engine: Engine,
    artist: str,
    title: str,
    *,
    in_use: Callable[[str], bool] | None = None,
    budget_s: float = COVER_TOTAL_BUDGET_S,
) -> tuple[bytes, str] | None:
    """Fetch album cover from releases.

    At most 3 releases; do not touch what is already in rqbit or preparing for Play;
    delete the added temporary release after reading.
    """
    deadline = time.monotonic() + budget_s
    check_in_use = in_use or (lambda _: False)
    track = {"artist": artist, "title": title, "album": title}

    try:
        hits = engine.select_source(track)
    except Exception as exc:
        logger.info("cover: failed %s", type(exc).__name__)
        raise

    candidates = hits[:3]
    if not candidates:
        logger.info("cover: none")
        return None

    try:
        existing_torrents = engine.gateway.list_torrents()
        existing_hashes = {
            str(t.get("info_hash") or "").casefold()
            for t in existing_torrents
            if t.get("info_hash")
        }
    except Exception as exc:
        logger.info("cover: failed %s", type(exc).__name__)
        raise

    peers = engine._rqbit_peers()
    dest = engine._rqbit_dest()

    for hit in candidates:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break

        locator = hit.get("source_locator")
        payload = hit.get("torrent") if isinstance(hit.get("torrent"), (bytes, bytearray)) else None
        if not (locator or payload):
            continue

        source: str | bytes
        if locator:
            step_timeout = min(RESOLVE_TIMEOUT_S, max(0.5, deadline - time.monotonic()))
            resolved = resolve_locator(str(locator), timeout=step_timeout)
            if resolved is None:
                continue
            source = resolved
        else:
            source = bytes(payload)

        preliminary_hash = str(
            hit.get("info_hash")
            or (magnet_info_hash(source) if isinstance(source, str) else "")
            or ""
        ).casefold()

        # 3. Do not interfere with Play: skip release that is already in rqbit
        if preliminary_hash and (preliminary_hash in existing_hashes or check_in_use(preliminary_hash)):
            continue

        list_timeout = min(LIST_TIMEOUT_S, max(0.5, deadline - time.monotonic()))
        try:
            actual_hash, files = list_files_with_hash(
                engine.gateway, source, peers=peers, timeout=list_timeout
            )
        except Exception:  # noqa: BLE001, S112
            continue

        # Check actual info_hash recognized by rqbit
        info_hash = actual_hash or preliminary_hash
        if info_hash and (info_hash in existing_hashes or check_in_use(info_hash)):
            continue

        picked = pick_cover(files)
        if picked is None:
            continue

        file_index = int(picked["index"])
        try:
            if isinstance(source, str):
                added = engine.gateway.add_source(
                    source, output_folder=str(dest), peers=peers, only_file=file_index
                )
            else:
                added = engine.gateway.add_torrent(
                    source, output_folder=str(dest), peers=peers, only_file=file_index
                )
        except Exception:  # noqa: BLE001, S112
            continue

        torrent_id = added["id"]
        current_hash = str(added.get("info_hash") or info_hash or "").casefold()

        blob: bytes | None = None
        try:
            read_budget = max(0.5, deadline - time.monotonic())
            blob = read_whole(engine.gateway, torrent_id, picked, read_budget)
        finally:
            # Delete right after reading unless prepare picked it up (in_use)
            if not (current_hash and check_in_use(current_hash)):
                try:
                    engine.gateway.delete(torrent_id)
                except Exception:  # noqa: BLE001, S110
                    pass

        if blob is not None:
            media_type = image_media_type(blob, str(picked.get("name") or ""))
            logger.info("cover: found")
            return blob, media_type

    logger.info("cover: none")
    return None
