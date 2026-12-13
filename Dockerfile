FROM python:3.12-slim AS build

COPY --from=ghcr.io/astral-sh/uv:0.10.11 /uv /uvx /bin/

WORKDIR /app

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

COPY pyproject.toml uv.lock ./
COPY lib/ ./lib/

RUN apt-get update && apt-get install -y --no-install-recommends \
        gcc python3-dev \
    && rm -rf /var/lib/apt/lists/*

RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --no-install-project --frozen

COPY . .
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen

FROM python:3.12-slim AS runtime

RUN apt-get update && apt-get install -y --no-install-recommends \
        libglib2.0-0 \
        libjemalloc2 \
        ffmpeg \
        media-types \
        curl unzip ca-certificates chromium \
    && rm -rf /var/lib/apt/lists/*

COPY --from=oven/bun:1.4.3@sha256:ec06c3b6cea04192ae6770c434f668ca41d343ad19fa6472216c7b48be39c598 /usr/local/bin/bun /usr/local/bin/bun
COPY tools/yt-sabr/package.json tools/yt-sabr/bun.lock /app/tools/yt-sabr/
RUN --mount=type=cache,target=/root/.bun/install/cache \
    cd /app/tools/yt-sabr && bun install --frozen-lockfile --production --ignore-scripts

ENV PATH="/app/.venv/bin:$PATH"
ENV LD_PRELOAD=libjemalloc.so.2

WORKDIR /app
COPY --from=build /app /app


CMD ["python", "bot.py"]
