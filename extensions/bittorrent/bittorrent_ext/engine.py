"""Release journey to first bytes — ported from `server/app/main.py` (FT-613).

Rules and thresholds are the same as core's: `_acquire`, `_probe`, `_attempt`, `_acquire_any`, `_drop`,
`_metadata_ready`, `_select_source` (its candidate search part). Closures from `create_app`
became class methods; everything related to database, sessions, and core tokens stayed in core.
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any

from httpx import HTTPStatusError

from bittorrent_ext.adapters import resolve_locator, sanitize_magnet
from bittorrent_ext.matching import choose_audio_file, other_version, tags_contradict, why_no_audio_file
from bittorrent_ext.media import file_tags
from bittorrent_ext.resolver import SourceResolver
from bittorrent_ext.rqbit import RqbitGateway, magnet_info_hash
from bittorrent_ext.swarm import snapshot

logger = logging.getLogger("bittorrent_ext")

MAX_CANDIDATES = 4
PROBE_BYTES = 32_768
PROBE_TIMEOUT_S = 6.0
RESOLVE_TIMEOUT_S = 10.0
LIST_TIMEOUT_S = 20.0
MIN_STEP_S = 2.0
FAILED_SOURCE_TTL_S = 600.0
METADATA_TIMEOUT_S = 4.0
PLAYBACK_BUDGET_S = 50.0


class AcquireFailed(Exception):
    """No byte retrieval path succeeded. `reason` — contract reason."""

    def __init__(self, reason: str = "unavailable") -> None:
        super().__init__(reason)
        self.reason = reason


def _ms(since: float) -> int:
    return int((time.monotonic() - since) * 1000)


class Engine:
    def __init__(
        self,
        gateway: RqbitGateway,
        adapters: list[Any],
        output_dir: Path,
        peer: str | None = None,
        *,
        metadata_timeout_s: float = METADATA_TIMEOUT_S,
        list_timeout_s: float = LIST_TIMEOUT_S,
        probe_timeout_s: float = PROBE_TIMEOUT_S,
        playback_budget_s: float = PLAYBACK_BUDGET_S,
        in_use: Any = None,
    ) -> None:
        self.gateway = gateway
        self.resolver = SourceResolver(adapters)
        self.output_dir = output_dir
        self.peer = peer
        self.metadata_timeout_s = metadata_timeout_s
        self.list_timeout_s = list_timeout_s
        self.probe_timeout_s = probe_timeout_s
        self.playback_budget_s = playback_budget_s
        # A rejected candidate does not remove a release that is currently playing or pinned.
        self._in_use = in_use or (lambda info_hash: False)
        self.failed_sources: dict[str, float] = {}
        self.files_by_hash: dict[str, list[dict[str, Any]]] = {}

    # ------------------------------------------------------------ candidate search

    def select_source(self, track: dict[str, Any]) -> list[dict[str, Any]]:
        """Candidates across adapters, best first (`SourceResolver.candidates`)."""
        return self.resolver.candidates(track, "", False)

    def candidate_for(self, record: dict[str, Any], track: dict[str, Any], raw_locator: str | None) -> dict[str, Any]:
        """Candidate from record: remembered file that already played proceeds without list search.

        What was remembered before remixes started being filtered is untrusted (like `_select_source`).
        """
        info_hash = str(record.get("info_hash") or "").casefold()
        file_index = record.get("file_index")
        files = self.files_by_hash.get(info_hash)
        if file_index is not None and files and other_version(files, int(file_index), track):
            file_index = None
        return {
            "adapter": "memory",
            "confidence": 1.0,
            "info_hash": info_hash,
            "source_locator": raw_locator or record.get("locator"),
            "torrent": record.get("torrent"),
            "remembered_file": file_index,
            "verified": bool(record.get("verified")),
        }

    # ------------------------------------------------------------ failure memory

    def _left(self, deadline: float) -> float:
        return deadline - time.monotonic()

    def _step(self, limit: float, deadline: float) -> float:
        """Step timeout: its own limit, but no further than total Play budget."""
        return max(0.5, min(limit, self._left(deadline)))

    def mark_failed(self, *keys: str | None) -> None:
        moment = time.monotonic()
        for key in keys:
            if key:
                self.failed_sources[key] = moment

    def recently_failed(self, key: str | None) -> bool:
        moment = self.failed_sources.get(key) if key else None
        return moment is not None and time.monotonic() - moment < FAILED_SOURCE_TTL_S

    def _drop(self, torrent_id: Any, info_hash: str, tag: str) -> None:
        """Remove rejected release from rqbit so it does not keep downloading."""
        if info_hash and self._in_use(info_hash):
            return
        try:
            self.gateway.delete(torrent_id)
        except Exception as exc:  # noqa: BLE001
            logger.info("%s: rejected torrent was not removed: %s", tag, type(exc).__name__)

    def _claim(self, race: dict[str, Any], item: dict[str, Any]) -> bool:
        """Claim the right to remove a candidate release; second caller gets False."""
        with race["lock"]:
            if item.get("dropped"):
                return False
            item["dropped"] = True
            return True

    def _metadata_ready(self, torrent_id: Any, deadline: float) -> bool:
        """Wait until rqbit parses torrent metadata."""
        until = time.monotonic() + self._step(self.metadata_timeout_s, deadline)
        while time.monotonic() < until:
            try:
                stats = self.gateway.stats(torrent_id)
            except Exception:  # noqa: BLE001
                return False
            if int(stats.get("total_bytes") or 0) > 0:
                return True
            time.sleep(0.1)
        return False

    def _probe(
        self, track: dict[str, Any], torrent_id: Any, file_index: int, deadline: float, name: str = ""
    ) -> str:
        """Ask the bytes themselves whether it is the right song: ok, another, or error name."""
        try:
            blob = self.gateway.read_range(
                torrent_id,
                file_index,
                start=0,
                end=PROBE_BYTES - 1,
                timeout=self._step(self.playback_budget_s, deadline),
            )
        except HTTPStatusError as exc:
            try:
                state = self.gateway.stats(torrent_id).get("state")
            except Exception:  # noqa: BLE001
                state = None
            if state not in ("initializing", "live", "paused", "error"):
                state = "state unknown"
            return f"HTTP {exc.response.status_code} (torrent {state})"
        except Exception as exc:  # noqa: BLE001
            return type(exc).__name__
        tags = file_tags(blob)
        return "another" if tags and tags_contradict(track, tags, name) else "ok"

    def _attempt(
        self,
        candidate: dict[str, Any],
        track: dict[str, Any],
        deadline: float,
        tag: str,
        race: dict[str, Any],
        mine: dict[str, Any],
    ) -> tuple[dict[str, Any], str] | None:
        """One candidate up to first bytes; `None` — failed, reason in log and in `mine["reason"]`."""
        locator = candidate.get("source_locator")
        try:
            extra, state = self._acquire(candidate, track, deadline, tag)
        except AcquireFailed as exc:
            mine["reason"] = exc.reason
            self.mark_failed(locator)
            return None
        except Exception as exc:  # noqa: BLE001
            logger.info("%s: candidate rejected by engine: %s", tag, type(exc).__name__)
            mine["reason"] = "unavailable"
            self.mark_failed(locator)
            return None
        torrent_id = extra.get("rqbit_id")
        info_hash = str(extra.get("info_hash") or "")
        with race["lock"]:
            mine["torrent"] = (torrent_id, info_hash)
            stopped = race["stop"]
        if stopped:
            if self._claim(race, mine):
                self._drop(torrent_id, info_hash, tag)
            return None
        if not self._metadata_ready(torrent_id, deadline):
            mine["reason"] = "unavailable"
            if not race["stop"] and self._claim(race, mine):
                logger.info("%s: candidate gave no metadata in time (%d ms)", tag, _ms(mine["began"]))
                self._drop(torrent_id, info_hash, tag)
                self.mark_failed(locator, info_hash)
            return None
        # Remembered file already played and its tags were verified.
        if candidate.get("remembered_file") is not None and candidate.get("verified"):
            verdict = "ok"
        else:
            mine["probing"] = time.monotonic()
            verdict = self._probe(
                track, torrent_id, int(extra.get("file_index") or 0), deadline, str(extra.get("file_name") or "")
            )
        if race["stop"]:
            return None
        extra["verified"] = verdict == "ok"
        if verdict != "ok":
            if verdict == "another":
                mine["reason"] = "wrong_track"
                logger.info("%s: candidate names another song", tag)
            else:
                mine["reason"] = "unavailable"
                logger.info("%s: gave no audio: %s after %d ms", tag, verdict, _ms(mine["probing"]))
            if self._claim(race, mine):
                self._drop(torrent_id, info_hash, tag)
            self.mark_failed(locator, info_hash)
            return None
        return extra, state

    def acquire_any(
        self, track: dict[str, Any], ranked: list[dict[str, Any]], deadline: float, ref: str
    ) -> tuple[dict[str, Any], str]:
        """Iterate candidates until one begins streaming."""
        fresh = [item for item in ranked if not self.recently_failed(item.get("source_locator"))]
        stale = [item for item in ranked if self.recently_failed(item.get("source_locator"))]
        waiting = list(enumerate((fresh + stale)[:MAX_CANDIDATES], start=1))
        race: dict[str, Any] = {"lock": threading.Lock(), "stop": False}
        tries: list[dict[str, Any]] = []
        pool = ThreadPoolExecutor(max_workers=MAX_CANDIDATES)

        def failure() -> AcquireFailed:
            reasons = [item.get("reason") for item in tries if item.get("reason")]
            if "wrong_track" in reasons:
                return AcquireFailed("wrong_track")
            return AcquireFailed(str(reasons[0]) if reasons else "unavailable")

        def stop_all(winner: dict[str, Any] | None) -> None:
            with race["lock"]:
                race["stop"] = True
                live = [
                    (item, item.get("torrent"))
                    for item in tries
                    if item is not winner and not item["future"].done()
                ]
            kept = winner.get("torrent") if winner else None
            for item, torrent in live:
                if winner is not None:
                    logger.info("%s: removed, #%d answered first", item["tag"], winner["number"])
                else:
                    logger.info("%s: gave no audio in time (%d ms)", item["tag"], _ms(item["began"]))
                if torrent is None:
                    continue  # still being added — will remove itself (`_attempt`)
                if item.get("late"):
                    self.mark_failed(item["candidate"].get("source_locator"), torrent[1])
                # Two candidates can be the same release — leave it alone.
                if kept is None or (torrent[0] != kept[0] and not (torrent[1] and torrent[1] == kept[1])):
                    if self._claim(race, item):
                        self._drop(torrent[0], torrent[1], item["tag"])

        try:
            while True:
                for item in tries:
                    if item["future"].done() and item["future"].result() is not None:
                        stop_all(item)
                        if item.get("late"):
                            logger.info("%s: audio arrived after %d ms", item["tag"], _ms(item["probing"]))
                        logger.info("%s: ready in %d ms", item["tag"], _ms(item["began"]))
                        return item["future"].result()
                for item in tries:
                    probing = item.get("probing")
                    if (
                        not item.get("late")
                        and probing is not None
                        and not item["future"].done()
                        and time.monotonic() - probing >= self.probe_timeout_s
                    ):
                        item["late"] = True
                        logger.info("%s: probe did not arrive in time", item["tag"])
                current = tries[-1] if tries else None
                if waiting and (current is None or current["future"].done() or current.get("late")):
                    number, candidate = waiting.pop(0)
                    tag = f"{ref} #{number} ({float(candidate.get('confidence') or 0):.2f})"
                    if self._left(deadline) < MIN_STEP_S:
                        logger.info("%s: budget spent, not tried", tag)
                        waiting.clear()
                    else:
                        mine: dict[str, Any] = {
                            "number": number,
                            "tag": tag,
                            "candidate": candidate,
                            "began": time.monotonic(),
                        }
                        mine["future"] = pool.submit(self._attempt, candidate, track, deadline, tag, race, mine)
                        tries.append(mine)
                    continue
                live = [item["future"] for item in tries if not item["future"].done()]
                if not live and not waiting:
                    raise failure()
                if self._left(deadline) <= 0:
                    stop_all(None)
                    raise failure()
                wait(live, timeout=0.05, return_when=FIRST_COMPLETED)
        finally:
            pool.shutdown(wait=False)

    # ------------------------------------------------------------ adding to rqbit

    def _rqbit_dest(self) -> Path:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        return self.output_dir

    def _rqbit_peers(self) -> list[str]:
        return [peer for peer in (self.peer or "").split(",") if peer]

    def _acquire(
        self, chosen: dict[str, Any], track: dict[str, Any], deadline: float, tag: str
    ) -> tuple[dict[str, Any], str]:
        """Turn chosen candidate into a release in rqbit with selected file.

        Order matches core: `source_locator` comes first, before `.torrent` bytes.
        Blocking calls here are intentional: the whole function runs in a thread.
        """
        gateway = self.gateway
        locator = chosen.get("source_locator")
        payload = chosen.get("torrent")

        if not (locator or isinstance(payload, (bytes, bytearray))):
            raise AcquireFailed("not_found")
        dest = self._rqbit_dest()
        peers = self._rqbit_peers()
        began = time.monotonic()
        source: str | bytes
        if locator:
            # Indexer URL can be a redirect to magnet — rqbit will not follow it.
            # The URL itself does not leave this function: it contains Prowlarr apikey.
            resolved = resolve_locator(str(locator), timeout=self._step(RESOLVE_TIMEOUT_S, deadline))
            if resolved is None:
                logger.info("%s: candidate locator did not resolve (%d ms)", tag, _ms(began))
                raise AcquireFailed("unavailable")
            source = resolved
        else:
            source = bytes(payload)  # type: ignore[arg-type]
        kind = "magnet" if isinstance(source, str) else "torrent file"
        known = str(
            chosen.get("info_hash")
            or (magnet_info_hash(source) if isinstance(source, str) else "")
            or ""
        ).casefold()
        files = self.files_by_hash.get(known) if known else None
        held: dict[str, Any] | None = None
        if known and isinstance(source, str):
            # The release is already in rqbit - take the file list and readiness from it, not from the swarm.
            try:
                held = gateway.held(known)
            except Exception as exc:  # noqa: BLE001
                logger.info("%s: engine did not answer about the release: %s", tag, type(exc).__name__)
                held = None
            if held is not None and files is None:
                files = self.files_by_hash[known] = held["files"]
                kind += ", held by the engine"
        if files is not None:
            kind += ", files known"
        else:
            # First file list, only then addition: `list_only` downloads nothing,
            # and this is the only moment when a file can still be picked instead of downloading the whole release.
            try:
                files = gateway.list_files(source, peers=peers, timeout=self._step(self.list_timeout_s, deadline))
            except Exception as exc:  # noqa: BLE001
                logger.info(
                    "%s: candidate metadata did not arrive: %s after %d ms (%s)",
                    tag,
                    type(exc).__name__,
                    _ms(began),
                    kind,
                )
                raise AcquireFailed("unavailable") from None
            if known:
                self.files_by_hash[known] = files
        remembered = chosen.get("remembered_file")
        file_index: int | None
        if remembered is not None and any(int(item["index"]) == remembered for item in files):
            file_index = int(remembered)
        else:
            file_index = choose_audio_file(files, track)
        if file_index is None:
            # Disc image, SACD image, concert video, APE — nothing to play.
            logger.info(
                "%s: candidate has no matching audio file: %s", tag, why_no_audio_file(files, track)
            )
            raise AcquireFailed("no_audio")
        picked: dict[str, Any] = next((item for item in files if int(item["index"]) == file_index), {})
        name = str(picked.get("name") or "")
        logger.info(
            "%s: %d files, chose .%s %.1f MB in %d ms (%s)",
            tag,
            len(files),
            name.rsplit(".", 1)[-1].lower() if "." in name else "?",
            int(picked.get("length") or 0) / 1_000_000,
            _ms(began),
            kind,
        )
        complete = False
        if held is not None:
            try:
                before = snapshot(
                    gateway.stats(held["id"]), file_index=file_index, file_size=int(picked.get("length") or 0)
                )
                complete = bool(before and before["have_pct"] == 100)
            except Exception:  # noqa: BLE001
                complete = False
        if isinstance(source, str):
            added = gateway.add_source(source, output_folder=str(dest), peers=peers, only_file=file_index)
        else:
            added = gateway.add_torrent(source, output_folder=str(dest), peers=peers, only_file=file_index)
        info_hash = str(
            added.get("info_hash")
            or (magnet_info_hash(source) if isinstance(source, str) else "")
            or ""
        ).casefold()
        extra: dict[str, Any] = {
            "rqbit_id": added["id"],
            "file_index": file_index,
            "file_name": name,
            "file_size": int(picked.get("length") or 0),
            "via": "cache" if complete else "link" if isinstance(source, str) else "file",
        }
        if info_hash:
            self.files_by_hash.setdefault(info_hash, files)
            extra["info_hash"] = info_hash
        if locator and info_hash:
            # Only magnet without private tracker keys is stored, not indexer URL.
            stored = sanitize_magnet(source) if isinstance(source, str) else None
            extra["source_locator"] = stored or f"magnet:?xt=urn:btih:{info_hash}"
        return extra, "resolving"

    def current_torrent_id(self, record: dict[str, Any]) -> Any | None:
        """Torrent ID in live rqbit, rather than what it was during preparation.

        rqbit numbers torrents from zero and after restart assigns the same numbers to other torrents.
        `ensure_source` looks up torrent by info_hash and re-adds it if rqbit lost it.
        """
        only_file = int(record.get("file_index") or 0)
        try:
            if record.get("locator"):
                torrent = self.gateway.ensure_source(
                    str(record["locator"]),
                    record.get("info_hash") or None,
                    output_folder=str(self._rqbit_dest()),
                    peers=self._rqbit_peers(),
                    only_file=only_file,
                )
            elif record.get("torrent"):
                torrent = self.gateway.add_torrent(
                    bytes(record["torrent"]),
                    output_folder=str(self._rqbit_dest()),
                    peers=self._rqbit_peers(),
                    only_file=only_file,
                )
            else:
                return None
        except Exception as exc:  # noqa: BLE001
            logger.warning("source reissue failed: %s", type(exc).__name__)
            return None
        return torrent.get("id")

