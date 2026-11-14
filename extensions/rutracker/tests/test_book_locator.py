"""FT-841: the index names a book's release link with tracker addresses.

Lead check. A bare `magnet:?xt=urn:btih:<hash>` leaves the engine to find peers by DHT alone:
on production every audiobook timed out on its file list (13.10). Music already gets
`magnet_for(...)` with the announce list; books must get the same link.
"""

from __future__ import annotations

from fastapi.testclient import TestClient
from rutracker_ext.app import create_app
from rutracker_ext.release_index import magnet_for

HASH = "ab" * 20


def _client() -> TestClient:
    return TestClient(create_app(database_url="postgresql://music@127.0.0.1:1/none"))


def test_book_locator_is_the_music_magnet_with_trackers() -> None:
    answer = _client().post("/v1/book_locator", json={"id": HASH})
    assert answer.status_code == 200, answer.text
    assert answer.json() == {"source_locator": magnet_for(HASH)}
    assert "&tr=" in answer.json()["source_locator"]


def test_book_locator_needs_no_database() -> None:
    # The address above is dead on purpose: the link is built from the hash alone.
    assert _client().post("/v1/book_locator", json={"id": HASH.upper()}).status_code == 200


def test_book_locator_rejects_anything_but_a_hash() -> None:
    for bad in ({"id": "zz" * 20}, {"id": HASH[:39]}, {"id": 5}, {}, [HASH]):
        assert _client().post("/v1/book_locator", json=bad).status_code == 400, bad
