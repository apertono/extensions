# Apertonodo lyrics extension from LRCLIB (FT-620, contracts/lyrics-api.md)
FROM python:3.12-slim

WORKDIR /app

# The production server installs packages via its own mirror, like the core image.
ARG PIP_INDEX_URL
ARG PIP_TRUSTED_HOST

COPY pyproject.toml .
COPY lyrics_ext/ lyrics_ext/

RUN pip install --no-cache-dir .

ENV LRCLIB_URL=https://lrclib.net
ENV LRCLIB_USER_AGENT="Apertonodo-lyrics/0.1.0 (+https://github.com/reynikman/apertonodo)"
ENV EXT_DATA_DIR=/data
EXPOSE 8080

CMD ["python", "-m", "lyrics_ext"]
