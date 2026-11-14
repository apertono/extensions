from __future__ import annotations

import json
import re
from typing import Any

from bittorrent_ext import classical
from bittorrent_ext.canonical import normalize_text

CONFIDENCE_THRESHOLD = 0.75
# What can be a song at all. Everything else in a release is covers, logs,
# .cue, SACD images and concert videos.
AUDIO_SUFFIXES = (
    ".mp3",
    ".flac",
    ".m4a",
    ".aac",
    ".ogg",
    ".opus",
    ".wav",
    ".ape",
    ".wv",
    ".alac",
)
# Of these the phone plays only the following: ExoPlayer without extra decoders
# opens neither APE nor WavPack. The tracker has many such releases, and the server
# used to issue a token for them: the song failed with "Failed - retry" after
# buffering, and by the server's reply it looked like success.
PLAYABLE_SUFFIXES = (".mp3", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wav")
# Larger than that is not one song but a whole disc. A ten-minute 24/96 FLAC track
# fits in about 180 MB, while an album in one file weighs 300-500 MB.
SINGLE_TRACK_MAX_BYTES = 200_000_000
# Exactly enough that a perfect match with no seeds (1.0) falls
# below the threshold and gets no token.
DEAD_SWARM_FACTOR = 0.5
BLACKLIST = ("live", "cover", "karaoke", "instrumental", "demo", "remix")
_CONCERT_MARKERS = ("concert", "tour")
_TOUR_WITH_YEAR = re.compile(r"\b(?:tour\s+\d{4}|\d{4}\s+(?:world\s+)?tour)\b")
# Media in the release title: [7"] [24/96] ... Stumblin' In, [LP], Vinyl Rip.
_ANALOG_TITLE = re.compile(r"\[\s*(?:lp|(?:7|10|12)\s*(?:\"|''|”|inch))\s*\]|\bvinyl|\bвинил", re.IGNORECASE)
# Hi-res in the release title: "FLAC 24bit/192kHz", "[HiRes]", "24 bit / 96 kHz",
# "88.2 kHz". A number without `kHz` is not a sign: the year "1996" and "Top 96
# Hits" are not a frequency, and "320 kbps" and "lossless" have nothing to do with quality.
# 44.1/48 kHz alone is ordinary CD quality, a sign only paired with 24
# bit ("24/48", "24bit/48kHz" - the branches above).
_HIRES_TITLE = re.compile(
    r"\bhi[-\s]?res\b"
    r"|\b24\s*-?\s*bit\b"
    r"|\b24\s*[-/]\s*(?:44|48|88|96|176|192)(?:[.,]\d)?\b"
    r"|\b(?:88|96|176|192)(?:[.,]\d)?\s*-?\s*khz\b",
    re.IGNORECASE,
)
# For a file name inside a release the list is wider: "Creep (Acoustic)", "Breathe
# (Reprise)" and "One More Time Mix" are shorter than the real recording and used to win
# over it by size.
DERIVATIVE_FILE_WORDS = (
    *BLACKLIST,
    "acoustic",
    "reprise",
    "rehearsal",
    "unplugged",
    "edit",
    "mix",
)
SEARCH_STOPWORDS_RAW = (
    "the",
    "a",
    "an",
    "song",
    "track",
    "mp3",
    "песня",
    "песню",
    "трек",
)
_FEAT = re.compile(r"\b(feat|ft|featuring)\b.*$", re.IGNORECASE)
_CYR_TO_LAT = str.maketrans(
    {
        "а": "a",
        "б": "b",
        "в": "v",
        "г": "g",
        "д": "d",
        "е": "e",
        "ё": "e",
        "ж": "zh",
        "з": "z",
        "и": "i",
        "й": "y",
        "к": "k",
        "л": "l",
        "м": "m",
        "н": "n",
        "о": "o",
        "п": "p",
        "р": "r",
        "с": "s",
        "т": "t",
        "у": "u",
        "ф": "f",
        "х": "h",
        "ц": "ts",
        "ч": "ch",
        "ш": "sh",
        "щ": "sch",
        "ъ": "",
        "ы": "y",
        "ь": "",
        "э": "e",
        "ю": "yu",
        "я": "ya",
    }
)


def fold_query(value: str) -> str:
    text = normalize_text(_FEAT.sub("", value))
    return text.translate(_CYR_TO_LAT)


SEARCH_STOPWORDS = frozenset(fold_query(word) for word in SEARCH_STOPWORDS_RAW)


def _tokens(value: str) -> set[str]:
    return {token for token in fold_query(value).split() if token}


def _jaccard(left: set[str], right: set[str]) -> float:
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def _containment(wanted: set[str], blob: set[str]) -> float:
    """What share of the wanted words was found. Extra candidate words are not penalised."""
    if not wanted:
        return 0.0
    return len(wanted & blob) / len(wanted)


def _requested_blacklist(requested: str) -> set[str]:
    tokens = _tokens(requested)
    return {word for word in (*BLACKLIST, *_CONCERT_MARKERS) if word in tokens}


def _own_words(track: dict[str, Any]) -> set[str]:
    """Version markers that are part of the song or artist name.

    'Live and Let Die', the band Live, 'Cover Me' - there the word is not a version
    mark but part of the name. Any release with it used to get 0.05, and such
    songs never played.
    """
    own = _tokens(f"{track.get('artist', '')} {track.get('title', '')}")
    return {word for word in (*BLACKLIST, *_CONCERT_MARKERS) if word in own}


# Genre and media in brackets before the artist: "(Thrash Metal) [CD] Metallica - ...".
_LEADING_TAGS = re.compile(r"^(?:\s*[\(\[][^\)\]]*[\)\]])+\s*")
_RELEASE_SEP = re.compile(r"\s+[-–—]\s+")


def _release_artist_credit(artist: str, release_title: str) -> float:
    """How far the release artist is the one that was asked for.

    A release title is built as 'Artist - Album - year, format'. The artist used to be
    searched for in the whole title, and 'Apocalyptica - Plays Metallica by
    Four Cellos' passed the threshold for Metallica: a cello cover played instead of
    'Enter Sandman' on FLAC. Now only the part before the first dash is looked at.
    Without a dash the artist cannot be told from the title - then we trust it only if the
    title starts with it.
    """
    wanted = {token for token in _tokens(artist) if token not in SEARCH_STOPWORDS}
    if not wanted:
        return 0.0
    head = _LEADING_TAGS.sub("", release_title)
    parts = _RELEASE_SEP.split(head, maxsplit=1)
    if len(parts) == 2:
        credited = {token for token in _tokens(parts[0]) if token not in SEARCH_STOPWORDS}
        return _containment(wanted, credited)
    words = [token for token in fold_query(head).split() if token not in SEARCH_STOPWORDS]
    ordered = [token for token in fold_query(artist).split() if token not in SEARCH_STOPWORDS]
    return 1.0 if ordered and words[: len(ordered)] == ordered else 0.0


def _candidate_text(candidate: dict[str, Any]) -> str:
    tags = candidate.get("tags") or {}
    parts = [
        str(candidate.get("title") or ""),
        str(candidate.get("artist") or ""),
        str(candidate.get("file_path") or ""),
        str(tags.get("title") or ""),
        str(tags.get("artist") or ""),
    ]
    return " ".join(parts)


def _duration_score(track_ms: int, candidate_ms: int | None) -> float:
    # Unknown on either side - the score is neutral. A song from our own release list
    # has no duration (there is nowhere to get it), and without this line such a song
    # would count as diverging in length from any candidate that names its own
    # duration: 0.25 of the score was lost for nothing.
    if candidate_ms is None or not track_ms:
        return 0.6
    delta = abs(int(track_ms) - int(candidate_ms))
    if delta <= 3000:
        return 1.0
    if delta <= 15000:
        return 0.45
    return 0.0


def score_candidate(
    track: dict[str, Any],
    candidate: dict[str, Any],
    requested: str = "",
) -> float:
    allowed = _requested_blacklist(requested)
    tolerated = allowed | _own_words(track)
    blob_tokens = _tokens(_candidate_text(candidate))
    if _version_marked(blob_tokens, tolerated, _candidate_text(candidate)):
        return 0.05
    track_tokens = _tokens(f"{track.get('artist', '')} {track.get('title', '')}")
    name_score = _jaccard(track_tokens, blob_tokens - (set(BLACKLIST) - tolerated))
    if candidate.get("source_locator"):
        # A live tracker publishes releases, not songs. In the title
        # "Metallica - Metallica (2021 Remastered Deluxe Box Set)" the words
        # "Enter Sandman" are absent altogether: the word match came out 0.07, and
        # no real source passed the threshold - on live sources
        # playback always answered "unresolved".
        #
        # So a release that names the whole artist is considered suitable.
        # The guarantee "the wrong song does not play" does not vanish, it moves
        # to where it can be checked on the merits: the needed file inside
        # the release is looked up by `choose_audio_file` by title, and the match is
        # confirmed by the tags of the file itself (`tags_contradict`). We no longer
        # trust the release title - but we do not demand the impossible of it either.
        #
        # The `source_locator` condition is not decoration: it exactly
        # separates candidates whose file will be checked by tags from
        # fixture files on disk, where there is no such check and the only
        # protection is the title match.
        #
        # The artist is looked for not in the whole title but where a release has
        # the artist - see `_release_artist_credit`: otherwise a tribute album
        # "X Plays Metallica" counted as a release by Metallica itself.
        name_score = max(
            name_score,
            0.9
            * _release_artist_credit(
                str(track.get("artist") or ""), str(candidate.get("title") or "")
            ),
        )
    duration = candidate.get("duration_ms", candidate.get("duration_hint"))
    duration_score = _duration_score(int(track.get("duration_ms") or 0), duration)
    bonus = 0.15 if allowed and allowed <= blob_tokens else 0.0
    if allowed and not (allowed & blob_tokens):
        bonus = -0.2
    score = min(1.0, max(0.0, 0.75 * name_score + 0.25 * duration_score + bonus))
    # A release without seeds will not play, however exactly it matches by title.
    # Such a candidate must not get a token: the user would see an endless
    # "buffering" instead of an honest refusal. Fixture candidates have no such field,
    # and this does not affect them.
    seeders = candidate.get("seeders")
    if isinstance(seeders, int) and seeders <= 0:
        score *= DEAD_SWARM_FACTOR
    return round(score, 4)


def analog(candidate: dict[str, Any]) -> bool:
    """A digitised record or cassette: needle, crackle and hiss are audible in the recording.

    Valuable where there is no digital edition, but when choosing it comes after digital -
    otherwise the "best quality" 24/96 meant the surface noise of a 1978 vinyl.
    """
    return bool(candidate.get("analog")) or bool(_ANALOG_TITLE.search(str(candidate.get("title") or "")))


def hires(candidate: dict[str, Any]) -> bool:
    """A hi-res release (24 bit, 88-192 kHz): the same sound in a heavier file.

    Such a file is 3-6 times larger than an ordinary FLAC of the same song, starts
    slower over the network and more often turns out to be exotic. When choosing it comes after
    an ordinary release, but is not thrown out: if there is no other, it
    plays (see the sorting in `resolver.py`).
    """
    return bool(_HIRES_TITLE.search(str(candidate.get("title") or "")))


def _version_marked(tokens: set[str], tolerated: set[str], text: str = "") -> bool:
    for word in BLACKLIST:
        if word in tolerated or not (word in tokens or _plural(word) in tokens):
            continue
        # "Discography [Studio + Live]" is not a concert release but all albums at once,
        # studio ones too. A live version inside is cut off by choosing the file by name.
        if word == "live" and "studio" in tokens:
            continue
        return True
    if "concert" in tokens and "concert" not in tolerated:
        return True
    tour_with_year = bool(_TOUR_WITH_YEAR.search(fold_query(text.replace("_", " "))))
    return tour_with_year and "tour" not in tolerated


def other_version_release(track: dict[str, Any], title: str) -> bool:
    """The release title promises the wrong version - the same rules as for search."""
    return _version_marked(_tokens(title), _own_words(track), title)


def _plural(word: str) -> str:
    """'Remixes', 'Covers', 'Demos' - the same sign of the wrong version.

    The release 'Metallica - Enter Sandman (Dirty Funker Remixes)' used to pass the
    threshold: the list had only 'remix', and memory pinned the remix to the song.
    'Live' in the plural is not taken: 'Nine Lives' is a studio album.
    """
    if word == "live":
        return word
    return word + ("es" if word.endswith("x") else "s")


def tags_contradict(track: dict[str, Any], tags: dict[str, str], name: str = "") -> bool:
    """The tags of the file itself name a different song.

    The comparison goes field by field. A common bag of words will not do here:
    inside an album torrent a foreign track matches by artist almost
    fully, and that is exactly what must be caught - while by title it has no
    common word with the needed track.

    The threshold is deliberately coarse: one common word is enough. 'Duality (Live)'
    against 'Duality' is not a contradiction, versions are weeded out by
    ranking, not by this check. An empty tag means nothing: a file without
    tags has nothing to check against, and it cannot be declared foreign.
    """
    for field in ("title", "artist"):
        value = str(tags.get(field) or "")
        if not value:
            continue
        wanted = _tokens(str(track.get(field) or ""))
        actual = _tokens(value)
        if wanted and actual and (
            not (wanted & actual) or (field == "artist" and classical.weak_artist_overlap(track, value))
        ):
            if field == "artist" and _artist_excused(track, tags, name):
                continue
            return True
    return False


def _artist_excused(track: dict[str, Any], tags: dict[str, str], name: str) -> bool:
    """The artist in the tag is not the one, but it is the same classical work (`classical.artist_excused`)."""
    return classical.artist_excused(track, tags, name)


def pick_best(
    track: dict[str, Any],
    candidates: list[dict[str, Any]],
    requested: str = "",
) -> dict[str, Any] | None:
    ranked = sorted(
        candidates,
        key=lambda item: score_candidate(track, item, requested=requested),
        reverse=True,
    )
    if not ranked:
        return None
    best = ranked[0]
    if score_candidate(track, best, requested=requested) < CONFIDENCE_THRESHOLD:
        return None
    return best


def _folder(name: str) -> str:
    return name.rsplit("/", 1)[0] if "/" in name else ""


def _stem_tokens(name: str) -> list[str]:
    """Words of the file name without folders and extension."""
    base = name.rsplit("/", 1)[-1]
    if "." in base:
        base = base.rsplit(".", 1)[0]
    # normalize_text counts the underscore as a letter: "Enter_Sandman" would be
    # one word and would not be found by title.
    return fold_query(base.replace("_", " ")).split()


def _disc_images(files: list[dict[str, Any]], audio: list[dict[str, Any]]) -> set[int]:
    """Indexes of audio files that are in fact whole discs.

    Two signs. A file larger than one song (`SINGLE_TRACK_MAX_BYTES`). Or its
    folder holds a .cue and there are no more audio files than .cue files: this is what
    "image+.cue" looks like - the most common kind of FLAC on RuTracker. Such an image used to
    pass the "one audio file" rule, and instead of the needed song the first
    track of the album played. "tracks+.cue" - a dozen tracks and one .cue per folder - does not
    match the sign: there each song lies in a separate file.
    """
    cues: dict[str, int] = {}
    for item in files:
        name = str(item.get("name") or "")
        if name.lower().endswith(".cue"):
            cues[_folder(name)] = cues.get(_folder(name), 0) + 1
    per_folder: dict[str, int] = {}
    for item in audio:
        folder = _folder(str(item.get("name") or ""))
        per_folder[folder] = per_folder.get(folder, 0) + 1
    images: set[int] = set()
    for item in audio:
        folder = _folder(str(item.get("name") or ""))
        too_big = int(item.get("length") or 0) > SINGLE_TRACK_MAX_BYTES
        with_cue = cues.get(folder, 0) > 0 and per_folder[folder] <= cues[folder]
        if too_big or with_cue:
            images.add(int(item["index"]))
    return images


def _title_words(track: dict[str, Any]) -> set[str]:
    return {
        token
        for token in fold_query(str(track.get("title") or "")).split()
        if token and token not in SEARCH_STOPWORDS
    }


def choose_audio_file(
    files: list[dict[str, Any]], track: dict[str, Any], *, strict: bool = False
) -> int | None:
    """Which release file to play - or a refusal if there is nothing to play.

    Trackers hold releases, not songs. Measurements on six live releases of
    "Metallica - Black Album": one has 194 files, a track each, another has three .flac
    whole discs, a third has an `.iso` SACD image altogether. File number zero was always taken before -
    in an album that is the first track, in an image a picture, and the person
    heard not what they asked for, or heard nothing.

    Rules.
    1. Only audio files that the phone can play count
       (`PLAYABLE_SUFFIXES`): ExoPlayer does not open APE and WavPack.
    2. Whole-disc images are never taken (`_disc_images`): one
       song cannot be pulled out of an image, and the first album track would play.
    3. Of the rest, the file whose name has all the title words is taken.
       Among them, those promising the wrong version are cut off first - demo, live, cover,
       acoustic, reprise, mix and others (`DERIVATIVE_FILE_WORDS`), if the person
       did not ask for one. Then the name with the fewest extra words wins:
       "04 - One.flac" against "One More Time Mix", "Creep" against "Creep
       (Acoustic)". And only then the smaller size.

       The order is exactly this, and it is not decoration. In the live release "Metallica -
       Enter Sandman" `01 - Enter Sandman.flac` and
       `04 - Enter Sandman (Demo).flac` lie side by side. The demo is shorter, so "the smallest"
       chose it: the phone played a draft instead of the song, and by the server's reply
       it looked like success. Size tells a track from a disc image, but
       does not tell a song from its draft - for that the name is needed.
    4. No file with the title, but the release has only one audio file and it is the size
       of a song - take it: this is how the legal fixture (`legal.mp3`) lies, and single releases
       look the same. A foreign song here is caught by the tags of the chosen
       file (`tags_contradict`), and they are now read from FLAC too.

    `strict` - only a file with the song title and not another version: this is how
    a release is checked from which the same artist already played - the
    song may not be in it.

    Indexes are counted over the whole list, including padding files: rqbit numbers
    files exactly so, and a shift would mean reading a foreign file.
    """
    audio = [
        item
        for item in files
        if str(item.get("name") or "").lower().endswith(AUDIO_SUFFIXES)
    ]
    playable = [
        item
        for item in audio
        if str(item.get("name") or "").lower().endswith(PLAYABLE_SUFFIXES)
    ]
    images = _disc_images(files, playable)
    tracks = [item for item in playable if int(item["index"]) not in images]
    if not tracks:
        return None
    wanted = _title_words(track)
    artist = set(fold_query(str(track.get("artist") or "")).split())
    unwanted = tuple(word for word in DERIVATIVE_FILE_WORDS if word not in wanted)
    best: tuple[int, int, int, int] | None = None
    for item in tracks:
        name = str(item.get("name") or "")
        stem = _stem_tokens(name)
        if not wanted or not wanted <= set(stem):
            continue
        path_words = set(fold_query(name.replace("_", " ")).split())
        derivative = 1 if any(word in path_words for word in unwanted) else 0
        extras = len(
            {token for token in stem if not token.isdigit()} - wanted - artist - SEARCH_STOPWORDS
        )
        candidate = (derivative, extras, int(item.get("length") or 0), int(item["index"]))
        if best is None or candidate < best:
            best = candidate
    if strict:
        return best[3] if best is not None and best[0] == 0 else None
    if best is not None:
        return best[3]
    if len(audio) == 1 and len(tracks) == 1:
        return int(tracks[0]["index"])
    # Part of a classical work: the file is "02 - II. Adagio", and the work is in the folder.
    title = str(track.get("title") or "")
    parts = [
        int(item["index"])
        for item in tracks
        if classical.file_matches(title, str(item.get("name") or ""), str(track.get("artist") or ""))
    ]
    return parts[0] if len(parts) == 1 else None


def other_version(files: list[dict[str, Any]], index: int, track: dict[str, Any]) -> bool:
    """The chosen file name promises the wrong version: remix, live, demo and others.

    Such a file may play if there is no other, but it must not be remembered for the song -
    otherwise a remix would become "this song" forever.
    """
    wanted = _title_words(track)
    unwanted = [word for word in DERIVATIVE_FILE_WORDS if word not in wanted]
    for item in files:
        if int(item["index"]) == index:
            # The file and its folder: "Live/01 - One.flac" is a concert, and the top
            # directory "Discography [Studio + Live]" is all albums at once.
            near = "/".join(str(item.get("name") or "").split("/")[-2:])
            words = set(fold_query(near.replace("_", " ")).split())
            return _version_marked(words, _own_words(track), near) or any(
                word in words or _plural(word) in words for word in unwanted
            )
    return False


def why_no_audio_file(files: list[dict[str, Any]], track: dict[str, Any]) -> str:
    """Why `choose_audio_file` refused - for a log line, without file names.

    A file name names the song, and the song is what the person searched for: it does not
    go into the log for the same reason as the query text. The reason is only the kind.
    """
    audio = [
        str(item.get("name") or "")
        for item in files
        if str(item.get("name") or "").lower().endswith(AUDIO_SUFFIXES)
    ]
    if not audio:
        return "no audio files"
    playable = [
        item
        for item in files
        if str(item.get("name") or "").lower().endswith(PLAYABLE_SUFFIXES)
    ]
    if not playable:
        kinds = sorted({name.rsplit(".", 1)[-1].lower() for name in audio})
        return "only formats the phone cannot play: " + ",".join(kinds)
    if len(_disc_images(files, playable)) == len(playable):
        return "only whole-disc images"
    return f"no file named after the song among {len(playable)} audio files"


def contains_edition_name(text: str, name: str) -> bool:
    """Return True if edition name appears as a delimited token in text."""
    if not text or not name:
        return False
    pattern = r"(?i)(?:^|[\s/\\_()\[\].,\-])" + re.escape(name) + r"(?:$|[\s/\\_()\[\].,\-])"
    return bool(re.search(pattern, text))


def check_file_edition_contradiction(
    file_item: dict[str, Any],
    track: dict[str, Any],
    known_editions: dict[str, str],
    requested_version: str = "studio",
) -> bool:
    """Return True if known edition kind disagrees with path, tags, or requested version."""
    kinds_by_source: dict[str, set[str]] = {"edition": set(), "tags": set(), "path": set()}

    file_ed = str(file_item.get("edition") or "").strip()
    if file_ed:
        for ed_name, ed_kind in known_editions.items():
            if contains_edition_name(file_ed, ed_name):
                kinds_by_source["edition"].add(ed_kind)

    raw_tags = file_item.get("tags")
    tags = json.loads(raw_tags) if isinstance(raw_tags, str) else raw_tags
    if isinstance(tags, dict):
        for field in ("album", "title"):
            val = str(tags.get(field) or "").strip()
            if val:
                for ed_name, ed_kind in known_editions.items():
                    if contains_edition_name(val, ed_name):
                        kinds_by_source["tags"].add(ed_kind)

    path = str(file_item.get("path") or "").strip()
    for ed_name, ed_kind in known_editions.items():
        if contains_edition_name(path, ed_name):
            kinds_by_source["path"].add(ed_kind)

    if requested_version == "studio":
        own = _own_words(track)
        unwanted = tuple(word for word in DERIVATIVE_FILE_WORDS if word not in own)
        for word in unwanted:
            if contains_edition_name(path, word):
                kinds_by_source["path"].add(word)

    all_kinds = kinds_by_source["edition"] | kinds_by_source["tags"] | kinds_by_source["path"]
    contradiction = len(all_kinds) > 1 or any(k != requested_version for k in all_kinds)
    return contradiction


def pick_edition_candidate(
    track: dict[str, Any],
    files: list[dict[str, Any]],
    known_editions: dict[str, str],
    requested_edition: str = "",
    requested_version: str = "studio",
) -> dict[str, Any] | None:
    """Select the best file candidate matching requested edition and version.

    Rejects files with contradicting tags, contradicting edition kind in path/tags,
    or artist mismatch. Does not treat smaller file size as evidence of studio original.
    """
    valid_candidates: list[dict[str, Any]] = []

    for file_item in files:
        raw_tags = file_item.get("tags")
        if isinstance(raw_tags, str):
            try:
                tags = json.loads(raw_tags)
            except Exception:
                tags = None
        elif isinstance(raw_tags, dict):
            tags = raw_tags
        else:
            tags = None

        if tags is not None and tags_contradict(track, tags):
            continue

        size = int(file_item.get("size") or 0)
        if check_file_edition_contradiction(
            file_item, track, known_editions, requested_version
        ):
            continue

        has_known_tags = bool(tags and tags.get("title") and tags.get("artist"))
        identity = has_known_tags
        fingerprint = file_item.get("fingerprint") if identity else None

        file_ed = str(file_item.get("edition") or "").strip()
        edition_matches = bool(
            requested_edition and file_ed and contains_edition_name(file_ed, requested_edition)
        )

        title_tokens = _title_words(track)
        path = str(file_item.get("path") or "")
        stem = set(_stem_tokens(path))
        title_overlap = len(title_tokens & stem)

        valid_candidates.append(
            {
                "path": path,
                "version": requested_version,
                "fingerprint": fingerprint,
                "identity": identity,
                "accepted": True,
                "size": size,
                "edition_matches": 1 if edition_matches else 0,
                "identity_score": 1 if identity else 0,
                "title_overlap": title_overlap,
            }
        )

    if not valid_candidates:
        return None

    valid_candidates.sort(
        key=lambda c: (
            -c["identity_score"],
            -c["edition_matches"],
            -c["title_overlap"],
            c["path"],
        ),
    )
    return valid_candidates[0]

