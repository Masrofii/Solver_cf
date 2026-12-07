# GoLogin Farm — Railway / Docker image
#
# Contains: Python app (bot, panel, gateway, farmer) + patched Chromium
# (patchright) used for signups. The Turnstile solver runs as a separate
# Railway service (see deploy/railway/solver/).
FROM python:3.12-slim-bookworm

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    STORAGE_DIR=/data/storage

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Dependencies first so code changes don't invalidate the wheel layer.
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Patchright's patched Chromium + the shared libraries it needs.
RUN patchright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/*

COPY . .
RUN chmod +x deploy/railway/entrypoint.sh

# Panel ($PORT at runtime), HTTP gateway, SOCKS5 gateway.
EXPOSE 8080 10000 1080

ENTRYPOINT ["/bin/bash", "deploy/railway/entrypoint.sh"]
# No CMD: the entrypoint defaults to "all" and honours RUN_MODE, so one image
# can run as the master (all) or as a worker (RUN_MODE="worker 8").
