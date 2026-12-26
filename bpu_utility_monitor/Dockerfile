FROM python:3.12-slim-bookworm
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
RUN apt-get update && apt-get install -y --no-install-recommends poppler-utils libzbar0 tzdata ca-certificates && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir playwright==1.62.0 paho-mqtt==2.1.0 websocket-client==1.8.0 pillow==13.0.0 \
    && python -m playwright install --with-deps chromium \
    && chmod -R a+rX /ms-playwright \
    && groupadd -r bpu && useradd -r -g bpu -d /data/store bpu
WORKDIR /app
COPY authenticator.py monitor.py portal_sync.py addon.py rates.py history.py ha_stats.py ./
CMD ["python", "/app/addon.py"]
