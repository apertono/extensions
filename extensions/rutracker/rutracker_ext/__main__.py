"""Run the RuTracker extension via uvicorn (FT-593)."""

from __future__ import annotations

import os
from copy import deepcopy

import uvicorn
from uvicorn.config import LOGGING_CONFIG as _UVICORN_LOGGING_CONFIG

from rutracker_ext.app import create_app
from rutracker_ext.release_index import api_client
from rutracker_ext.schema import own_schema_url

# Without explicit entries, extension loggers get lost in uvicorn config: INFO
# lines (seeder crawler, release list rejection) stay silent. Same approach as in
# `bittorrent_ext/__main__.py`. `music_stream` is the logger name for moved
# modules (`release_index.py`).
LOGGING_CONFIG = deepcopy(_UVICORN_LOGGING_CONFIG)
for _name in ("rutracker_ext", "music_stream"):
    LOGGING_CONFIG["loggers"][_name] = {
        "handlers": ["default"],
        "level": "INFO",
        "propagate": False,
    }


def main() -> None:
    database_url = own_schema_url(os.environ["DATABASE_URL"])
    proxy = os.environ.get("RELEASE_INDEX_PROXY") or None
    check_every_s = float(os.environ.get("SEEDERS_CHECK_INTERVAL_S") or 3600.0)
    app = create_app(
        database_url=database_url,
        api=lambda: api_client(proxy),
        check_every_s=check_every_s,
    )
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT") or 8080), log_config=LOGGING_CONFIG)


if __name__ == "__main__":
    main()