"""Runs the Internet Archive extension via uvicorn (FT-614)."""

from __future__ import annotations

import logging
import os
from pathlib import Path

import uvicorn

from archive_ext.app import create_app


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    archive_url = os.environ.get("ARCHIVE_URL", "https://archive.org")
    data_dir = Path(os.environ.get("EXT_DATA_DIR", "/data"))
    app = create_app(archive_url=archive_url, data_dir=data_dir)
    uvicorn.run(app, host="0.0.0.0", port=8080)


if __name__ == "__main__":
    main()
