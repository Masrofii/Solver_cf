# SSH Gateway — isolated SSH accounts over Cloudflare Tunnel
# Runs on a Render Docker web service with a persistent disk mounted at /data.
FROM cloudflare/cloudflared:latest AS cloudflared

# Tiny LD_PRELOAD shim so sshd works without CAP_AUDIT_WRITE (Render drops it).
FROM debian:bookworm-slim AS audit-shim
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/*
COPY noaudit.c /tmp/noaudit.c
RUN gcc -shared -fPIC -O2 -Wall -o /libnoaudit.so /tmp/noaudit.c

FROM debian:bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PORT=8080 \
    GATEWAY_DATA_DIR=/data \
    GATEWAY_SSH_HOSTNAME=ssh.commandor.my.id \
    GATEWAY_WEB_HOSTNAME=gateway.commandor.my.id \
    HEALTH_INTERVAL_SEC=60 \
    GATEWAY_QUOTA_CHECK_INTERVAL_SEC=2

RUN apt-get update && apt-get install -y --no-install-recommends \
        openssh-server \
        python3 \
        ca-certificates \
        tini \
        procps \
        coreutils \
        util-linux \
        passwd \
        adduser \
        tailscale \
    && rm -rf /var/lib/apt/lists/*

COPY --from=cloudflared /usr/local/bin/cloudflared /usr/local/bin/cloudflared
COPY --from=audit-shim /libnoaudit.so /usr/local/lib/libnoaudit.so

RUN mkdir -p /data /run/sshd /usr/local/bin \
    && chmod 755 /usr/local/bin/cloudflared /usr/local/lib/libnoaudit.so

COPY gwcommon.py gwweb.py gateway.py gwshell.py /usr/local/bin/
COPY gw-shell /usr/local/bin/gw-shell

RUN chmod 755 /usr/local/bin/gateway.py /usr/local/bin/gwshell.py /usr/local/bin/gwweb.py /usr/local/bin/gw-shell \
    && printf '#!/bin/sh\nexec python3 /usr/local/bin/gwweb.py --motd "$@"\n' > /usr/local/bin/gw-motd \
    && chmod 755 /usr/local/bin/gw-motd

# 8080: HTTP login/status page for Cloudflare Tunnel ingress
# $PORT (set by Render, default 8080): Render web service health check + routing
EXPOSE 8080

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python3", "-u", "/usr/local/bin/gateway.py"]
