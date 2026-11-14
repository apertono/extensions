"""Runs the BitTorrent extension via uvicorn (FT-613)."""

from __future__ import annotations

import logging
import os
from copy import deepcopy
from pathlib import Path
from typing import Any

import uvicorn
from uvicorn.config import LOGGING_CONFIG as _UVICORN_LOGGING_CONFIG

from bittorrent_ext.adapters import TorznabAdapter
from bittorrent_ext.app import create_app
from bittorrent_ext.index_http import HttpIndexAdapter
from bittorrent_ext.rqbit import StreamAborted


class HideStreamAbort(logging.Filter):
    """A swarm abort in the middle of a song is not an extension crash, no Traceback needed (like core's `app/log_config.py`)."""

    def filter(self, record: logging.LogRecord) -> bool:
        return not (record.exc_info and isinstance(record.exc_info[1], StreamAborted))


# Without dedicated entries, extension loggers get lost in uvicorn config: INFO lines (`prepare N`, `stream N`) stay silent.
LOGGING_CONFIG = deepcopy(_UVICORN_LOGGING_CONFIG)
LOGGING_CONFIG["filters"] = {"stream_abort": {"()": HideStreamAbort}}
LOGGING_CONFIG["loggers"]["uvicorn.error"]["filters"] = ["stream_abort"]
for _name in ("bittorrent_ext", "music_stream"):
    LOGGING_CONFIG["loggers"][_name] = {
        "handlers": ["default"],
        "level": "INFO",
        "propagate": False,
    }


def _env_float(name: str) -> float | None:
    val = os.environ.get(name)
    if val is None or not val.strip():
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def main() -> None:
    rqbit_url = os.environ.get("RQBIT_URL") or "http://rqbit:3030"
    # Release indexes before Torznab: just as today the custom release list comes before
    # Prowlarr. Comma-separated list, spaces stripped.
    index_urls = [
        part.strip()
        for part in (os.environ.get("INDEX_URLS") or "").split(",")
        if part.strip()
    ]
    adapters: list[Any] = [HttpIndexAdapter(url) for url in index_urls]
    torznab_url = os.environ.get("TORZNAB_URL") or ""
    if torznab_url:
        adapters.append(
            TorznabAdapter(
                base_url=torznab_url,
                api_key=os.environ.get("TORZNAB_APIKEY") or "",
                timeout=float(os.environ.get("TORZNAB_TIMEOUT_S") or 6.0),
            )
        )
    data_dir = Path(os.environ.get("EXT_DATA_DIR") or "/data")
    limit_gb = _env_float("STORAGE_LIMIT_GB")
    min_free_gb = _env_float("STORAGE_MIN_FREE_GB")
    sweep_interval_s = _env_float("SWEEP_INTERVAL_S")
    gb = 1_000_000_000
    app = create_app(
        rqbit_url=rqbit_url,
        adapters=adapters,
        data_dir=data_dir,
        peer=os.environ.get("RQBIT_PEER") or None,
        storage_limit_bytes=int(limit_gb * gb) if limit_gb is not None else None,
        storage_min_free_bytes=int(min_free_gb * gb) if min_free_gb is not None else None,
        sweep_interval_s=sweep_interval_s,
        index_urls=index_urls,
    )
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT") or 8080), log_config=LOGGING_CONFIG)


if __name__ == "__main__":
    main()
