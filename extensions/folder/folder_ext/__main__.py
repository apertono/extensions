"""Runs the "own folder" extension via uvicorn (FT-590)."""

from __future__ import annotations

import os
from pathlib import Path

import uvicorn

from folder_ext.app import create_app


def main() -> None:
    music_dir = Path(os.environ.get("MUSIC_DIR", "/music"))
    app = create_app(music_dir)
    uvicorn.run(app, host="0.0.0.0", port=8080)


if __name__ == "__main__":
    main()
