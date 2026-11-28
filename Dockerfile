# syntax=docker/dockerfile:1
# agentpages-mcp in HTTP mode (Streamable HTTP at /mcp). Same layout as the AgentPages image.

# --- Build stage: the locked dependencies and the project, non-editable, in /app/.venv. ---
FROM python:3.12-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:0.11.21 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python3.12 \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /app

COPY pyproject.toml uv.lock README.md ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable

# --- Final stage: Python and the venv only. No uv, no source tree, no caches. ---
FROM python:3.12-slim

# /data is owned by the runtime user, so a fresh named volume mounted there copies that
# ownership on first use (the SQLite database for OAuth lives there).
RUN groupadd --gid 10001 agentpages \
    && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /nonexistent \
        --shell /usr/sbin/nologin agentpages \
    && mkdir -p /data && chown 10001:10001 /data

COPY --from=builder /app/.venv /app/.venv

ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

USER 10001:10001
EXPOSE 8080
CMD ["agentpages-mcp", "--http", "--host", "0.0.0.0", "--port", "8080"]
