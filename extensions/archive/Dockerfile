# Apertonodo Internet Archive music extension (FT-614, P10, contracts/extension-api.md)
FROM python:3.12-slim

WORKDIR /app

COPY pyproject.toml .
COPY archive_ext/ archive_ext/

RUN pip install --no-cache-dir .

ENV ARCHIVE_URL=https://archive.org
ENV EXT_DATA_DIR=/data
EXPOSE 8080

CMD ["python", "-m", "archive_ext"]
