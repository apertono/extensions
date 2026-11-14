"""FT-750/FT-598: the service itself answers `/v1/catalog` and `/v1/has`.

The routes were written and tested on a bare FastAPI app, but `create_app` never
installed them. The BitTorrent extension treats a 404 from an index as "this
index has no catalog", so on switchover day the list of playable songs would
have been rebuilt empty without a single error.
"""

from __future__ import annotations

from rutracker_ext.app import create_app


def test_catalog_and_has_routes_are_installed() -> None:
    app = create_app(database_url="postgresql://music@127.0.0.1:1/none")
    paths = {getattr(route, "path", "") for route in app.routes}
    assert "/v1/catalog" in paths, "create_app installs the catalog route, not the test"
    assert "/v1/has" in paths, "create_app installs the has route, not the test"
