FROM ghcr.io/astral-sh/uv:trixie-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    media-types \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY . /app
WORKDIR /app

# uv 0.13.14 predates the 3.15.3 download metadata.
RUN uv python install --python-downloads-json-url \
    https://raw.githubusercontent.com/astral-sh/uv/842fd50e899158d2430aecbea1e4801f0c8d1c24/crates/uv-python-managed/download-metadata.json \
    3.15.3t \
    && uv sync --python 3.15.3t --locked --no-dev --compile-bytecode

ENV GRANIAN_WORKERS=4
ENTRYPOINT ["uv", "run", "--no-sync", "--python", "3.15.3t", "run.py", "--host", "0.0.0.0", "--port", "80"]

EXPOSE 80
