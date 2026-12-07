# Cloudflare Turnstile solver — Railway service
#
# Build this directory as its own Railway service:
#   railway up --service solver --path deploy/railway/solver
#
# It serves /solve and /health on :6767 and is reached over Railway's private
# network at http://solver.railway.internal:6767 (no public domain needed).
FROM node:22-bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive \
    NODE_ENV=production \
    PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1 \
    PORT=6767 \
    POOL_SIZE=8

# xvfb lets the headed Chromium (required by Turnstile) run without a display.
RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 python3-venv xvfb xauth ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

# Patchright's Chromium is what server.js launches (findPatchrightExe()).
RUN python3 -m venv /opt/patchright \
    && /opt/patchright/bin/pip install --no-cache-dir patchright \
    && /opt/patchright/bin/patchright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/*

ENV PATH="/opt/patchright/bin:${PATH}"

WORKDIR /app

COPY package.json package-lock.json ./
RUN npm ci --omit=dev \
    && rm -rf /root/.npm

COPY server.js ./

EXPOSE 6767

HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${PORT}/health" || exit 1

CMD ["xvfb-run", "-a", "--server-args=-screen 0 1280x1024x24", "node", "server.js"]
