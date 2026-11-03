# syntax=docker/dockerfile:1

FROM python:3.12-slim

# Avoid interactive prompts, write .pyc off, unbuffered logs for docker logs
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Install dependencies first for better layer caching
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application code
COPY core ./core
COPY models ./models
COPY app ./app

# Non-root user. It must own (or be able to remove) the symlinks under /mnt/plex: the only thing
# v3 ever deletes on disk is a broken symlink there (never a real file, never anything on the
# InfiniDysk mount). Set PUID/PGID to the owner of those symlinks on the host. See README.
ARG PUID=1000
ARG PGID=1000
RUN groupadd -g "${PGID}" appgrp 2>/dev/null || true \
 && useradd -u "${PUID}" -g "${PGID}" -M -s /usr/sbin/nologin appusr 2>/dev/null || true \
 && mkdir -p /config && chown "${PUID}:${PGID}" /config

EXPOSE 8080

# Healthcheck hits the unauthenticated /healthz endpoint
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3).status==200 else 1)"

USER appusr

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]
