"""FT-841: the books service opens a book by the index's link, not by a bare hash.

Lead check. The index (`POST /v1/book_locator`) returns the release link with tracker
addresses; the engine must receive exactly that link for the file list, for preparing and for
bytes. If the index does not answer, the bare magnet is the fallback — a slow start is better
than no book.
"""

from __future__ import annotations

from typing import Any

from bittorrent_ext.books import create_books_app
from fastapi import Request
from fastapi.responses import JSONResponse, Response
from fastapi.testclient import TestClient
from test_books import HASH, Gateway, Index, _serve

LOCATOR = f"magnet:?xt=urn:btih:{HASH}&tr=http://tracker.test/announce"
BARE = f"magnet:?xt=urn:btih:{HASH}"


def _index(status: int = 200) -> Index:
    index = Index([])
    asked: list[Any] = []
    index.locator_calls = asked  # type: ignore[attr-defined]

    @index.app.post("/v1/book_locator")
    async def locator(request: Request) -> Response:
        asked.append(await request.json())
        if status != 200:
            return JSONResponse({"error": "unavailable"}, status_code=status)
        return JSONResponse({"source_locator": LOCATOR})

    return index


def _open_book(index: Index, gateway: Gateway) -> None:
    with _serve(index.app) as url:
        client = TestClient(create_books_app(index_url=url, gateway=gateway, wait_s=5.0))
        listed = client.post("/v1/books/files", json={"id": HASH})
        assert listed.status_code == 200 and listed.json()["state"] == "ready", listed.text
        assert "magnet" not in listed.text, "the link stays inside the service"
        assert client.get(f"/v1/books/file/{HASH}/0").status_code == 200


def test_engine_gets_the_link_with_trackers() -> None:
    index, gateway = _index(), Gateway()
    _open_book(index, gateway)
    assert index.locator_calls and index.locator_calls[0] == {"id": HASH}  # type: ignore[attr-defined]
    assert gateway.listed == [LOCATOR]
    assert gateway.ensured and {locator for locator, _ in gateway.ensured} == {LOCATOR}


def test_bare_magnet_when_the_index_is_silent() -> None:
    index, gateway = _index(status=503), Gateway()
    _open_book(index, gateway)
    assert gateway.listed == [BARE]
    assert {locator for locator, _ in gateway.ensured} == {BARE}
