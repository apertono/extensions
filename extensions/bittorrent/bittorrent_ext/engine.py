"""Release journey to first bytes — ported from `server/app/main.py` (FT-613).

Rules and thresholds are the same as core's: `_acquire`, `_probe`, `_attempt`, `_acquire_any`, `_drop`,
`_metadata_ready`, `_select_source` (its candidate search part). Closures from `create_app`
became class methods; everything related to database, sessions, and core tokens stayed in core.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any

from httpx import HTTPStatusError

from bittorrent_ext.adapters import resolve_locator, sanitize_magnet
from bittorrent_ext.matching import (
    choose_audio_file,
    other_version,
    tags_contradict,
    why_no_audio_file,
)
from bittorrent_ext.media import file_tags
from bittorrent_ext.resolver import SourceResolver
from bittorrent_ext.rqbit import (
    MAX_SEEN_PEERS,
    READ_TIMEOUT_S,
    RqbitGateway,
    is_initializing_http_error,
    magnet_info_hash,
)
from bittorrent_ext.swarm import snapshot

logger = logging.getLogger("bittorrent_ext")

MAX_CANDIDATES = 4
PROBE_BYTES = 32_768
PROBE_TIMEOUT_S = 6.0
RESOLVE_TIMEOUT_S = 10.0
LIST_TIMEOUT_S = 20.0
MIN_STEP_S = 2.0
FAILED_SOURCE_TTL_S = 600.0
# Waiting for state=='live' (not just total_bytes>0) needs ~4-6s on HDD-backed rqbit 9.0.1.
METADATA_TIMEOUT_S = 8.0
DROP_TIMEOUT_S = 2.0
PLAYBACK_BUDGET_S = 50.0
READY_STATES = frozenset({"live"})
PEER_CACHE_TTL_S = 300.0
PEER_CACHE_MAX = 512
INIT_PROBE_MAX_RETRIES = 4
INIT_PROBE_WAIT_CAP_S = 4.0
INIT_PROBE_SLEEP_S = 0.2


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
        self._peers_lock = threading.Lock()
        self.peers_by_hash: dict[str, tuple[float, list[str]]] = {}
        self._active_lock = threading.Lock()
        self._active_torrents: dict[Any, int] = {}
        self._active_hashes: dict[str, int] = {}
        self._torrent_locks_guard = threading.Lock()
        self._torrent_locks: dict[str, list[Any]] = {}
        self._pending_drops: set[tuple[Any, str]] = set()
        self._recheck_drops: set[tuple[Any, str]] = set()
        self._drop_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="apertonodo-drop")

    # ------------------------------------------------------------ peer cache

    def _remember_peers(self, info_hash: str, peers: list[str]) -> None:
        """Store normalized public peers discovered during `list_only` under a bounded TTL cache."""
        key = info_hash.casefold()
        if not key or not peers:
            return
        now = time.monotonic()
        with self._peers_lock:
            self.peers_by_hash[key] = (now, list(peers[:MAX_SEEN_PEERS]))
            if len(self.peers_by_hash) > PEER_CACHE_MAX:
                expired = [k for k, (ts, _) in self.peers_by_hash.items() if now - ts > PEER_CACHE_TTL_S]
                for k in expired:
                    self.peers_by_hash.pop(k, None)
                while len(self.peers_by_hash) > PEER_CACHE_MAX:
                    oldest = min(self.peers_by_hash, key=lambda k: self.peers_by_hash[k][0])
                    self.peers_by_hash.pop(oldest, None)

    def _known_peers(self, info_hash: str) -> list[str]:
        key = info_hash.casefold()
        if not key:
            return []
        now = time.monotonic()
        with self._peers_lock:
            entry = self.peers_by_hash.get(key)
            if entry is None:
                return []
            ts, peers = entry
            if now - ts > PEER_CACHE_TTL_S:
                self.peers_by_hash.pop(key, None)
                return []
            return list(peers)

    @staticmethod
    def _merge_peers(fixed: list[str], discovered: list[str]) -> list[str]:
        """Keep trusted fixed peers first (e.g. loopback in tests), then add discovered public peers."""
        merged: list[str] = []
        seen: set[str] = set()
        for source_list in (fixed, discovered):
            for peer in source_list:
                if peer and peer not in seen:
                    seen.add(peer)
                    merged.append(peer)
                    if len(merged) >= MAX_SEEN_PEERS:
                        return merged
        return merged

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

    def _gateway_delete(self, torrent_id: Any, *, deadline: float | None = None) -> None:
        try:
            self.gateway.delete(torrent_id, deadline=deadline)
        except TypeError:
            self.gateway.delete(torrent_id)

    @contextmanager
    def _torrent_lifecycle_lock(self, torrent_id: Any, info_hash: str) -> Iterator[None]:
        """Ref-counted per-torrent lock serializing register vs delete at the delete boundary."""
        key = info_hash.casefold() if info_hash else f"id:{torrent_id}"
        with self._torrent_locks_guard:
            entry = self._torrent_locks.get(key)
            if entry is None:
                entry = [threading.Lock(), 0]
                self._torrent_locks[key] = entry
            entry[1] += 1
            lock: threading.Lock = entry[0]
        try:
            with lock:
                yield
        finally:
            with self._torrent_locks_guard:
                entry[1] -= 1
                if entry[1] <= 0 and self._torrent_locks.get(key) is entry:
                    del self._torrent_locks[key]

    def _drop_guarded(self, torrent_id: Any, info_hash: str, tag: str) -> None:
        """Delete rejected release; atomically re-check if another _drop arrived while finishing."""
        norm_hash = info_hash.casefold()
        dedup_key = (torrent_id, norm_hash)
        try:
            while True:
                with self._torrent_lifecycle_lock(torrent_id, norm_hash):
                    with self._active_lock:
                        self._recheck_drops.discard(dedup_key)
                        held = self._active_torrents.get(torrent_id, 0) > 0 or (
                            bool(norm_hash) and self._active_hashes.get(norm_hash, 0) > 0
                        )
                    if not held and not (norm_hash and self._in_use(norm_hash)):
                        drop_deadline = time.monotonic() + DROP_TIMEOUT_S
                        try:
                            self._gateway_delete(torrent_id, deadline=drop_deadline)
                        except Exception as exc:  # noqa: BLE001
                            logger.info("%s: rejected torrent was not removed: %s", tag, type(exc).__name__)
                with self._active_lock:
                    if dedup_key in self._recheck_drops:
                        continue
                    self._pending_drops.discard(dedup_key)
                    return
        except BaseException:
            with self._active_lock:
                self._recheck_drops.discard(dedup_key)
                self._pending_drops.discard(dedup_key)
            raise

    def _drop(
        self, torrent_id: Any, info_hash: str, tag: str, *, deadline: float | None = None
    ) -> None:
        """Schedule bounded, deduplicated cleanup without blocking the caller's Play deadline."""
        del deadline
        norm_hash = info_hash.casefold()
        dedup_key = (torrent_id, norm_hash)
        with self._active_lock:
            if dedup_key in self._pending_drops:
                self._recheck_drops.add(dedup_key)
                return
            self._pending_drops.add(dedup_key)
        self._drop_pool.submit(self._drop_guarded, torrent_id, norm_hash, tag)

    @staticmethod
    def _same_torrent(left: tuple[Any, str] | None, right: tuple[Any, str] | None) -> bool:
        if left is None or right is None:
            return False
        return left[0] == right[0] or (bool(left[1]) and left[1] == right[1])

    def _register_candidate_torrent(
        self, race: dict[str, Any], mine: dict[str, Any], torrent_id: Any, info_hash: str
    ) -> bool:
        """Atomically bind torrent to candidate and increment process-wide ownership refcounts."""
        norm_hash = info_hash.casefold()
        with self._torrent_lifecycle_lock(torrent_id, norm_hash), race["lock"], self._active_lock:
            mine["torrent"] = (torrent_id, norm_hash)
            mine["released"] = False
            self._active_torrents[torrent_id] = self._active_torrents.get(torrent_id, 0) + 1
            if norm_hash:
                self._active_hashes[norm_hash] = self._active_hashes.get(norm_hash, 0) + 1
            return bool(race["stop"])

    def _release_candidate_torrent(
        self,
        race: dict[str, Any],
        mine: dict[str, Any],
        tag: str,
        *,
        keep: bool,
        deadline: float | None = None,
    ) -> None:
        """Atomically release ownership and drop only when no race or concurrent Play holds it."""
        should_drop = False
        torrent_id: Any = None
        norm_hash = ""
        with race["lock"], self._active_lock:
            if mine.get("released"):
                return
            torrent = mine.get("torrent")
            mine["released"] = True
            if torrent is None:
                return
            torrent_id, norm_hash = torrent
            left_tid = self._active_torrents.get(torrent_id, 0) - 1
            if left_tid <= 0:
                self._active_torrents.pop(torrent_id, None)
                left_tid = 0
            else:
                self._active_torrents[torrent_id] = left_tid
            left_hash = 0
            if norm_hash:
                left_hash = self._active_hashes.get(norm_hash, 0) - 1
                if left_hash <= 0:
                    self._active_hashes.pop(norm_hash, None)
                    left_hash = 0
                else:
                    self._active_hashes[norm_hash] = left_hash
            if keep or mine.get("dropped"):
                mine["dropped"] = True
                return
            if self._same_torrent(torrent, race.get("kept")):
                mine["dropped"] = True
                return
            if left_tid == 0 and left_hash == 0:
                mine["dropped"] = True
                should_drop = True
        if should_drop:
            self._drop(torrent_id, norm_hash, tag, deadline=deadline)

    def _metadata_ready(
        self,
        torrent_id: Any,
        deadline: float,
        stop_check: Callable[[], bool] | None = None,
    ) -> bool:
        """Wait until rqbit parses torrent metadata and exits `initializing` into a ready state."""
        rem = self._left(deadline)
        if rem <= 0:
            return False
        until = min(deadline, time.monotonic() + min(self.metadata_timeout_s, rem))
        while time.monotonic() < until:
            if stop_check is not None and stop_check():
                return False
            try:
                stats = self.gateway.stats(torrent_id, deadline=until)
            except Exception:  # noqa: BLE001
                return False
            state = stats.get("state")
            if state == "error":
                return False
            if int(stats.get("total_bytes") or 0) > 0 and state in READY_STATES:
                return True
            left = until - time.monotonic()
            if left <= 0:
                break
            time.sleep(min(0.15, left))
        return False

    def _probe(
        self,
        track: dict[str, Any],
        torrent_id: Any,
        file_index: int,
        deadline: float,
        name: str = "",
        stop_check: Callable[[], bool] | None = None,
    ) -> str:
        """Ask the bytes themselves whether it is the right song: ok, another, cancelled, or error name."""
        for attempt in range(INIT_PROBE_MAX_RETRIES + 1):
            if stop_check is not None and stop_check():
                return "cancelled"
            rem = self._left(deadline)
            if rem <= 0:
                return "ReadTimeout"
            try:
                try:
                    blob = self.gateway.read_range(
                        torrent_id,
                        file_index,
                        start=0,
                        end=PROBE_BYTES - 1,
                        timeout=min(self.playback_budget_s, rem),
                        deadline=deadline,
                    )
                except TypeError:
                    blob = self.gateway.read_range(
                        torrent_id,
                        file_index,
                        start=0,
                        end=PROBE_BYTES - 1,
                        timeout=min(self.playback_budget_s, rem),
                    )
            except HTTPStatusError as exc:
                status = exc.response.status_code
                body_is_init = is_initializing_http_error(exc)
                state: Any = None
                stats_left = self._left(deadline)
                if stats_left > 0:
                    try:
                        state = self.gateway.stats(
                            torrent_id, deadline=min(deadline, time.monotonic() + min(2.0, stats_left))
                        ).get("state")
                    except Exception:  # noqa: BLE001
                        state = None
                # Only retry HTTP 500 when rqbit's own error body confirms an init/not-live race;
                # never mask unrelated disk/I/O 500s even if stats() happens to report initializing.
                transient_init = body_is_init and (state == "initializing" or state in READY_STATES)
                if (
                    transient_init
                    and attempt < INIT_PROBE_MAX_RETRIES
                    and self._left(deadline) > 0
                    and not (stop_check is not None and stop_check())
                ):
                    if state == "initializing":
                        wait_until = min(deadline, time.monotonic() + INIT_PROBE_WAIT_CAP_S)
                        if not self._metadata_ready(torrent_id, wait_until, stop_check=stop_check):
                            if stop_check is not None and stop_check():
                                return "cancelled"
                            return f"HTTP {status} (torrent initializing)"
                    else:
                        left = self._left(deadline)
                        if left > 0:
                            time.sleep(min(INIT_PROBE_SLEEP_S, left))
                    continue
                if state not in ("initializing", "live", "paused", "error"):
                    state = "initializing" if body_is_init else "state unknown"
                elif body_is_init and state in READY_STATES:
                    state = "initializing"
                return f"HTTP {status} (torrent {state})"
            except Exception as exc:  # noqa: BLE001
                return type(exc).__name__
            tags = file_tags(blob)
            return "another" if tags and tags_contradict(track, tags, name) else "ok"
        return "HTTP 500 (torrent initializing)"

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
        def stop_check() -> bool:
            return bool(race["stop"])
        if stop_check():
            return None
        try:
            extra, state = self._acquire(
                candidate, track, deadline, tag, stop_check=stop_check
            )
        except AcquireFailed as exc:
            if exc.reason == "cancelled" or stop_check():
                return None
            mine["reason"] = exc.reason
            self.mark_failed(locator)
            return None
        except Exception as exc:  # noqa: BLE001
            if not stop_check():
                logger.info("%s: candidate rejected by engine: %s", tag, type(exc).__name__)
                mine["reason"] = "unavailable"
                self.mark_failed(locator)
            return None
        torrent_id = extra.get("rqbit_id")
        info_hash = str(extra.get("info_hash") or "")
        stopped = self._register_candidate_torrent(race, mine, torrent_id, info_hash)
        if stopped:
            self._release_candidate_torrent(race, mine, tag, keep=False, deadline=deadline)
            return None
        if not self._metadata_ready(torrent_id, deadline, stop_check=stop_check):
            if stop_check():
                self._release_candidate_torrent(race, mine, tag, keep=False, deadline=deadline)
                return None
            mine["reason"] = "unavailable"
            logger.info("%s: candidate gave no metadata in time (%d ms)", tag, _ms(mine["began"]))
            self._release_candidate_torrent(race, mine, tag, keep=False, deadline=deadline)
            self.mark_failed(locator, info_hash)
            return None
        # Remembered file already played and its tags were verified.
        if (
            candidate.get("remembered_file") is not None
            and candidate.get("verified")
            and not extra.get("reselected")
        ):
            verdict = "ok"
        else:
            mine["probing"] = time.monotonic()
            verdict = self._probe(
                track,
                torrent_id,
                int(extra.get("file_index") or 0),
                deadline,
                str(extra.get("file_name") or ""),
                stop_check=stop_check,
            )
        if stop_check() or verdict == "cancelled":
            self._release_candidate_torrent(race, mine, tag, keep=False, deadline=deadline)
            return None
        extra["verified"] = verdict == "ok"
        if verdict != "ok":
            if verdict == "another":
                mine["reason"] = "wrong_track"
                logger.info("%s: candidate names another song", tag)
            else:
                mine["reason"] = "unavailable"
                logger.info("%s: gave no audio: %s after %d ms", tag, verdict, _ms(mine["probing"]))
            self._release_candidate_torrent(race, mine, tag, keep=False, deadline=deadline)
            self.mark_failed(locator, info_hash)
            return None
        self._release_candidate_torrent(race, mine, tag, keep=True, deadline=deadline)
        return extra, state

    def acquire_any(
        self, track: dict[str, Any], ranked: list[dict[str, Any]], deadline: float, ref: str
    ) -> tuple[dict[str, Any], str]:
        """Iterate candidates until one begins streaming."""
        fresh = [item for item in ranked if not self.recently_failed(item.get("source_locator"))]
        stale = [item for item in ranked if self.recently_failed(item.get("source_locator"))]
        waiting = list(enumerate((fresh + stale)[:MAX_CANDIDATES], start=1))
        tries: list[dict[str, Any]] = []
        race: dict[str, Any] = {"lock": threading.Lock(), "stop": False, "kept": None, "tries": tries}
        pool = ThreadPoolExecutor(max_workers=MAX_CANDIDATES)

        def failure() -> AcquireFailed:
            reasons = [item.get("reason") for item in tries if item.get("reason")]
            if "wrong_track" in reasons:
                return AcquireFailed("wrong_track")
            return AcquireFailed(str(reasons[0]) if reasons else "unavailable")

        def stop_all(winner: dict[str, Any] | None) -> None:
            with race["lock"]:
                race["stop"] = True
                kept = winner.get("torrent") if winner else None
                race["kept"] = kept
                live = [
                    (item, item.get("torrent"))
                    for item in tries
                    if item is not winner and not item["future"].done()
                ]
            cleanup_deadline = min(deadline, time.monotonic() + DROP_TIMEOUT_S)
            for item, torrent in live:
                if winner is not None:
                    logger.info("%s: removed, #%d answered first", item["tag"], winner["number"])
                else:
                    logger.info("%s: gave no audio in time (%d ms)", item["tag"], _ms(item["began"]))
                if torrent is None:
                    continue  # still being added — will remove itself (`_attempt`)
                if winner is None and item.get("late"):
                    self.mark_failed(item["candidate"].get("source_locator"), torrent[1])
                self._release_candidate_torrent(
                    race, item, item["tag"], keep=False, deadline=cleanup_deadline
                )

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
                        with race["lock"]:
                            tries.append(mine)
                        mine["future"] = pool.submit(self._attempt, candidate, track, deadline, tag, race, mine)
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
        self,
        chosen: dict[str, Any],
        track: dict[str, Any],
        deadline: float,
        tag: str,
        *,
        stop_check: Callable[[], bool] | None = None,
    ) -> tuple[dict[str, Any], str]:
        """Turn chosen candidate into a release in rqbit with selected file.

        Order matches core: `source_locator` comes first, before `.torrent` bytes.
        Blocking calls here are intentional: the whole function runs in a thread.
        """
        gateway = self.gateway
        locator = chosen.get("source_locator")
        payload = chosen.get("torrent")

        if stop_check is not None and stop_check():
            raise AcquireFailed("cancelled")
        if not (locator or isinstance(payload, (bytes, bytearray))):
            raise AcquireFailed("not_found")
        if self._left(deadline) <= 0:
            raise AcquireFailed("unavailable")
        dest = self._rqbit_dest()
        fixed_peers = self._rqbit_peers()
        began = time.monotonic()
        source: str | bytes
        if locator:
            # Indexer URL can be a redirect to magnet — rqbit will not follow it.
            # The URL itself does not leave this function: it contains Prowlarr apikey.
            resolved = resolve_locator(str(locator), timeout=min(RESOLVE_TIMEOUT_S, max(0.1, self._left(deadline))))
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
        discovered_peers: list[str] = []
        held: dict[str, Any] | None = None
        if stop_check is not None and stop_check():
            raise AcquireFailed("cancelled")
        if known and isinstance(source, str):
            # The release is already in rqbit - take the file list and readiness from it, not from the swarm.
            try:
                try:
                    held = gateway.held(known, deadline=deadline)
                except TypeError:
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
            list_peers = self._merge_peers(fixed_peers, self._known_peers(known))
            list_deadline = min(deadline, time.monotonic() + self.list_timeout_s)
            try:
                if hasattr(gateway, "list_files_with_peers"):
                    files, discovered_peers = gateway.list_files_with_peers(
                        source,
                        peers=list_peers,
                        timeout=self.list_timeout_s,
                        deadline=list_deadline,
                    )
                else:
                    files = gateway.list_files(source, peers=list_peers, timeout=self.list_timeout_s)
                    discovered_peers = []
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
                self._remember_peers(known, discovered_peers)
        remembered = chosen.get("remembered_file")
        file_index: int | None
        reselected = False
        if (
            remembered is not None
            and any(int(item["index"]) == int(remembered) for item in files)
            and not other_version(files, int(remembered), track)
        ):
            file_index = int(remembered)
        else:
            if remembered is not None:
                reselected = True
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
                    gateway.stats(held["id"], deadline=deadline),
                    file_index=file_index,
                    file_size=int(picked.get("length") or 0),
                )
                complete = bool(before and before["have_pct"] == 100)
            except Exception:  # noqa: BLE001
                complete = False
        if stop_check is not None and stop_check():
            raise AcquireFailed("cancelled")
        # Use peers discovered in this call immediately (even when `known` is empty before add),
        # falling back to TTL-cached peers if `files` came from memory.
        add_peers = self._merge_peers(fixed_peers, discovered_peers or self._known_peers(known))
        if isinstance(source, str):
            added = gateway.add_source(
                source,
                output_folder=str(dest),
                peers=add_peers,
                only_file=file_index,
                deadline=deadline,
            )
        else:
            added = gateway.add_torrent(
                source,
                output_folder=str(dest),
                peers=add_peers,
                only_file=file_index,
                deadline=deadline,
            )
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
        if reselected:
            extra["reselected"] = True
        if info_hash:
            self.files_by_hash.setdefault(info_hash, files)
            if discovered_peers:
                self._remember_peers(info_hash, discovered_peers)
            extra["info_hash"] = info_hash
        if locator and info_hash:
            # Only magnet without private tracker keys is stored, not indexer URL.
            stored = sanitize_magnet(source) if isinstance(source, str) else None
            extra["source_locator"] = stored or f"magnet:?xt=urn:btih:{info_hash}"
        return extra, "resolving"

    def current_torrent_id(
        self, record: dict[str, Any], *, deadline: float | None = None
    ) -> Any | None:
        """Torrent ID in live rqbit, rather than what it was during preparation.

        rqbit numbers torrents from zero and after restart assigns the same numbers to other torrents.
        `ensure_source` looks up torrent by info_hash and re-adds it if rqbit lost it.
        """
        only_file = int(record.get("file_index") or 0)
        info_hash = str(record.get("info_hash") or "").casefold()
        peers = self._merge_peers(self._rqbit_peers(), self._known_peers(info_hash))
        effective_deadline = (
            deadline
            if deadline is not None
            else time.monotonic() + min(self.list_timeout_s, READ_TIMEOUT_S)
        )
        try:
            if record.get("locator"):
                torrent = self.gateway.ensure_source(
                    str(record["locator"]),
                    info_hash or None,
                    output_folder=str(self._rqbit_dest()),
                    peers=peers,
                    only_file=only_file,
                    deadline=effective_deadline,
                )
            elif record.get("torrent"):
                torrent = self.gateway.add_torrent(
                    bytes(record["torrent"]),
                    output_folder=str(self._rqbit_dest()),
                    peers=peers,
                    only_file=only_file,
                    deadline=effective_deadline,
                )
            else:
                return None
        except Exception as exc:  # noqa: BLE001
            logger.warning("source reissue failed: %s", type(exc).__name__)
            return None
        return torrent.get("id")
