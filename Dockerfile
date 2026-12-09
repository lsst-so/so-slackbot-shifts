# syntax=docker/dockerfile:1
#
# Long-running image: the container stays up and syncs the Slack groups every
# day at SYNC_TIME (default 08:00 America/Santiago). Each sync runs in a
# short-lived child process, so memory does not build up (see
# so_shifts_slackbot/service.py and docs/deployment.md).

# --- build: install the locked dependencies into /app/.venv -----------------
FROM python:3.13-slim AS build

COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app

# Dependencies first, so code changes reuse this layer.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

COPY so_shifts_slackbot/ ./so_shifts_slackbot/
RUN uv sync --frozen --no-dev --no-editable

# --- runtime -----------------------------------------------------------------
FROM python:3.13-slim

# tini as PID 1 forwards SIGTERM to the service, which then stops after the
# current sync, and reaps the sync child processes.
RUN apt-get update \
    && apt-get install -y --no-install-recommends tini \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/app/.venv/bin:$PATH"

COPY --from=build /app/.venv /app/.venv

# All settings come from the environment, including the Google token
# (GSPREAD_TOKEN_JSON); nothing is written to disk.
RUN useradd --system --create-home --uid 1000 shiftsbot
USER shiftsbot
WORKDIR /home/shiftsbot

# The source label lets GitHub Container Registry link the image to this repo.
LABEL org.opencontainers.image.source="https://github.com/lsst-so/so-slackbot-shifts" \
      org.opencontainers.image.description="Rubin Observatory shifts Slack bot: syncs Slack user groups from the Unified Summit Shifts Schedule"

# Default: the service. For a one-off run, override the command, e.g.
#   docker run … ghcr.io/lsst-so/so-slackbot-shifts shifts-slackbot --dry-run
ENTRYPOINT ["tini", "--"]
CMD ["shifts-slackbot-service"]
