from __future__ import annotations

import copy
import json
import logging
import time
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import httpx

from bittorrent_ext.media import media_path_for
from bittorrent_ext.rqbit import magnet_info_hash

TORZNAB_NS = {"torznab": "http://torznab.com/schemas/2015/feed"}
MUSIC_CATEGORY = "3000"

logger = logging.getLogger("music_stream")


def _hit(**fields: Any) -> dict[str, Any]:
    return fields


class IndexerError(Exception):
    """Torznab answered with `<error code=… description=…/>` instead of results."""


# Parameter names under which trackers and indexers carry a personal key.
_SECRET_PARAMS = frozenset({"apikey", "api_key", "passkey", "pk", "token", "key", "uk", "auth"})


def sanitize_magnet(locator: str) -> str | None:
    """A magnet that is safe to store: only hash and trackers without secrets.

    The database stores what can be used to rediscover the torrent after an rqbit restart.
    Neither an indexer URL (contains Prowlarr apikey) nor a tracker with a private key
    (`pk=`, `passkey=`) must be there — those are external secrets. Non-magnet yields
    None: an indexer URL is never stored in the database.
    """
    text = locator.strip()
    if not text.casefold().startswith("magnet:"):
        return None
    params = urllib.parse.parse_qsl(urllib.parse.urlsplit(text).query, keep_blank_values=False)
    kept: list[tuple[str, str]] = []
    for key, value in params:
        if key == "xt":
            kept.append((key, value))
        elif key == "tr":
            query = urllib.parse.urlsplit(value).query.casefold()
            names = {part.split("=", 1)[0] for part in query.split("&") if part}
            if not names & _SECRET_PARAMS:
                kept.append((key, value))
    if not any(key == "xt" for key, _ in kept):
        return None
    return "magnet:?" + urllib.parse.urlencode(kept, safe=":/")


def resolve_locator(
    locator: str,
    *,
    timeout: float = 10.0,
    client: httpx.Client | None = None,
    max_hops: int = 3,
) -> str | bytes | None:
    """URL from indexer output -> what the engine understands.

    Prowlarr on RuTracker serves not a file from the URL, but `301` to `magnet:` —
    this is meant for a torrent client that follows such a redirect itself.
    rqbit will not follow it: magnet is not an HTTP scheme, and the request would not
    execute at all. Therefore, the redirect is resolved here.

    Returns magnet, .torrent bytes (if the URL directly serves the file), or
    None if neither. Bytes rather than the original URL: previously
    the URL was returned, and with it Prowlarr apikey leaked into `playback_sessions` —
    precisely what documentation called impossible.
    """
    text = locator.strip()
    if not text:
        return None
    if text.startswith("magnet:"):
        return text
    own = client is None
    http = client or httpx.Client(timeout=timeout, follow_redirects=False)
    try:
        current = text
        for _ in range(max_hops):
            response = http.get(current)
            target = response.headers.get("location", "").strip()
            if target.startswith("magnet:"):
                return target
            if response.status_code == 200:
                # A real .torrent starts with a bencode dictionary.
                return response.content if response.content[:1] == b"d" else None
            if not target.startswith(("http://", "https://")):
                break
            current = target
    except httpx.HTTPError:
        # Dead URL is a reason to take the next candidate rather than crash.
        logger.info("locator did not resolve")
        return None
    finally:
        if own:
            http.close()
    logger.info("locator gave neither magnet nor torrent")
    return None


class LocalFixtureAdapter:
    name = "local_fixture"

    def __init__(self, path: Path) -> None:
        payload = json.loads(Path(path).read_text())
        self._sources = list(payload["sources"])

    def discover(self, track: dict[str, Any]) -> list[dict[str, Any]]:
        """Only records for which a file actually exists on disk.

        The check is not overcaution. There are 21 records in the index, but only two files nearby:
        the remaining nineteen were generated from the same catalog, matching the track
        perfectly — both in title and duration. "Queen — Bohemian
        Rhapsody" scored 0.81 against the 0.75 threshold.

        Then the resolver's early exit kicked in: a confident candidate was
        found, so the live indexer was never queried. But there was no way to use that candidate —
        it had no locator, no file either, and `media_path_for` returned
        None. Externally, this resulted in a rejection in 0.1 s with no log line at all.

        Thus fixture not only did not help — it masked the real source.
        Measurement of September 18, 2026: that is how "queen bohemian
        rhapsody" and "radiohead creep" ended, both in 0.1 s.

        And the record is returned only for its own track, by `track_id`. The index is simply
        a "track -> file" table; there is nothing to guess by title. Previously it guessed:
        a real "Nothing Else Matters" from MusicBrainz matched the fixture by
        name and duration, and instead of the song, ninety seconds of a test tone
        played — the owner heard it on the phone as "ultrasound".
        """
        wanted = str(track.get("id") or "")
        hits: list[dict[str, Any]] = []
        for item in self._sources:
            if not wanted or str(item.get("track_id") or "") != wanted:
                continue
            if media_path_for({"file_path": item["file_path"]}) is None:
                continue
            hits.append(
                _hit(
                    adapter=self.name,
                    title=item.get("tags", {}).get("title") or item["file_path"],
                    artist=item.get("tags", {}).get("artist") or "",
                    file_path=item["file_path"],
                    info_hash=item["asset_key"],
                    file_index=int(item.get("file_index") or 0),
                    size=item.get("size"),
                    codec_hint=item.get("codec_hint"),
                    duration_ms=item.get("duration_hint"),
                    duration_hint=item.get("duration_hint"),
                    tags=item.get("tags") or {},
                    track_id=item.get("track_id"),
                    source_locator=None,
                    exact=True,
                )
            )
        return hits


def parse_torznab(xml: str, *, adapter_name: str) -> list[dict[str, Any]]:
    """Parse Torznab RSS into candidates.

    `source_locator` — what allows retrieving the torrent again after restart:
    magnet from `torznab:attr name="magneturl"` or URL from `<enclosure>`.
    rqbit accepts both forms identically. An `info_hash` alone without a locator
    is useless: the engine cannot find metadata for it without DHT.
    """
    text = xml.strip()
    if not text:
        return []
    root = ET.fromstring(text)
    if root.tag == "error":
        # This is how the indexer answers for an invalid key, disabled tracker, or
        # limit. Parsed as search results, such response gave "nothing found".
        raise IndexerError(root.attrib.get("code") or "?")
    hits: list[dict[str, Any]] = []
    for item in root.findall("./channel/item"):
        title = (item.findtext("title") or "").strip()
        attrs = {
            attr.attrib.get("name", ""): attr.attrib.get("value", "")
            for attr in item.findall("torznab:attr", TORZNAB_NS)
        }
        enclosure = item.find("enclosure")
        enclosure_url = enclosure.attrib.get("url", "") if enclosure is not None else ""
        locator = attrs.get("magneturl") or enclosure_url or None
        # Not from guid: in Prowlarr, that holds the release page URL, not the hash.
        info_hash = (
            attrs.get("infohash") or magnet_info_hash(attrs.get("magneturl") or "") or ""
        ).casefold()
        if locator and not locator.startswith(("magnet:", "http://", "https://")):
            locator = None
        size = None
        raw_size = (item.findtext("size") or "").strip()
        if enclosure is not None and enclosure.attrib.get("length"):
            raw_size = enclosure.attrib["length"]
        if raw_size.isdigit():
            size = int(raw_size)
        seeders = attrs.get("seeders", "")
        hits.append(
            _hit(
                adapter=adapter_name,
                title=title,
                artist="",
                file_path=title,
                info_hash=info_hash,
                file_index=0,
                size=size,
                codec_hint=None,
                duration_ms=None,
                duration_hint=None,
                tags={},
                track_id=None,
                source_locator=locator,
                seeders=int(seeders) if seeders.isdigit() else None,
            )
        )
    return hits


class TorznabAdapter:
    """Torznab-compatible indexer.

    Without `base_url`, works on provided XML — this is the fixture mode used
    by the public deployment. With `base_url`, queries the live indexer; URL and
    key come from the environment and do not enter the repository.
    """

    # Queries tracker: advance preparation is not allowed here (`prepare`).
    remote = True

    name = "torznab"
    # Indexer results for a single track live for ten minutes. Retry after refusal is
    # the most common second request, and without cache it paid 5–15 seconds
    # to RuTracker via FlareSolverr again, out of the overall Play tap budget.
    CACHE_TTL_S = 600.0
    CACHE_MAX = 256

    def __init__(
        self,
        *,
        xml: str | None = None,
        base_url: str | None = None,
        api_key: str = "",
        timeout: float = 6.0,
        limit: int = 25,
        client: httpx.Client | None = None,
    ) -> None:
        self._xml = xml or ""
        self._base_url = (base_url or "").rstrip("/")
        self._api_key = api_key
        self._timeout = timeout
        self._limit = limit
        self._client = client
        self._cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}

    @property
    def live(self) -> bool:
        return bool(self._base_url)

    def _query(self, track: dict[str, Any]) -> str:
        parts = [str(track.get("artist") or ""), str(track.get("title") or "")]
        return " ".join(part for part in parts if part).strip()

    def discover(self, track: dict[str, Any]) -> list[dict[str, Any]]:
        if not self.live:
            return parse_torznab(self._xml, adapter_name=self.name)
        query = self._query(track)
        if not query:
            return []
        key = query.casefold()
        cached = self._cache.get(key)
        if cached is not None and time.monotonic() - cached[0] < self.CACHE_TTL_S:
            return copy.deepcopy(cached[1])
        params = {
            "t": "search",
            "q": query,
            "cat": MUSIC_CATEGORY,
            "limit": str(self._limit),
        }
        if self._api_key:
            params["apikey"] = self._api_key
        client = self._client or httpx.Client(timeout=self._timeout)
        try:
            response = client.get(f"{self._base_url}/api", params=params)
            response.raise_for_status()
            hits = parse_torznab(response.text, adapter_name=self.name)
            # Do not cache empty results: a retry a minute later should query
            # the indexer again rather than answering "nothing found" for ten minutes.
            if hits:
                self._cache[key] = (time.monotonic(), hits)
                while len(self._cache) > self.CACHE_MAX:
                    self._cache.pop(next(iter(self._cache)))
            return copy.deepcopy(hits)
        except IndexerError as exc:
            # Only code: description may contain tracker name and account details.
            logger.info("torznab discover failed: indexer error %s", exc)
            return []
        except (httpx.HTTPError, ET.ParseError) as exc:
            # A dead indexer must not crash playback: resolver simply stays
            # with candidates from other adapters. We do not write the query to log,
            # but write the exception class: without it, `ReadTimeout` of an overloaded
            # indexer is indistinguishable from 500 and corrupt XML, requiring manual
            # reproduction from inside the container. The adjacent catalog line
            # in main.py is designed the same way.
            logger.info("torznab discover failed: %s", type(exc).__name__)
            return []
        finally:
            if self._client is None:
                client.close()
