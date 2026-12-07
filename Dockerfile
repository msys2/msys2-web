FROM ghcr.io/astral-sh/uv:trixie-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    media-types \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY . /app
WORKDIR /app

RUN uv sync --python 3.15 --locked --no-dev --compile-bytecode

ENTRYPOINT ["uv", "run", "--no-sync", "granian", "--interface", "asgi", "--host", "0.0.0.0", "--port", "80", "--workers", "1", "--access-log", "app:asgi_app"]

EXPOSE 80
