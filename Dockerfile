FROM python:3.12-slim-bookworm

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# Headed Chromium + Xvfb for patchright; libgl/glib for ddddocr (opencv).
RUN apt-get update && apt-get install -y --no-install-recommends \
        chromium \
        xvfb xauth \
        libnss3 libatk1.0-0 libatk-bridge2.0-0 libcups2 libdrm2 libgbm1 \
        libasound2 libpango-1.0-0 libcairo2 libxkbcommon0 \
        libgl1 libglib2.0-0 fonts-liberation \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY solver.py .
RUN mkdir -p /app/samples

ENV CHROMIUM_PATH=/usr/bin/chromium \
    SAMPLES_DIR=/app/samples

# Render injects $PORT; solver.py listens on $SOLVER_LISTEN.
CMD ["sh", "-c", "SOLVER_LISTEN=0.0.0.0:${PORT:-8192} exec xvfb-run -a -s '-screen 0 1280x800x24' python3 /app/solver.py"]
