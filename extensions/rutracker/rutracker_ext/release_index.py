"""Our own release list: a song is found in the database, not by going to the tracker.

Measurement of 18 September: of 74 songs that did not play, for 46 the indexer found not a single
release. The cause is not the tracker but the way of searching: Prowlarr looks for "artist
song" in the release title, and an album title does not contain the song title. In the RuTracker
dump every release has a description with a track list, and by it 45
of those 46 are found (.planning/2026-09-18-source-index/findings.md).

Here are four things:

- `load` - the dump (`rutracker-YYYYMMDD.xml.xz`) streamed into the `releases` table:
  only music forums, title and track list lines. It is loaded into
  a staging table and replaces the working one with one rename, so
  search during loading works on the old list.
- `refresh_seeders` - how many seeders each release has, from the static
  tracker API export (`static/pvc/f/<forum>`). Once a day.
- `refresh_feed` - fresh releases from the forum feed (`atom/f/<forum>.atom`).
  The feed has no track list; a dump reload does not erase these rows until it
  contains the same topic itself.
- `ReleaseIndexAdapter` - the source adapter, stands before Prowlarr.

The words "torrent", "magnet" do not go out from here into the client API: the adapter hands
candidates to the resolver, like Torznab.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import lzma
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Iterator
from datetime import datetime, timezone
from typing import IO, Any

import asyncpg
import httpx

from rutracker_ext.names import first_artist, norm
from rutracker_ext.schema import own_schema_url

logger = logging.getLogger("music_stream")

API_BASE = "https://api.rutracker.cc/v1"
# Music, popular, jazz and blues, rock, electronic, Hi-Res. Audiobooks (33)
# and music video (39) are not ours.
MUSIC_CATEGORIES = ("8", "35", "31", "22", "23", "37")
# Public announcers without a personal key - the same as in the magnets of the
# tracker itself. The main thing is the hash: rqbit finds seeders through DHT even without them.
ANNOUNCE = (
    "http://bt2.t-ru.org/ann?magnet",
    "http://bt3.t-ru.org/ann?magnet",
    "http://bt4.t-ru.org/ann?magnet",
)
# "Digitisations from analogue media" (2219) and its subforums - records and cassettes.
# The list is from `static/cat_forum_tree` as of 30.09.2026. The media is not always named in
# the release title: "[EP][24/96] ... Stumblin' In - 1978" from 1444 is vinyl too.
ANALOG_FORUMS = frozenset(
    {2219, 123, 239, 450, 506, 974, 1217, 1444, 1625, 1660, 1754, 1756, 1758, 1766, 1835, 2301, 2401}
)
MAX_TRACK_LINES = 400
SEARCH_LIMIT = 25
# Releases that the phone will not play: a whole disc image, APE, WavPack,
# SACD/DSD. File choice would reject them anyway, but after spending one of
# the four press attempts (`MAX_CANDIDATES`) and seconds on the file list. At
# the G38 baseline 9 songs ended this way. Words are after `norm`.
UNPLAYABLE = r"\m(image|ape|wavpack|wv|iso|sacd|dsd|dsf|dff)\M"
SEEDERS_REFRESH_S = 24 * 3600.0
DELETED = "[УДАЛЕНО]"
# Title tail in the feed: " [285.7 MB]". Without it, search with equal seeders
# puts a fresh release below any with a known size (`NULLS LAST`).
SIZE_TAIL = re.compile(r"\s+\[(\d+(?:\.\d+)?)\s*(KB|MB|GB)\]\s*$", re.I)
SIZE_UNIT = {"KB": 1024, "MB": 1024**2, "GB": 1024**3}
ATOM = "{http://www.w3.org/2005/Atom}"
BTIH = re.compile(r"urn:btih:([0-9A-Fa-f]+)")
TOPIC_IN_LINK = re.compile(r"viewtopic\.php\?t=(\d+)")
TOPIC_IN_ID = re.compile(r"/t/(\d+)\s*$")
# Track list line: "01. Artist - Song [04:06]", "A1 Song", "12) Song",
# «1.Telemetric Sounds 13:30», «02] Last Runaway», «LP-A1 Where No Life Dwells».
# The number is up to three digits, a record side ("a1") and a side with a prefix
# ("LP-A1"). The separator is a dot, parenthesis, "]", hyphen, colon; a space after
# it is optional only if a letter follows - otherwise "12.03.2019" and "1.5 GB"
# would become songs. The duration at the end of a line is cut off, in brackets
# or without ("[04:06]", "03:28", "(00:01:41)"): for search it is noise.
TRACK_LINE = re.compile(
    r"^\s*(?:LP-[A-Da-d]\d{1,2}|[A-Da-d]\d{1,2}|\d{1,3})"
    r"(?:[.)\]:-](?:\s+|(?=[^\W\d_]))|\s+)"
    r"(.+?)"
    r"(?:\s*(?:[\[(]\d{1,2}:\d{2}(?::\d{2})?[\])]|\d{1,2}:\d{2}(?::\d{2})?))?"
    r"\s*$",
    re.M,
)
# A track list line may be coloured with BB-code, and then the number moves away
# from the start of the line: "• [color=gray]04.[/color]  Song". We strip tags and
# list markers before parsing. The tag expression after "[" requires
# a letter or "*", so it does not eat the duration "[04:06]" at the end of a line -
# TRACK_LINE still cuts that off.
BB_TAG = re.compile(r"\[/?[a-z*]+(?:=[^\]\n]*)?\]")
# List markers are more than a dot and a star: "&#10023; 01 - Song" is a ✧
# after the HTML entity is expanded, and next to it in the sample are diamonds and arrows.
LIST_MARK = re.compile(r"^[ \t]*[•·▪►*✧✦★☆✩◆◇▲▼▶◀➔➤➜→»«❖❏❑]+[ \t]*", re.M)
# Duration at the start of a line: "[04:03] 1. Song", "(04:03) 1. Song",
# "04:03 01. Song". Stripped before TRACK_LINE - otherwise the duration itself
# would become the number, and "03 1. Song" would be recorded as a song.
LEAD_DURATION = re.compile(
    r"^[ \t]*(?:[\[(]\d{1,2}:\d{2}(?::\d{2})?[\])]|\d{1,2}:\d{2}(?::\d{2})?)[ \t]*",
    re.M,
)


def magnet_for(info_hash: str) -> str:
    trackers = "".join(f"&tr={url}" for url in ANNOUNCE)
    return f"magnet:?xt=urn:btih:{info_hash.casefold()}{trackers}"


def music_forums(tree: dict[str, Any]) -> set[int]:
    """Numbers of music forums from `static/cat_forum_tree`."""
    forums: set[int] = set()
    for category in MUSIC_CATEGORIES:
        for parent, children in (tree.get("tree", {}).get(category) or {}).items():
            forums.add(int(parent))
            forums.update(int(child) for child in children)
    return forums


def parse_dump(stream: IO[bytes], forums: set[int]) -> Iterator[tuple[Any, ...]]:
    """Rows for `releases` from the dump XML, only from the `forums` forums."""
    seen: set[int] = set()
    for _event, element in ET.iterparse(stream, events=("end",)):
        if element.tag != "torrent" or element.get("id") is None:
            continue
        forum = element.find("forum")
        torrent = element.find("torrent")
        forum_id = int(forum.get("id") or 0) if forum is not None else 0
        info_hash = (torrent.get("hash") or "") if torrent is not None else ""
        topic_id = int(element.get("id") or 0)
        title = (element.findtext("title") or "").strip()
        # The dump keeps deleted topics too - 40,892 in music. There is no release
        # behind them, yet they appeared in results next to live ones.
        deleted = title.startswith(DELETED)
        if forum_id in forums and info_hash and topic_id not in seen and not deleted:
            seen.add(topic_id)
            # The description is stored with HTML entities ("&#10023; 01 - Song"), and until
            # they are expanded the list marker is not visible. Expanding brings the line
            # to the same form as `norm` of the query: "Simon &amp; Garfunkel" and
            # "Simon & Garfunkel" are found alike.
            content = html.unescape(element.findtext("content") or "")
            content = BB_TAG.sub("", content)
            content = LIST_MARK.sub("", content)
            content = LEAD_DURATION.sub("", content)
            lines = TRACK_LINE.findall(content)[:MAX_TRACK_LINES]
            unixts = element.get("unixts") or ""
            size = element.get("size") or ""
            yield (
                topic_id,
                info_hash.casefold(),
                forum_id,
                int(size) if size.isdigit() else None,
                datetime.fromtimestamp(int(unixts), timezone.utc) if unixts.isdigit() else None,
                title,
                norm(title),
                # The end of a line is not a boundary for word-by-word phrase search: a phrase
                # will occasionally be glued from the tail of one line and the start of the next.
                # Such a miss is caught by file choice by title, as with Prowlarr.
                "\n".join(norm(line) for line in lines),
            )
        element.clear()


def _title_and_size(title: str) -> tuple[str, int | None]:
    found = SIZE_TAIL.search(title)
    if not found:
        return title, None
    amount = float(found.group(1))
    return title[: found.start()].rstrip(), round(amount * SIZE_UNIT[found.group(2).upper()])


def parse_feed(xml: str, forums: set[int]) -> Iterator[tuple[Any, ...]]:
    """Rows for `releases` from the forum Atom feed, only from `forums`."""
    root = ET.fromstring(xml)
    seen: set[int] = set()
    for entry in root.findall(f"{ATOM}entry"):
        title_raw = (entry.findtext(f"{ATOM}title") or "").strip()
        if title_raw.startswith(DELETED):
            continue
        topic_id = 0
        info_hash = ""
        for link in entry.findall(f"{ATOM}link"):
            href = link.get("href") or ""
            if (link.get("rel") or "") == "enclosure":
                found = BTIH.search(href)
                if found:
                    info_hash = found.group(1).casefold()
            else:
                found = TOPIC_IN_LINK.search(href)
                if found:
                    topic_id = int(found.group(1))
        if not topic_id:
            found = TOPIC_IN_ID.search(entry.findtext(f"{ATOM}id") or "")
            if found:
                topic_id = int(found.group(1))
        category = entry.find(f"{ATOM}category")
        term = (category.get("term") if category is not None else "") or ""
        forum_id = int(term[2:]) if term.startswith("f-") and term[2:].isdigit() else 0
        if forum_id not in forums or not info_hash or not topic_id or topic_id in seen:
            continue
        seen.add(topic_id)
        title, size_bytes = _title_and_size(title_raw)
        updated = (entry.findtext(f"{ATOM}updated") or "").strip()
        try:
            when = datetime.fromisoformat(updated) if updated else None
        except ValueError:
            when = None
        yield (
            topic_id,
            info_hash,
            forum_id,
            size_bytes,
            when,
            title,
            norm(title),
            "",
        )


COLUMNS = (
    "topic_id",
    "info_hash",
    "forum_id",
    "size_bytes",
    "registered_at",
    "title",
    "title_norm",
    "tracks_norm",
)


async def load(database_url: str, rows: Iterable[tuple[Any, ...]], batch: int = 20000) -> int:
    """Replace the whole release list. Returns the number loaded."""
    conn = await asyncpg.connect(database_url)
    try:
        await conn.execute("DROP TABLE IF EXISTS releases_load")
        await conn.execute("CREATE TABLE releases_load (LIKE releases INCLUDING DEFAULTS)")
        total = 0
        chunk: list[tuple[Any, ...]] = []
        for row in rows:
            chunk.append(row)
            if len(chunk) >= batch:
                await conn.copy_records_to_table("releases_load", records=chunk, columns=COLUMNS)
                total += len(chunk)
                chunk = []
                logger.info("release index: %d loaded", total)
        if chunk:
            await conn.copy_records_to_table("releases_load", records=chunk, columns=COLUMNS)
            total += len(chunk)
        await conn.execute("ALTER TABLE releases_load ADD PRIMARY KEY (topic_id)")
        # After the PK: otherwise "the topic is not in the dump" would read a million rows for each
        # feed row. The dump is stronger - a matching topic is not carried over.
        await conn.execute(
            "INSERT INTO releases_load ("
            "topic_id, info_hash, forum_id, size_bytes, registered_at, "
            "title, title_norm, tracks_norm, from_feed"
            ") SELECT "
            "topic_id, info_hash, forum_id, size_bytes, registered_at, "
            "title, title_norm, tracks_norm, from_feed "
            "FROM releases o "
            "WHERE o.from_feed "
            "AND NOT EXISTS ("
            "SELECT 1 FROM releases_load n WHERE n.topic_id = o.topic_id)"
        )
        await conn.execute(
            "CREATE INDEX releases_load_title_fts ON releases_load "
            "USING gin (to_tsvector('simple', title_norm))"
        )
        await conn.execute(
            "CREATE INDEX releases_load_tracks_fts ON releases_load "
            "USING gin (to_tsvector('simple', tracks_norm))"
        )
        async with conn.transaction():
            await conn.execute("DROP TABLE releases")
            await conn.execute("ALTER TABLE releases_load RENAME TO releases")
            await conn.execute("ALTER INDEX releases_load_pkey RENAME TO releases_pkey")
            await conn.execute("ALTER INDEX releases_load_title_fts RENAME TO releases_title_fts")
            await conn.execute(
                "ALTER INDEX releases_load_tracks_fts RENAME TO releases_tracks_fts"
            )
        return total
    finally:
        await conn.close()


class TrackerBusy(Exception):
    """FT-116: the tracker said "slow down" — the whole walk stops at once."""

    def __init__(self, retry_after_s: float | None) -> None:
        super().__init__("tracker busy")
        self.retry_after_s = retry_after_s


def _check_busy(response: httpx.Response) -> None:
    if response.status_code in (429, 503):
        retry = response.headers.get("Retry-After")
        try:
            seconds = float(retry) if retry is not None else None
        except ValueError:
            seconds = None
        raise TrackerBusy(seconds)


def fetch_json(client: httpx.Client, path: str) -> dict[str, Any]:
    response = client.get(f"{API_BASE}/{path}")
    _check_busy(response)
    response.raise_for_status()
    return response.json()


def api_client(proxy: str | None, timeout: float = 60.0) -> httpx.Client:
    # From the production server api.rutracker.cc does not answer directly (ConnectTimeout,
    # like MusicBrainz), through the home exit - 200 in 2.5 s.
    return httpx.Client(
        timeout=timeout,
        proxy=proxy or None,
        headers={"User-Agent": "flowtune/1"},
    )


async def refresh_seeders(
    database_url: str,
    client: httpx.Client,
    *,
    pause_s: float = 0.3,
) -> tuple[int, int]:
    """Seeders from `static/pvc/f/<forum>` for all music forums.

    Gently: one forum at a time with a pause; 331 forums - 194 s (measured 19.09).
    A release that is in no forum is closed - it is set to zero, but
    only if all forums were read: otherwise an unread forum would zero out
    something alive. Returns (releases with data, forums with a refusal).
    """
    tree = fetch_json(client, "static/cat_forum_tree")["result"]
    seeders: dict[int, tuple[int, str | None]] = {}
    failed = 0
    for forum in sorted(music_forums(tree)):
        try:
            payload = fetch_json(client, f"static/pvc/f/{forum}")
        except httpx.HTTPStatusError as exc:
            # 404 - a forum without releases (discussions, archives): 41 of 331 such.
            # Counting them as a refusal would mean never closing the dead.
            if exc.response.status_code == 404:
                continue
            failed += 1
            logger.info("release index: forum %d failed: %s", forum, type(exc).__name__)
            continue
        except (httpx.HTTPError, ValueError) as exc:
            failed += 1
            logger.info("release index: forum %d failed: %s", forum, type(exc).__name__)
            continue
        for topic, values in (payload.get("result") or {}).items():
            # Format: [tor_status, seeders, reg_time, size, ..., info_hash, ...]
            if isinstance(values, list) and len(values) > 1 and isinstance(values[1], int):
                info_hash = None
                if len(values) > 7 and isinstance(values[7], str):
                    info_hash = values[7].casefold()
                seeders[int(topic)] = (values[1], info_hash)
        if pause_s:
            # runs in its own thread and event loop (main._refresh_daily_safely, CLI); blocking here pauses only the robot, not the API
            time.sleep(pause_s)  # noqa: ASYNC251
    conn = await asyncpg.connect(database_url)
    try:
        await conn.execute("DROP TABLE IF EXISTS release_seeders_load")
        await conn.execute(
            "CREATE TABLE release_seeders_load (LIKE release_seeders INCLUDING DEFAULTS)"
        )
        await conn.copy_records_to_table(
            "release_seeders_load",
            records=[(topic_id, n, h) for topic_id, (n, h) in seeders.items()],
            columns=("topic_id", "seeders", "info_hash"),
        )
        skip_fresh_feed = ""
        if failed:
            # Unread forum: its releases keep the previous numbers and hash.
            carried = "SELECT topic_id, seeders, checked_at, info_hash FROM release_seeders o"
        else:
            # All forums were read: a release that is in none is closed.
            # A fresh feed row is an exception: the export is built once a day,
            # and a topic after the build would otherwise get a false zero and not play. 48
            # hours, not 24: a topic an hour before the next build would otherwise
            # still fall under zero. No row means "unknown", the score
            # is not touched.
            carried = "SELECT topic_id, 0, now(), NULL FROM releases o"
            skip_fresh_feed = (
                "AND NOT (o.from_feed AND o.registered_at > now() - interval '48 hours')"
            )
        await conn.execute(
            f"INSERT INTO release_seeders_load (topic_id, seeders, checked_at, info_hash) {carried} "
            "WHERE NOT EXISTS "
            "(SELECT 1 FROM release_seeders_load n WHERE n.topic_id = o.topic_id) "
            f"{skip_fresh_feed}"
        )
        await conn.execute("ALTER TABLE release_seeders_load ADD PRIMARY KEY (topic_id)")
        async with conn.transaction():
            await conn.execute("DROP TABLE release_seeders")
            await conn.execute("ALTER TABLE release_seeders_load RENAME TO release_seeders")
            await conn.execute(
                "ALTER INDEX release_seeders_load_pkey RENAME TO release_seeders_pkey"
            )
    finally:
        await conn.close()
    logger.info("release index: seeders for %d releases, %d forums failed", len(seeders), failed)
    return len(seeders), failed


async def refresh_feed(
    database_url: str,
    client: httpx.Client,
    *,
    pause_s: float = 0.3,
) -> tuple[int, int]:
    """Fresh releases from the feed of each music forum.

    An already known topic is not overwritten: the dump has a track list, the feed does not.
    Returns (how many added, forums with a refusal).
    """
    tree = fetch_json(client, "static/cat_forum_tree")["result"]
    forums = music_forums(tree)
    rows: list[tuple[Any, ...]] = []
    failed = 0
    for forum in sorted(forums):
        try:
            # runs in its own thread and event loop (main._refresh_daily_safely, CLI); blocking here pauses only the robot, not the API
            response = client.get(f"https://feed.rutracker.cc/atom/f/{forum}.atom")  # noqa: ASYNC212
            _check_busy(response)
            response.raise_for_status()
            rows.extend(parse_feed(response.text, forums))
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                continue
            failed += 1
            logger.info("release index: forum %d failed: %s", forum, type(exc).__name__)
            continue
        except (httpx.HTTPError, ET.ParseError) as exc:
            failed += 1
            logger.info("release index: forum %d failed: %s", forum, type(exc).__name__)
            continue
        if pause_s:
            time.sleep(pause_s)  # noqa: ASYNC251
    conn = await asyncpg.connect(database_url)
    try:
        added = 0
        if rows:
            before = await conn.fetchval("SELECT COUNT(*) FROM releases")
            await conn.executemany(
                "INSERT INTO releases ("
                "topic_id, info_hash, forum_id, size_bytes, registered_at, "
                "title, title_norm, tracks_norm, from_feed"
                ") VALUES ($1, $2, $3, $4, $5, $6, $7, $8, true) "
                "ON CONFLICT (topic_id) DO NOTHING",
                rows,
            )
            added = await conn.fetchval("SELECT COUNT(*) FROM releases") - before
    finally:
        await conn.close()
    logger.info("release index: feed %d releases, %d forums failed", added, failed)
    return added, failed


async def refresh_daily(
    database_url: str,
    client: httpx.Client,
    *,
    pause_s: float = 0.3,
) -> tuple[int, int]:
    """Feed, then seeders: a new topic immediately gets a seeder count.

    A feed refusal does not cancel seeders - otherwise a day without numbers because of the feed.
    """
    try:
        await refresh_feed(database_url, client, pause_s=pause_s)
    except TrackerBusy:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.info("release index: feed failed: %s", type(exc).__name__)
    return await refresh_seeders(database_url, client, pause_s=pause_s)


async def seeders_age_s(database_url: str) -> float | None:
    """How many seconds ago the seeders were updated; None - the list is empty."""
    conn = await asyncpg.connect(database_url)
    try:
        row = await conn.fetchrow(
            "SELECT EXISTS (SELECT 1 FROM releases) AS any, "
            "(SELECT EXTRACT(EPOCH FROM now() - max(checked_at)) FROM release_seeders) AS age"
        )
    finally:
        await conn.close()
    if not row["any"]:
        return None
    return float(row["age"]) if row["age"] is not None else float("inf")


# First the artist's releases, then the song among them. The other way round the track list
# index returns thousands of releases where the song words just occur
# ("light", "my", "fire" - 5939), and the phrase is rechecked in each: measured on the
# full dump - 3.1 s against 84 ms in this order.
SEARCH_SQL = """
WITH artist AS MATERIALIZED (
    SELECT topic_id, info_hash, forum_id, title, title_norm, tracks_norm, size_bytes
    FROM releases
    WHERE to_tsvector('simple', title_norm) @@ phraseto_tsquery('simple', $1)
)
SELECT a.topic_id,
       -- Свежий хеш из суточной выгрузки, если робот его уже видел. Писать
       -- его в `releases` нельзя: это UPDATE миллиона строк во все индексы,
       -- включая треклисты.
       COALESCE(s.info_hash, a.info_hash) AS info_hash,
       forum_id, title, size_bytes, s.seeders,
       to_tsvector('simple', title_norm) @@ phraseto_tsquery('simple', $2) AS in_title
FROM artist a
LEFT JOIN release_seeders s ON s.topic_id = a.topic_id
WHERE (to_tsvector('simple', title_norm) @@ phraseto_tsquery('simple', $2)
       OR to_tsvector('simple', tracks_norm) @@ phraseto_tsquery('simple', $2))
  AND title_norm !~ $4
ORDER BY in_title DESC, s.seeders DESC NULLS LAST, size_bytes ASC NULLS LAST
LIMIT $3
"""


async def search(database_url: str, artist: str, title: str, limit: int = SEARCH_LIMIT) -> list:
    """Releases where the artist is in the title and the song is in the title or the track list."""
    conn = await asyncpg.connect(database_url)
    try:
        return await conn.fetch(SEARCH_SQL, first_artist(artist), norm(title), limit, UNPLAYABLE)
    finally:
        await conn.close()


class ReleaseIndexAdapter:
    """Candidates from our own release list, before the live indexer.

    The answer has the same fields as Torznab: they are checked the same way afterwards (the artist
    threshold, file choice by title, file tags). A release without
    seeders arrives with `seeders=0`, and `score_candidate` lowers it below the
    threshold - as with Torznab.
    """

    name = "release_index"
    live = False  # our own database, not the internet: tests do not turn this off

    def __init__(self, database_url: str) -> None:
        self.database_url = database_url

    def discover(self, track: dict[str, Any]) -> list[dict[str, Any]]:
        artist = str(track.get("artist") or "")
        title = str(track.get("title") or "")
        if not norm(artist) or not norm(title):
            return []
        try:
            rows = asyncio.run(search(self.database_url, artist, title))
        except Exception as exc:  # noqa: BLE001
            # Our own database is unavailable - Prowlarr remains, Play does not fail.
            logger.info("release index failed: %s", type(exc).__name__)
            return []
        return [
            {
                "adapter": self.name,
                "title": row["title"],
                "artist": "",
                "file_path": row["title"],
                "info_hash": row["info_hash"],
                "file_index": 0,
                "size": row["size_bytes"],
                "codec_hint": None,
                "duration_ms": None,
                "duration_hint": None,
                "tags": {},
                "track_id": None,
                "source_locator": magnet_for(row["info_hash"]),
                "seeders": row["seeders"],
                "analog": row["forum_id"] in ANALOG_FORUMS,
            }
            for row in rows
        ]


def main(argv: list[str]) -> int:
    """`load [file|-]` - the dump into the database (xz, `-` - from stdin); `seeders` - seeders; `feed` - fresh releases from the feed."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    database_url = own_schema_url(os.environ["DATABASE_URL"])
    proxy = os.environ.get("RELEASE_INDEX_PROXY") or None
    command = argv[0] if argv else ""
    if command == "load":
        source = argv[1] if len(argv) > 1 else "-"
        with api_client(proxy) as client:
            forums = music_forums(fetch_json(client, "static/cat_forum_tree")["result"])
        raw = sys.stdin.buffer if source == "-" else open(source, "rb")
        with lzma.open(raw) as stream:
            total = asyncio.run(load(database_url, parse_dump(stream, forums)))
        print(json.dumps({"loaded": total, "forums": len(forums)}))
        return 0
    if command == "seeders":
        with api_client(proxy) as client:
            known, failed = asyncio.run(refresh_seeders(database_url, client))
        print(json.dumps({"releases": known, "forums_failed": failed}))
        return 0 if not failed else 1
    if command == "feed":
        with api_client(proxy) as client:
            added, failed = asyncio.run(refresh_feed(database_url, client))
        print(json.dumps({"added": added, "forums_failed": failed}))
        return 0 if not failed else 1
    print(main.__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
