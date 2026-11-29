# syntax=docker/dockerfile:1

FROM python:3.13-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.13.10 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0 \
    UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /src

# Dependencies first: this layer is reused until pyproject.toml or uv.lock change.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

COPY README.md ./
COPY lbzbot ./lbzbot
# The project itself is always rebuilt (uv would reuse a cached wheel of the same version).
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable --reinstall-package lbzbot --refresh-package lbzbot


FROM python:3.13-slim
RUN groupadd --system --gid 568 lbzbot \
 && useradd --system --uid 568 --gid 568 --home-dir /data --no-create-home --shell /usr/sbin/nologin lbzbot \
 && install -d -o 568 -g 568 -m 750 /data
COPY --from=build /app/.venv /app/.venv
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    LBZBOT_DB_PATH=/data/lbzbot.db
USER 568:568
WORKDIR /data
VOLUME ["/data"]
CMD ["python", "-m", "lbzbot"]
