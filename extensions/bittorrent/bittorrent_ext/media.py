from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi.responses import FileResponse, Response

ROOT = Path(__file__).resolve().parents[2]
AUDIO_DIR = ROOT / "contracts" / "fixtures" / "audio"
# TPE1 is artist, TIT2 is title, TCOM is composer (in classical music the catalog writes it, not
# the performer). Nothing else from the tag is needed:
# everything else is either incomparable with the track or lies more often than helps.
_WANTED_FRAMES = {b"TPE1": "artist", b"TIT2": "title", b"TCOM": "composer"}


def _frame_text(payload: bytes) -> str:
    """Text of an ID3v2 frame taking into account the encoding byte at the start."""
    if not payload:
        return ""
    encoding, body = payload[0], payload[1:]
    try:
        if encoding == 0:
            text = body.decode("latin-1")
        elif encoding == 1:
            text = body.decode("utf-16")
        elif encoding == 2:
            text = body.decode("utf-16-be")
        else:
            text = body.decode("utf-8")
    except (UnicodeDecodeError, LookupError):
        return ""
    return text.split("\x00", 1)[0].strip()


def id3_tags(blob: bytes) -> dict[str, str]:
    """Artist and title from ID3v2 at the start of the file.

    Read from a chunk rather than the whole file: we must check what actually
    arrived from the release, as early as possible. A truncated chunk is not an error:
    parsing proceeds while bytes suffice, returning whatever was found.
    Neither a tag nor needed frames yields an empty dict, meaning "nothing to
    verify with", not "foreign file".
    """
    if len(blob) < 10 or blob[:3] != b"ID3":
        return {}
    major = blob[3]
    if major not in (3, 4):
        return {}
    size = 0
    for byte in blob[6:10]:
        if byte > 0x7F:
            return {}
        size = (size << 7) | byte
    found: dict[str, str] = {}
    pos, end = 10, min(len(blob), 10 + size)
    while pos + 10 <= end:
        frame_id = blob[pos : pos + 4]
        if not frame_id.strip(b"\x00"):
            break
        raw = blob[pos + 4 : pos + 8]
        if major == 4:
            frame_size = 0
            for byte in raw:
                if byte > 0x7F:
                    return found
                frame_size = (frame_size << 7) | byte
        else:
            frame_size = int.from_bytes(raw, "big")
        if frame_size <= 0:
            break
        name = _WANTED_FRAMES.get(frame_id)
        if name is not None:
            text = _frame_text(blob[pos + 10 : pos + 10 + frame_size])
            if text:
                found[name] = text
        pos += 10 + frame_size
    return found


_VORBIS_FIELDS = {"ARTIST": "artist", "TITLE": "title", "COMPOSER": "composer"}
_VORBIS_COMMENT = 4


def _vorbis_comments(body: bytes) -> dict[str, str]:
    """Fields from a VORBIS_COMMENT block: lengths are little-endian, strings are UTF-8."""
    found: dict[str, str] = {}
    if len(body) < 8:
        return found
    pos = 4 + int.from_bytes(body[0:4], "little")
    if pos + 4 > len(body):
        return found
    count = int.from_bytes(body[pos : pos + 4], "little")
    pos += 4
    for _ in range(count):
        if pos + 4 > len(body):
            break
        size = int.from_bytes(body[pos : pos + 4], "little")
        pos += 4
        raw = body[pos : pos + size]
        pos += size
        if len(raw) < size:
            break
        key, _, value = raw.decode("utf-8", "replace").partition("=")
        name = _VORBIS_FIELDS.get(key.strip().upper())
        if name and value.strip() and name not in found:
            found[name] = value.strip()
    return found


def flac_tags(blob: bytes) -> dict[str, str]:
    """Artist and title from the start of FLAC.

    FLAC stores tags not in ID3, but in a Vorbis Comment block within metadata at
    the start of the file. Previously only ID3 was read, and on FLAC — trackers'
    primary format — the "tags name a different song" check did nothing: an
    Apocalyptica cover passed for Metallica. A truncated chunk is parsed while
    bytes suffice; an unread block means "nothing to verify with".
    """
    if len(blob) < 8 or blob[:4] != b"fLaC":
        return {}
    pos = 4
    while pos + 4 <= len(blob):
        header = blob[pos]
        length = int.from_bytes(blob[pos + 1 : pos + 4], "big")
        if header & 0x7F == _VORBIS_COMMENT:
            return _vorbis_comments(blob[pos + 4 : pos + 4 + length])
        if header & 0x80:
            break
        pos += 4 + length
    return {}


def file_tags(blob: bytes) -> dict[str, str]:
    """Tags from the start of the file: ID3 for MP3, Vorbis Comment for FLAC."""
    if blob[:3] == b"ID3":
        return id3_tags(blob)
    return flac_tags(blob)


def media_path_for(candidate: dict[str, Any]) -> Path | None:
    name = Path(str(candidate.get("file_path") or "")).name
    if not name:
        return None
    path = AUDIO_DIR / name
    if path.is_file():
        return path
    return None


# Response type by filename extension. Previously everything was called audio/mpeg,
# and a cached file on the phone would get the wrong extension (FT-524).
_AUDIO_TYPES = {
    ".mp3": "audio/mpeg",
    ".flac": "audio/flac",
    ".opus": "audio/ogg",
    ".ogg": "audio/ogg",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".aac": "audio/mp4",
}


def audio_type(name: str) -> str:
    return _AUDIO_TYPES.get(Path(name).suffix.lower(), "audio/mpeg")


def audio_response(path: Path, range_header: str | None = None) -> Response:
    del range_header
    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-store",
    }
    return FileResponse(path, media_type=audio_type(path.name), headers=headers)
