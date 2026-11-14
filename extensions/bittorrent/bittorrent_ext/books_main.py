"""Runs the BitTorrent audiobook process via uvicorn (FT-774)."""

from __future__ import annotations

import os

import uvicorn
from fastapi import FastAPI

from bittorrent_ext.__main__ import LOGGING_CONFIG
from bittorrent_ext.books import create_books_app
from bittorrent_ext.rqbit import RqbitGateway


def app_from_env() -> FastAPI:
    if "INDEX_URL" not in os.environ or not os.environ["INDEX_URL"].strip():
        raise KeyError("INDEX_URL")
    index_url = os.environ["INDEX_URL"]
    rqbit_url = os.environ.get("RQBIT_URL") or "http://rqbit:3030"
    peer = os.environ.get("RQBIT_PEER")
    peers = [p.strip() for p in peer.split(",") if p.strip()] if peer else None
    gateway = RqbitGateway(rqbit_url)
    return create_books_app(index_url=index_url, gateway=gateway, peers=peers)


def main() -> None:
    app = app_from_env()
    uvicorn.run(app, host="0.0.0.0", port=8080, log_config=LOGGING_CONFIG)


if __name__ == "__main__":
    main()
