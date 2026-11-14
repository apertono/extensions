# Third-party notices: BitTorrent extension

Components that the extension redistributes or runs. The core keeps its own list in the root `THIRD_PARTY_NOTICES.md`.

| Component | Version | License | Notice |
|---|---|---|---|
| [rqbit](https://github.com/ikatson/rqbit) | 9.0.1 (`a499d2f`) | Apache-2.0 | `licenses/rqbit-NOTICE.txt` |
| ikatson/rqbit:9.0.1 (image) | 9.0.1 | Apache-2.0 | `licenses/rqbit-NOTICE.txt` |
| libtorrent-rasterbar Python bindings (`libtorrent==2.1.1`) | 2.1.1 | BSD-3-Clause (test-only acquisition spike) | |

rqbit is run as an unmodified sidecar. Its HTTP API is not published to the
phone. Do not copy rqbit source into this tree. The Apache License 2.0 text is in
`third_party/licenses/Apache-2.0.txt` of the core repository.

## Python dependencies

Direct dependencies declared in `pyproject.toml` of this extension.

| Component | License |
|---|---|
| [FastAPI](https://github.com/fastapi/fastapi) | MIT |
| [Uvicorn](https://github.com/Kludex/uvicorn) | BSD-3-Clause |
| [httpx](https://github.com/encode/httpx) | BSD-3-Clause |
| [pytest](https://github.com/pytest-dev/pytest) (tests only) | MIT |
