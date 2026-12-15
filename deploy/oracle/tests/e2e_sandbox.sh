#!/usr/bin/env bash
# e2e_sandbox.sh -- end-to-end rehearsal of fetch/build/activate/rollback as a NORMAL user.
# NOT collected by pytest. Everything lives in one mktemp dir; real systemd/sudo are replaced
# by fakes that start the real uvicorn/next processes from the release on 8110/3110.
#
#   FRONTEND_REPO=/path/to/photo-platform-frontend ./e2e_sandbox.sh [--backend-sha SHA] [--frontend-sha SHA]
#
# The backend SHA must be a commit that contains requirements*.lock (and ideally deploy/oracle).
set -euo pipefail

usage() {
  cat <<'USAGE'
Usage: e2e_sandbox.sh [--backend-sha SHA] [--frontend-sha SHA] [--help]
Env:   FRONTEND_REPO (default /home/trusty/projects/photo-platform-frontend)
Needs: git, python3.12, node + npm on PATH, free ports 8110, 3110, 18110, network for npm/pip.
Defaults: backend SHA = HEAD of this repo, frontend SHA = HEAD of $FRONTEND_REPO.
Touches only its own temp dir; kills only the PIDs it recorded.
USAGE
}

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ORACLE="$(cd "$HERE/.." && pwd)"
BACKEND_REPO="$(cd "$ORACLE/../.." && pwd)"
FRONTEND_REPO="${FRONTEND_REPO:-/home/trusty/projects/photo-platform-frontend}"
BSHA="" FSHA=""
while (($#)); do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --backend-sha) BSHA="${2:-}"; shift 2 ;;
    --frontend-sha) FSHA="${2:-}"; shift 2 ;;
    *) usage >&2; exit 1 ;;
  esac
done
[[ -n "$BSHA" ]] || BSHA="$(git -C "$BACKEND_REPO" rev-parse HEAD)"
[[ -n "$FSHA" ]] || FSHA="$(git -C "$FRONTEND_REPO" rev-parse HEAD)"

for t in git node npm; do command -v "$t" >/dev/null || { echo "missing tool: $t" >&2; exit 1; }; done
PY312="$(command -v python3.12 || true)"
[[ -n "$PY312" ]] || { echo "python3.12 not found" >&2; exit 1; }

# Refuse to run if anything already listens on the ports we are about to use.
for p in 8110 3110 18110; do
  if ss -ltnH 2>/dev/null | awk '{print $4}' | grep -Eq ":${p}\$"; then
    echo "port $p is already in use; refusing to run" >&2; exit 1
  fi
done

SB="$(mktemp -d "${TMPDIR:-/tmp}/sportlens-e2e.XXXXXX")"
case "$SB" in */sportlens-e2e.*) ;; *) echo "unexpected temp dir $SB" >&2; exit 1 ;; esac
# BASE mirrors /srv/sportlens/app; data/backup live beside it like /srv/sportlens/{data,backup}
# on the VM, but the sandbox keeps everything under one temp dir.
mkdir -p "$SB"/{pids,flags,fake,etc,base/data,base/backup,base/releases,base/src}

cleanup() {
  local f pid
  for f in "$SB"/pids/*; do
    [[ -f "$f" ]] || continue
    pid="$(cat "$f")"
    [[ "$pid" =~ ^[0-9]+$ ]] && kill -- "-$pid" 2>/dev/null || true
  done
  sleep 1
  chmod -R u+w -- "$SB" 2>/dev/null || true
  rm -rf -- "$SB"
}
trap cleanup EXIT

export SB
export E2E_ORACLE="$ORACLE"
export SPORTLENS_BASE="$SB/base"
export SPORTLENS_APP_GROUP=
export SPORTLENS_NODE_BIN
SPORTLENS_NODE_BIN="$(dirname "$(command -v node)")"
export SPORTLENS_PYTHON="$PY312"
export SPORTLENS_ETC="$SB/etc"
export SPORTLENS_SYSTEMCTL="$SB/fake/systemctl"
export SPORTLENS_JOURNALCTL="$SB/fake/journalctl"
export SPORTLENS_HEALTH_TIMEOUT=25
BASE="$SPORTLENS_BASE"
DEPLOY="$ORACLE/deploy.sh"

# ---------------------------------------------------------------- fakes
cat > "$SB/fake/systemctl" <<'FAKE'
#!/usr/bin/env bash
# Records every call; starts the REAL processes from <BASE>/current as the current user.
set -euo pipefail
verb="${1:-}" unit="${2:-}"
echo "$verb $unit" >> "$SB/calls.log"
BASE="$SPORTLENS_BASE"
stop_unit() {  # stop_unit api|web port
  local f="$SB/pids/$1"
  if [[ -f "$f" ]]; then kill -- "-$(cat "$f")" 2>/dev/null || true; rm -f "$f"; fi
  for _ in $(seq 1 30); do
    ss -ltnH | awk '{print $4}' | grep -Eq ":$2\$" || return 0
    sleep 0.5
  done
}
cur_name() { basename "$(readlink "$BASE/current")"; }
case "$verb $unit" in
  "restart sportlens-demo-api.service")
    stop_unit api 8110
    cd "$BASE/current/backend"
    setsid env -i PATH=/usr/bin:/bin DEMO_DATA_DIR="$BASE/data" DEMO_CORS_ORIGINS=http://127.0.0.1:3110 PYTHONDONTWRITEBYTECODE=1 \
      "$BASE/current/venv/bin/uvicorn" demo_app:app --host 127.0.0.1 --port 8110 --workers 1 --no-server-header \
      >"$SB/api.log" 2>&1 < /dev/null &
    echo $! > "$SB/pids/api" ;;
  "restart sportlens-demo-web.service")
    stop_unit web 3110
    if [[ -f "$SB/flags/break-release" && "$(cur_name)" == "$(cat "$SB/flags/break-release")" ]]; then
      echo "fake: refusing to start web for the deliberately broken release" >> "$SB/calls.log"
      exit 0
    fi
    cd "$BASE/current/frontend"
    setsid env -i PATH="$SPORTLENS_NODE_BIN:/usr/bin:/bin" DEMO_API_URL=http://127.0.0.1:8110 NODE_ENV=production \
      NEXT_TELEMETRY_DISABLED=1 DEMO_ALLOW_LOCAL=1 \
      node node_modules/next/dist/bin/next start -H 127.0.0.1 -p 3110 >"$SB/web.log" 2>&1 < /dev/null &
    echo $! > "$SB/pids/web" ;;
  "start sportlens-demo-seed.service")
    "$BASE/current/venv/bin/python" "$BASE/current/backend/scripts/seed_demo.py" --data-dir "$BASE/data" >> "$SB/seed.log" 2>&1 ;;
  "start sportlens-demo-backup.service")
    # Real backup.sh, as the current user, against the sandbox data/backup dirs.
    if [[ -f "$SB/flags/fail-backup" ]]; then echo "fake: backup forced to fail" >> "$SB/calls.log"; exit 1; fi
    DEMO_DATA_DIR="$BASE/data" SPORTLENS_BACKUP_DIR="$BASE/backup" "$E2E_ORACLE/backup.sh" >> "$SB/backup.log" 2>&1 ;;
  "stop sportlens-demo-api.service") stop_unit api 8110 ;;
  "stop sportlens-demo-web.service") stop_unit web 3110 ;;
  status*) echo "fake systemctl status $unit" ;;
  *) echo "fake systemctl: unexpected call: $*" >&2; exit 1 ;;
esac
FAKE
cat > "$SB/fake/journalctl" <<'FAKE'
#!/usr/bin/env bash
# Only the seed unit has a "journal" in the sandbox.
[[ "${2:-}" == sportlens-demo-seed.service ]] && tail -n 100 "$SB/seed.log" 2>/dev/null
exit 0
FAKE
chmod +x "$SB/fake/systemctl" "$SB/fake/journalctl"
: > "$SB/seed.log"

# ---------------------------------------------------------------- tiny test harness
PASS=0 FAIL=0
check() {  # check "<description>" cmd...
  local d="$1"; shift
  if "$@" >/dev/null 2>&1; then echo "PASS  $d"; PASS=$((PASS + 1)); else echo "FAIL  $d"; FAIL=$((FAIL + 1)); fi
}
expect_fail() {
  local d="$1"; shift
  if "$@" >/dev/null 2>&1; then echo "FAIL  $d (expected failure)"; FAIL=$((FAIL + 1)); else echo "PASS  $d"; PASS=$((PASS + 1)); fi
}
current_name() { basename "$(readlink "$BASE/current" 2>/dev/null || echo none)"; }
build_release() {  # prints the release name on stdout, build log on stderr
  "$DEPLOY" build "$BSHA" "$FSHA" --tunnel-test 2>&1 | tee "$SB/build.log" >&2
  sed -n 's/^OK built release \([^ ]*\) .*/\1/p' "$SB/build.log" | tail -n1
}

# ---------------------------------------------------------------- bundles
echo "== bundles"
mk_bundle() {  # mk_bundle <repo> <sha> <outfile>
  local mirror
  mirror="$SB/mirror-$(basename "$3" .bundle).git"
  git clone --quiet --bare "$1" "$mirror"
  git --git-dir="$mirror" update-ref refs/e2e/deploy "$2"
  git --git-dir="$mirror" bundle create "$3" refs/e2e/deploy >/dev/null 2>&1
}
mk_bundle "$BACKEND_REPO" "$BSHA" "$SB/backend.bundle"
mk_bundle "$FRONTEND_REPO" "$FSHA" "$SB/frontend.bundle"

echo "== fetch"
expect_fail "fetch refuses a branch name" "$DEPLOY" fetch backend main --bundle "$SB/backend.bundle"
check "fetch backend" "$DEPLOY" fetch backend "$BSHA" --bundle "$SB/backend.bundle"
check "fetch frontend" "$DEPLOY" fetch frontend "$FSHA" --bundle "$SB/frontend.bundle"

echo "== build r1 (tunnel-test)"
R1="$(build_release)"
check "release r1 built" test -n "$R1" -a -f "$BASE/releases/$R1/RELEASE.json"
check "r1 is recorded as tunnel-test" grep -q '"mode": "tunnel-test"' "$BASE/releases/$R1/RELEASE.json"
expect_fail "r1 tree is read-only" touch "$BASE/releases/$R1/backend/should-not-write"

echo "== activate r1"
check "activate r1 (seeds first)" "$DEPLOY" activate "$R1"
expect_fail "first deploy takes no pre-activate backup" grep -q 'start sportlens-demo-backup.service' "$SB/calls.log"
check "current -> r1" test "$(current_name)" = "$R1"
check "healthcheck --local" "$ORACLE/healthcheck.sh" --local
"$ORACLE/healthcheck.sh" --local || true

echo "== second seed is idempotent"
SEED_OUT="$("$DEPLOY" seed 2>&1 || true)"
echo "$SEED_OUT"
check "seed reports created=0 for 3 tenants" test "$(grep -c 'created=0' <<<"$SEED_OUT")" -ge 3
expect_fail "seed created nothing new" grep -Eq 'created=[1-9]' <<<"$SEED_OUT"

echo "== backup + restore test"
export DEMO_DATA_DIR="$BASE/data" SPORTLENS_BACKUP_DIR="$BASE/backup" SPORTLENS_VENV="$BASE/current/venv"
check "backup.sh" "$ORACLE/backup.sh"
BK="$(find "$BASE/backup" -mindepth 1 -maxdepth 1 -type d -name '2*' | sort | tail -n1)"
check "restore-test passes" "$ORACLE/backup.sh" --restore-test "$BK"
unset DEMO_DATA_DIR SPORTLENS_BACKUP_DIR SPORTLENS_VENV

echo "== broken release triggers automatic rollback"
sleep 2   # release names have 1-second resolution
R2="$(build_release)"
echo "$R2" > "$SB/flags/break-release"
export SPORTLENS_HEALTH_TIMEOUT=12
expect_fail "activate of broken r2 exits non-zero" "$DEPLOY" activate "$R2"
check "automatic rollback left current -> r1" test "$(current_name)" = "$R1"
check "healthy again after rollback" "$ORACLE/healthcheck.sh" --local
rm -f "$SB/flags/break-release"
export SPORTLENS_HEALTH_TIMEOUT=25

echo "== manual rollback"
sleep 2
R3="$(build_release)"
touch "$SB/flags/fail-backup"
expect_fail "activate aborts when the pre-activate backup fails" "$DEPLOY" activate "$R3"
check "failed pre-activate backup left current -> r1" test "$(current_name)" = "$R1"
rm -f "$SB/flags/fail-backup"
check "activate r3" "$DEPLOY" activate "$R3"
check "pre-activate backup ran on a later deploy" grep -q 'start sportlens-demo-backup.service' "$SB/calls.log"
BK3="$(find "$BASE/backup" -mindepth 1 -maxdepth 1 -type d -name '2*' | sort | tail -n1)"
check "backup dirs are 0750 and files 0640" test "$(stat -c %a "$BK3")" = 750 -a "$(stat -c %a "$BK3/SHA256SUMS")" = 640
check "previous -> r1" test "$(basename "$(readlink "$BASE/previous")")" = "$R1"
check "rollback" "$DEPLOY" rollback
check "current -> r1 after rollback" test "$(current_name)" = "$R1"
check "previous -> r3 after rollback" test "$(basename "$(readlink "$BASE/previous")")" = "$R3"

echo "== tunnel-test guard"
touch "$SB/etc/PUBLIC_RELEASE_APPROVED"
expect_fail "tunnel-test release refused once public release is approved" "$DEPLOY" activate "$R3"
rm -f "$SB/etc/PUBLIC_RELEASE_APPROVED"

echo "== list / prune"
"$DEPLOY" list
"$DEPLOY" prune --keep 1
check "dry-run prune removed nothing" test -d "$BASE/releases/$R2"
check "prune --yes" "$DEPLOY" prune --keep 1 --yes
check "broken r2 pruned" test ! -e "$BASE/releases/$R2"
check "current r1 kept" test -d "$BASE/releases/$R1"
check "previous r3 kept" test -d "$BASE/releases/$R3"

echo
echo "e2e result: $PASS passed, $FAIL failed"
((FAIL == 0))
