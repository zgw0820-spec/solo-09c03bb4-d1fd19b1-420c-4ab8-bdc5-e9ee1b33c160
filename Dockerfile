# Core Framebuffer Cropper — stdlib-only Python service.
# Build:  docker compose build   (or: docker build -t core-cropper .)
# Run:    docker compose up -d
FROM python:3.11-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    HOST=0.0.0.0 \
    PORT=8080 \
    CORE_SHRINK_DATA=/data \
    CROPPER_UPLOAD_IDLE_TIMEOUT=60

WORKDIR /app

# Only the application package is needed (web assets live inside app/web).
COPY app ./app

RUN groupadd --system --gid 10001 coreuser \
    && useradd --system --uid 10001 --gid coreuser --home-dir /data --shell /usr/sbin/nologin coreuser \
    && mkdir -p /data \
    && chown -R coreuser:coreuser /data /app

VOLUME ["/data"]
EXPOSE 8080

USER coreuser

HEALTHCHECK --interval=10s --timeout=5s --start-period=5s --retries=5 \
    CMD python3 -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('PORT','8080')+'/api/health', timeout=3)" || exit 1

# `python -m app.server` reads HOST/PORT/CORE_SHRINK_DATA from the environment.
CMD ["python3", "-m", "app.server"]
