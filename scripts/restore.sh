#!/usr/bin/env bash
#
# Rabbit Hole Mapper — restore.
#
# The inverse of scripts/backup.sh. Restores, in this order:
#
#   postgres   pg_restore --clean --if-exists of the custom-format dump
#   neo4j      neo4j-admin database load --overwrite-destination (offline: the
#              container is stopped for the load and started again afterwards)
#   qdrant     snapshot upload over the REST API, priority=snapshot
#   minio      mirror of the backed-up bucket back into MinIO, if `mc` is present
#
# Usage:
#   scripts/restore.sh --from backups/rhm-20260101T030000Z           # asks first
#   scripts/restore.sh --from backups/rhm-20260101T030000Z --yes     # no prompt
#   scripts/restore.sh --from ... --dry-run                          # show the plan
#   scripts/restore.sh --from ... --only postgres                    # one component
#
# --from accepts either the timestamped directory or the .tar.gz an operator
# shipped off-host; a tarball is extracted to a temp dir first.
#
# THIS IS DESTRUCTIVE. It replaces the current database contents. It asks for
# confirmation unless --yes is passed, and it refuses to run non-interactively
# without --yes.
#
# Credentials come from the same environment variables as the application; a
# repo-root .env is loaded if present. Nothing is hardcoded.
#
# Secret handling (audit S10): no credential is ever passed in argv (MinIO via
# MC_HOST_<alias> in the environment, the Qdrant API key via a 0600 curl config
# file), and every command this script echoes goes through `redact` first so a
# secret cannot reach stdout, a log, or a --dry-run transcript.
#
# Exit codes: 0 success, 1 usage error, 2 a restore step failed, 3 aborted.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

if [ -t 1 ]; then
  C_INFO=$'\033[36m'; C_OK=$'\033[32m'; C_WARN=$'\033[33m'; C_ERR=$'\033[31m'; C_OFF=$'\033[0m'
else
  C_INFO=''; C_OK=''; C_WARN=''; C_ERR=''; C_OFF=''
fi

log()  { printf '%s[restore]%s %s\n' "$C_INFO" "$C_OFF" "$*"; }
ok()   { printf '%s[  ok   ]%s %s\n' "$C_OK" "$C_OFF" "$*"; }
warn() { printf '%s[warn   ]%s %s\n' "$C_WARN" "$C_OFF" "$*" >&2; }
die()  { printf '%s[fail   ]%s %s\n' "$C_ERR" "$C_OFF" "$*" >&2; exit "${2:-2}"; }

usage() {
  sed -n '2,36p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
  exit "${1:-0}"
}

# ── Secret handling (audit S10) ──────────────────────────────────────────────

# Values of these variables are credentials and must never be printed.
SECRET_VARS=(
  S3_SECRET_KEY S3_ACCESS_KEY QDRANT_API_KEY POSTGRES_PASSWORD NEO4J_PASSWORD
  REDIS_PASSWORD SECRET_KEY CLERK_SECRET_KEY LANGFUSE_SECRET_KEY
  GRAFANA_ADMIN_PASSWORD
)

# redact <text> — mask known secret values, then any credential-looking token
# that slipped past the value pass.
redact() {
  local text="$1" name value
  for name in "${SECRET_VARS[@]}"; do
    value="${!name:-}"
    [ "${#value}" -ge 6 ] || continue
    text="${text//"$value"/***REDACTED***}"
  done
  printf '%s' "$text" | sed -E 's/(api-key:|password=|--requirepass[= ])[^[:space:]"'"'"']+/\1***REDACTED***/g'
}

# qdrant_curl <curl args...> — Qdrant API key via a 0600 config file, never argv.
qdrant_curl() {
  local cfg rc=0
  cfg="$(mktemp "${TMPDIR:-/tmp}/rhm-curl.XXXXXX")"
  chmod 600 "$cfg"
  if [ -n "${QDRANT_API_KEY:-}" ]; then
    printf 'header = "api-key: %s"\n' "$QDRANT_API_KEY" > "$cfg"
  fi
  curl --config "$cfg" "$@" || rc=$?
  rm -f "$cfg"
  return "$rc"
}

# MC_HOST_<alias> carries the MinIO endpoint and credentials in the environment.
set_mc_alias() {
  local endpoint="$S3_ENDPOINT" scheme="http"
  case "$endpoint" in
    https://*) scheme="https"; endpoint="${endpoint#https://}" ;;
    http://*)  endpoint="${endpoint#http://}" ;;
  esac
  endpoint="${endpoint%/}"
  export MC_HOST_rhmbackup="${scheme}://${S3_ACCESS_KEY}:${S3_SECRET_KEY}@${endpoint}"
}

DRY_RUN=0
ASSUME_YES=0
FROM=""
ONLY=""
SKIP_NEO4J=0

while [ $# -gt 0 ]; do
  case "$1" in
    --from)     FROM="${2:?--from needs a backup directory}"; shift ;;
    --from=*)   FROM="${1#*=}" ;;
    --only)     ONLY="${2:?--only needs postgres|neo4j|qdrant|minio}"; shift ;;
    --only=*)   ONLY="${1#*=}" ;;
    --skip-neo4j) SKIP_NEO4J=1 ;;
    --yes|-y)   ASSUME_YES=1 ;;
    --dry-run)  DRY_RUN=1 ;;
    -h|--help)  usage 0 ;;
    *)          die "unknown argument: $1 (try --help)" 1 ;;
  esac
  shift
done

[ -n "$FROM" ] || { usage 1; }

case "$ONLY" in
  ""|postgres|neo4j|qdrant|minio) ;;
  *) die "--only must be one of postgres, neo4j, qdrant, minio (got '${ONLY}')" 1 ;;
esac

wants() { [ -z "$ONLY" ] || [ "$ONLY" = "$1" ]; }

# ── Environment (same names as api/app/config.py) ────────────────────────────

load_env_file() {
  local file="$1" line key value
  [ -f "$file" ] || return 0
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in ''|'#'*) continue ;; esac
    case "$line" in *=*) ;; *) continue ;; esac
    key="${line%%=*}"
    value="${line#*=}"
    case "$key" in *[!A-Za-z0-9_]*|[0-9]*) continue ;; esac
    case "$value" in
      \"*\") value="${value#\"}"; value="${value%\"}" ;;
      \'*\') value="${value#\'}"; value="${value%\'}" ;;
    esac
    export "$key=$value"
  done < "$file"
}

[ "${RHM_SKIP_ENV_FILE:-0}" = "1" ] || load_env_file "${REPO_ROOT}/.env"

POSTGRES_USER="${POSTGRES_USER:-rhm}"
POSTGRES_DB="${POSTGRES_DB:-rabbithole}"
PGHOST="${PGHOST:-localhost}"
PGPORT="${PGPORT:-5432}"

NEO4J_DATABASE="${NEO4J_DATABASE:-neo4j}"

QDRANT_URL="${QDRANT_URL:-http://localhost:6333}"
QDRANT_COLLECTION="${QDRANT_COLLECTION:-claims}"

S3_ENDPOINT="${S3_ENDPOINT:-http://localhost:9000}"
S3_BUCKET="${S3_BUCKET:-rabbithole-blobs}"

COMPOSE_FILE="${RHM_COMPOSE_FILE:-${REPO_ROOT}/infra/docker/docker-compose.yml}"
COMPOSE_PROD_FILE="${RHM_COMPOSE_PROD_FILE:-${REPO_ROOT}/infra/docker/docker-compose.prod.yml}"

compose() {
  if [ -f "$COMPOSE_PROD_FILE" ] && [ "${RHM_COMPOSE_USE_PROD:-1}" = "1" ]; then
    docker compose -f "$COMPOSE_FILE" -f "$COMPOSE_PROD_FILE" "$@"
  else
    docker compose -f "$COMPOSE_FILE" "$@"
  fi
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

run() {
  local desc="$1"; shift
  log "$(redact "${desc}")"
  printf '         $ %s\n' "$(redact "$*")"
  [ "$DRY_RUN" -eq 1 ] && return 0
  "$@"
}

# ── Source resolution ────────────────────────────────────────────────────────

TMP_EXTRACT=""
cleanup() {
  if [ -n "$TMP_EXTRACT" ] && [ -d "$TMP_EXTRACT" ]; then
    rm -rf "$TMP_EXTRACT"
  fi
  return 0
}
trap 'cleanup; printf "%s[fail   ]%s restore aborted at line %s (exit %s)\n" "$C_ERR" "$C_OFF" "$LINENO" "$?" >&2' ERR

SRC="$FROM"
case "$FROM" in
  *.tar.gz|*.tgz)
    if [ "$DRY_RUN" -eq 1 ]; then
      log "would extract ${FROM} to a temporary directory"
      SRC="<extracted>"
    else
      [ -f "$FROM" ] || die "backup archive not found: ${FROM}" 1
      TMP_EXTRACT="$(mktemp -d)"
      chmod 700 "$TMP_EXTRACT"
      tar -xzf "$FROM" -C "$TMP_EXTRACT"
      # The archive contains a single rhm-<stamp>/ directory.
      SRC="$(find "$TMP_EXTRACT" -maxdepth 1 -mindepth 1 -type d | head -n 1)"
      [ -n "$SRC" ] || die "no directory inside ${FROM}" 1
      log "extracted ${FROM} -> ${SRC}"
    fi
    ;;
esac

if [ "$DRY_RUN" -eq 0 ] && [ "$SRC" != "<extracted>" ]; then
  [ -d "$SRC" ] || die "backup directory not found: ${SRC}" 1
fi

PG_DUMP_FILE="${SRC}/postgres/${POSTGRES_DB}.dump"
NEO4J_DUMP_FILE="${SRC}/neo4j/${NEO4J_DATABASE}.dump"
QDRANT_DIR="${SRC}/qdrant"
MINIO_DIR="${SRC}/minio/${S3_BUCKET}"

# ── Plan and confirmation ────────────────────────────────────────────────────

log "restore source   ${SRC}"
log "dry_run          ${DRY_RUN}"
log "target database  ${POSTGRES_DB} @ ${PGHOST}:${PGPORT}"
log "target neo4j     ${NEO4J_DATABASE}"
log "target qdrant    ${QDRANT_URL} / collection '${QDRANT_COLLECTION}'"
log "target minio     ${S3_ENDPOINT} / bucket '${S3_BUCKET}'"
echo

printf '%sPLAN%s\n' "$C_INFO" "$C_OFF"
wants postgres && printf '  postgres  pg_restore --clean --if-exists  <- %s\n' "$PG_DUMP_FILE"
if wants neo4j && [ "$SKIP_NEO4J" -eq 0 ]; then
  printf '  neo4j     stop, database load --overwrite-destination, start  <- %s\n' "$NEO4J_DUMP_FILE"
fi
wants qdrant && printf '  qdrant    snapshot upload (replaces collection contents)  <- %s\n' "${QDRANT_DIR}/<snapshot>"
wants minio && printf '  minio     mc mirror --overwrite (adds/overwrites objects)  <- %s\n' "$MINIO_DIR"
echo

if [ "$DRY_RUN" -eq 1 ]; then
  warn "dry run: nothing below this line is executed"
fi

if [ "$DRY_RUN" -eq 0 ] && [ "$ASSUME_YES" -eq 0 ]; then
  if [ ! -t 0 ]; then
    die "refusing to restore non-interactively without --yes" 3
  fi
  printf '%sThis REPLACES the current contents of %s, %s, %s and %s.%s\n' \
    "$C_WARN" "$POSTGRES_DB" "$NEO4J_DATABASE" "$QDRANT_COLLECTION" "$S3_BUCKET" "$C_OFF"
  printf 'Type "restore" to continue: '
  read -r answer
  [ "$answer" = "restore" ] || { warn "aborted by operator"; exit 3; }
fi

# ── Restore steps ────────────────────────────────────────────────────────────

pg_restore_step() {
  if [ "$DRY_RUN" -eq 0 ] && [ ! -f "$PG_DUMP_FILE" ]; then
    warn "no postgres dump at ${PG_DUMP_FILE} — skipping"
    return 0
  fi

  # --clean --if-exists makes the restore idempotent; --no-owner/--no-privileges
  # because the role in the dump may not exist on the target.
  if have pg_restore && [ "${RHM_PG_MODE:-auto}" != "docker" ]; then
    [ -n "${POSTGRES_PASSWORD:-}" ] && export PGPASSWORD="$POSTGRES_PASSWORD"
    run "postgres: pg_restore into ${POSTGRES_DB}" \
      pg_restore --clean --if-exists --no-owner --no-privileges \
        --host="$PGHOST" --port="$PGPORT" \
        --username="$POSTGRES_USER" --dbname="$POSTGRES_DB" \
        "$PG_DUMP_FILE"
    return 0
  fi

  require_docker
  log "postgres: pg_restore into ${POSTGRES_DB} (in container, dump piped on stdin)"
  printf '         $ docker compose exec -T postgres pg_restore --clean --if-exists --no-owner --no-privileges -U %s -d %s < %s\n' \
    "$POSTGRES_USER" "$POSTGRES_DB" "$PG_DUMP_FILE"
  if [ "$DRY_RUN" -eq 0 ]; then
    compose exec -T postgres pg_restore --clean --if-exists --no-owner --no-privileges \
      --username="$POSTGRES_USER" --dbname="$POSTGRES_DB" < "$PG_DUMP_FILE"
  fi
}

neo4j_restore_step() {
  if [ "$DRY_RUN" -eq 0 ] && [ ! -f "$NEO4J_DUMP_FILE" ]; then
    warn "no neo4j dump at ${NEO4J_DUMP_FILE} — skipping"
    return 0
  fi

  require_docker
  local container volume image host_dir
  container="$(compose ps -q neo4j 2>/dev/null || true)"
  if [ "$DRY_RUN" -eq 1 ]; then
    volume="<neo4j_data volume>"
    image="neo4j:5.20-community"
    host_dir="$(dirname "$NEO4J_DUMP_FILE")"
  else
    [ -n "$container" ] || die "neo4j container is not running; start the stack first"
    volume="$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Name}}{{end}}{{end}}' "$container")"
    [ -n "$volume" ] || die "could not resolve the neo4j /data volume"
    image="$(docker inspect -f '{{.Config.Image}}' "$container")"
    host_dir="$(cd "$(dirname "$NEO4J_DUMP_FILE")" && pwd)"
  fi

  # --overwrite-destination is what makes this a restore rather than a merge.
  run "neo4j: stop container (load is offline-only)" compose stop neo4j
  run "neo4j: database load ${NEO4J_DATABASE} (overwriting)" \
    docker run --rm \
      -v "${volume}:/data" \
      -v "${host_dir}:/backups:ro" \
      "$image" neo4j-admin database load "$NEO4J_DATABASE" \
        --from-path=/backups --overwrite-destination --verbose
  run "neo4j: start container" compose start neo4j
}

qdrant_restore_step() {
  local snapshot

  if [ "$DRY_RUN" -eq 0 ]; then
    snapshot="$(find "$QDRANT_DIR" -maxdepth 1 -type f -name '*.snapshot' | head -n 1 || true)"
    [ -n "$snapshot" ] || { warn "no snapshot file in ${QDRANT_DIR} — skipping qdrant"; return 0; }
  else
    snapshot="${QDRANT_DIR}/<snapshot>"
  fi

  log "qdrant: upload snapshot into collection '${QDRANT_COLLECTION}'"
  printf '         $ curl -X PUT %s/collections/%s/snapshots/upload?priority=snapshot -F snapshot=@%s   (api key via 0600 config file)\n' \
    "$QDRANT_URL" "$QDRANT_COLLECTION" "$snapshot"
  [ "$DRY_RUN" -eq 1 ] && return 0

  have curl || die "curl is required for the qdrant restore step"
  qdrant_curl -fsS -X PUT \
    "${QDRANT_URL}/collections/${QDRANT_COLLECTION}/snapshots/upload?priority=snapshot" \
    -F "snapshot=@${snapshot}" \
    || die "qdrant rejected the snapshot upload (check QDRANT_COLLECTION and the snapshot version)"
  ok "qdrant: snapshot uploaded"
}

minio_restore_step() {
  if ! have mc; then
    warn "minio: 'mc' is not installed — bucket '${S3_BUCKET}' NOT restored."
    warn "        Objects referenced by s3_blob_key will 404 until it is."
    return 0
  fi
  if [ -z "${S3_ACCESS_KEY:-}" ] || [ -z "${S3_SECRET_KEY:-}" ]; then
    warn "minio: S3_ACCESS_KEY/S3_SECRET_KEY are not set — skipping bucket restore"
    return 0
  fi
  if [ "$DRY_RUN" -eq 0 ] && [ ! -d "$MINIO_DIR" ]; then
    warn "minio: no mirrored bucket at ${MINIO_DIR} — skipping"
    return 0
  fi

  # Credentials travel in MC_HOST_rhmbackup, so the echoed command is safe.
  set_mc_alias
  log "minio: alias 'rhmbackup' -> ${S3_ENDPOINT} (credentials via MC_HOST_rhmbackup)"
  run "minio: mirror ${MINIO_DIR} -> rhmbackup/${S3_BUCKET}" \
    mc mirror --overwrite "$MINIO_DIR" "rhmbackup/${S3_BUCKET}"
}

# ── Main ─────────────────────────────────────────────────────────────────────

if wants postgres; then pg_restore_step; fi
if wants neo4j && [ "$SKIP_NEO4J" -eq 0 ]; then neo4j_restore_step; fi
if wants qdrant; then qdrant_restore_step; fi
if wants minio; then minio_restore_step; fi

echo
if [ "$DRY_RUN" -eq 1 ]; then
  ok "dry run complete — nothing was changed"
else
  ok "restore complete"
  cat <<'EOF'
Next steps:
  1. Verify the API sees the restored graph:
       curl -fsS http://localhost:8000/health | python3 -m json.tool
  2. Recreate Qdrant vectors if the snapshot was skipped or the embedding model
     changed — extraction upserts will not backfill on their own:
       (re-run the extraction task for the affected rabbit holes)
  3. Run the post-deploy check:  scripts/smoke.sh
EOF
fi
