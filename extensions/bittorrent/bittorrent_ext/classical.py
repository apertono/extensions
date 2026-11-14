"""Parts of classical works: catalog names against file names and file tags (FT-869).

A catalog names a movement as one phrase ("Piano Concerto No. 2 in C minor, Op. 18: II. Adagio
sostenuto"). A release names the file after the movement only ("02 - II. Adagio sostenuto.flac")
and keeps the work in the folder. Titles that do not look classical are never touched here.
"""

from __future__ import annotations

import re

from bittorrent_ext.canonical import normalize_text

_ROMAN = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6, "VII": 7, "VIII": 8, "IX": 9, "X": 10}
_NUMBER_WORDS = {n: f"partnumber{'x' * n}" for n in range(1, 11)}
_PART_NUMBER_TOKENS = {word: n for n, word in _NUMBER_WORDS.items()}
# Upper-case roman numeral followed by a dot: the movement marker, not "I" the pronoun or "C" the key.
_ROMAN_PART = re.compile(r"(?<![A-Za-z0-9])(IX|IV|VIII|VII|VI|V|III|II|I|X)\.(?=\s|$)")
_LETTER_DIGIT = re.compile(r"(?<=[a-z])(?=\d)|(?<=\d)(?=[a-z])")
_ALIASES = {"nr": "no", "num": "no", "opus": "op", "kk": "k", "kv": "k"}
_CATALOG = re.compile(
    r"\b(?:op|opus|bwv|wab|rv|kk|kv|hob|th|buxwv|wwv|sz|hwv|wq|trv)\b\.?\s*\d",
    re.IGNORECASE,
)
# A lone letter ("D 3", "L 12", "K 5") names a catalog only next to a form word.
_LETTER_CATALOG = re.compile(r"\b[a-z]\b\.?\s*\d", re.IGNORECASE)
_NUMBERED = re.compile(r"\bn[or]?\b\.?\s*\d", re.IGNORECASE)
FORM_WORDS = frozenset(
    (
        "concerto", "symphony", "sonata", "suite", "quartet", "quintet", "trio", "partita", "prelude",
        "fugue", "etude", "nocturne", "rhapsody", "waltz", "mass", "requiem", "cantata", "overture",
        "variations", "rondo", "serenade", "sinfonia", "symphonie", "sonatina", "impromptu", "mazurka",
        "polonaise", "ballade", "scherzo", "toccata", "invention",
    )
)


def _tokens(text: str) -> list[str]:
    marked = _ROMAN_PART.sub(lambda m: f" {_NUMBER_WORDS[_ROMAN[m.group(1)]]} ", text)
    folded = normalize_text(marked.replace("_", " "))
    split = _LETTER_DIGIT.sub(" ", folded)
    return [_ALIASES.get(token, token) for token in split.split()]


def tokens(text: str) -> set[str]:
    return set(_tokens(text))


def part_numbers(text: str) -> set[int]:
    """Movement numbers marked with a roman numeral and a dot."""
    return {_PART_NUMBER_TOKENS[token] for token in _tokens(text) if token in _PART_NUMBER_TOKENS}


def split_title(title: str) -> tuple[str, str]:
    """`(work, movement)`; the movement is empty when the title has no colon tail."""
    head, sep, tail = title.rpartition(":")
    if not sep or not head.strip() or not tail.strip():
        return title, ""
    return head, tail


def is_classical(title: str) -> bool:
    if _CATALOG.search(title):
        return True
    if not tokens(title) & FORM_WORDS:
        return False
    return bool(_NUMBERED.search(title) or _LETTER_CATALOG.search(title))


def has_catalog_number(title: str) -> bool:
    """An opus or catalog number names the work by itself; form and number alone do not."""
    return bool(_CATALOG.search(title) or (_LETTER_CATALOG.search(title) and tokens(title) & FORM_WORDS))


_SUFFIXES = frozenset({"ii", "iii", "iv", "jr", "sr", "junior", "senior"})
_TRACK_NUMBER = re.compile(r"^\s*\d{1,3}\s*(?:[-._)]\s*|\s+)")
_PARENS = re.compile(r"[(\[]([^)\]]*)[)\]]")
_PLAIN_PARENS = frozenset(
    {"remastered", "remaster", "digital", "live", "version", "edition", "hd", "flac", "stereo", "mono", "mix"}
)


def surname(artist: str) -> str:
    """The last significant word of the catalog artist: the composer's family name."""
    words = [t for t in _tokens(artist) if not t.isdigit() and t not in _SUFFIXES]
    return words[-1] if words else ""


def _strip_track_number(stem: str) -> str:
    return _TRACK_NUMBER.sub("", stem, count=1)


def _names_another_person(title: str, artist: str, name: str) -> bool:
    """A bracket in the file name holds words that are neither the title nor the composer."""
    known = tokens(title) | tokens(artist) | _PLAIN_PARENS
    for group in _PARENS.findall(_stem(name)):
        words = tokens(group)
        if words and not any(t.isdigit() for t in words) and words - known:
            return True
    return False


def _composer_in_path(artist: str, name: str) -> bool:
    family = surname(artist)
    return bool(family) and family in tokens(name)


def work_key(title: str) -> set[str]:
    """Form words and every number of the work: what a folder or a file name has to repeat."""
    head, _ = split_title(title)
    found = tokens(head)
    return {token for token in found if token.isdigit() or token in FORM_WORDS}


def _movement_words(tail: str) -> set[str]:
    return {token for token in tokens(tail) if token not in _PART_NUMBER_TOKENS}


def _stem(name: str) -> str:
    base = name.rsplit("/", 1)[-1]
    return base.rsplit(".", 1)[0] if "." in base else base


def file_matches(title: str, name: str, artist: str = "") -> bool:
    """The file named `name` (path inside the release) is this classical title.

    Whole-work titles need the work key in the file name itself and no movement marker there.
    Movement titles need the movement words in the file name and the work key in the path; a
    movement number, when the file marks one, must be the same. A work without an opus or
    catalog number also needs the composer in the path, and a bracket naming anyone else
    refuses the file. The file name may carry no words beyond the title (exact match).
    """
    if not is_classical(title):
        return False
    key = work_key(title)
    if not any(token.isdigit() for token in key):
        return False
    if not has_catalog_number(title) and not _composer_in_path(artist, name):
        return False
    if _names_another_person(title, artist, name):
        return False
    stem = _strip_track_number(_stem(name))
    stem_tokens = tokens(stem)
    head, tail = split_title(title)
    if tail:
        wanted_parts = part_numbers(tail)
        have_parts = part_numbers(stem)
        if have_parts and wanted_parts and have_parts != wanted_parts:
            return False
        words = _movement_words(tail)
        folder = name.rsplit("/", 1)[0] if "/" in name else ""
        if not (words and words <= stem_tokens and key <= tokens(folder) | stem_tokens):
            return False
    else:
        if not key <= stem_tokens or part_numbers(stem):
            return False
        words = set()
    extras = {
        t
        for t in stem_tokens
        if not t.isdigit() and t not in _PART_NUMBER_TOKENS and t not in tokens(head) and t not in words
    }
    return not (extras - tokens(artist))


_ENSEMBLE_WORDS = frozenset(
    {
        "orchestra", "orchestre", "orchester", "orquesta", "philharmonic", "philharmonia", "philharmoniker",
        "symphony", "symphonic", "sinfonia", "sinfonietta", "choir", "chorus", "chor", "coro", "ensemble",
        "quartet", "quartett", "quatuor", "trio", "quintet", "consort", "camerata", "players", "soloists",
        "оркестр", "хор", "ансамбль", "квартет", "капелла",
    }
)
# Choirs sing sacred pieces unaccompanied, not pop covers; string quartets and orchestras do play covers.
_CHORAL_WORDS = frozenset({"choir", "chorus", "chor", "coro", "consort", "хор", "капелла"})


def artist_excused(track: dict[str, str], tags: dict[str, str], name: str = "") -> bool:
    """The artist tag is not the catalog artist, yet the file is the same classical piece.

    The catalog writes the composer, the tag writes the orchestra. Needs the composer to agree:
    the composer tag has the catalog artist's family name (never a shared first name), or, with
    no composer tag, an ensemble in the artist tag and the tag title plus the file path naming
    the same work and movement, with the composer in the path unless the work has an opus.
    """
    title = str(track.get("title") or "")
    artist = str(track.get("artist") or "")
    family = surname(artist)
    composer = tokens(str(tags.get("composer") or ""))
    ensemble = tokens(str(tags.get("artist") or "")) & _ENSEMBLE_WORDS
    if composer:
        if not family or family not in composer:
            return False
        return is_classical(title) or bool(ensemble & _CHORAL_WORDS)
    if not ensemble or not is_classical(title):
        return False
    tag_title = str(tags.get("title") or "")
    if not has_catalog_number(title) and family not in tokens(tag_title) | tokens(name):
        return False
    return titles_agree(title, tag_title, name)


def titles_agree(title: str, tag_title: str, name: str = "") -> bool:
    """The tag title names the same work and movement as the catalog title.

    A tag that keeps only the movement ("II. Adagio sostenuto") is read together with the path
    of the file, which has to name the work. Used only to excuse a performer in the artist tag.
    """
    if not is_classical(title):
        return False
    key = work_key(title)
    if not any(token.isdigit() for token in key):
        return False
    stem = _stem(name) if name else ""
    pool = tokens(tag_title) | tokens(name)
    if not key <= pool:
        return False
    _, tail = split_title(title)
    if not tail:
        return True
    wanted_parts = part_numbers(tail)
    marked = part_numbers(tag_title) or part_numbers(stem)
    if wanted_parts and marked and marked != wanted_parts:
        return False
    return _movement_words(tail) <= tokens(tag_title) | tokens(stem)


def weak_artist_overlap(track: dict[str, str], artist_tag: str) -> bool:
    """One shared word is not enough for a work known only by form and number.

    "Symphony No. 9" by a catalog composer and by a soloist who happens to share the family name
    are two different songs; with an opus or catalog number the title itself names the work.
    """
    title = str(track.get("title") or "")
    if not is_classical(title) or has_catalog_number(title):
        return False
    wanted, actual = tokens(str(track.get("artist") or "")), tokens(artist_tag)
    if len(wanted & actual) >= 2:
        return False
    return not actual <= {surname(str(track.get("artist") or ""))}
