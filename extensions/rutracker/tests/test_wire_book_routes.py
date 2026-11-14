"""FT-774: RuTracker extension serves book list to BitTorrent-books from its own process."""

from __future__ import annotations

from rutracker_ext.app import create_app


def test_book_candidates_route_is_installed() -> None:
    app = create_app(database_url="postgresql://music@127.0.0.1:1/none")
    paths = {getattr(route, "path", "") for route in app.routes}
    assert "/v1/book_candidates" in paths, "book route is mounted by create_app, not the test"
