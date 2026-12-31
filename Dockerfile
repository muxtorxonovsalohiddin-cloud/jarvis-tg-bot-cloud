FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Asia/Tashkent \
    PIP_NO_CACHE_DIR=1

RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends ffmpeg tzdata ca-certificates curl xz-utils \
    && curl -fsSL https://nodejs.org/dist/v22.14.0/node-v22.14.0-linux-x64.tar.xz | tar -xJ -C /usr/local --strip-components=1 \
    && node --version \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY bgutil/package.json bgutil/package-lock.json ./bgutil/
RUN cd /app/bgutil && npm ci --omit=dev --ignore-scripts --no-audit --no-fund && npm cache clean --force

COPY bgutil/build ./bgutil/build
COPY jarvis_telegram_bot.py daily_report.py server_bootstrap.py ./

EXPOSE 10000

CMD ["python", "server_bootstrap.py"]
