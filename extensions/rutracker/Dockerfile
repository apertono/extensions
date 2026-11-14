# Apertono RuTracker extension (FT-593, P8, contracts/index-api.md)
# Own release list (`releases`) and the seeders robot as a separate program.
# Needs a reachable Postgres: -e DATABASE_URL=postgresql://...; the tracker API
# is reached through -e RELEASE_INDEX_PROXY=http://... (see server/app/release_index.py).
FROM python:3.12-slim

WORKDIR /app

COPY pyproject.toml .
COPY rutracker_ext/ rutracker_ext/

RUN pip install --no-cache-dir .

EXPOSE 8080

CMD ["python", "-m", "rutracker_ext"]