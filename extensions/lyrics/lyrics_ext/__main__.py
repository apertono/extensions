"""Runs the lyrics extension via uvicorn (FT-620)."""

from __future__ import annotations

import logging
import os
from pathlib import Path

import uvicorn

from lyrics_ext.app import create_app


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    lrclib_url = os.environ.get("LRCLIB_URL", "https://lrclib.net")
    user_agent = os.environ.get(
        "LRCLIB_USER_AGENT",
        "Apertonodo-lyrics/0.1.0 (+https://github.com/reynikman/apertonodo)",
    )
    # Empty means no proxy: compose substitutes an empty string, not nothing.
    proxy = os.environ.get("LRCLIB_PROXY") or None
    data_dir = Path(os.environ.get("EXT_DATA_DIR", "/data"))
    app = create_app(
        lrclib_url=lrclib_url,
        data_dir=data_dir,
        user_agent=user_agent,
        proxy=proxy,
    )
    uvicorn.run(app, host="0.0.0.0", port=8080)


if __name__ == "__main__":
    main()
