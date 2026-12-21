# syntax=docker/dockerfile:1.7

# Lightweight encrypted SQLite backup & restore runner
FROM debian:bookworm-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        bash \
        ca-certificates \
        coreutils \
        curl \
        openssl \
        rclone \
        sqlite3 \
        tar \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 --system nexus \
    && useradd --uid 10001 --gid 10001 --system --no-create-home --shell /sbin/nologin nexus

COPY deploy/backup.sh /usr/local/bin/backup.sh
RUN chmod 0755 /usr/local/bin/backup.sh

USER nexus
ENTRYPOINT ["/usr/local/bin/backup.sh"]
CMD ["backup"]
