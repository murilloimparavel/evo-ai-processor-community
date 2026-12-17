FROM ghcr.io/astral-sh/uv:0.11.33 AS uv
FROM oven/bun:1.4.5 AS bun
FROM docker:29-cli AS docker-cli
FROM node:24.24.0-bookworm-slim AS node

FROM cgr.dev/chainguard/wolfi-base:latest AS base

RUN apk upgrade --no-cache && apk add --no-cache python-3.11 ca-certificates

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    VIRTUAL_ENV=/opt/venv \
    PATH="/opt/venv/bin:$PATH"

COPY --from=uv /uv /uvx /usr/local/bin/

FROM base AS dependencies
RUN apk add --no-cache build-base python-3.11-dev postgresql-18-dev
COPY requirements.txt ./
RUN uv venv --python /usr/bin/python3.11 "$VIRTUAL_ENV" && uv pip install --no-cache -r requirements.txt

FROM base AS runtime
# Compose uses curl for health checks. MCP stdio servers can use npx or Docker CLI.
RUN apk add --no-cache curl libpq-18 libstdc++ tzdata
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=bun /usr/local/bin/bun /usr/local/bin/bun
COPY --from=docker-cli /usr/local/bin/docker /usr/local/bin/docker
# npm 12.2.3 still bundles tar 7. Use Bun for MCP package execution, keeping
# Node as the interpreter for Node shebangs. Only npx-style MCP launches
# (npx [-y|--yes] package [args]) are supported, not the general npm CLI.
RUN printf '%s\n' '#!/bin/sh' 'exec bun x "$@"' > /usr/local/bin/npx \
    && chmod 755 /usr/local/bin/npx && test "$(node --version)" = v24.24.0 && docker --version \
    && test "$(npx -y semver@7.7.4 1.2.3)" = 1.2.3 \
    && test "$(npx --yes semver@7.7.4 1.2.3)" = 1.2.3 \
    && rm -rf /root/.bun/install/cache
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
RUN uv pip install --no-cache -e . --no-deps && uv pip check && python -c "from zoneinfo import ZoneInfo; ZoneInfo('UTC'); ZoneInfo('America/Sao_Paulo')"

ENV PORT=8000 \
    HOST=0.0.0.0 \
    DEBUG=false

# Expose port
EXPOSE 8000

CMD ["sh", "-c", "alembic upgrade head && python -m scripts.run_seeders && uvicorn src.main:app --host $HOST --port $PORT"]
