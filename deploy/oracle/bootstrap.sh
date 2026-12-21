#!/usr/bin/env bash
# Idempotent Oracle Cloud Always Free (Ubuntu 24.04 ARM64) bootstrap script for NEXUS.
#
# Usage:
#   sudo bash deploy/oracle/bootstrap.sh
#   sudo BLOCK_DEVICE=/dev/oracleoci/oraclevdb bash deploy/oracle/bootstrap.sh
#
# Optional environment overrides:
#   NEXUS_USER                 Non-root deploy user name (default: nexus)
#   NEXUS_UID                  UID/GID matching container user (default: 10001)
#   APP_DIR                    Application checkout path (default: /opt/nexus)
#   DATA_DIR                   Persistent block volume mount point (default: /data)
#   SECRETS_DIR                Host secrets directory (default: /etc/nexus/secrets)
#   BLOCK_DEVICE               Optional attached Oracle block volume (e.g. /dev/oracleoci/oraclevdb)
#   COPY_SSH_KEYS_FROM         Optional user whose authorized_keys to seed (default: ubuntu)

set -euo pipefail

NEXUS_USER="${NEXUS_USER:-nexus}"
NEXUS_UID="${NEXUS_UID:-10001}"
NEXUS_GID="${NEXUS_GID:-10001}"
APP_DIR="${APP_DIR:-/opt/nexus}"
DATA_DIR="${DATA_DIR:-/data}"
SECRETS_DIR="${SECRETS_DIR:-/etc/nexus/secrets}"
BLOCK_DEVICE="${BLOCK_DEVICE:-}"
COPY_SSH_KEYS_FROM="${COPY_SSH_KEYS_FROM:-ubuntu}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DEPLOY_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

log() {
    printf '[%s] [nexus-bootstrap] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"
}

die() {
    printf '[%s] [nexus-bootstrap] ERROR: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2
    exit 1
}

require_root() {
    if [ "${EUID}" -ne 0 ]; then
        die "Run this script as root (for example: sudo bash deploy/oracle/bootstrap.sh)"
    fi
}

check_os() {
    if [ -r /etc/os-release ]; then
        # shellcheck disable=SC1091
        . /etc/os-release
        log "Detected OS: ${PRETTY_NAME:-unknown} (arch: $(uname -m))"
        if [ "${ID:-}" != "ubuntu" ]; then
            log "Warning: This script targets Ubuntu 24.04 ARM64; proceeding carefully on ${ID:-unknown}"
        fi
    fi
}

ensure_deploy_user() {
    if ! getent group "$NEXUS_USER" >/dev/null 2>&1; then
        log "Creating group $NEXUS_USER (gid=$NEXUS_GID)"
        groupadd --gid "$NEXUS_GID" "$NEXUS_USER"
    fi

    if ! id -u "$NEXUS_USER" >/dev/null 2>&1; then
        log "Creating non-root deploy user $NEXUS_USER (uid=$NEXUS_UID)"
        useradd \
            --uid "$NEXUS_UID" \
            --gid "$NEXUS_USER" \
            --create-home \
            --shell /bin/bash \
            "$NEXUS_USER"
    fi

    local nexus_home ssh_dir
    nexus_home="$(getent passwd "$NEXUS_USER" | cut -d: -f6)"
    ssh_dir="${nexus_home}/.ssh"
    install -d -m 0700 -o "$NEXUS_USER" -g "$NEXUS_USER" "$ssh_dir"

    if [ ! -f "${ssh_dir}/authorized_keys" ] && [ -n "$COPY_SSH_KEYS_FROM" ]; then
        local src_home src_keys
        src_home="$(getent passwd "$COPY_SSH_KEYS_FROM" 2>/dev/null | cut -d: -f6 || true)"
        src_keys="${src_home}/.ssh/authorized_keys"
        if [ -n "$src_home" ] && [ -f "$src_keys" ]; then
            log "Seeding ${ssh_dir}/authorized_keys from ${COPY_SSH_KEYS_FROM}"
            install -m 0600 -o "$NEXUS_USER" -g "$NEXUS_USER" "$src_keys" "${ssh_dir}/authorized_keys"
        fi
    fi
}

install_base_packages() {
    log "Updating apt metadata and installing base security and operations packages"
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -y
    apt-get install -y --no-install-recommends \
        apt-listchanges \
        ca-certificates \
        curl \
        fail2ban \
        git \
        gnupg \
        jq \
        lsb-release \
        openssl \
        rclone \
        sqlite3 \
        ufw \
        unattended-upgrades
}

install_docker() {
    if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
        log "Docker Engine and Docker Compose plugin already installed"
    else
        log "Installing Docker Engine and Docker Compose plugin from official Docker repository"
        install -m 0755 -d /etc/apt/keyrings
        if [ ! -f /etc/apt/keyrings/docker.asc ]; then
            curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
            chmod a+r /etc/apt/keyrings/docker.asc
        fi

        local arch codename
        arch="$(dpkg --print-architecture)"
        # shellcheck disable=SC1091
        codename="$(. /etc/os-release && printf '%s' "${VERSION_CODENAME}")"

        cat <<EOF > /etc/apt/sources.list.d/docker.list
deb [arch=${arch} signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu ${codename} stable
EOF

        export DEBIAN_FRONTEND=noninteractive
        apt-get update -y
        apt-get install -y \
            docker-ce \
            docker-ce-cli \
            containerd.io \
            docker-buildx-plugin \
            docker-compose-plugin
    fi

    usermod -aG docker "$NEXUS_USER"
    systemctl enable --now docker
}

configure_docker_logging() {
    log "Configuring Docker daemon log rotation in /etc/docker/daemon.json"
    install -d -m 0755 /etc/docker

    local tmp_file
    tmp_file="$(mktemp)"
    cat <<'EOF' > "$tmp_file"
{
  "log-driver": "json-file",
  "log-opts": {
    "max-size": "10m",
    "max-file": "5"
  },
  "live-restore": true
}
EOF

    if [ ! -f /etc/docker/daemon.json ] || ! cmp -s "$tmp_file" /etc/docker/daemon.json; then
        install -m 0644 "$tmp_file" /etc/docker/daemon.json
        systemctl restart docker
    fi
    rm -f "$tmp_file"
}

configure_ufw() {
    log "Configuring UFW firewall (allow 22/tcp, 80/tcp, 443/tcp, 443/udp only)"
    ufw default deny incoming
    ufw default allow outgoing
    ufw allow 22/tcp comment 'SSH'
    ufw allow 80/tcp comment 'HTTP'
    ufw allow 443/tcp comment 'HTTPS'
    ufw allow 443/udp comment 'HTTP3'
    ufw --force enable
}

configure_fail2ban() {
    log "Configuring fail2ban SSH jail"
    install -d -m 0755 /etc/fail2ban/jail.d
    cat <<'EOF' > /etc/fail2ban/jail.d/nexus-sshd.local
[sshd]
enabled = true
port = ssh
backend = systemd
maxretry = 5
findtime = 10m
bantime = 1h
EOF
    systemctl enable --now fail2ban
    systemctl restart fail2ban
}

configure_unattended_upgrades() {
    log "Configuring unattended security upgrades"
    cat <<'EOF' > /etc/apt/apt.conf.d/20auto-upgrades
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Download-Upgradeable-Packages "1";
APT::Periodic::AutocleanInterval "7";
APT::Periodic::Unattended-Upgrade "1";
EOF

    cat <<'EOF' > /etc/apt/apt.conf.d/51nexus-unattended-upgrades
Unattended-Upgrade::Automatic-Reboot "false";
Unattended-Upgrade::Remove-Unused-Dependencies "true";
Unattended-Upgrade::Remove-Unused-Kernel-Packages "true";
EOF

    systemctl enable --now unattended-upgrades
}

mount_block_volume() {
    if [ -z "$BLOCK_DEVICE" ]; then
        log "BLOCK_DEVICE not set; using existing filesystem at $DATA_DIR"
        return 0
    fi

    [ -b "$BLOCK_DEVICE" ] || die "BLOCK_DEVICE is not a block device: $BLOCK_DEVICE"
    install -d -m 0755 "$DATA_DIR"

    if mountpoint -q "$DATA_DIR"; then
        log "$DATA_DIR is already mounted; skipping format and mount"
    else
        local fstype
        fstype="$(blkid -o value -s TYPE "$BLOCK_DEVICE" 2>/dev/null || true)"
        if [ -z "$fstype" ]; then
            log "Formatting uninitialized block volume $BLOCK_DEVICE as ext4"
            mkfs.ext4 -F -L nexus-data "$BLOCK_DEVICE"
            fstype="ext4"
        else
            log "Detected existing filesystem ($fstype) on $BLOCK_DEVICE; preserving data"
        fi

        local uuid
        uuid="$(blkid -o value -s UUID "$BLOCK_DEVICE")"
        [ -n "$uuid" ] || die "Could not read UUID for $BLOCK_DEVICE"

        if ! grep -q "UUID=${uuid}" /etc/fstab; then
            log "Adding UUID=${uuid} mount entry for $DATA_DIR to /etc/fstab"
            printf 'UUID=%s %s %s defaults,nofail,_netdev 0 2\n' "$uuid" "$DATA_DIR" "$fstype" >> /etc/fstab
        fi

        mount "$DATA_DIR"
        log "Mounted $BLOCK_DEVICE at $DATA_DIR"
    fi
}

prepare_directories_and_secrets() {
    log "Creating application, data, and secrets directories"
    install -d -m 0755 -o "$NEXUS_USER" -g "$NEXUS_USER" "$APP_DIR"
    install -d -m 0750 -o "$NEXUS_USER" -g "$NEXUS_USER" \
        "$DATA_DIR" \
        "${DATA_DIR}/control" \
        "${DATA_DIR}/tenants" \
        "${DATA_DIR}/logs" \
        "${DATA_DIR}/backups"

    install -d -m 0700 -o "$NEXUS_USER" -g "$NEXUS_USER" "$SECRETS_DIR"

    local created_secret=false
    if [ ! -f "${SECRETS_DIR}/master.key" ]; then
        log "Generating new master secret key at ${SECRETS_DIR}/master.key (mode 0600)"
        umask 0077
        openssl rand -base64 32 > "${SECRETS_DIR}/master.key"
        chown "${NEXUS_USER}:${NEXUS_USER}" "${SECRETS_DIR}/master.key"
        chmod 0600 "${SECRETS_DIR}/master.key"
        created_secret=true
    fi

    if [ ! -f "${SECRETS_DIR}/backup.key" ]; then
        log "Generating new backup encryption key at ${SECRETS_DIR}/backup.key (mode 0600)"
        umask 0077
        openssl rand -base64 32 > "${SECRETS_DIR}/backup.key"
        chown "${NEXUS_USER}:${NEXUS_USER}" "${SECRETS_DIR}/backup.key"
        chmod 0600 "${SECRETS_DIR}/backup.key"
        created_secret=true
    fi

    if [ "$created_secret" = "true" ]; then
        log "IMPORTANT: Back up ${SECRETS_DIR}/master.key and ${SECRETS_DIR}/backup.key offline outside this VM and outside R2."
    fi
}

install_unit_file() {
    local src_rel="$1"
    local dest="$2"
    local mode="$3"
    if [ -f "${REPO_DEPLOY_DIR}/${src_rel}" ]; then
        install -m "$mode" "${REPO_DEPLOY_DIR}/${src_rel}" "$dest"
        return 0
    fi
    return 1
}

install_disk_guard_and_systemd() {
    log "Installing disk-space guard script and systemd units"

    if ! install_unit_file "disk-guard.sh" /usr/local/bin/nexus-disk-guard.sh 0755; then
        cat <<'EOF' > /usr/local/bin/nexus-disk-guard.sh
#!/usr/bin/env bash
set -euo pipefail
THRESHOLD="${DISK_ALERT_THRESHOLD_PCT:-80}"
for path in / /data; do
    [ -d "$path" ] || continue
    pct="$(df -P "$path" | awk 'NR==2 {gsub(/%/, "", $5); print $5}')"
    if [ -n "$pct" ] && [ "$pct" -ge "$THRESHOLD" ]; then
        logger -p daemon.warning -t nexus-disk-guard "NEXUS disk alert: ${path}=${pct}% (>= ${THRESHOLD}%)"
        exit 1
    fi
done
EOF
        chmod 0755 /usr/local/bin/nexus-disk-guard.sh
    fi

    if ! install_unit_file "systemd/nexus.service" /etc/systemd/system/nexus.service 0644; then
        cat <<EOF > /etc/systemd/system/nexus.service
[Unit]
Description=NEXUS Production Stack (Docker Compose)
After=network-online.target docker.service
Wants=network-online.target
Requires=docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
User=${NEXUS_USER}
Group=${NEXUS_USER}
WorkingDirectory=${APP_DIR}
ExecStart=/usr/bin/docker compose up -d --remove-orphans
ExecStop=/usr/bin/docker compose down
ExecReload=/usr/bin/docker compose up -d --remove-orphans
TimeoutStartSec=300
TimeoutStopSec=120

[Install]
WantedBy=multi-user.target
EOF
    fi

    if ! install_unit_file "systemd/nexus-backup.service" /etc/systemd/system/nexus-backup.service 0644; then
        cat <<EOF > /etc/systemd/system/nexus-backup.service
[Unit]
Description=NEXUS Nightly Encrypted SQLite Backup
After=network-online.target docker.service nexus.service
Wants=network-online.target

[Service]
Type=oneshot
User=${NEXUS_USER}
Group=${NEXUS_USER}
WorkingDirectory=${APP_DIR}
ExecStart=/usr/bin/docker compose --profile backup run --rm backup
Nice=10
IOSchedulingClass=best-effort
IOSchedulingPriority=6
EOF
    fi

    if ! install_unit_file "systemd/nexus-backup.timer" /etc/systemd/system/nexus-backup.timer 0644; then
        cat <<'EOF' > /etc/systemd/system/nexus-backup.timer
[Unit]
Description=Run NEXUS nightly encrypted SQLite backup

[Timer]
OnCalendar=*-*-* 03:15:00 UTC
RandomizedDelaySec=15m
Persistent=true
Unit=nexus-backup.service

[Install]
WantedBy=timers.target
EOF
    fi

    if ! install_unit_file "systemd/nexus-disk-guard.service" /etc/systemd/system/nexus-disk-guard.service 0644; then
        cat <<'EOF' > /etc/systemd/system/nexus-disk-guard.service
[Unit]
Description=NEXUS Disk Space Guard
After=local-fs.target

[Service]
Type=oneshot
ExecStart=/usr/local/bin/nexus-disk-guard.sh
EOF
    fi

    if ! install_unit_file "systemd/nexus-disk-guard.timer" /etc/systemd/system/nexus-disk-guard.timer 0644; then
        cat <<'EOF' > /etc/systemd/system/nexus-disk-guard.timer
[Unit]
Description=Check NEXUS filesystem usage every 15 minutes

[Timer]
OnBootSec=5m
OnUnitActiveSec=15m
Unit=nexus-disk-guard.service

[Install]
WantedBy=timers.target
EOF
    fi

    systemctl daemon-reload
    systemctl enable nexus.service
    systemctl enable --now nexus-backup.timer
    systemctl enable --now nexus-disk-guard.timer
}

main() {
    require_root
    check_os
    ensure_deploy_user
    install_base_packages
    install_docker
    configure_docker_logging
    configure_ufw
    configure_fail2ban
    configure_unattended_upgrades
    mount_block_volume
    prepare_directories_and_secrets
    install_disk_guard_and_systemd

    log "Bootstrap complete."
    log "Next steps:"
    log "  1. Confirm Oracle Cloud VCN Security List allows TCP 80, TCP 443, and UDP 443."
    log "  2. Clone the repository into ${APP_DIR} as user ${NEXUS_USER}."
    log "  3. Copy .env.production.example to ${APP_DIR}/.env (chmod 0600) and fill real values."
    log "  4. Back up ${SECRETS_DIR}/master.key and ${SECRETS_DIR}/backup.key offline."
    log "  5. Start the stack with: sudo systemctl start nexus.service"
}

main "$@"
