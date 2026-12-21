#!/usr/bin/env bash
# Encrypted online SQLite backup and verified restore tool for NEXUS (ADR 0009).
#
# Usage:
#   deploy/backup.sh [backup] [--local-only]
#   deploy/backup.sh restore <encrypted-archive> <target-dir> [--force]
#
# Key environment variables:
#   CONTROL_DATA_DIR         Directory holding control SQLite DBs (default: /data/control)
#   TENANTS_DATA_DIR         Directory holding per-tenant dirs */nexus.db (default: /data/tenants)
#   BACKUP_LOCAL_DIR         Local archive staging/retention dir (default: /data/backups)
#   BACKUP_KEY_FILE          Passphrase file for AES-256-CBC encryption (default: /run/secrets/backup.key)
#   R2_ENDPOINT              Cloudflare R2 S3 endpoint URL (optional in local-only mode)
#   R2_BUCKET                Cloudflare R2 bucket name (optional in local-only mode)
#   R2_ACCESS_KEY_ID         Cloudflare R2 access key ID
#   R2_SECRET_ACCESS_KEY     Cloudflare R2 secret access key
#   BACKUP_RETENTION_DAILY   Daily backups to retain (default: 7)
#   BACKUP_RETENTION_WEEKLY  Weekly backups to retain (default: 4)
#   BACKUP_HEARTBEAT_URL     Optional healthchecks.io-compatible heartbeat URL
#   REQUIRE_REMOTE_UPLOAD    Set "true" to fail if R2 config is missing (default: false)

set -euo pipefail

CONTROL_DATA_DIR="${CONTROL_DATA_DIR:-/data/control}"
TENANTS_DATA_DIR="${TENANTS_DATA_DIR:-/data/tenants}"
BACKUP_LOCAL_DIR="${BACKUP_LOCAL_DIR:-/data/backups}"
BACKUP_KEY_FILE="${BACKUP_KEY_FILE:-/run/secrets/backup.key}"
R2_ENDPOINT="${R2_ENDPOINT:-}"
R2_BUCKET="${R2_BUCKET:-}"
R2_ACCESS_KEY_ID="${R2_ACCESS_KEY_ID:-}"
R2_SECRET_ACCESS_KEY="${R2_SECRET_ACCESS_KEY:-}"
BACKUP_RETENTION_DAILY="${BACKUP_RETENTION_DAILY:-7}"
BACKUP_RETENTION_WEEKLY="${BACKUP_RETENTION_WEEKLY:-4}"
BACKUP_HEARTBEAT_URL="${BACKUP_HEARTBEAT_URL:-}"
REQUIRE_REMOTE_UPLOAD="${REQUIRE_REMOTE_UPLOAD:-false}"
BACKUP_CADENCE="${BACKUP_CADENCE:-auto}"

OPENSSL_ITERATIONS=200000
WORK_DIR=""
HEARTBEAT_ACTIVE=false

log() {
    printf '[%s] [nexus-backup] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"
}

die() {
    printf '[%s] [nexus-backup] ERROR: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2
    exit 1
}

cleanup() {
    local exit_code=$?
    if [ -n "${WORK_DIR:-}" ] && [ -d "$WORK_DIR" ]; then
        rm -rf "$WORK_DIR"
    fi
    if [ "$exit_code" -ne 0 ] && [ "$HEARTBEAT_ACTIVE" = "true" ] && [ -n "$BACKUP_HEARTBEAT_URL" ]; then
        if command -v curl >/dev/null 2>&1; then
            curl -fsS -m 10 "${BACKUP_HEARTBEAT_URL%/}/fail" >/dev/null 2>&1 || true
        fi
    fi
    exit "$exit_code"
}
trap cleanup EXIT

require_cmd() {
    command -v "$1" >/dev/null 2>&1 || die "Required command not found: $1"
}

sha256_file() {
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$1"
    elif command -v shasum >/dev/null 2>&1; then
        shasum -a 256 "$1"
    else
        die "Neither sha256sum nor shasum is available"
    fi
}

verify_sha256sums() {
    local dir="$1"
    if command -v sha256sum >/dev/null 2>&1; then
        (cd "$dir" && sha256sum -c SHA256SUMS)
    elif command -v shasum >/dev/null 2>&1; then
        (cd "$dir" && shasum -a 256 -c SHA256SUMS)
    else
        die "Neither sha256sum nor shasum is available"
    fi
}

sqlite_snapshot() {
    local src="$1"
    local dest="$2"
    mkdir -p "$(dirname "$dest")"

    # Always use SQLite online backup API so WAL databases are snapshotted safely.
    sqlite3 -init /dev/null -batch "$src" ".timeout 15000" ".backup '$dest'"

    local check
    check="$(sqlite3 -init /dev/null -batch -noheader "$dest" "PRAGMA quick_check;")"
    if [ "$check" != "ok" ]; then
        die "PRAGMA quick_check failed for snapshot $dest: $check"
    fi
}

prune_local_dir() {
    local dir="$1"
    local keep="$2"
    local pattern="$3"

    [ -d "$dir" ] || return 0

    local files=()
    while IFS= read -r f; do
        [ -n "$f" ] && files+=("$f")
    done < <(find "$dir" -maxdepth 1 -type f -name "$pattern" -print | LC_ALL=C sort)

    local count="${#files[@]}"
    if [ "$count" -le "$keep" ]; then
        return 0
    fi

    local remove_count=$((count - keep))
    local i=0
    while [ "$i" -lt "$remove_count" ]; do
        log "Pruning expired local backup: ${files[$i]}"
        rm -f "${files[$i]}"
        i=$((i + 1))
    done
}

configure_rclone_env() {
    export RCLONE_CONFIG_R2_TYPE="s3"
    export RCLONE_CONFIG_R2_PROVIDER="Cloudflare"
    export RCLONE_CONFIG_R2_ENDPOINT="$R2_ENDPOINT"
    export RCLONE_CONFIG_R2_ACCESS_KEY_ID="$R2_ACCESS_KEY_ID"
    export RCLONE_CONFIG_R2_SECRET_ACCESS_KEY="$R2_SECRET_ACCESS_KEY"
    export RCLONE_CONFIG_R2_ACL="private"
    export RCLONE_CONFIG_R2_NO_CHECK_BUCKET="true"
}

upload_to_r2() {
    local local_file="$1"
    local prefix="$2"
    local keep="$3"
    local filename
    filename="$(basename "$local_file")"

    if command -v rclone >/dev/null 2>&1; then
        configure_rclone_env
        log "Uploading ${filename} to r2:${R2_BUCKET}/${prefix}/ via rclone"
        rclone copyto "$local_file" "r2:${R2_BUCKET}/${prefix}/${filename}"

        local remote_files=()
        while IFS= read -r f; do
            [ -n "$f" ] && remote_files+=("$f")
        done < <(rclone lsf --files-only "r2:${R2_BUCKET}/${prefix}" | grep -E '\.tar\.gz\.enc$' | LC_ALL=C sort || true)

        local count="${#remote_files[@]}"
        if [ "$count" -gt "$keep" ]; then
            local remove_count=$((count - keep))
            local i=0
            while [ "$i" -lt "$remove_count" ]; do
                log "Pruning expired remote backup: ${prefix}/${remote_files[$i]}"
                rclone deletefile "r2:${R2_BUCKET}/${prefix}/${remote_files[$i]}"
                i=$((i + 1))
            done
        fi
    elif command -v aws >/dev/null 2>&1; then
        log "Uploading ${filename} to s3://${R2_BUCKET}/${prefix}/ via aws cli"
        AWS_ACCESS_KEY_ID="$R2_ACCESS_KEY_ID" \
        AWS_SECRET_ACCESS_KEY="$R2_SECRET_ACCESS_KEY" \
        AWS_DEFAULT_REGION="auto" \
            aws s3 cp "$local_file" "s3://${R2_BUCKET}/${prefix}/${filename}" \
                --endpoint-url "$R2_ENDPOINT" \
                --only-show-errors

        local remote_files=()
        while IFS= read -r f; do
            [ -n "$f" ] && remote_files+=("$f")
        done < <(
            AWS_ACCESS_KEY_ID="$R2_ACCESS_KEY_ID" \
            AWS_SECRET_ACCESS_KEY="$R2_SECRET_ACCESS_KEY" \
            AWS_DEFAULT_REGION="auto" \
                aws s3 ls "s3://${R2_BUCKET}/${prefix}/" --endpoint-url "$R2_ENDPOINT" \
                | awk '{print $4}' | grep -E '\.tar\.gz\.enc$' | LC_ALL=C sort || true
        )

        local count="${#remote_files[@]}"
        if [ "$count" -gt "$keep" ]; then
            local remove_count=$((count - keep))
            local i=0
            while [ "$i" -lt "$remove_count" ]; do
                log "Pruning expired remote backup: ${prefix}/${remote_files[$i]}"
                AWS_ACCESS_KEY_ID="$R2_ACCESS_KEY_ID" \
                AWS_SECRET_ACCESS_KEY="$R2_SECRET_ACCESS_KEY" \
                AWS_DEFAULT_REGION="auto" \
                    aws s3 rm "s3://${R2_BUCKET}/${prefix}/${remote_files[$i]}" \
                        --endpoint-url "$R2_ENDPOINT" \
                        --only-show-errors
                i=$((i + 1))
            done
        fi
    else
        die "R2 upload requested, but neither rclone nor aws CLI is installed"
    fi
}

cmd_backup() {
    local local_only=false
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --local-only)
                local_only=true
                shift
                ;;
            *)
                die "Unknown backup option: $1"
                ;;
        esac
    done

    require_cmd sqlite3
    require_cmd openssl
    require_cmd tar

    [ -r "$BACKUP_KEY_FILE" ] || die "Backup key file not readable: $BACKUP_KEY_FILE"
    [ -s "$BACKUP_KEY_FILE" ] || die "Backup key file is empty: $BACKUP_KEY_FILE"

    if [ "$local_only" = "false" ] && [ -n "$BACKUP_HEARTBEAT_URL" ]; then
        HEARTBEAT_ACTIVE=true
    fi

    local timestamp dow is_weekly=false
    timestamp="$(date -u +%Y%m%dT%H%M%SZ)"
    dow="$(date -u +%u)"
    if [ "$BACKUP_CADENCE" = "weekly" ] || { [ "$BACKUP_CADENCE" = "auto" ] && [ "$dow" = "7" ]; }; then
        is_weekly=true
    fi

    WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/nexus-backup.XXXXXX")"
    chmod 0700 "$WORK_DIR"
    local stage_dir="$WORK_DIR/snapshot"
    mkdir -p "$stage_dir/control" "$stage_dir/tenants"

    local db_count=0
    local rel_files=()

    # Snapshot all control databases.
    if [ -d "$CONTROL_DATA_DIR" ]; then
        while IFS= read -r db_path; do
            [ -n "$db_path" ] || continue
            local base
            base="$(basename "$db_path")"
            log "Snapshotting control DB: $base"
            sqlite_snapshot "$db_path" "$stage_dir/control/$base"
            rel_files+=("control/$base")
            db_count=$((db_count + 1))
        done < <(find "$CONTROL_DATA_DIR" -maxdepth 1 -type f -name '*.db' -print | LC_ALL=C sort)
    fi

    # Snapshot all per-tenant databases under TENANTS_DATA_DIR/<slug>/*.db.
    if [ -d "$TENANTS_DATA_DIR" ]; then
        while IFS= read -r db_path; do
            [ -n "$db_path" ] || continue
            local tenant_dir tenant_slug base
            tenant_dir="$(dirname "$db_path")"
            tenant_slug="$(basename "$tenant_dir")"
            base="$(basename "$db_path")"
            log "Snapshotting tenant DB: ${tenant_slug}/${base}"
            sqlite_snapshot "$db_path" "$stage_dir/tenants/${tenant_slug}/${base}"
            rel_files+=("tenants/${tenant_slug}/${base}")
            db_count=$((db_count + 1))
        done < <(find "$TENANTS_DATA_DIR" -mindepth 2 -maxdepth 2 -type f -name '*.db' -print | LC_ALL=C sort)
    fi

    if [ "$db_count" -eq 0 ]; then
        die "No SQLite databases found under CONTROL_DATA_DIR=$CONTROL_DATA_DIR or TENANTS_DATA_DIR=$TENANTS_DATA_DIR"
    fi

    # Write manifest.json.
    local host_name
    host_name="$(hostname 2>/dev/null || echo unknown)"
    {
        printf '{\n'
        printf '  "created_at_utc": "%s",\n' "$timestamp"
        printf '  "hostname": "%s",\n' "$host_name"
        printf '  "database_count": %d,\n' "$db_count"
        printf '  "weekly": %s,\n' "$is_weekly"
        printf '  "files": [\n'
        local idx=0
        for rel in "${rel_files[@]}"; do
            idx=$((idx + 1))
            if [ "$idx" -lt "${#rel_files[@]}" ]; then
                printf '    "%s",\n' "$rel"
            else
                printf '    "%s"\n' "$rel"
            fi
        done
        printf '  ]\n'
        printf '}\n'
    } > "$stage_dir/manifest.json"

    # Generate SHA-256 checksums for every snapshotted DB and manifest.
    (
        cd "$stage_dir"
        : > SHA256SUMS
        sha256_file "manifest.json" >> SHA256SUMS
        for rel in "${rel_files[@]}"; do
            sha256_file "$rel" >> SHA256SUMS
        done
    )

    local tar_path="$WORK_DIR/nexus-backup-${timestamp}.tar.gz"
    tar -czf "$tar_path" -C "$stage_dir" .

    mkdir -p "$BACKUP_LOCAL_DIR/daily" "$BACKUP_LOCAL_DIR/weekly"
    local daily_file="$BACKUP_LOCAL_DIR/daily/nexus-backup-daily-${timestamp}.tar.gz.enc"
    openssl enc -aes-256-cbc -pbkdf2 -iter "$OPENSSL_ITERATIONS" -salt \
        -in "$tar_path" \
        -out "$daily_file" \
        -pass "file:$BACKUP_KEY_FILE"
    chmod 0600 "$daily_file"
    log "Created encrypted daily archive: $daily_file ($db_count databases)"

    local weekly_file=""
    if [ "$is_weekly" = "true" ]; then
        weekly_file="$BACKUP_LOCAL_DIR/weekly/nexus-backup-weekly-${timestamp}.tar.gz.enc"
        cp "$daily_file" "$weekly_file"
        chmod 0600 "$weekly_file"
        log "Created encrypted weekly archive: $weekly_file"
    fi

    # Enforce local retention.
    prune_local_dir "$BACKUP_LOCAL_DIR/daily" "$BACKUP_RETENTION_DAILY" 'nexus-backup-daily-*.tar.gz.enc'
    prune_local_dir "$BACKUP_LOCAL_DIR/weekly" "$BACKUP_RETENTION_WEEKLY" 'nexus-backup-weekly-*.tar.gz.enc'

    # Upload to Cloudflare R2 if configured and not --local-only.
    if [ "$local_only" = "true" ]; then
        log "Skipping remote R2 upload (--local-only)"
    elif [ -n "$R2_ENDPOINT" ] && [ -n "$R2_BUCKET" ]; then
        [ -n "$R2_ACCESS_KEY_ID" ] || die "R2_ACCESS_KEY_ID must be set when R2_ENDPOINT is configured"
        [ -n "$R2_SECRET_ACCESS_KEY" ] || die "R2_SECRET_ACCESS_KEY must be set when R2_ENDPOINT is configured"
        upload_to_r2 "$daily_file" "daily" "$BACKUP_RETENTION_DAILY"
        if [ -n "$weekly_file" ]; then
            upload_to_r2 "$weekly_file" "weekly" "$BACKUP_RETENTION_WEEKLY"
        fi
    else
        if [ "$REQUIRE_REMOTE_UPLOAD" = "true" ]; then
            die "R2_ENDPOINT and R2_BUCKET are required when REQUIRE_REMOTE_UPLOAD=true"
        fi
        log "R2_ENDPOINT/R2_BUCKET not set; kept encrypted backup locally only"
    fi

    # Ping optional heartbeat on success.
    if [ "$HEARTBEAT_ACTIVE" = "true" ] && [ -n "$BACKUP_HEARTBEAT_URL" ]; then
        require_cmd curl
        curl -fsS -m 10 --retry 3 "$BACKUP_HEARTBEAT_URL" >/dev/null
        log "Sent success heartbeat"
    fi

    log "Backup completed successfully"
}

cmd_restore() {
    local archive=""
    local target_dir=""
    local force=false

    while [ "$#" -gt 0 ]; do
        case "$1" in
            --force)
                force=true
                shift
                ;;
            -*)
                die "Unknown restore option: $1"
                ;;
            *)
                if [ -z "$archive" ]; then
                    archive="$1"
                elif [ -z "$target_dir" ]; then
                    target_dir="$1"
                else
                    die "Unexpected argument: $1"
                fi
                shift
                ;;
        esac
    done

    [ -n "$archive" ] && [ -n "$target_dir" ] || die "Usage: $0 restore <encrypted-archive> <target-dir> [--force]"
    [ -r "$archive" ] || die "Archive not readable: $archive"
    [ -r "$BACKUP_KEY_FILE" ] || die "Backup key file not readable: $BACKUP_KEY_FILE"
    [ -s "$BACKUP_KEY_FILE" ] || die "Backup key file is empty: $BACKUP_KEY_FILE"

    require_cmd sqlite3
    require_cmd openssl
    require_cmd tar

    if [ -e "$target_dir" ] && [ -n "$(ls -A "$target_dir" 2>/dev/null || true)" ]; then
        if [ "$force" != "true" ]; then
            die "Target directory is not empty: $target_dir (pass --force to overwrite)"
        fi
    fi

    mkdir -p "$target_dir"
    WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/nexus-restore.XXXXXX")"
    chmod 0700 "$WORK_DIR"

    local decrypted_tar="$WORK_DIR/restored.tar.gz"
    log "Decrypting archive: $archive"
    openssl enc -d -aes-256-cbc -pbkdf2 -iter "$OPENSSL_ITERATIONS" \
        -in "$archive" \
        -out "$decrypted_tar" \
        -pass "file:$BACKUP_KEY_FILE"

    log "Extracting backup to: $target_dir"
    tar -xzf "$decrypted_tar" -C "$target_dir"

    [ -f "$target_dir/SHA256SUMS" ] || die "Restored archive is missing SHA256SUMS"
    log "Verifying SHA-256 checksums"
    verify_sha256sums "$target_dir"

    local verified=0
    while IFS= read -r db_path; do
        [ -n "$db_path" ] || continue
        local check
        check="$(sqlite3 -init /dev/null -batch -noheader "$db_path" "PRAGMA quick_check;")"
        if [ "$check" != "ok" ]; then
            die "PRAGMA quick_check failed for restored DB $db_path: $check"
        fi
        log "Verified SQLite integrity: $db_path (ok)"
        verified=$((verified + 1))
    done < <(find "$target_dir" -type f -name '*.db' -print | LC_ALL=C sort)

    if [ "$verified" -eq 0 ]; then
        die "No SQLite databases found in restored archive"
    fi

    log "Restore drill succeeded ($verified databases verified in $target_dir)"
}

usage() {
    cat <<'EOF'
NEXUS Encrypted SQLite Backup & Restore Tool

Usage:
  backup.sh [backup] [--local-only]
  backup.sh restore <encrypted-archive> <target-dir> [--force]
  backup.sh --help

Subcommands:
  backup    Snapshot control + tenant SQLite DBs with .backup, check integrity,
            encrypt with AES-256-CBC (PBKDF2), upload to Cloudflare R2, and
            enforce 7 daily / 4 weekly retention.
  restore   Decrypt an archive into a fresh directory, verify SHA-256 checksums,
            and run PRAGMA quick_check on every restored database.
EOF
}

main() {
    local subcmd="${1:-backup}"
    case "$subcmd" in
        backup)
            [ "$#" -gt 0 ] && shift
            cmd_backup "$@"
            ;;
        --local-only)
            cmd_backup "$@"
            ;;
        restore)
            shift
            cmd_restore "$@"
            ;;
        -h|--help|help)
            usage
            ;;
        *)
            die "Unknown subcommand: $subcmd (run '$0 --help')"
            ;;
    esac
}

main "$@"
