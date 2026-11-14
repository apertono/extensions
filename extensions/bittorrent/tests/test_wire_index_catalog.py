"""FT-750/FT-598: the music extension relays the playable list of its indexes.

`install_index_catalog` was written and tested on a bare FastAPI app, but
`create_app` never installed it and `/v1/info` never declared `catalog` or
`has`. The core asks only extensions that declare them, so after the
switchover nothing would have counted as playable.
"""

from __future__ import annotations

import inspect
from pathlib import Path

import bittorrent_ext.__main__ as entry
from bittorrent_ext.app import create_app
from fastapi.testclient import TestClient


def _app(tmp_path: Path, **kwargs: object):
    return create_app(
        adapters=[],
        rqbit_url="http://127.0.0.1:9",
        data_dir=tmp_path,
        sweep_interval_s=0,
        **kwargs,
    )


def test_with_an_index_the_service_serves_and_declares_the_list(tmp_path: Path) -> None:
    app = _app(tmp_path, index_urls=["http://127.0.0.1:9"])
    paths = {getattr(route, "path", "") for route in app.routes}
    assert "/v1/catalog" in paths
    assert "/v1/has" in paths
    features = TestClient(app).get("/v1/info").json()["features"]
    assert {"catalog", "has", "pins", "cover"} <= set(features)


def test_without_an_index_the_service_does_not_promise_a_list(tmp_path: Path) -> None:
    # Torznab alone cannot list what it has: the core must not wait for a list.
    app = _app(tmp_path)
    paths = {getattr(route, "path", "") for route in app.routes}
    assert "/v1/catalog" not in paths
    assert "/v1/has" not in paths
    features = TestClient(app).get("/v1/info").json()["features"]
    assert set(features) == {"pins", "cover"}


def test_the_entry_point_passes_its_indexes() -> None:
    assert "index_urls=index_urls" in inspect.getsource(entry.main)
