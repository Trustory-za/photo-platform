#!/usr/bin/env bash
# backup.sh -- consistent backup of the demo tenant databases + media, and a restore test.
#   backup.sh                      (as sportlens-api via sportlens-demo-backup.service)
#   backup.sh --restore-test DIR   (as sportlens-deploy: proves a backup really restores)
set -euo pipefail
# Backup dirs end up 0750 and files 0640 (group sportlens-deploy via the setgid backup dir),
# so the operator can verify, restore-test and copy backups off the box.
umask 027

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

usage() {
  cat <<'USAGE'
Usage: backup.sh [--dry-run]
       backup.sh --restore-test <backup-dir>
       backup.sh --help

  (no args)       For every tenant: sqlite3 ".backup" of demo.db, tar of media/, then
                  SHA256SUMS, into /srv/sportlens/backup/<UTC-timestamp>/ (dirs 0750, files 0640,
                  group sportlens-deploy). Keeps the last 7. Exits 0 with a message
                  when no tenant directory exists yet.
  --dry-run       Print what would be backed up; write nothing.
  --restore-test  Verify checksums, restore into a temp dir, start the API from the release
                  on 127.0.0.1:18110, require /ready 200 and compare per-tenant event counts
                  with the live API, stop it BY PID and delete the temp dir.

Environment: DEMO_DATA_DIR (/srv/sportlens/data), SPORTLENS_BACKUP_DIR (/srv/sportlens/backup),
SPORTLENS_VENV (<release>/venv), SPORTLENS_SOURCE_API (http://127.0.0.1:8110),
SPORTLENS_RESTORE_PORT (18110).
USAGE
}

DATA_DIR="${DEMO_DATA_DIR:-/srv/sportlens/data}"
BACKUP_DIR="${SPORTLENS_BACKUP_DIR:-/srv/sportlens/backup}"
KEEP=7
STAMP_RE='^[0-9]{8}T[0-9]{6}Z$'
TENANT_RE='^[a-z0-9][a-z0-9-]*$'

die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
log() { printf '%s\n' "$*"; }

list_tenants() {  # tenant dirs that hold a regular demo.db (never follows symlinks)
  local d t
  for d in "$DATA_DIR"/*; do
    [[ -d "$d" && ! -L "$d" ]] || continue
    t="$(basename "$d")"
    [[ "$t" =~ $TENANT_RE ]] || continue
    [[ -f "$d/demo.db" && ! -L "$d/demo.db" ]] && printf '%s\n' "$t"
  done
}

work=""   # global on purpose, see the EXIT trap in do_backup
do_backup() {
  local dry="$1"
  command -v sqlite3 >/dev/null || die "sqlite3 not installed"
  [[ -d "$DATA_DIR" && ! -L "$DATA_DIR" ]] || die "data dir missing or a symlink: $DATA_DIR"
  [[ -d "$BACKUP_DIR" && ! -L "$BACKUP_DIR" ]] || die "backup dir missing or a symlink: $BACKUP_DIR"
  local tenants
  [[ -r "$DATA_DIR" && -x "$DATA_DIR" ]] || die "data dir is not readable: $DATA_DIR"
  # Exit 0 only when the data dir holds no tenant directories AT ALL (nothing seeded yet).
  # A tenant directory without a usable demo.db is still an error below.
  local entry has_dirs=0
  for entry in "$DATA_DIR"/*; do
    if [[ -d "$entry" ]]; then has_dirs=1; break; fi
  done
  if ((has_dirs == 0)); then
    log "nothing to back up yet: no tenant directories under $DATA_DIR (not seeded)"
    return 0
  fi
  mapfile -t tenants < <(list_tenants)
  ((${#tenants[@]} > 0)) || die "tenant directories exist but none has a regular demo.db under $DATA_DIR"

  local stamp final
  stamp="$(date -u +%Y%m%dT%H%M%SZ)"
  work="$BACKUP_DIR/.incomplete-$stamp-$$"
  final="$BACKUP_DIR/$stamp"
  if [[ "$dry" == 1 ]]; then
    log "would back up: ${tenants[*]} -> $final (keep $KEEP)"
    return 0
  fi
  [[ ! -e "$final" ]] || die "$final already exists"
  # Written under a dot-name and renamed at the end, so a half-written backup can never
  # match the retention pattern or be mistaken for a good one.
  mkdir "$work"
  # `work` is a GLOBAL (declared above do_backup): the EXIT trap runs after `set -e` has aborted
  # the function, when a `local` would already be gone.
  trap 'if [[ -n "$work" ]]; then rm -rf -- "$work"; fi' EXIT

  local t
  for t in "${tenants[@]}"; do
    mkdir "$work/$t"
    # Why .backup and not cp: sqlite's online-backup API copies a transactionally consistent
    # snapshot while the API may be reading or writing. A plain cp of demo.db can miss pages
    # that still live in a -wal file (if WAL is ever enabled) or catch a half-written page;
    # a restored copy of that is corrupt or silently stale. The DB is copied FIRST and media
    # SECOND: media files are only ever added, so the tar is a superset of what the DB
    # references and a restore never has a row pointing at a missing preview.
    sqlite3 "$DATA_DIR/$t/demo.db" ".backup '$work/$t/demo.db'"
    [[ "$(sqlite3 "$work/$t/demo.db" 'PRAGMA integrity_check;')" == "ok" ]] || die "integrity_check failed for $t"
    tar -C "$DATA_DIR/$t" -cf "$work/$t/media.tar" media
    log "backed up $t"
  done
  local sums
  sums="$(cd "$work" && find . -type f -print0 | sort -z | xargs -0 sha256sum)"
  printf '%s\n' "$sums" > "$work/SHA256SUMS"
  # Explicit modes (not just the umask): 0750 dirs, 0640 files; group comes from the setgid dir.
  find "$work" -type d -exec chmod 0750 {} +
  find "$work" -type f -exec chmod 0640 {} +
  mv -T "$work" "$final"
  work=""
  trap - EXIT
  log "OK backup $final"
  prune_old
}

prune_old() {
  local all=() d n total idx=0
  for d in "$BACKUP_DIR"/*; do
    [[ -d "$d" && ! -L "$d" && "$(basename "$d")" =~ $STAMP_RE ]] && all+=("$d")
  done
  total=${#all[@]}
  ((total > KEEP)) || return 0
  # Names are UTC timestamps, so the glob order is chronological.
  for d in "${all[@]}"; do
    idx=$((idx + 1))
    ((total - idx < KEEP)) && continue
    n="$(basename "$d")"
    [[ "$d" == "$BACKUP_DIR/$n" && "$n" =~ $STAMP_RE ]] || continue
    rm -rf -- "$d"
    log "pruned old backup $n"
  done
  # Abandoned partial backups from crashed runs (older than a day), exact dot-pattern only.
  find "$BACKUP_DIR" -maxdepth 1 -type d -name '.incomplete-*' -mmin +1440 -exec rm -rf -- {} + 2>/dev/null || true
}

RESTORE_BASE="" RESTORE_TMP="" RESTORE_PID=""
restore_cleanup() {
  # Stop only the process we started, by PID; never pkill by name.
  if [[ -n "$RESTORE_PID" ]] && kill -0 "$RESTORE_PID" 2>/dev/null; then
    kill "$RESTORE_PID" 2>/dev/null || true
    wait "$RESTORE_PID" 2>/dev/null || true
  fi
  # Delete exactly the directory we created.
  if [[ -n "$RESTORE_TMP" && "$RESTORE_TMP" == "$RESTORE_BASE"/sportlens-restore.* ]]; then rm -rf -- "$RESTORE_TMP"; fi
}

restore_test() {
  local src="${1:-}"
  [[ -n "$src" && -d "$src" && ! -L "$src" ]] || die "restore-test needs an existing backup directory"
  [[ -f "$src/SHA256SUMS" ]] || die "no SHA256SUMS in $src"
  command -v curl >/dev/null || die "curl not installed"
  local venv="${SPORTLENS_VENV:-$(cd "$SCRIPT_DIR/../../.." 2>/dev/null && pwd)/venv}"
  local backend="$SCRIPT_DIR/../.."
  [[ -x "$venv/bin/uvicorn" ]] || die "uvicorn not found in $venv (set SPORTLENS_VENV)"
  [[ -f "$backend/demo_app.py" ]] || die "demo_app.py not found relative to this script"
  local port="${SPORTLENS_RESTORE_PORT:-18110}" source_api="${SPORTLENS_SOURCE_API:-http://127.0.0.1:8110}"

  (cd "$src" && sha256sum --quiet -c SHA256SUMS) || die "checksum verification FAILED"
  log "checksums OK"

  # Globals on purpose: the EXIT trap runs after this function has returned.
  RESTORE_BASE="${TMPDIR:-/tmp}"
  RESTORE_TMP="$(mktemp -d "$RESTORE_BASE/sportlens-restore.XXXXXX")"
  RESTORE_PID=""
  trap restore_cleanup EXIT

  local t tenants=()
  for d in "$src"/*/; do
    t="$(basename "$d")"
    [[ "$t" =~ $TENANT_RE && -f "$src/$t/demo.db" ]] || continue
    tenants+=("$t")
    mkdir "$RESTORE_TMP/$t"
    cp "$src/$t/demo.db" "$RESTORE_TMP/$t/demo.db"
    tar -C "$RESTORE_TMP/$t" -xf "$src/$t/media.tar"
  done
  ((${#tenants[@]} > 0)) || die "no tenants in backup"
  chmod 0700 "$RESTORE_TMP"

  # Scrubbed environment: only what the app needs; no operator key, no inherited secrets.
  (cd "$backend" && exec env -i PATH=/usr/bin:/bin "DEMO_DATA_DIR=$RESTORE_TMP" "DEMO_CORS_ORIGINS=http://127.0.0.1:$port" \
      PYTHONDONTWRITEBYTECODE=1 "$venv/bin/uvicorn" demo_app:app --host 127.0.0.1 --port "$port" --workers 1 --no-server-header \
      >"$RESTORE_TMP/uvicorn.log" 2>&1) &
  RESTORE_PID=$!

  local code=""
  for _ in $(seq 1 30); do
    code="$(curl -s --connect-timeout 2 --max-time 5 -o /dev/null -w '%{http_code}' "http://127.0.0.1:$port/ready" || true)"
    [[ "$code" == 200 ]] && break
    kill -0 "$RESTORE_PID" 2>/dev/null || { tail -n 20 "$RESTORE_TMP/uvicorn.log" >&2; die "restored API exited early"; }
    sleep 1
  done
  [[ "$code" == 200 ]] || die "restored API /ready returned '$code', expected 200"
  log "restored API ready"

  # Event counts as the API reports them (published events only), restored vs live source.
  # They can legitimately differ if an operator changed photo state AFTER the backup was
  # taken; a mismatch is reported as a failure so a human looks at it.
  count_events() {  # count_events <base-url> <tenant>
    curl -s --connect-timeout 2 --max-time 10 "$1/demo/$2/events" | python3 -I -c 'import json,sys; print(len(json.load(sys.stdin)["events"]))'
  }
  local bad=0 a b
  for t in "${tenants[@]}"; do
    a="$(count_events "http://127.0.0.1:$port" "$t" 2>/dev/null || echo ERR)"
    b="$(count_events "$source_api" "$t" 2>/dev/null || echo ERR)"
    if [[ "$a" != ERR && "$a" == "$b" ]]; then
      log "PASS $t events: restored=$a source=$b"
    else
      log "FAIL $t events: restored=$a source=$b"; bad=1
    fi
  done
  ((bad == 0)) || die "restore test FAILED"
  log "RESULT: restore test PASS"
}

case "${1:-}" in
  -h|--help) usage ;;
  --restore-test) [[ $# -eq 2 ]] || { usage >&2; exit 1; }; restore_test "$2" ;;
  --dry-run) do_backup 1 ;;
  "") do_backup 0 ;;
  *) usage >&2; exit 1 ;;
esac
