# syntax=docker/dockerfile:1
# Target: Raspberry Pi 5 (aarch64 / linux/arm64). The dev Mac is also arm64,
# so builds are native there too — but the platform is pinned explicitly so an
# x86_64 image can never be produced by accident. Build with:
#   docker buildx build --platform linux/arm64 -t bot-harness:arm64 .
# (docker compose already sets `platform: linux/arm64`.)
FROM --platform=linux/arm64 python:3.12-slim-bookworm

COPY --from=ghcr.io/astral-sh/uv:0.9.7 /uv /usr/local/bin/uv

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_NO_CACHE=1 \
    UV_PYTHON_DOWNLOADS=never \
    DISPLAY=:99 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

# Xvfb for headed Chromium, fonts so pages render like a real desktop,
# and the base libs Patchright's --with-deps step needs to install Chromium deps.
RUN apt-get update && apt-get install -y --no-install-recommends \
        xvfb \
        xauth \
        fonts-liberation \
        fonts-noto-color-emoji \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Browser stage: Patchright's bundled ARM64 Chromium. Kept before the source
# copy so code changes reuse this (slow) layer from cache.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --no-install-project
RUN patchright install chromium

RUN apt-get update && apt-get install -y --no-install-recommends \
        libglib2.0-0 libnss3 libatk1.0-0 libatk-bridge2.0-0 libcups2 libdrm2 \
        libxkbcommon0 libxcomposite1 libxdamage1 libxfixes3 libxrandr2 libgbm1 \
        libasound2 libpango-1.0-0 libcairo2 libatspi2.0-0 libx11-6 libxcb1 \
        libxext6 libxi6 libxtst6 \
    && rm -rf /var/lib/apt/lists/*

COPY src ./src
RUN uv sync --locked --no-dev --no-editable

COPY config ./config
COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh \
    && mkdir -p /app/data

ENTRYPOINT ["entrypoint.sh"]
CMD ["bot-harness", "run"]
