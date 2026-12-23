FROM python:3.11-slim

# unrar + 7z for archive extraction, curl for the container health check
RUN apt-get update && apt-get install -y --no-install-recommends \
        unrar-free p7zip-full ca-certificates \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Persistent data lives under /data (Render disk mount point)
ENV ULP_DB_PATH=/data/ulp.db \
    KEYS_DB_PATH=/data/ulp.db \
    ADDR_CONFIG_PATH=/data/addr_config.json \
    BOT_STATE_PATH=/data/bot_state.pkl
RUN mkdir -p /data
VOLUME ["/data"]

# Render Web Service routes to $PORT — health.py binds it when PORT is set
EXPOSE 8080

CMD ["python", "-u", "bot.py"]
