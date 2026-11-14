"""FT-869: parts of classical works are recognised in release files and in file tags.

Lead check. A probe of the live `classical` genre (138 songs): 63 refusals were "another song" and
19 were "no file named after the song". The catalog names a movement as a whole phrase
("Piano Concerto No. 2 in C minor, Op. 18: II. Adagio sostenuto"), a release names the file after
the movement only ("02 - II. Adagio sostenuto.flac") and tags the performer, not the composer.

All names below are invented.
"""

from __future__ import annotations

import struct
from typing import Any

import pytest
from bittorrent_ext.matching import choose_audio_file, tags_contradict
from bittorrent_ext.media import file_tags

WORK = "Piano Concerto No. 2 in C minor, Op. 18"
PART = f"{WORK}: II. Adagio sostenuto"
TRACK = {"artist": "Ivan Example", "title": PART}
FOLDER = "Example - Piano Concerto No. 2, Op. 18 (Big City Philharmonic)"


def _files(*names: str) -> list[dict[str, Any]]:
    return [{"index": i, "name": name, "length": 30_000_000} for i, name in enumerate(names)]


def _id3(**frames: str) -> bytes:
    body = b""
    for frame_id, text in frames.items():
        payload = b"\x03" + text.encode("utf-8")
        body += frame_id.encode() + struct.pack(">I", len(payload)) + b"\x00\x00" + payload
    size = len(body)
    syncsafe = bytes([(size >> 21) & 0x7F, (size >> 14) & 0x7F, (size >> 7) & 0x7F, size & 0x7F])
    return b"ID3\x03\x00\x00" + syncsafe + body


def _flac(*comments: str) -> bytes:
    vendor = b"test"
    block = struct.pack("<I", len(vendor)) + vendor + struct.pack("<I", len(comments))
    for comment in comments:
        raw = comment.encode("utf-8")
        block += struct.pack("<I", len(raw)) + raw
    return b"fLaC" + bytes([0x84]) + len(block).to_bytes(3, "big") + block


# --------------------------------------------------------------------------- file choice


@pytest.mark.parametrize(
    "stem",
    [
        "02 - II. Adagio sostenuto.flac",
        "2. Adagio sostenuto.flac",
        "02 - Adagio sostenuto.flac",
    ],
)
def test_movement_named_after_the_part_only_is_found_when_the_folder_names_the_work(stem: str) -> None:
    files = _files(f"{FOLDER}/01 - I. Moderato.flac", f"{FOLDER}/{stem}", f"{FOLDER}/03 - III. Allegro scherzando.flac")
    assert choose_audio_file(files, TRACK) == 1


def test_movement_is_found_with_a_work_name_in_the_file_and_a_different_spelling() -> None:
    files = _files(
        "Album/01 - Piano Concerto No.2 Op.18 - I. Moderato.flac",
        "Album/02 - Piano Concerto No.2 Op.18 - II. Adagio sostenuto.flac",
    )
    assert choose_audio_file(files, TRACK) == 1


@pytest.mark.parametrize(
    "files",
    [
        # the part name alone, the folder does not name the work
        ["Greatest Adagios/02 - Adagio sostenuto.flac"],
        # the same part name in another work (other numbers)
        ["Example - Piano Concerto No. 3, Op. 37/02 - II. Adagio sostenuto.flac"],
        # the right work, another movement number
        [f"{FOLDER}/02 - III. Adagio sostenuto.flac"],
        # the right work, another movement
        [f"{FOLDER}/01 - I. Moderato.flac", f"{FOLDER}/02 - II. Allegretto.flac"],
    ],
)
def test_part_name_of_another_work_or_movement_is_not_taken(files: list[str]) -> None:
    assert choose_audio_file(_files(*files, "x/extra track.flac"), TRACK) is None


def test_catalog_numbers_written_differently_still_name_the_work() -> None:
    track = {"artist": "Ana Example", "title": "Keyboard Sonata in C Major, Kk. 159"}
    assert choose_audio_file(_files("Album/05 - Sonata K.159 in C.flac", "Album/06 - Sonata K.160.flac"), track) == 0
    assert choose_audio_file(_files("Album/06 - Sonata K.160.flac", "Album/07 - Sonata K.161.flac"), track) is None


def test_whole_work_title_does_not_take_one_movement_by_the_relaxed_rule() -> None:
    track = {"artist": "Ivan Example", "title": "Piano Sonata No. 7, Op. 240"}
    assert choose_audio_file(_files("Album/01 - Sonata 7 Op 240 - I. Allegro.flac", "Album/02 - Other.flac"), track) is None
    assert choose_audio_file(_files("Album/01 - Sonata 7 Op 240.flac", "Album/02 - Other.flac"), track) == 0


def test_plain_titles_keep_their_old_rule() -> None:
    track = {"artist": "Band", "title": "Enter Evening"}
    files = _files("Album/01 - Enter Evening.flac", "Album/02 - Other Song.flac")
    assert choose_audio_file(files, track) == 0
    assert choose_audio_file(_files("Album/02 - Other Song.flac", "Album/03 - Third.flac"), track) is None


# --------------------------------------------------------------------------- tags


def test_tags_name_a_performer_and_the_same_part_of_the_same_work() -> None:
    tags = {"artist": "Big City Philharmonic", "title": PART}
    assert tags_contradict(TRACK, tags) is False


def test_tags_with_only_the_part_are_checked_against_the_file_path() -> None:
    tags = {"artist": "Big City Philharmonic", "title": "II. Adagio sostenuto"}
    name = f"{FOLDER}/02 - II. Adagio sostenuto.flac"
    assert tags_contradict(TRACK, tags, name) is False
    assert tags_contradict(TRACK, tags, "Greatest Adagios/02 - Adagio sostenuto.flac") is True
    assert tags_contradict(TRACK, tags) is True


@pytest.mark.parametrize(
    "title",
    [
        "Piano Concerto No. 3 in C minor, Op. 37: II. Adagio sostenuto",
        f"{WORK}: III. Allegro scherzando",
    ],
)
def test_other_work_or_other_part_with_another_artist_is_still_another_song(title: str) -> None:
    assert tags_contradict(TRACK, {"artist": "Big City Philharmonic", "title": title}) is True


def test_composer_tag_stands_in_for_a_performer_artist_tag() -> None:
    track = {"artist": "Anton Example", "title": "Locus iste"}
    tags = {"artist": "Choir of Somewhere", "title": "Locus iste", "composer": "Example, Anton"}
    assert tags_contradict(track, tags) is False
    assert tags_contradict(track, {k: v for k, v in tags.items() if k != "composer"}) is True


def test_a_pop_cover_is_still_another_song() -> None:
    track = {"artist": "Band", "title": "Enter Evening Now"}
    cover = {"artist": "Evening String Quartet", "title": "Enter Evening Now", "composer": "Writer Person"}
    assert tags_contradict(track, cover) is True
    assert tags_contradict({"artist": "Band", "title": "Enter Evening"}, {"artist": "Other", "title": "Other"}) is True


def test_file_with_foreign_artist_and_title_is_still_another_song() -> None:
    assert tags_contradict(TRACK, {"artist": "Somebody", "title": "Unrelated words"}) is True


# --------------------------------------------------------------------------- tag reading


def test_composer_is_read_from_id3_and_from_flac() -> None:
    assert file_tags(_id3(TPE1="Performer", TIT2="Piece", TCOM="Writer Person")) == {
        "artist": "Performer",
        "title": "Piece",
        "composer": "Writer Person",
    }
    assert file_tags(_flac("ARTIST=Performer", "TITLE=Piece", "COMPOSER=Writer Person")) == {
        "artist": "Performer",
        "title": "Piece",
        "composer": "Writer Person",
    }


def test_a_cover_with_the_writer_in_the_composer_tag_is_still_another_song() -> None:
    # Catalog song by the writer; the file is another singer's cover that credits the writer as composer.
    track = {"artist": "Writer Person", "title": "Along the Tower"}
    cover = {"artist": "Guitar Hero", "title": "Along the Tower", "composer": "Writer Person"}
    assert tags_contradict(track, cover) is True
    # An ensemble playing a pop song is a cover too (second look: string-quartet covers are common).
    orchestra = {"artist": "Big City Philharmonic", "title": "Along the Tower", "composer": "Writer Person"}
    assert tags_contradict(track, orchestra) is True


# --------------------------------------------------------------------------- second look (Return 1)
# Each case below played the wrong recording on the first version of this card.

BEETHOVEN = "Ludwig Example"


def test_same_form_and_number_by_another_composer_is_another_work() -> None:
    track = {"artist": BEETHOVEN, "title": "Symphony No. 5 in C minor"}
    tags = {"artist": "Big City Philharmonic", "title": "Symphony No. 5 in E minor, Op. 64", "composer": "Pyotr Other"}
    assert tags_contradict(track, tags) is True


def test_a_part_in_a_folder_of_another_composer_is_not_chosen() -> None:
    track = {"artist": BEETHOVEN, "title": "Symphony No. 5: II. Andante con moto"}
    files = _files("Gustav Other - Symphony No. 5/02 - II. Andante con moto.flac", "Gustav Other - Symphony No. 5/cover.flac")
    assert choose_audio_file(files, track) is None


def test_a_compilation_track_naming_another_composer_is_not_chosen() -> None:
    track = {"artist": BEETHOVEN, "title": "Symphony No. 5 in C minor"}
    files = _files("Best of Classics/05 - Symphony No. 5 (Pyotr Other).flac", "Best of Classics/06 - Bolero.flac")
    assert choose_audio_file(files, track) is None


def test_a_soloist_tag_with_the_same_title_and_no_composer_is_another_song() -> None:
    track = {"artist": BEETHOVEN, "title": "Symphony No. 9"}
    assert tags_contradict(track, {"artist": "Rapper Example", "title": "Symphony No. 9"}) is True


@pytest.mark.parametrize("title", ["Vitamin D 3", "Type L 12"])
def test_a_letter_and_a_number_do_not_make_a_pop_title_classical(title: str) -> None:
    track = {"artist": "Band Example", "title": title}
    number = title.rsplit(" ", 1)[1]
    files = _files(f"Album/Song {number}.flac", "Album/Other.flac")
    assert choose_audio_file(files, track) is None


def test_composer_tag_sharing_only_a_first_name_is_another_composer() -> None:
    track = {"artist": "Johann Waltz II", "title": "Blue River Waltz, Op. 314"}
    tags = {"artist": "Big City Philharmonic", "title": "Blue River Waltz, Op. 314", "composer": "Johann Sebastian Fugue"}
    assert tags_contradict(track, tags) is True


def test_several_parts_with_the_same_word_are_not_guessed() -> None:
    track = {"artist": BEETHOVEN, "title": "Piano Sonata No. 8, Op. 13: Allegro"}
    folder = f"{BEETHOVEN} - Piano Sonata No. 8, Op. 13"
    files = _files(f"{folder}/01 - Grave - Allegro di molto e con brio.flac", f"{folder}/02 - Allegro.flac", f"{folder}/03 - Allegro assai.flac")
    assert choose_audio_file(files, track) in (1, None)


def test_a_track_number_is_not_the_number_of_the_work() -> None:
    track = {"artist": BEETHOVEN, "title": "Piano Sonata No. 14: II. Allegretto"}
    files = _files("Sonata collection/14 - II. Allegretto.flac", "Sonata collection/15 - I. Adagio.flac")
    assert choose_audio_file(files, track) is None
