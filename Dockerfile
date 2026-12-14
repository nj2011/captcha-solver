FROM python:3.12-slim-bookworm

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    EXTENSION_PATH=/app/extension

RUN apt-get update && apt-get install -y --no-install-recommends \
        xvfb xauth \
        libnss3 libatk1.0-0 libatk-bridge2.0-0 libcups2 libdrm2 libgbm1 \
        libasound2 libpango-1.0-0 libcairo2 libxkbcommon0 \
        libgl1 libglib2.0-0 fonts-liberation libatomic1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt && playwright install --with-deps chromium

COPY server.py docker-entrypoint.sh ./
COPY extension ./extension
RUN chmod +x /app/docker-entrypoint.sh

# Server reads $PORT and $CAPTCHA_PLUGIN_KEY (2captcha-compatible key).
ENTRYPOINT ["/app/docker-entrypoint.sh"]
