FROM python:3.12-slim

# TZ decides the timestamps in file names and logs. Override it in compose.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Asia/Taipei \
    STREAMCAP_CONFIG_DIR=/app/config \
    STREAMCAP_DOWNLOAD_DIR=/app/downloads \
    STREAMCAP_LOG_DIR=/app/logs

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /src
COPY pyproject.toml README.md ./
COPY streamcap ./streamcap
RUN pip install --no-cache-dir . && rm -rf /src

WORKDIR /app

EXPOSE 6006
VOLUME ["/app/config", "/app/downloads", "/app/logs"]
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('PORT', '6006') + '/healthz', timeout=4)"

# SIGTERM makes StreamCap stop every recording cleanly before it exits.
STOPSIGNAL SIGTERM
CMD ["python", "-m", "streamcap"]
