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

# Non-root user. NOTE: this user must be able to read AND delete the media
# files on the mounted volumes (purge uses os.remove). Set PUID/PGID at build
# or run time to match the owner of your media on the host. See README.
ARG PUID=1000
ARG PGID=1000
RUN groupadd -g "${PGID}" appgrp 2>/dev/null || true \
 && useradd -u "${PUID}" -g "${PGID}" -M -s /usr/sbin/nologin appusr 2>/dev/null || true

EXPOSE 8080

# Healthcheck hits the unauthenticated /healthz endpoint
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3).status==200 else 1)"

USER appusr

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]
