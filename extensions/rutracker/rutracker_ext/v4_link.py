from __future__ import annotations

import asyncio
import asyncpg
import json
import os
import re
import sys
import unicodedata
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any

from rutracker_ext.schema import own_schema_url

_TEXT_PUNCTUATION = re.compile(r"[^\w\s]+", re.UNICODE)
_SPACES = re.compile(r"\s+")
_VARIANT_ANNOTATION = re.compile(
    r"(?:\s*[\[(][^()\[\]]*\b(?:live|demo|remix(?:ed)?|acoustic)\b[^()\[\]]*[\])]|"
    r"\s+[-–—:]\s*(?:live|demo|remix(?:ed)?|acoustic)(?:\b.*)?)\s*$",
    re.IGNORECASE,
)
_EDITION_SUFFIX = re.compile(
    r"\s*[\[(][^()\[\]]*\b(?:deluxe|remaster(?:ed)?|reissue|anniversary|expanded|special)\b"
    r"[^()\[\]]*[\])]\s*$",
    re.IGNORECASE,
)
_VARIANT_SECONDARY_TYPES = frozenset({"live", "demo", "remix", "dj-mix"})
MAX_ARTIST_RELEASE_GROUPS = 3000
_SPECIAL = ("89ad4ac3-39f7-470e-963a-56509c546377", "125ec42a-7229-4250-afc5-e057484327fe",
            "f731ccc4-e22a-43af-a747-64213329e088", "9be7f096-97ec-4615-8957-8d40b5dcbc41",
            "eec63d3c-3b81-4ad4-b1e4-7c147d4d2b61")
SPECIAL_ARTISTS = frozenset({*map(uuid.UUID, _SPECIAL), *_SPECIAL})


def _text_key(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    value = unicodedata.normalize("NFKC", value).casefold()
    value = _TEXT_PUNCTUATION.sub(" ", value)
    return _SPACES.sub(" ", value).strip() or None


def _album_key(value: Any) -> str | None:
    if not isinstance(value, str) or _VARIANT_ANNOTATION.search(value):
        return None
    return _text_key(_EDITION_SUFFIX.sub("", value))


def _known_year(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        year = value
    elif isinstance(value, str) and value.isdigit():
        year = int(value)
    else:
        return False
    return 1 <= year <= 9999


def _artist_key(value: Any) -> str | None:
    if value is None:
        return None
    key = str(value).strip().casefold()
    return key or None


def _track_rows(value: Any) -> list[tuple[int, str, int | None]] | None:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)) or not value:
        return None
    rows: list[tuple[int, str, int | None]] = []
    for track in value:
        if not isinstance(track, Mapping):
            return None
        position = track.get("position")
        if isinstance(position, bool) or not isinstance(position, int) or position < 1:
            return None
        title = track.get("title")
        if not isinstance(title, str) or _VARIANT_ANNOTATION.search(title):
            return None
        title_key = _text_key(title)
        if title_key is None:
            return None
        duration = track.get("duration_ms")
        if duration is not None:
            if isinstance(duration, bool) or not isinstance(duration, int) or duration < 0:
                return None
            duration = duration or None
        rows.append((position, title_key, duration))
    if len({row[0] for row in rows}) != len(rows):
        return None
    return sorted(rows)


def _matches(source: Mapping[str, Any], candidate: Mapping[str, Any]) -> bool:
    secondary_types = candidate.get("secondary_types")
    if isinstance(secondary_types, Sequence) and not isinstance(secondary_types, (str, bytes)):
        if any(isinstance(kind, str) and kind.casefold() in _VARIANT_SECONDARY_TYPES for kind in secondary_types):
            return False
    artist = _artist_key(source.get("artist_mbid"))
    if artist is None or artist != _artist_key(candidate.get("artist_mbid")):
        return False
    if not _known_year(source.get("year")) or not _known_year(candidate.get("year")):
        return False
    album = _album_key(source.get("album"))
    if album is None or album != _album_key(candidate.get("album")):
        return False
    source_tracks = _track_rows(source.get("tracks"))
    candidate_tracks = _track_rows(candidate.get("tracks"))
    if source_tracks is None or candidate_tracks is None or len(source_tracks) != len(candidate_tracks):
        return False
    for source_track, candidate_track in zip(source_tracks, candidate_tracks, strict=True):
        if source_track[:2] != candidate_track[:2]:
            return False
        source_duration, candidate_duration = source_track[2], candidate_track[2]
        if source_duration is not None and candidate_duration is not None:
            if abs(source_duration - candidate_duration) > 2000:
                return False
    return True


def _candidate_id(candidate: Mapping[str, Any]) -> Any:
    return candidate.get("id") or candidate.get("release_mbid")


def _choose(matches: list[Mapping[str, Any]]) -> Any | None:
    if len(matches) == 1:
        return _candidate_id(matches[0])
    types = [str(candidate.get("primary_type") or "").casefold() for candidate in matches]
    if all(kind in {"album", "single"} for kind in types) and types.count("album") == 1:
        album = next(candidate for candidate in matches if str(candidate.get("primary_type")).casefold() == "album")
        return _candidate_id(album)
    return None


def auto_link_release(source: Mapping[str, Any], candidates: Sequence[Mapping[str, Any]]) -> Any | None:
    """Return one supported MusicBrainz release ID, or None when evidence is unsafe."""
    if not isinstance(source, Mapping) or not isinstance(candidates, Sequence):
        return None
    matches: dict[str, Mapping[str, Any]] = {}
    for candidate in candidates:
        if not isinstance(candidate, Mapping) or not _matches(source, candidate):
            continue
        identifier = _candidate_id(candidate)
        if identifier is not None and str(identifier).strip():
            matches.setdefault(str(identifier).strip().casefold(), candidate)
    return _choose(list(matches.values()))


# --- FT-020: release mapping store -------------------------------------------
#
# `release_mapping` says which catalog song a torrent release provides: one row
# per feed topic, keyed by a stable fingerprint. Every rebuild recomputes the
# rows into `release_mapping_load` and swaps it in in one transaction — rows are
# replaced, never added to. The staging table only exists during the rebuild,
# like `song_load`. topic_id, info_hash and file_index are source IDs.

_MAPPING_COLUMNS = (
    "fingerprint", "topic_id", "edition_id", "version_id", "song_id",
    "confidence", "reason", "state", "artist_mbid", "album", "track_count",
    "position", "year", "duration_ms", "info_hash", "file_index",
)
_PUBLIC_FIELDS = ("song_id", "version_id", "edition_id", "confidence", "reason", "state")
_STATE_LINKED, _STATE_CANDIDATE = "linked", "candidate"
_REASON_LINKED, _REASON_CANDIDATE = "full_metadata", "candidate_fallback"
_LINKED_CONFIDENCE, _CANDIDATE_CONFIDENCE = 1.0, 0.5

_YEAR_TAG = re.compile(r"\s*[\[(]\s*((?:19|20)\d{2})\s*[\])]")
_BRACKET_TAIL = re.compile(r"\s*[\[(][^()\[\]]*[\])]\s*$")
_VARIANT_WORDS = re.compile(r"\b(?:live|demo|remix(?:ed)?|acoustic)\b", re.IGNORECASE)
_TITLE_SPLIT = re.compile(r"\s+[-–—]\s+")
_TRACK_LINE = re.compile(r"^\s*(\d{1,3})[.)]\s+(.*?)\s*(?:[([]\s*(\d{1,2}):(\d{2})\s*[\])])?\s*$")
_TRACK_LINE_FLAT = re.compile(r"^\s*(\d{1,3})\s+(.+?)\s*$")


def _release_title(title: Any) -> tuple[str | None, str | None, int | None]:
    """Split a feed title into artist, album and year; trailing tags go away."""
    if not isinstance(title, str):
        return None, None, None
    parts = _TITLE_SPLIT.split(title.strip(), maxsplit=1)
    if len(parts) != 2:
        return None, None, None
    artist, rest = parts[0].strip(), parts[1].strip()
    year = None
    found = _YEAR_TAG.search(rest)
    if found:
        year = int(found.group(1))
        rest = (rest[: found.start()] + rest[found.end():]).strip()
    while True:
        tail = _BRACKET_TAIL.search(rest)
        # Variant annotations (live, demo, remix, acoustic) stay on purpose:
        # dropping them would pass a live release off as a studio one.
        if tail is None or _VARIANT_WORDS.search(tail.group(0)):
            break
        rest = rest[: tail.start()].strip()
    return artist or None, rest or None, year


def _tracklist(text: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        hit = _TRACK_LINE.match(line)
        if hit is not None:
            minutes, seconds = hit.group(3), hit.group(4)
            rows.append({"position": int(hit.group(1)), "title": hit.group(2).strip(),
                         "duration_ms": int(minutes) * 60000 + int(seconds) * 1000 if minutes is not None else None})
            continue
        flat = _TRACK_LINE_FLAT.match(line)
        rows.append({"position": int(flat.group(1)), "title": flat.group(2).strip(), "duration_ms": None}
                    if flat is not None else {"position": None, "title": line, "duration_ms": None})
    return rows


async def _cursor_rows(conn: Any, query: str, *args: Any) -> AsyncIterator[Any]:
    async for row in conn.cursor(query, *args, prefetch=500):
        yield row


async def _catalog(conn: Any, artist_ids: list[Any]) -> dict[str, Any]:
    groups = {}
    async for r in _cursor_rows(conn, "SELECT mbid, artist_mbid, primary_type, secondary_types FROM mb_release_group WHERE artist_mbid = ANY($1)", artist_ids):
        groups[r["mbid"]] = dict(r)
    releases = {}
    if groups:
        async for r in _cursor_rows(conn, "SELECT mbid, group_mbid, title, date FROM mb_release WHERE group_mbid = ANY($1)", list(groups)):
            group = groups[r["group_mbid"]]
            releases[r["mbid"]] = {**dict(r), "artist_mbid": group["artist_mbid"],
                                   "primary_type": group["primary_type"], "secondary_types": group["secondary_types"]}
    mediums: dict[Any, dict[str, Any]] = {}
    tracks: dict[Any, list[dict[str, Any]]] = {}
    counts: dict[Any, int] = {}
    if releases:
        async for r in _cursor_rows(conn, "SELECT id, release_mbid, position FROM mb_medium WHERE release_mbid = ANY($1)", list(releases)):
            mediums[r["id"]] = dict(r)
        async for r in _cursor_rows(conn, "SELECT medium_id, position, title, length_ms, recording_mbid FROM mb_track WHERE medium_id = ANY($1) ORDER BY medium_id, position", list(mediums)):
            medium = mediums[r["medium_id"]]
            counts[r["medium_id"]] = counts.get(r["medium_id"], 0) + 1
            tracks.setdefault(medium["release_mbid"], []).append({**dict(r), "medium_position": medium["position"]})
    editions: dict[Any, dict[str, Any]] = {}
    by_artist: dict[Any, list[dict[str, Any]]] = {}
    by_recording: dict[Any, list[dict[str, Any]]] = {}
    for ident, row in releases.items():
        date = row["date"] if isinstance(row["date"], str) else ""
        edition = {**row, "year": int(date[:4]) if date[:4].isdigit() else None,
                   "tracks": sorted(tracks.get(ident, []), key=lambda t: (t["medium_position"], t["position"]))}
        editions[ident] = edition
        by_artist.setdefault(edition["artist_mbid"], []).append(edition)
        for track in edition["tracks"]:
            by_recording.setdefault(track["recording_mbid"], []).append(edition)
    songs, versions = {}, {}
    songs_by_artist: dict[Any, list[dict[str, Any]]] = {}
    versions_by_song: dict[Any, list[dict[str, Any]]] = {}
    async for r in _cursor_rows(conn, "SELECT id, artist_mbid, title, original_recording_mbid FROM song WHERE artist_mbid = ANY($1)", artist_ids):
        songs[r["id"]] = dict(r)
        songs_by_artist.setdefault(r["artist_mbid"], []).append(dict(r))
    if songs:
        async for r in _cursor_rows(conn, "SELECT song_id, recording_mbid, kind FROM song_version WHERE song_id = ANY($1)", list(songs)):
            versions[r["recording_mbid"]] = dict(r)
            versions_by_song.setdefault(r["song_id"], []).append(dict(r))
    return {"editions": editions, "editions_by_artist": by_artist, "editions_by_recording": by_recording,
            "medium_counts": counts, "songs": songs, "songs_by_artist": songs_by_artist,
            "versions": versions, "versions_by_song": versions_by_song}


def _linked_row(edition: Mapping[str, Any], catalog: Mapping[str, Any], tracklist: list[dict[str, Any]]) -> dict[str, Any] | None:
    for track in edition["tracks"]:
        version = catalog["versions"].get(track["recording_mbid"])
        if version is None:
            continue
        song = catalog["songs"][version["song_id"]]
        key = _text_key(track["title"])
        hits = [r for r in tracklist if r["position"] is not None and _text_key(r["title"]) == key]
        return {
            "edition_id": edition["mbid"], "version_id": track["recording_mbid"], "song_id": version["song_id"],
            "confidence": _LINKED_CONFIDENCE, "reason": _REASON_LINKED, "state": _STATE_LINKED,
            "artist_mbid": song["artist_mbid"], "album": edition["title"],
            "track_count": catalog["medium_counts"][track["medium_id"]], "position": track["position"],
            "year": edition["year"], "duration_ms": track["length_ms"],
            "file_index": hits[0]["position"] if len(hits) == 1 else None,
        }
    return None


def _fallback_row(
    album: str | None, year: int | None, tracklist: list[dict[str, Any]],
    catalog: Mapping[str, Any], artist_mbid: Any,
) -> dict[str, Any] | None:
    """Title-only guess for releases the conservative linker cannot confirm."""
    keys = {key for key in (_text_key(album), *(_text_key(row["title"]) for row in tracklist)) if key}
    songs = [song for song in catalog["songs_by_artist"].get(artist_mbid, []) if _text_key(song["title"]) in keys]
    if len({song["id"] for song in songs}) != 1:
        return None  # ambiguous title: never glue songs together
    song = songs[0]
    version_id = song["original_recording_mbid"]
    if version_id is None:
        own = catalog["versions_by_song"].get(song["id"], [])
        if len(own) != 1:
            return None
        version_id = own[0]["recording_mbid"]
    reachable: list[Mapping[str, Any]] = [{"id": str(e["mbid"]), "primary_type": e["primary_type"]}
                                          for e in catalog["editions_by_recording"].get(version_id, [])]
    edition_id = _choose(reachable)
    if edition_id is None:
        return None
    hit = next((row for row in tracklist if _text_key(row["title"]) == _text_key(song["title"])), None)
    return {
        "edition_id": uuid.UUID(str(edition_id)), "version_id": version_id, "song_id": song["id"],
        "confidence": _CANDIDATE_CONFIDENCE, "reason": _REASON_CANDIDATE, "state": _STATE_CANDIDATE,
        "artist_mbid": song["artist_mbid"], "album": album, "track_count": len(tracklist) or None,
        "position": hit["position"] if hit else None, "year": year,
        "duration_ms": hit["duration_ms"] if hit else None, "file_index": hit["position"] if hit else None,
    }


def _derive(
    artist: str | None, album: str | None, year: int | None,
    tracklist: list[dict[str, Any]], catalog: Mapping[str, Any],
) -> dict[str, Any] | None:
    name = _text_key(artist)
    found = catalog["artists"].get(name) if name else None
    if not found or len(found) != 1:
        return None  # unknown or ambiguous artist: no evidence
    artist_mbid = next(iter(found))
    source = {"artist_mbid": str(artist_mbid), "album": album, "year": year,
              "tracks": [{k: row[k] for k in ("position", "title", "duration_ms")} for row in tracklist]}
    editions = catalog["editions_by_artist"].get(artist_mbid, [])
    candidates = [{"id": str(e["mbid"]), "artist_mbid": str(e["artist_mbid"]), "album": e["title"], "year": e["year"],
                   "tracks": [{"position": t["position"], "title": t["title"], "duration_ms": t["length_ms"]}
                              for t in e["tracks"]],
                   "primary_type": e["primary_type"], "secondary_types": e["secondary_types"]}
                  for e in editions]
    edition_id = auto_link_release(source, candidates)
    if edition_id is not None:
        edition = catalog["editions"].get(uuid.UUID(str(edition_id)))
        if edition is None:
            return None
        return _linked_row(edition, catalog, tracklist)
    return _fallback_row(album, year, tracklist, catalog, artist_mbid)


def _map_release(
    topic_id: Any, release: Mapping[str, Any] | None,
    old: Mapping[str, Any] | None, catalog: Mapping[str, Any],
) -> dict[str, Any] | None:
    if release is None:
        return {**dict(old), "_carry_version": True} if old is not None else None  # topic left the feed
    fresh = _derive(*_release_title(release.get("title")), _tracklist(release.get("tracks_norm")), catalog)
    if fresh is None:
        if old is None:
            return None
        fresh = {key: old[key] for key in _MAPPING_COLUMNS}
        fresh["_carry_version"] = True
    row = dict(fresh)
    row["fingerprint"], row["topic_id"] = f"topic:{topic_id}", topic_id
    row["info_hash"] = release["info_hash"]
    if old is None:
        return row  # first sight of the torrent: the file index comes from its tracklist
    if old["info_hash"] != release["info_hash"]:
        # New torrent for the same topic: same song, but the file index belonged to the old torrent.
        row["song_id"], row["version_id"], row["edition_id"] = old["song_id"], old["version_id"], old["edition_id"]
        row["_carry_version"] = True
        row["file_index"] = None
    else:
        row["file_index"] = old["file_index"]
    return row


async def _build(database_url: str) -> dict[str, Any]:
    conn = await asyncpg.connect(database_url)
    try:
        async with conn.transaction():
            feed_artist_by_topic, feed_keys = {}, set()
            async for row in _cursor_rows(conn, "SELECT topic_id, title FROM releases ORDER BY topic_id"):
                artist_key = _text_key(_release_title(row["title"])[0])
                feed_artist_by_topic[row["topic_id"]] = artist_key
                if artist_key:
                    feed_keys.add(artist_key)
            artist_names: dict[str, set] = {}
            async for row in _cursor_rows(conn, "SELECT mbid, name FROM mb_artist UNION ALL SELECT artist_mbid, name FROM mb_artist_alias"):
                key = _text_key(row["name"])
                if key in feed_keys:
                    artist_names.setdefault(key, set()).add(row["mbid"])
            topics_by_artist: dict[Any, list] = {}
            keys_by_artist: dict[Any, dict[str, set]] = {}
            for key, matches in artist_names.items():
                if len(matches) == 1:
                    keys_by_artist.setdefault(next(iter(matches)), {})[key] = matches
            for topic_id, key in feed_artist_by_topic.items():
                matches = artist_names.get(key, set()) if key is not None else set()
                if len(matches) == 1:
                    topics_by_artist.setdefault(next(iter(matches)), []).append(topic_id)
            placeholders = ", ".join(f"${index}" for index in range(1, len(_MAPPING_COLUMNS) + 1))
            await conn.execute("DROP TABLE IF EXISTS release_mapping_load")
            await conn.execute("CREATE TABLE release_mapping_load (LIKE release_mapping INCLUDING ALL)")

            totals = {"rows": 0, "linked": 0, "candidate": 0, "orphaned": 0}
            dropped = []

            async def publish(rows: list[dict[str, Any]]) -> None:
                carried = [row for row in rows if row.get("_carry_version")]
                carried_ids = {id(row) for row in carried}
                for row in carried:
                    row.pop("_carry_version")
                current = {}
                for start in range(0, len(carried), 5000):
                    versions = [row["version_id"] for row in carried[start:start + 5000]]
                    for version in await conn.fetch("SELECT recording_mbid, song_id FROM song_version WHERE recording_mbid = ANY($1)", versions):
                        current[version["recording_mbid"]] = version["song_id"]
                insert = []
                for row in rows:
                    if id(row) in carried_ids:
                        song_id = current.get(row["version_id"])
                        if song_id is None:
                            totals["orphaned"] += 1
                            continue
                        row["song_id"] = song_id
                    insert.append(tuple(row[column] for column in _MAPPING_COLUMNS))
                    totals["rows"] += 1
                    totals[row["state"]] += 1
                if insert:
                    await conn.executemany(f"INSERT INTO release_mapping_load ({', '.join(_MAPPING_COLUMNS)}) VALUES ({placeholders})", insert)

            all_artist_ids = sorted(topics_by_artist, key=str)
            active_artists = set()
            for start in range(0, len(all_artist_ids), 500):
                chunk = all_artist_ids[start:start + 500]
                counts = {r[0]: r[1] for r in await conn.fetch("SELECT artist_mbid, count(*) FROM mb_release_group WHERE artist_mbid = ANY($1) GROUP BY 1", chunk)}
                artist_ids = [aid for aid in chunk if aid not in SPECIAL_ARTISTS and counts.get(aid, 0) <= MAX_ARTIST_RELEASE_GROUPS]
                if not artist_ids:
                    continue
                active_artists.update(artist_ids)
                catalog = await _catalog(conn, artist_ids)
                catalog["artists"] = {key: matches for artist_id in artist_ids
                                       for key, matches in keys_by_artist[artist_id].items()}
                for artist_id in artist_ids:
                    topic_ids = topics_by_artist[artist_id]
                    for offset in range(0, len(topic_ids), 5000):
                        ids = topic_ids[offset:offset + 5000]
                        feed = {r["topic_id"]: dict(r) for r in await conn.fetch(
                            "SELECT topic_id, info_hash, title, tracks_norm FROM releases WHERE topic_id = ANY($1) ORDER BY topic_id", ids)}
                        old_rows = await conn.fetch("SELECT * FROM release_mapping WHERE fingerprint = ANY($1)",
                                                    [f"topic:{topic_id}" for topic_id in ids])
                        previous = {r["topic_id"]: dict(r) for r in old_rows}
                        rows = []
                        for topic_id in ids:
                            mapped = _map_release(topic_id, feed.get(topic_id), previous.get(topic_id), catalog)
                            if mapped is not None:
                                rows.append(mapped)
                            elif topic_id in previous:
                                dropped.append(topic_id)
                        await publish(rows)

            old_chunk: list[dict[str, Any]] = []
            async def flush_old() -> None:
                in_feed = [r["topic_id"] for r in old_chunk if r["topic_id"] in feed_artist_by_topic]
                hashes = {r["topic_id"]: r["info_hash"] for r in await conn.fetch(
                    "SELECT topic_id, info_hash FROM releases WHERE topic_id = ANY($1)", in_feed)} if in_feed else {}
                await publish([m for r in old_chunk if (m := _map_release(r["topic_id"], {"info_hash": hashes[r["topic_id"]]} if r["topic_id"] in hashes else None, r, {})) is not None])
                old_chunk.clear()

            async for old in _cursor_rows(conn, "SELECT * FROM release_mapping ORDER BY topic_id"):
                key = feed_artist_by_topic.get(old["topic_id"])
                matches = artist_names.get(key, set()) if key is not None else set()
                aid = next(iter(matches)) if len(matches) == 1 else None
                if old["topic_id"] in feed_artist_by_topic and aid in active_artists:
                    continue
                old_chunk.append(dict(old))
                if len(old_chunk) == 5000:
                    await flush_old()
            if old_chunk:
                await flush_old()
            assert not dropped, f"rebuild dropped established mappings: {sorted(dropped)}"
            await conn.execute("DROP TABLE IF EXISTS release_mapping")
            await conn.execute("ALTER TABLE release_mapping_load RENAME TO release_mapping")
            await conn.execute("ALTER INDEX IF EXISTS release_mapping_load_pkey RENAME TO release_mapping_pkey")
    finally:
        await conn.close()
    return totals


async def build(database_url: str) -> dict[str, Any]:
    """Rebuild `release_mapping` from the feed and the catalog, atomically.

    Either the whole mapping is published through the staging swap, or the
    rebuild fails loudly as AssertionError — never a half-written table.
    """
    try:
        return await _build(database_url)
    except Exception as exc:
        raise AssertionError(f"release_mapping rebuild failed: {type(exc).__name__}: {exc}") from exc


async def get_mapping(conn: Any, fingerprint: str) -> dict[str, Any] | None:
    """Public mapping row for one release fingerprint, or None; no source IDs."""
    row = await conn.fetchrow(f"SELECT {', '.join(_PUBLIC_FIELDS)} FROM release_mapping WHERE fingerprint = $1", fingerprint)
    return dict(row) if row is not None else None


def main() -> int:
    if sys.argv[1:] != ["build"] or "DATABASE_URL" not in os.environ:
        print("usage: DATABASE_URL=... python -m rutracker_ext.v4_link build", file=sys.stderr)
        return 2
    print(json.dumps(asyncio.run(build(own_schema_url(os.environ["DATABASE_URL"]))), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
