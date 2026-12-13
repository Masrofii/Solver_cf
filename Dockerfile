FROM python:3.11-slim

# unrar + 7z for archive extraction, and runtime deps
RUN apt-get update && apt-get install -y --no-install-recommends \
        unrar-free p7zip-full \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Persist the licence DB on a mounted volume so redeems survive restarts.
ENV KEYS_DB_PATH=/data/keys.db
VOLUME ["/data"]

CMD ["python", "-u", "bot.py"]
