# Apertonodo BitTorrent extension (FT-613, P8, contracts/extension-api.md)
# Needs a reachable rqbit: -e RQBIT_URL=http://rqbit:3030 (output folder shared with it, RQBIT_OUTPUT).
FROM python:3.12-slim

WORKDIR /app

COPY pyproject.toml .
COPY bittorrent_ext/ bittorrent_ext/

RUN pip install --no-cache-dir .

ENV EXT_DATA_DIR=/data
EXPOSE 8080

CMD ["python", "-m", "bittorrent_ext"]
