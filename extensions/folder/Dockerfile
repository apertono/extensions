# Apertonodo folder extension (FT-590, P8, contracts/extension-api.md)
# Example:
#   docker run -d --name apertono-ext-folder -v /path/to/my/music:/music:ro -e MUSIC_DIR=/music apertono-ext-folder
FROM python:3.12-slim

WORKDIR /app

COPY pyproject.toml .
COPY folder_ext/ folder_ext/

RUN pip install --no-cache-dir .

ENV MUSIC_DIR=/music
EXPOSE 8080

CMD ["python", "-m", "folder_ext"]
