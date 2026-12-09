#!/usr/bin/env bash
# Bootstrap a Linux VPS as a GoLogin farm worker host.
#
#   sudo bash deploy/vps/bootstrap.sh
#
# Idempotent. Tested on CentOS 7 (kernel 3.10, yum EOL) and Debian/Ubuntu.
# On CentOS/RHEL 7 it installs Docker's static 24.0.9 binaries because the
# distribution repositories are no longer usable; on Debian/Ubuntu it uses
# the distro docker.io package.
set -euo pipefail

DOCKER_VERSION="${DOCKER_VERSION:-24.0.9}"
DEPLOY_USER="${DEPLOY_USER:-${SUDO_USER:-admin}}"

log() { printf '[bootstrap] %s\n' "$*"; }
die() { printf '[bootstrap] ERROR: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run as root: sudo bash $0"
id "$DEPLOY_USER" >/dev/null 2>&1 || die "deploy user '$DEPLOY_USER' does not exist"
DEPLOY_GROUP="${DEPLOY_GROUP:-$(id -gn "$DEPLOY_USER")}"

# Kernel pieces Docker's bridge networking needs. Harmless if already loaded.
modprobe overlay 2>/dev/null || true
modprobe br_netfilter 2>/dev/null || true

mkdir -p /etc/sysctl.d
cat > /etc/sysctl.d/99-docker.conf <<'EOF'
net.bridge.bridge-nf-call-iptables = 1
net.bridge.bridge-nf-call-ip6tables = 1
net.ipv4.ip_forward = 1
EOF
sysctl --system >/dev/null 2>&1 || true

install_static_docker() {
    log "installing Docker ${DOCKER_VERSION} from static binaries"
    local tmp
    tmp="$(mktemp -d)"

    curl -fsSL -o "$tmp/docker.tgz" \
        "https://download.docker.com/linux/static/stable/x86_64/docker-${DOCKER_VERSION}.tgz"
    tar -xzf "$tmp/docker.tgz" -C /usr/local/bin --strip-components=1
    chmod +x /usr/local/bin/docker /usr/local/bin/dockerd /usr/local/bin/docker-init \
             /usr/local/bin/docker-proxy /usr/local/bin/containerd \
             /usr/local/bin/containerd-shim* /usr/local/bin/ctr /usr/local/bin/runc 2>/dev/null || true

    # sudo's secure_path on CentOS does not always include /usr/local/bin.
    ln -sf /usr/local/bin/docker /usr/bin/docker
    ln -sf /usr/local/bin/dockerd /usr/bin/dockerd

    mkdir -p /etc/docker
    cat > /etc/docker/daemon.json <<'EOF'
{
  "storage-driver": "overlay2",
  "log-driver": "json-file",
  "log-opts": {"max-size": "50m", "max-file": "3"}
}
EOF

    cat > /etc/systemd/system/docker.service <<'EOF'
[Unit]
Description=Docker Application Container Engine
Documentation=https://docs.docker.com
After=network-online.target
Wants=network-online.target

[Service]
Type=notify
ExecStart=/usr/local/bin/dockerd
ExecReload=/bin/kill -s HUP $MAINPID
TimeoutSec=0
RestartSec=2
Restart=always
LimitNOFILE=infinity
LimitNPROC=infinity
LimitCORE=infinity
TasksMax=infinity
Delegate=yes
KillMode=process
OOMScoreAdjust=-500

[Install]
WantedBy=multi-user.target
EOF

    systemctl daemon-reload
    systemctl enable docker
    systemctl restart docker
    rm -rf "$tmp"
}

if command -v docker >/dev/null 2>&1; then
    log "docker already installed: $(docker --version)"
    systemctl enable docker >/dev/null 2>&1 || true
    systemctl is-active docker >/dev/null 2>&1 || systemctl restart docker
elif command -v apt-get >/dev/null 2>&1; then
    log "installing docker.io via apt"
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq
    apt-get install -y -qq docker.io curl ca-certificates >/dev/null
    systemctl enable docker
    systemctl restart docker
elif command -v yum >/dev/null 2>&1; then
    install_static_docker
else
    die "unsupported distribution: neither apt-get nor yum found"
fi

for _ in $(seq 1 30); do
    docker info >/dev/null 2>&1 && break
    sleep 1
done
docker info >/dev/null 2>&1 || die "docker daemon did not start"

log "docker ready: $(docker --version)"
log "storage: $(docker info --format 'driver={{.Driver}} kernel={{.KernelVersion}}')"

install -d -o "$DEPLOY_USER" -g "$DEPLOY_GROUP" /opt/gologin
log "done; deploy user=$DEPLOY_USER app=/opt/gologin"
