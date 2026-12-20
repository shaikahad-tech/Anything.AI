#!/usr/bin/env bash
#
# Rabbit Hole Mapper — backup.
#
# Takes a consistent, timestamped backup of everything the stack cannot
# regenerate:
#
#   postgres   pg_dump -Fc of the app database (users, rabbit_holes, sources,
#              jobs, audit_log, billing_usage)
#   neo4j      neo4j-admin database dump of the graph (offline: Neo4j community
#              has no online backup, so the container is stopped for the dump
#              and started again afterwards)
#   qdrant     a snapshot of the claims collection, pulled over its REST API
#   minio      a mirror of the raw-blob bucket, only if `mc` is installed
#
# Usage:
#   scripts/backup.sh                    # back up to ./backups/rhm-<timestamp>
#   scripts/backup.sh --out /mnt/backups # back up somewhere else
#   scripts/backup.sh --dry-run          # print every command, touch nothing
#   scripts/backup.sh --skip-neo4j       # leave the graph out (no downtime)
#   scripts/backup.sh --keep 14          # delete local backups older than 14 days
#
# Credentials are never hardcoded: everything is read from the same environment
# variables the application uses (api/app/config.py, .env.example). A .env at the
# repo root is loaded automatically if present.
#
# Secret handling (audit S10). Two rules, both enforced below:
#   1. Nothing secret is passed in argv, where `ps`/`/proc` can read it. MinIO
#      credentials go through MC_HOST_<alias> in the environment; the Qdrant API
#      key goes through a 0600 curl config file.
#   2. Every command this script echoes is passed through `redact` first, so a
#      credential can never reach stdout, a CI log, or a --dry-run transcript.
# The backup directory is created 0700 and everything inside it 0600: it holds
# every tenant's data.
#
# Exit codes: 0 success, 1 usage error, 2 a backup step failed.

set -euo pipefail

# ── Paths and defaults ───────────────────────────────────────────────────────

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

DRY_RUN=0
SKIP_NEO4J=0
SKIP_MINIO=0
KEEP_DAYS=""
OUT_ROOT="${REPO_ROOT}/backups"

# ── Logging helpers ──────────────────────────────────────────────────────────

if [ -t 1 ]; then
  C_INFO=$'\033[36m'; C_OK=$'\033[32m'; C_WARN=$'\033[33m'; C_ERR=$'\033[31m'; C_OFF=$'\033[0m'
else
  C_INFO=''; C_OK=''; C_WARN=''; C_ERR=''; C_OFF=''
fi

# Any unexpected non-zero exit gets a clear one-line diagnosis rather than a
# silent stop in the middle of the run.
trap 'printf "%s[fail  ]%s backup aborted at line %s (exit %s)\n" "$C_ERR" "$C_OFF" "$LINENO" "$?" >&2' ERR

log()  { printf '%s[backup]%s %s\n' "$C_INFO" "$C_OFF" "$*"; }
ok()   { printf '%s[  ok  ]%s %s\n' "$C_OK" "$C_OFF" "$*"; }
warn() { printf '%s[warn  ]%s %s\n' "$C_WARN" "$C_OFF" "$*" >&2; }
die()  { printf '%s[fail  ]%s %s\n' "$C_ERR" "$C_OFF" "$*" >&2; exit "${2:-2}"; }

usage() {
  sed -n '2,40p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
  exit "${1:-0}"
}

# ── Secret handling (audit S10) ──────────────────────────────────────────────

# Environment variables whose *values* are credentials. Used by `redact` to mask
# them by value, which is more reliable than matching argument positions: a
# secret cannot slip through in an unexpected place.
SECRET_VARS=(
  S3_SECRET_KEY S3_ACCESS_KEY QDRANT_API_KEY POSTGRES_PASSWORD NEO4J_PASSWORD
  REDIS_PASSWORD SECRET_KEY CLERK_SECRET_KEY LANGFUSE_SECRET_KEY
  GRAFANA_ADMIN_PASSWORD
)

# redact <text> — mask every known secret value, then any credential-looking
# token that slipped past the value pass (e.g. a secret this shell never saw).
redact() {
  local text="$1" name value
  for name in "${SECRET_VARS[@]}"; do
    value="${!name:-}"
    # Empty or very short values are not secrets, and masking them would
    # redact unrelated text.
    [ "${#value}" -ge 6 ] || continue
    text="${text//"$value"/***REDACTED***}"
  done
  printf '%s' "$text" | sed -E 's/(api-key:|password=|--requirepass[= ])[^[:space:]"'"'"']+/\1***REDACTED***/g'
}

# qdrant_curl <curl args...> — call curl with the Qdrant API key supplied through
# a 0600 config file instead of a -H argument, so the key never appears in argv.
qdrant_curl() {
  local cfg
  cfg="$(mktemp "${TMPDIR:-/tmp}/rhm-curl.XXXXXX")"
  chmod 600 "$cfg"
  if [ -n "${QDRANT_API_KEY:-}" ]; then
    printf 'header = "api-key: %s"\n' "$QDRANT_API_KEY" > "$cfg"
  fi
  local rc=0
  curl --config "$cfg" "$@" || rc=$?
  rm -f "$cfg"
  return "$rc"
}

# MC_HOST_<alias> carries the MinIO endpoint and credentials in the environment,
# so `mc` never sees them as arguments.
set_mc_alias() {
  local endpoint="$S3_ENDPOINT" scheme="http"
  case "$endpoint" in
    https://*) scheme="https"; endpoint="${endpoint#https://}" ;;
    http://*)  endpoint="${endpoint#http://}" ;;
  esac
  endpoint="${endpoint%/}"
  export MC_HOST_rhmbackup="${scheme}://${S3_ACCESS_KEY}:${S3_SECRET_KEY}@${endpoint}"
}

# ── Argument parsing ─────────────────────────────────────────────────────────

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run)     DRY_RUN=1 ;;
    --out)         OUT_ROOT="${2:?--out needs a directory}"; shift ;;
    --out=*)       OUT_ROOT="${1#*=}" ;;
    --skip-neo4j)  SKIP_NEO4J=1 ;;
    --skip-minio)  SKIP_MINIO=1 ;;
    --keep)        KEEP_DAYS="${2:?--keep needs a number of days}"; shift ;;
    --keep=*)      KEEP_DAYS="${1#*=}" ;;
    -h|--help)     usage 0 ;;
    *)             die "unknown argument: $1 (try --help)" 1 ;;
  esac
  shift
done

# ── Environment ──────────────────────────────────────────────────────────────
# Same variable names as api/app/config.py. Defaults mirror docker-compose.yml
# so a local run works out of the box; no secret has a default.

load_env_file() {
  local file="$1" line key value
  [ -f "$file" ] || return 0
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in ''|'#'*) continue ;; esac
    case "$line" in *=*) ;; *) continue ;; esac
    key="${line%%=*}"
    value="${line#*=}"
    case "$key" in *[!A-Za-z0-9_]*|[0-9]*) continue ;; esac
    # Strip one layer of matching quotes, if present.
    case "$value" in
      \"*\") value="${value#\"}"; value="${value%\"}" ;;
      \'*\') value="${value#\'}"; value="${value%\'}" ;;
    esac
    export "$key=$value"
  done < "$file"
}

if [ "${RHM_SKIP_ENV_FILE:-0}" != "1" ]; then
  load_env_file "${REPO_ROOT}/.env"
fi

POSTGRES_USER="${POSTGRES_USER:-rhm}"
POSTGRES_DB="${POSTGRES_DB:-rabbithole}"
PGHOST="${PGHOST:-localhost}"
PGPORT="${PGPORT:-5432}"

NEO4J_USER="${NEO4J_USER:-neo4j}"
NEO4J_DATABASE="${NEO4J_DATABASE:-neo4j}"

QDRANT_URL="${QDRANT_URL:-http://localhost:6333}"
QDRANT_COLLECTION="${QDRANT_COLLECTION:-claims}"

S3_ENDPOINT="${S3_ENDPOINT:-http://localhost:9000}"
S3_BUCKET="${S3_BUCKET:-rabbithole-blobs}"

# Compose is used to reach services that cannot be backed up over a network
# protocol (neo4j-admin runs inside the container). Override if your compose
# files live elsewhere.
COMPOSE_FILE="${RHM_COMPOSE_FILE:-${REPO_ROOT}/infra/docker/docker-compose.yml}"
COMPOSE_PROD_FILE="${RHM_COMPOSE_PROD_FILE:-${REPO_ROOT}/infra/docker/docker-compose.prod.yml}"

compose() {
  if [ -f "$COMPOSE_PROD_FILE" ] && [ "${RHM_COMPOSE_USE_PROD:-1}" = "1" ]; then
    docker compose -f "$COMPOSE_FILE" -f "$COMPOSE_PROD_FILE" "$@"
  else
    docker compose -f "$COMPOSE_FILE" "$@"
  fi
}

# ── Execution helpers ────────────────────────────────────────────────────────

# run <description> <command...>
# Prints the command (always), executes it unless --dry-run.
run() {
  local desc="$1"; shift
  log "$(redact "${desc}")"
  printf '         $ %s\n' "$(redact "$*")"
  if [ "$DRY_RUN" -eq 1 ]; then
    return 0
  fi
  "$@"
}

# run_into <target-file> <description> <command...>
# Same as run(), but redirects the command's stdout into a file.
run_into() {
  local target="$1" desc="$2"; shift 2
  log "$(redact "${desc}")"
  printf '         $ %s > %s\n' "$(redact "$*")" "$target"
  if [ "$DRY_RUN" -eq 1 ]; then
    return 0
  fi
  "$@" > "$target"
}

have() { command -v "$1" >/dev/null 2>&1; }

require_docker() {
  if [ "$DRY_RUN" -eq 1 ] && ! have docker; then
    warn "docker not on PATH — dry run will print the docker commands without validating them"
    return 0
  fi
  have docker || die "docker is required for this step but is not on PATH"
  compose ps >/dev/null 2>&1 || die "cannot talk to the compose project at ${COMPOSE_FILE}"
}

# ── Backup steps ─────────────────────────────────────────────────────────────

pg_backup() {
  local target="$1"
  if have pg_dump && [ "${RHM_PG_MODE:-auto}" != "docker" ]; then
    if [ -n "${POSTGRES_PASSWORD:-}" ]; then
      export PGPASSWORD="$POSTGRES_PASSWORD"
    fi
    run_into "$target" "postgres: pg_dump ${POSTGRES_DB} -> $(basename "$target")" \
      pg_dump --format=custom --no-owner --no-privileges \
        --host="$PGHOST" --port="$PGPORT" \
        --username="$POSTGRES_USER" --dbname="$POSTGRES_DB"
    return 0
  fi

  # Fall back to the container: pg_dump inside postgres authenticates over the
  # unix socket, so no password is needed or exposed.
  require_docker
  run_into "$target" "postgres: pg_dump ${POSTGRES_DB} (in container) -> $(basename "$target")" \
    compose exec -T postgres pg_dump --format=custom --no-owner --no-privileges \
      --username="$POSTGRES_USER" --dbname="$POSTGRES_DB"
}

neo4j_backup() {
  local target_dir="$1"

  if have neo4j-admin && [ "${RHM_NEO4J_MODE:-auto}" = "host" ]; then
    run "neo4j: database dump ${NEO4J_DATABASE} (offline, host tool)" \
      neo4j-admin database dump "$NEO4J_DATABASE" --to-path="$target_dir" --overwrite-destination
    return 0
  fi

  require_docker
  # Neo4j community has no online backup: `database dump` requires the database
  # to be shut down. Stop the container, dump with a throwaway container that
  # mounts the same named volume, then start it again.
  local container volume
  container="$(compose ps -q neo4j 2>/dev/null || true)"
  if [ -z "$container" ] && [ "$DRY_RUN" -eq 0 ]; then
    die "neo4j container is not running; start the stack or pass --skip-neo4j"
  fi

  if [ "$DRY_RUN" -eq 1 ]; then
    volume="<neo4j_data volume>"
  else
    volume="$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Name}}{{end}}{{end}}' "$container")"
    [ -n "$volume" ] || die "could not resolve the neo4j /data volume from container ${container}"
  fi

  local image
  image="$(docker inspect -f '{{.Config.Image}}' "${container:-x}" 2>/dev/null || echo 'neo4j:5.20-community')"

  local host_dir
  if [ "$DRY_RUN" -eq 1 ]; then
    host_dir="$target_dir"
  else
    host_dir="$(cd "$target_dir" && pwd)"
  fi

  run "neo4j: stop container (dump is offline-only)" compose stop neo4j
  run "neo4j: database dump ${NEO4J_DATABASE} -> $(basename "$target_dir")" \
    docker run --rm \
      -v "${volume}:/data" \
      -v "${host_dir}:/backups" \
      "$image" neo4j-admin database dump "$NEO4J_DATABASE" --to-path=/backups --verbose
  run "neo4j: start container" compose start neo4j
}

qdrant_backup() {
  local target_dir="$1"

  log "qdrant: create snapshot of collection '${QDRANT_COLLECTION}'"
  printf '         $ curl -X POST %s/collections/%s/snapshots   (api key via 0600 config file)\n' \
    "$QDRANT_URL" "$QDRANT_COLLECTION"
  if [ "$DRY_RUN" -eq 1 ]; then
    printf '         $ curl -o %s/<snapshot-name> %s/collections/%s/snapshots/<snapshot-name>\n' \
      "$target_dir" "$QDRANT_URL" "$QDRANT_COLLECTION"
    return 0
  fi

  have curl || die "curl is required for the qdrant snapshot step"

  local response name
  response="$(qdrant_curl -fsS -X POST \
    "${QDRANT_URL}/collections/${QDRANT_COLLECTION}/snapshots")" \
    || die "qdrant refused the snapshot request (is Qdrant up at ${QDRANT_URL}?)"

  name="$(printf '%s' "$response" | sed -n 's/.*"name"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p')"
  [ -n "$name" ] || die "could not parse the snapshot name from: ${response}"

  qdrant_curl -fsS \
    -o "${target_dir}/${name}" \
    "${QDRANT_URL}/collections/${QDRANT_COLLECTION}/snapshots/${name}" \
    || die "failed to download snapshot ${name}"
  ok "qdrant: snapshot ${name} saved"
}

minio_backup() {
  local target_dir="$1"
  if [ "$SKIP_MINIO" -eq 1 ]; then
    log "minio: skipped (--skip-minio)"
    return 0
  fi
  if ! have mc; then
    warn "minio: 'mc' (MinIO client) is not installed — bucket '${S3_BUCKET}' NOT backed up."
    warn "        Install it (https://min.io/docs/minio/linux/reference/minio-mc.html) or"
    warn "        take a filesystem-level snapshot of the minio_data volume instead."
    return 0
  fi
  if [ -z "${S3_ACCESS_KEY:-}" ] || [ -z "${S3_SECRET_KEY:-}" ]; then
    warn "minio: S3_ACCESS_KEY/S3_SECRET_KEY are not set — skipping bucket mirror"
    return 0
  fi

  # Credentials travel in MC_HOST_rhmbackup, so this line carries no secret even
  # though it is echoed.
  set_mc_alias
  log "minio: alias 'rhmbackup' -> ${S3_ENDPOINT} (credentials via MC_HOST_rhmbackup)"
  run "minio: mirror bucket '${S3_BUCKET}' -> ${target_dir}/${S3_BUCKET}" \
    mc mirror --overwrite "rhmbackup/${S3_BUCKET}" "${target_dir}/${S3_BUCKET}"
}

# restrict_permissions <dir> — the backup holds every tenant's data.
# 0600 on the directory itself would clear the search bit and make the backup
# unreadable, so directories get 0700 and every file inside gets 0600.
restrict_permissions() {
  local dir="$1"
  chmod 700 "$dir"
  find "$dir" -type d -exec chmod 700 {} + 2>/dev/null || true
  find "$dir" -type f -exec chmod 600 {} + 2>/dev/null || true
}

write_manifest() {
  local dir="$1"
  {
    printf 'rabbit-hole-mapper backup\n'
    printf 'created_at   %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
    printf 'host         %s\n' "$(hostname 2>/dev/null || echo unknown)"
    printf 'repo_root    %s\n' "$REPO_ROOT"
    printf 'postgres_db  %s\n' "$POSTGRES_DB"
    printf 'neo4j_db     %s%s\n' "$NEO4J_DATABASE" "$([ "$SKIP_NEO4J" -eq 1 ] && echo ' (skipped)')"
    printf 'qdrant_coll  %s\n' "$QDRANT_COLLECTION"
    printf 's3_bucket    %s\n' "$S3_BUCKET"
    printf '\ncontents\n'
  } > "${dir}/MANIFEST.txt"

  # Sizes and checksums let you prove a restore source is intact before using it.
  ( cd "$dir" && find . -type f ! -name MANIFEST.txt ! -name SHA256SUMS -print0 \
      | xargs -0 -r ls -l 2>/dev/null | awk '{print $5"  "$9}' >> MANIFEST.txt ) || true
  ( cd "$dir" && find . -type f ! -name SHA256SUMS -print0 | xargs -0 -r sha256sum > SHA256SUMS ) || true

  restrict_permissions "$dir"
}

prune_old() {
  [ -n "$KEEP_DAYS" ] || return 0
  log "prune: removing backups in ${OUT_ROOT} older than ${KEEP_DAYS} days"
  if [ "$DRY_RUN" -eq 1 ]; then
    printf '         $ find %s -maxdepth 1 -name "rhm-*" -type d -mtime +%s\n' "$OUT_ROOT" "$KEEP_DAYS"
    return 0
  fi
  find "$OUT_ROOT" -maxdepth 1 -name 'rhm-*' -type d -mtime "+${KEEP_DAYS}" -print -exec rm -rf {} + || true
}

# ── Main ─────────────────────────────────────────────────────────────────────

STAMP="$(date -u '+%Y%m%dT%H%M%SZ')"
DEST="${OUT_ROOT}/rhm-${STAMP}"

log "backup started  dry_run=${DRY_RUN}"
log "destination      ${DEST}"

if [ "$DRY_RUN" -eq 1 ]; then
  warn "dry run: no directory is created, no command is executed"
else
  mkdir -p "${DEST}/postgres" "${DEST}/neo4j" "${DEST}/qdrant" "${DEST}/minio"
  # 0700, not 0600: a directory needs its execute bit to be traversable. The
  # files inside are 0600 (see restrict_permissions).
  chmod 700 "$DEST"
fi

pg_backup "${DEST}/postgres/${POSTGRES_DB}.dump"

if [ "$SKIP_NEO4J" -eq 1 ]; then
  log "neo4j: skipped (--skip-neo4j)"
else
  neo4j_backup "${DEST}/neo4j"
fi

qdrant_backup "${DEST}/qdrant"
minio_backup "${DEST}/minio"

if [ "$DRY_RUN" -eq 0 ]; then
  write_manifest "$DEST"
  ok "manifest and checksums written"
  du -sh "$DEST" 2>/dev/null || true
else
  log "would write ${DEST}/MANIFEST.txt and ${DEST}/SHA256SUMS"
fi

prune_old

ok "backup finished: ${DEST}"
log "verify with: scripts/restore.sh --from ${DEST} --dry-run"
