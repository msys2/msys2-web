FROM ghcr.io/astral-sh/uv:trixie-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    media-types \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY . /app
WORKDIR /app

RUN uv sync --python 3.15t --locked --no-dev --compile-bytecode

ENV GRANIAN_WORKERS=4
ENTRYPOINT ["uv", "run", "--no-sync", "--python", "3.15t", "run.py", "--host", "0.0.0.0", "--port", "80"]

EXPOSE 80
