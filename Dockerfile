# syntax=docker/dockerfile:1.6
#
# microstructure-research — container image
#
# Multi-stage build:
#   1. builder : install Python dependencies into a user-local prefix
#   2. runtime : minimal image, non-root user, runs the FastAPI app
#
# Build:   docker build -t microstructure-research:latest .
# Run:     docker run --rm -p 8000:8000 --env-file .env microstructure-research:latest

ARG PYTHON_VERSION=3.12

# -----------------------------------------------------------------------------
# Stage 1: builder
# -----------------------------------------------------------------------------
FROM python:${PYTHON_VERSION}-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /build

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        build-essential \
        gcc \
        libgomp1 \
    && rm -rf /var/lib/apt/lists/*

# Copy only the requirements first to maximize Docker layer caching.
COPY project003/requirements.txt ./requirements.txt

RUN pip install --user --no-cache-dir -r requirements.txt

# -----------------------------------------------------------------------------
# Stage 2: runtime
# -----------------------------------------------------------------------------
FROM python:${PYTHON_VERSION}-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/home/app/.local/bin:${PATH}" \
    PYTHONPATH="/app"

# libgomp1 is required by xgboost at runtime.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        libgomp1 \
        curl \
        tini \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --shell /bin/bash --uid 1000 app

WORKDIR /app

# Copy installed Python packages from builder into the app user's local site.
COPY --from=builder --chown=app:app /root/.local /home/app/.local

# Copy application source.
COPY --chown=app:app project003 /app/project003

USER app

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD curl --silent --fail http://127.0.0.1:8000/healthz || exit 1

ENTRYPOINT ["/usr/bin/tini", "--", "uvicorn", "project003.app:app", "--host", "0.0.0.0", "--port", "8000"]
