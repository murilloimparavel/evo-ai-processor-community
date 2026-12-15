FROM ghcr.io/astral-sh/uv:0.11.16 AS uv
FROM node:24-bookworm-slim AS node
FROM docker:29-cli AS docker-cli

FROM python:3.11-slim-trixie AS base

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    VIRTUAL_ENV=/opt/venv \
    PATH="/opt/venv/bin:$PATH"

COPY --from=uv /uv /uvx /usr/local/bin/

FROM base AS dependencies
RUN apt-get update && apt-get install -y --no-install-recommends build-essential libpq-dev \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt ./
RUN uv venv "$VIRTUAL_ENV" && uv pip install --no-cache -r requirements.txt

FROM base AS runtime
# Compose uses curl for health checks. MCP stdio servers can use npx or Docker CLI.
# Build backends run in uv's isolated build environments, outside the runtime.
RUN python -m pip uninstall -y setuptools wheel \
    && apt-get update && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends curl libpq5 libstdc++6 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
COPY --from=docker-cli /usr/local/bin/docker /usr/local/bin/docker
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && npx --version && docker --version
COPY --from=dependencies /opt/venv /opt/venv
COPY requirements.txt ./

# Copy source code (this invalidates cache only when code changes)
COPY src/ ./src/
COPY README.md ./README.md
COPY pyproject.toml ./pyproject.toml
COPY scripts/ ./scripts/
COPY migrations/ ./migrations/
COPY alembic.ini ./alembic.ini

# Install the package in editable mode using UV (no deps since they're already installed)
RUN uv pip install --no-cache -e . --no-deps && uv pip check

ENV PORT=8000 \
    HOST=0.0.0.0 \
    DEBUG=false

# Expose port
EXPOSE 8000

CMD ["sh", "-c", "alembic upgrade head && python -m scripts.run_seeders && uvicorn src.main:app --host $HOST --port $PORT"]
