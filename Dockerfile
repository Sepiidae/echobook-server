# Both stages must use the same Python: the venv is copied across. Change PYTHON here only.
ARG PYTHON=3.12
FROM ghcr.io/astral-sh/uv:python${PYTHON}-bookworm-slim AS build
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev

FROM python:${PYTHON}-slim-bookworm
# External programs, run as separate processes (never linked): bsdtar (libarchive, BSD) reads CBR
# and CB7 comics for metadata; ffmpeg/ffprobe make audiobooks (text to speech).
RUN apt-get update && apt-get install -y --no-install-recommends libarchive-tools ffmpeg \
    && rm -rf /var/lib/apt/lists/*
RUN useradd --system --uid 10001 --home /data echobook && mkdir -p /data && chown echobook /data
COPY --from=build /app /app
ENV PATH=/app/.venv/bin:$PATH ECHOBOOK_DATA_DIR=/data ECHOBOOK_HOST=0.0.0.0 ECHOBOOK_PORT=8080
USER echobook
VOLUME /data
EXPOSE 8080
HEALTHCHECK CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz')"
ENTRYPOINT ["echobook"]
CMD ["serve"]
