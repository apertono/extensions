"""The empty test database receives the same tables as production.

The schema is applied by the extension itself — `rutracker_ext.schema.apply_schema`, the same
call that the application makes at startup. Autouse fixture: moved modules
(`load` and `search`) read and write to these tables before the test brings up
`create_app` (see `test_robot_fills_seeders_by_itself`, `test_log_has_no_song_words`).
"""

from __future__ import annotations

import asyncio

import pytest

from rutracker_ext.schema import apply_schema


@pytest.fixture(autouse=True)
def _schema(request: pytest.FixtureRequest) -> None:
    # An empty database without tables is what the first test checks: the extension applies them itself.
    if "database_url" not in request.fixturenames or request.node.name.startswith(
        "test_tables_appear_on_an_empty_database"
    ):
        return
    asyncio.run(apply_schema(request.getfixturevalue("database_url")))