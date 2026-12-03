FROM python:3.14-slim

COPY --from=ghcr.io/astral-sh/uv:0.12 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1 \
    DOWNLOADS_DIR=/downloads \
    PLAYLISTS_DIR=/playlists \
    CONFIG_DIR=/config \
    PORT=8080 \
    FETCH_ALL_SCHEDULE="0 2 * * *" \
    PUID=99 \
    PGID=100 \
    UMASK=000

WORKDIR /app

# The scripts are run directly, so only the dependencies are installed.
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --frozen --no-install-project --no-dev

COPY shibbydex_downloader.py webui.py ./
COPY assets ./assets
COPY --chmod=755 entrypoint.sh /entrypoint.sh

RUN mkdir -p /downloads /playlists /config && chmod 777 /downloads /playlists /config

VOLUME ["/downloads", "/playlists", "/config"]
EXPOSE 8080

ENTRYPOINT ["/entrypoint.sh"]
CMD ["/app/.venv/bin/python", "/app/webui.py"]
