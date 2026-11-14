"""FT-774: BitTorrent book process starts with its own command from environment."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient


def test_books_app_is_built_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INDEX_URL", "http://rutracker:8080")
    monkeypatch.setenv("RQBIT_URL", "http://rqbit:3030")
    from bittorrent_ext.books_main import app_from_env

    app = app_from_env()
    info = TestClient(app).get("/v1/info")
    assert info.status_code == 200
    assert info.json()["kind"] == "books"


def test_books_app_needs_index_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("INDEX_URL", raising=False)
    from bittorrent_ext.books_main import app_from_env

    with pytest.raises(KeyError):
        app_from_env()
