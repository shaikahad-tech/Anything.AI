#!/usr/bin/env bash
#
# Rabbit Hole Mapper — post-deploy smoke test.
#
# Runs the four checks that catch almost every bad deploy, in the order that
# fails fastest:
#
#   1. GET /health            → 200, JSON status == "ok"
#   2. GET /health            → checks.neo4j.ok == true  (the graph is reachable, not just
#                               the process answering)
#   3. GET /api/v1/rabbitholes → 200 or 401, never 5xx  (401 is the correct
#                               answer when auth is on and no token is sent —
#                               it proves the route and the auth dependency work)
#   4. GET /metrics           → 200 and contains a known metric name
#                               (proves prometheus_client is installed AND
#                               setup_metrics() was called in create_app)
#
# Usage:
#   scripts/smoke.sh                                   # http://localhost:8000
#   scripts/smoke.sh --base-url https://api.example.com
#   scripts/smoke.sh --base-url http://api:8000 --timeout 5
#   scripts/smoke.sh --base-url ... --token "$CLERK_JWT"   # also expect 200
#
# Exit codes: 0 all checks passed, 1 at least one check failed, 2 usage/environment error.
# Nothing is modified: every request is a GET.

set -euo pipefail

if [ -t 1 ]; then
  C_INFO=$'\033[36m'; C_OK=$'\033[32m'; C_WARN=$'\033[33m'; C_ERR=$'\033[31m'; C_OFF=$'\033[0m'
else
  C_INFO=''; C_OK=''; C_WARN=''; C_ERR=''; C_OFF=''
fi

BASE_URL="${RHM_BASE_URL:-http://localhost:8000}"
TIMEOUT="${RHM_SMOKE_TIMEOUT:-10}"
TOKEN="${RHM_SMOKE_TOKEN:-}"
VERBOSE=0

usage() {
  sed -n '2,26p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
  exit "${1:-0}"
}

while [ $# -gt 0 ]; do
  case "$1" in
    --base-url) BASE_URL="${2:?--base-url needs a URL}"; shift ;;
    --base-url=*) BASE_URL="${1#*=}" ;;
    --timeout) TIMEOUT="${2:?--timeout needs seconds}"; shift ;;
    --timeout=*) TIMEOUT="${1#*=}" ;;
    --token) TOKEN="${2:?--token needs a JWT}"; shift ;;
    --token=*) TOKEN="${1#*=}" ;;
    --verbose|-v) VERBOSE=1 ;;
    -h|--help) usage 0 ;;
    *) printf 'unknown argument: %s (try --help)\n' "$1" >&2; exit 2 ;;
  esac
  shift
done

BASE_URL="${BASE_URL%/}"

command -v curl >/dev/null 2>&1 || { printf 'curl is required but was not found on PATH\n' >&2; exit 2; }

PASSED=0
FAILED=0
FAILURES=""

pass() { PASSED=$((PASSED + 1)); printf '%s[ PASS ]%s %s\n' "$C_OK" "$C_OFF" "$*"; }
fail() { FAILED=$((FAILED + 1)); FAILURES="${FAILURES}  - $1
"; printf '%s[ FAIL ]%s %s\n' "$C_ERR" "$C_OFF" "$*"; }
info() { printf '%s[ info ]%s %s\n' "$C_INFO" "$C_OFF" "$*"; }
warn() { printf '%s[ warn ]%s %s\n' "$C_WARN" "$C_OFF" "$*"; }

# Auth header built once as an array: interpolating it unquoted would split
# "Authorization: Bearer <jwt>" into separate curl arguments.
AUTH_HEADERS=()
if [ -n "$TOKEN" ]; then
  AUTH_HEADERS=(-H "Authorization: Bearer ${TOKEN}")
fi

# http_get <path> <output-file> → prints the status code
http_get() {
  local path="$1" out="$2"
  curl -sS --max-time "$TIMEOUT" -o "$out" -w '%{http_code}' \
    -H 'Accept: application/json' \
    ${AUTH_HEADERS[@]+"${AUTH_HEADERS[@]}"} \
    "${BASE_URL}${path}" 2>/dev/null || printf '000'
}

# json_get <file> <python-expression-on-d>
json_get() {
  local file="$1" expr="$2"
  python3 - "$file" "$expr" <<'PY' 2>/dev/null || true
import json, sys
path, expr = sys.argv[1], sys.argv[2]
try:
    d = json.load(open(path, encoding="utf-8"))
except Exception:
    sys.exit(1)
value = eval(expr, {"__builtins__": {}}, {"d": d})  # noqa: S307 - fixed expressions only
if isinstance(value, bool):
    print("true" if value else "false")
elif value is None:
    print("null")
else:
    print(value)
PY
}

printf '%sRabbit Hole Mapper — smoke test%s\n' "$C_INFO" "$C_OFF"
info "base url   ${BASE_URL}"
info "timeout    ${TIMEOUT}s"
info "auth       $([ -n "$TOKEN" ] && echo 'bearer token supplied' || echo 'no token (401 expected on protected routes)')"
echo

TMPDIR_SMOKE="$(mktemp -d)"
trap 'rm -rf "$TMPDIR_SMOKE"' EXIT

# ── Check 1 + 2: /health ─────────────────────────────────────────────────────

HEALTH_BODY="${TMPDIR_SMOKE}/health.json"
HEALTH_CODE="$(http_get /health "$HEALTH_BODY")"

if [ "$HEALTH_CODE" != "200" ]; then
  fail "GET /health returned ${HEALTH_CODE} (expected 200)"
else
  pass "GET /health returned 200"

  if [ "$VERBOSE" -eq 1 ]; then
    python3 -m json.tool "$HEALTH_BODY" 2>/dev/null || cat "$HEALTH_BODY"
  fi

  STATUS="$(json_get "$HEALTH_BODY" 'd.get("status")')"
  ENVIRONMENT="$(json_get "$HEALTH_BODY" 'd.get("environment")')"
  # `/health` deliberately no longer reports the auth mode (audit C4): telling an
  # anonymous caller whether the dev bypass is active is itself a leak.
  info "environment=${ENVIRONMENT:-?}"

  if [ "$STATUS" = "ok" ]; then
    pass "health status is 'ok'"
  else
    fail "health status is '${STATUS:-<missing>}' (expected 'ok')"
  fi

  # The response shape is {"checks": {"neo4j": {"ok": bool, ...}, ...}}.
  NEO4J="$(json_get "$HEALTH_BODY" 'd.get("checks", {}).get("neo4j", {}).get("ok")')"
  case "$NEO4J" in
    true)  pass "neo4j is reachable" ;;
    false) fail "neo4j is NOT reachable (check NEO4J_URI and the neo4j container)" ;;
    *)     fail "health payload has no checks.neo4j.ok field (got '${NEO4J:-<missing>}')" ;;
  esac

  for sub in postgres redis qdrant; do
    ok="$(json_get "$HEALTH_BODY" "d.get('checks', {}).get('$sub', {}).get('ok')")"
    case "$ok" in
      true)  pass "$sub is reachable" ;;
      false) warn "$sub is not reachable (required for postgres, optional otherwise)" ;;
      *)     warn "$sub not reported by /health" ;;
    esac
  done
  if [ "$ENVIRONMENT" = "development" ] && [ "${RHM_SMOKE_EXPECT_PROD:-0}" = "1" ]; then
    fail "environment is 'development' but a production deployment was expected"
  fi
fi

# ── Check 3: a protected API route answers, and does not 5xx ─────────────────

RH_BODY="${TMPDIR_SMOKE}/rabbitholes.json"
RH_CODE="$(http_get /api/v1/rabbitholes "$RH_BODY")"
case "$RH_CODE" in
  200) pass "GET /api/v1/rabbitholes returned 200" ;;
  401) pass "GET /api/v1/rabbitholes returned 401 (auth enforced, route reachable)" ;;
  403) warn  "GET /api/v1/rabbitholes returned 403 — reachable, but the token lacks the scope" ;;
  000) fail "GET /api/v1/rabbitholes got no response (connection refused or timed out)" ;;
  *)   fail "GET /api/v1/rabbitholes returned ${RH_CODE} (expected 200 or 401)" ;;
esac

if [ -n "$TOKEN" ] && [ "$RH_CODE" != "200" ]; then
  fail "a bearer token was supplied but /api/v1/rabbitholes returned ${RH_CODE} instead of 200"
fi

# ── Check 4: /metrics is exposed and carries a real metric ───────────────────

METRICS_BODY="${TMPDIR_SMOKE}/metrics.txt"
METRICS_CODE="$(http_get /metrics "$METRICS_BODY")"

if [ "$METRICS_CODE" != "200" ]; then
  fail "GET /metrics returned ${METRICS_CODE} (expected 200 — is setup_metrics(app) called?)"
else
  pass "GET /metrics returned 200"

  # http_requests_total is created unconditionally by api/app/metrics.py, so its
  # absence means the endpoint is being served by something else entirely.
  if grep -q '^http_requests_total' "$METRICS_BODY" 2>/dev/null; then
    pass "/metrics exposes http_requests_total"
  else
    fail "/metrics responded but has no http_requests_total series"
  fi

  # A stronger signal that the API has actually served traffic since it started.
  if grep -q '^http_request_duration_seconds_bucket' "$METRICS_BODY" 2>/dev/null; then
    pass "/metrics exposes http_request_duration_seconds buckets"
  else
    warn "/metrics has no http_request_duration_seconds_bucket yet (no traffic recorded?)"
  fi
fi

# ── Summary ──────────────────────────────────────────────────────────────────

echo
if [ "$FAILED" -eq 0 ]; then
  printf '%sSMOKE PASS%s — %s checks passed\n' "$C_OK" "$C_OFF" "$PASSED"
  exit 0
fi

printf '%sSMOKE FAIL%s — %s passed, %s failed\n' "$C_ERR" "$C_OFF" "$PASSED" "$FAILED"
printf 'failures:\n%s' "$FAILURES"
cat <<'EOF'

Diagnostics to run next:
  docker compose -f infra/docker/docker-compose.yml -f infra/docker/docker-compose.prod.yml ps
  docker compose ... logs --tail=100 api
  curl -sS <base-url>/health | python3 -m json.tool
See deploy/RUNBOOK.md § 12 "Smoke test fails" (deploy/RUNBOOK.md#12-smoke-test-fails).
EOF
exit 1
