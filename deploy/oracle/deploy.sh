#!/usr/bin/env bash
# deploy.sh -- build, activate and roll back SportLens demo releases.
# Run as the unprivileged operator `sportlens-deploy` (never root).
# Only the exact sudo commands in sudoers/sportlens-deploy are used.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# ---- configuration (env overrides exist for sandbox tests; defaults are the real VM) ----
# /srv/sportlens itself is root-owned; the deploy account owns only this app subtree.
BASE="${SPORTLENS_BASE:-/srv/sportlens/app}"
NODE_BIN="${SPORTLENS_NODE_BIN:-/opt/node/bin}"
# `-` (not `:-`): an explicitly EMPTY value means "do not chgrp" (tests run without the group).
APP_GROUP="${SPORTLENS_APP_GROUP-sportlens-app}"
SYSTEMCTL="${SPORTLENS_SYSTEMCTL:-sudo -n /usr/bin/systemctl}"
JOURNALCTL="${SPORTLENS_JOURNALCTL:-sudo -n /usr/bin/journalctl}"
PYTHON="${SPORTLENS_PYTHON:-/usr/bin/python3.12}"
ETC="${SPORTLENS_ETC:-/etc/sportlens}"
HEALTH_TIMEOUT="${SPORTLENS_HEALTH_TIMEOUT:-60}"

read -r -a SYSTEMCTL_CMD <<<"$SYSTEMCTL"
read -r -a JOURNALCTL_CMD <<<"$JOURNALCTL"

API_UNIT="sportlens-demo-api.service"
WEB_UNIT="sportlens-demo-web.service"
SEED_UNIT="sportlens-demo-seed.service"
BACKUP_UNIT="sportlens-demo-backup.service"
NPM_REGISTRY="https://registry.npmjs.org/"
PYPI_INDEX="https://pypi.org/simple"
RELEASE_RE='^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}-[0-9a-f]{8}$'
SHA_RE='^[0-9a-f]{40}$'

usage() {
  cat <<'USAGE'
Usage: deploy.sh <command> [args]

Commands:
  fetch <backend|frontend> <40-hex-sha> (--bundle FILE | --remote URL)
        Import code into /srv/sportlens/app/src/<name>.git and verify the exact commit.
        Only full lowercase 40-hex SHAs are accepted (never branch names).
  build <backend-sha> <frontend-sha> (--api-url https://API_HOST | --tunnel-test)
        Build a new release dir under releases/. Exactly one mode flag is required.
        --tunnel-test builds an http loopback release that must never be public.
  activate <release-name>   Back up (if a release is already live), switch `current`, seed,
                            restart, health-check; automatic rollback of the CODE on
                            failure (data is never rolled back; see runbook section 7).
  seed                      Run the idempotent seed unit and show its result.
  rollback                  Switch `current` back to `previous`.
  list                      Show releases (marks current / previous).
  prune [--keep N] [--yes]  Remove old releases (default keep 3). Dry run without --yes.
  status                    Show current release metadata and unit states.
  -h, --help                This help.

Environment overrides (for sandbox tests only; defaults are the real VM):
  SPORTLENS_BASE (/srv/sportlens/app)  SPORTLENS_NODE_BIN (/opt/node/bin)
  SPORTLENS_APP_GROUP (sportlens-app; empty = skip chgrp)
  SPORTLENS_SYSTEMCTL ("sudo -n /usr/bin/systemctl")  SPORTLENS_JOURNALCTL
  SPORTLENS_PYTHON (/usr/bin/python3.12)  SPORTLENS_ETC (/etc/sportlens)
  SPORTLENS_HEALTH_TIMEOUT (60 seconds)
USAGE
}

log()  { printf '%s\n' "$*"; }
warn() { printf 'WARN: %s\n' "$*" >&2; }
die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

require_sha() { [[ "$1" =~ $SHA_RE ]] || die "'$1' is not a full 40-hex lowercase commit SHA (branch names and short SHAs are refused)"; }
require_release_name() { [[ "$1" =~ $RELEASE_RE ]] || die "'$1' is not a valid release name"; }

# Strings pulled from RELEASE.json by sed: the file is written by this script, one key per line.
release_field() {  # release_field <release-dir> <key>
  sed -n "s/^ *\"$2\": *\"\\(.*\\)\",\\{0,1\\}\$/\\1/p" "$1/RELEASE.json" 2>/dev/null | head -n1
}

link_target_name() {  # basename of what a symlink points at, or empty
  local l="$1"
  [[ -L "$l" ]] || return 0
  basename "$(readlink "$l")"
}

# ---------------------------------------------------------------- fetch
cmd_fetch() {
  local name="${1:-}" sha="${2:-}"
  [[ $# -ge 2 ]] || die "usage: fetch <backend|frontend> <sha> (--bundle FILE | --remote URL)"
  shift 2
  [[ "$name" == backend || "$name" == frontend ]] || die "first argument must be 'backend' or 'frontend'"
  require_sha "$sha"
  local kind="${1:-}" src="${2:-}"
  [[ -n "$src" && $# -eq 2 ]] || die "need exactly one of --bundle FILE or --remote URL"
  local repo="$BASE/src/$name.git"
  # Validate the source BEFORE creating anything on disk.
  case "$kind" in
    --bundle) [[ -f "$src" && ! -L "$src" ]] || die "bundle file not found (or a symlink): $src" ;;
    --remote) ;;
    *) die "need --bundle FILE or --remote URL" ;;
  esac
  mkdir -p "$BASE/src"
  if [[ ! -d "$repo" ]]; then git init --quiet --bare "$repo"; fi

  # No credentials are stored or read from files by this script; interactive prompts are off.
  case "$kind" in
    --bundle)
      git --git-dir="$repo" bundle verify "$src" >/dev/null || die "git bundle verify failed"
      # Bundle refs are namespaced so they can never overwrite anything else in the mirror.
      git --git-dir="$repo" fetch --quiet --no-tags "$src" '+refs/*:refs/bundle/*'
      ;;
    --remote)
      # HTTPS or SSH only; refuse file://, ext::, git://, and credentials embedded in the URL.
      if [[ "$src" =~ ^https://[A-Za-z0-9.-]+(:[0-9]+)?/[A-Za-z0-9._~/-]+$ \
         || "$src" =~ ^ssh://[A-Za-z0-9_-]+@[A-Za-z0-9.-]+(:[0-9]+)?/[A-Za-z0-9._~/-]+$ \
         || "$src" =~ ^[A-Za-z0-9_-]+@[A-Za-z0-9.-]+:[A-Za-z0-9._~/-]+$ ]]; then :; else
        die "remote URL must be https://host/path, ssh://user@host/path or user@host:path (no embedded credentials)"
      fi
      GIT_TERMINAL_PROMPT=0 GIT_ALLOW_PROTOCOL=https:ssh \
        git --git-dir="$repo" fetch --quiet --no-tags "$src" '+refs/heads/*:refs/remote-src/heads/*' '+refs/tags/*:refs/remote-src/tags/*'
      ;;
    *) die "need --bundle FILE or --remote URL" ;;
  esac

  local got
  got="$(git --git-dir="$repo" rev-parse --verify "${sha}^{commit}" 2>/dev/null)" \
    || die "commit $sha is not present in the fetched $name source"
  [[ "$got" == "$sha" ]] || die "resolved commit '$got' differs from requested '$sha'"
  log "OK fetched $name @ $sha"
}

# ---------------------------------------------------------------- build
# Clean build environment: nothing from the operator's shell (tokens, proxies, NODE_OPTIONS...)
# can leak into a release. BUILD_TMP lives inside the release dir.
BUILD_REL=""
CLEAN_EXTRA=()
clean() {
  env -i "PATH=$CLEAN_PATH" "HOME=$HOME" "LANG=C.UTF-8" "TMPDIR=$BUILD_TMP" \
    "PIP_CACHE_DIR=$HOME/.cache/pip" "npm_config_cache=$HOME/.npm" \
    "${CLEAN_EXTRA[@]}" "$@"
}

safe_rm_release() {  # exact-path guarded removal of one release dir
  local d="$1"
  [[ -n "$d" && "$d" == "$BASE/releases/"* && "$(basename "$d")" =~ $RELEASE_RE && ! -L "$d" ]] || { warn "refusing to remove $d"; return 1; }
  chmod -R u+w -- "$d" 2>/dev/null || true
  rm -rf -- "$d"
}

cmd_build() {
  local bsha="${1:-}" fsha="${2:-}"
  [[ $# -ge 3 ]] || die "usage: build <backend-sha> <frontend-sha> (--api-url https://API_HOST | --tunnel-test)"
  shift 2
  require_sha "$bsha"; require_sha "$fsha"
  local mode="" api_url=""
  case "${1:-}" in
    --tunnel-test) mode="tunnel-test"; [[ $# -eq 1 ]] || die "--tunnel-test takes no value" ;;
    --api-url)
      mode="public"; api_url="${2:-}"; [[ $# -eq 2 ]] || die "--api-url needs a value"
      # Scheme + host[:port] only: it is baked into the browser bundle at build time.
      [[ "$api_url" =~ ^https://[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?(:[0-9]+)?$ ]] \
        || die "--api-url must look like https://api.example.org (https only, no path, no credentials)"
      ;;
    *) die "exactly one of --api-url https://HOST or --tunnel-test is required" ;;
  esac
  local brepo="$BASE/src/backend.git" frepo="$BASE/src/frontend.git"
  git --git-dir="$brepo" cat-file -e "${bsha}^{commit}" 2>/dev/null || die "backend $bsha not fetched; run fetch first"
  git --git-dir="$frepo" cat-file -e "${fsha}^{commit}" 2>/dev/null || die "frontend $fsha not fetched; run fetch first"
  [[ -x "$NODE_BIN/node" && -x "$NODE_BIN/npm" ]] || die "node/npm not found in $NODE_BIN"
  [[ -x "$PYTHON" ]] || die "python not found: $PYTHON"

  local name rel
  name="$(date -u +%Y%m%dT%H%M%SZ)-${bsha:0:8}-${fsha:0:8}"
  rel="$BASE/releases/$name"
  [[ ! -e "$rel" ]] || die "release $name already exists"
  mkdir -p "$BASE/releases"
  # Build in the FINAL location: a venv has absolute paths baked in and cannot be moved.
  # An unfinished release has no RELEASE.json and is removed on any failure.
  mkdir "$rel" "$rel/backend" "$rel/frontend" "$rel/.tmp"
  # EXIT (not ERR): `die` calls exit, which ERR traps never see. Cleared on success below.
  BUILD_REL="$rel"
  trap 'if [[ -n "${BUILD_REL:-}" ]]; then safe_rm_release "$BUILD_REL" || true; fi' EXIT
  BUILD_TMP="$rel/.tmp"
  CLEAN_PATH="$NODE_BIN:/usr/bin:/bin"

  log "== export sources"
  git --git-dir="$brepo" archive --format=tar "$bsha" | tar -x -C "$rel/backend"
  git --git-dir="$frepo" archive --format=tar "$fsha" | tar -x -C "$rel/frontend"
  for f in requirements.lock requirements-build.lock requirements-dev.lock; do
    [[ -f "$rel/backend/$f" ]] || die "backend commit $bsha has no $f (commit the lock files first)"
  done
  [[ -f "$rel/backend/demo_app.py" ]] || die "backend commit has no demo_app.py"
  [[ -f "$rel/frontend/package-lock.json" ]] || die "frontend commit has no package-lock.json"

  log "== python venv (hash-pinned)"
  CLEAN_EXTRA=("PIP_DISABLE_PIP_VERSION_CHECK=1" "PIP_NO_INPUT=1" "PIP_CONFIG_FILE=/dev/null"
    "PIP_INDEX_URL=$PYPI_INDEX")
  clean "$PYTHON" -m venv "$rel/venv"
  local vpy="$rel/venv/bin/python"
  # Build tooling first, wheels only. pyftpdlib is sdist-only and is built with
  # --no-build-isolation, so it must find the PINNED setuptools/wheel already in the venv
  # instead of downloading unpinned ones into an isolated build env.
  clean "$vpy" -I -m pip install --require-hashes --only-binary=:all: -r "$rel/backend/requirements-build.lock"
  clean "$vpy" -I -m pip install --require-hashes --no-build-isolation --no-deps -r "$rel/backend/requirements.lock"
  clean "$vpy" -I -m pip check
  # Pre-compile app code now: the runtime tree is read-only so Python could never cache it.
  clean "$vpy" -I -m compileall -q "$rel/backend" >/dev/null || warn "compileall reported problems (non-fatal)"

  log "== frontend build ($mode)"
  # Empty config files (not /dev/null: npm refuses the same path for user AND global config)
  # so no ~/.npmrc, token, proxy or alternative registry can influence the build.
  : > "$BUILD_TMP/npmrc-user"; : > "$BUILD_TMP/npmrc-global"
  CLEAN_EXTRA=("NEXT_TELEMETRY_DISABLED=1" "npm_config_audit=false" "npm_config_fund=false"
    "npm_config_update_notifier=false" "npm_config_userconfig=$BUILD_TMP/npmrc-user"
    "npm_config_globalconfig=$BUILD_TMP/npmrc-global" "npm_config_registry=$NPM_REGISTRY")
  if [[ "$mode" == tunnel-test ]]; then
    CLEAN_EXTRA+=("NEXT_PUBLIC_DEMO_API_URL=http://127.0.0.1:8110" "DEMO_ALLOW_LOCAL=1")
  else
    CLEAN_EXTRA+=("NEXT_PUBLIC_DEMO_API_URL=$api_url")
  fi
  # Every locked tarball must come from the public npm registry (no git/http/other hosts).
  "$PYTHON" -I - "$rel/frontend/package-lock.json" "$NPM_REGISTRY" <<'PY' \
    || die "package-lock.json has a resolved URL outside $NPM_REGISTRY; refusing to build"
import json, sys
lock = json.load(open(sys.argv[1]))
prefix = sys.argv[2]
found = []
def walk_deps(deps):
    for name, d in (deps or {}).items():
        if "resolved" in d:
            found.append((name, d["resolved"]))
        walk_deps(d.get("dependencies"))
for name, d in lock.get("packages", {}).items():
    if "resolved" in d:
        found.append((name, d["resolved"]))
walk_deps(lock.get("dependencies"))
bad = [(n, u) for n, u in found if not u.startswith(prefix)]
for n, u in bad:
    print(f"non-registry resolved URL: {n or '(root)'} -> {u}", file=sys.stderr)
sys.exit(1 if bad else 0)
PY
  # --ignore-scripts: no dependency lifecycle script runs as the operator. Verified on the
  # pinned frontend (0fb14e4b): the build and `next start` work without any `npm rebuild`
  # (only dev-only unrs-resolver has an install script, and it is not needed). If a future
  # dependency needs one, add an explicit `npm rebuild <pkg>` for exactly that package.
  # `npm run build` is the project's own build script and does run.
  (cd "$rel/frontend" && clean npm ci --ignore-scripts && clean npm run build && clean npm prune --omit=dev --ignore-scripts)
  [[ -f "$rel/frontend/node_modules/next/dist/bin/next" ]] || die "next binary missing after build"
  [[ -d "$rel/frontend/.next" ]] || die "frontend build produced no .next directory"

  log "== RELEASE.json"
  local pyver nodever npmver
  pyver="$("$vpy" -I -c 'import platform; print(platform.python_version())')"
  nodever="$("$NODE_BIN/node" --version)"
  npmver="$(clean npm --version)"
  # "$PYTHON" -I (stdlib only) writes the JSON so quoting can never produce invalid JSON.
  "$PYTHON" -I - "$rel" "$name" "$bsha" "$fsha" "$mode" "$api_url" "$pyver" "$nodever" "$npmver" <<'PY'
import hashlib, json, sys, datetime
rel, name, bsha, fsha, mode, api_url, pyver, nodever, npmver = sys.argv[1:10]
def h(p):
    return hashlib.sha256(open(p, "rb").read()).hexdigest()
data = {
    "name": name,
    "backend_sha": bsha,
    "frontend_sha": fsha,
    "built_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "mode": mode,
    "api_url": api_url,
    "python": pyver,
    "node": nodever,
    "npm": npmver,
    "lock_sha256": {f: h(f"{rel}/backend/{f}") for f in
                    ("requirements.lock", "requirements-build.lock", "requirements-dev.lock")},
}
with open(f"{rel}/RELEASE.json", "w") as fh:
    json.dump(data, fh, indent=2)
    fh.write("\n")
PY

  # Finalise: drop scratch, share with the app group, make read-only.
  rm -rf -- "$rel/.tmp"
  if [[ -n "$APP_GROUP" ]] && getent group "$APP_GROUP" >/dev/null 2>&1; then
    chgrp -R "$APP_GROUP" "$rel"
  fi
  chmod -R g+rX,o-rwx,a-w "$rel"
  BUILD_REL=""
  trap - EXIT
  log "OK built release $name (mode: $mode)"
  [[ "$mode" == tunnel-test ]] && log "NOTE: tunnel-test release; must never be used publicly."
  return 0
}

# ---------------------------------------------------------------- helpers for activation
switch_link() {  # switch_link <link-path> <target-abs-path>  (atomic replace)
  local link="$1" target="$2" tmp
  tmp="${link}.tmp.$$"
  ln -s "$target" "$tmp"
  mv -T "$tmp" "$link"
}

sc() { "${SYSTEMCTL_CMD[@]}" "$@"; }

restart_services() {
  sc restart "$API_UNIT" && sc restart "$WEB_UNIT"
}

wait_healthy() {
  local deadline=$((SECONDS + HEALTH_TIMEOUT))
  while ((SECONDS < deadline)); do
    if "$SCRIPT_DIR/healthcheck.sh" --local >/dev/null 2>&1; then return 0; fi
    sleep 3
  done
  # Show WHY once, loudly.
  "$SCRIPT_DIR/healthcheck.sh" --local >&2 || true
  return 1
}

guard_release_mode() {  # refuse tunnel-test releases once the public release is approved
  local rel="$1" mode
  mode="$(release_field "$rel" mode)"
  if [[ "$mode" == tunnel-test && -e "$ETC/PUBLIC_RELEASE_APPROVED" ]]; then
    die "release $(basename "$rel") is a tunnel-test build; $ETC/PUBLIC_RELEASE_APPROVED exists, so it must not run. Build with --api-url."
  fi
}

verify_release() {
  local rel="$1"
  [[ -d "$rel" && ! -L "$rel" ]] || die "release not found: $rel"
  [[ -f "$rel/RELEASE.json" ]] || die "$rel has no RELEASE.json (unfinished build?)"
  [[ -x "$rel/venv/bin/uvicorn" ]] || die "$rel has no venv/bin/uvicorn"
  [[ -f "$rel/backend/demo_app.py" ]] || die "$rel has no backend/demo_app.py"
  [[ -f "$rel/frontend/node_modules/next/dist/bin/next" ]] || die "$rel has no Next.js runtime"
  [[ -d "$rel/frontend/.next" ]] || die "$rel has no frontend build"
}

# restore_state <old-current-target> <old-previous-target>: put both links back (empty = remove).
restore_state() {
  local oc="$1" op="$2"
  if [[ -n "$oc" ]]; then switch_link "$BASE/current" "$oc"; else rm -f -- "$BASE/current"; fi
  if [[ -n "$op" ]]; then switch_link "$BASE/previous" "$op"; else rm -f -- "$BASE/previous"; fi
}

# ---------------------------------------------------------------- seed
cmd_seed() {
  [[ -L "$BASE/current" ]] || die "no active release (current link missing); activate one first"
  log "== seed"
  local rc=0
  sc start "$SEED_UNIT" || rc=$?
  local out="" n=0
  # The sudoers journalctl form is fixed (-u UNIT --no-pager -n 100), so the journal cannot be
  # filtered by start time; instead require a clean unit exit AND >= 3 result lines. The journal
  # can lag a moment behind the unit exit, so retry a few times.
  for _ in 1 2 3 4 5; do
    out="$("${JOURNALCTL_CMD[@]}" -u "$SEED_UNIT" --no-pager -n 100 2>&1 || true)"
    n="$(grep -Ec 'created=[0-9]+ existing=[0-9]+' <<<"$out" || true)"
    if ((n >= 3 || rc != 0)); then break; fi
    sleep 1
  done
  # The newest run is the last 3 tenant lines of the journal tail.
  grep -E 'created=[0-9]+ existing=[0-9]+' <<<"$out" | tail -n 3 || true
  if ((rc != 0)); then
    printf '%s\n' "$out" | tail -n 20 >&2
    die "seed unit failed (exit $rc)"
  fi
  if ((n < 3)); then
    printf '%s\n' "$out" | tail -n 20 >&2
    die "seed unit exited 0 but the journal shows only $n 'created=N existing=M' lines (expected 3 tenants)"
  fi
  log "OK seed finished"
}

# ---------------------------------------------------------------- activate
cmd_activate() {
  local name="${1:-}"
  [[ $# -eq 1 ]] || die "usage: activate <release-name>"
  require_release_name "$name"
  local rel="$BASE/releases/$name"
  verify_release "$rel"
  guard_release_mode "$rel"

  local old_cur="" old_prev=""
  [[ -L "$BASE/current" ]] && old_cur="$(readlink "$BASE/current")"
  [[ -L "$BASE/previous" ]] && old_prev="$(readlink "$BASE/previous")"
  if [[ "$old_cur" == "$rel" ]]; then log "release $name is already current; re-running restart + health"; fi

  # Data is never rolled back by this script. If a release is already live (not the first
  # deploy), take a backup FIRST and abort without touching anything if it fails.
  if [[ -n "$old_cur" ]]; then
    log "== pre-activate backup"
    sc start "$BACKUP_UNIT" || die "pre-activate backup failed; nothing was switched or restarted"
  fi

  log "== switch current -> $name"
  if [[ -n "$old_cur" && "$old_cur" != "$rel" ]]; then switch_link "$BASE/previous" "$old_cur"; fi
  switch_link "$BASE/current" "$rel"

  local failed=""
  # Always seed: it is idempotent (SHA-256 dedup, created=0 on re-run) and sportlens-deploy
  # does not read the 0750 data dir directly to decide whether seeding is needed.
  # Subshell: `die` inside cmd_seed must not skip the rollback below.
  (cmd_seed) || failed="seed"
  if [[ -z "$failed" ]]; then
    log "== restart services"
    restart_services || failed="restart"
  fi
  if [[ -z "$failed" ]]; then
    log "== waiting up to ${HEALTH_TIMEOUT}s for healthcheck"
    wait_healthy || failed="healthcheck"
  fi

  if [[ -z "$failed" ]]; then
    log "OK release $name is live (loopback only)"
    return 0
  fi

  printf '\n!!!!!!!! ACTIVATION FAILED at step: %s -- rolling back the CODE (data is NOT rolled back) !!!!!!!!\n' "$failed" >&2
  restore_state "$old_cur" "$old_prev"
  if [[ -n "$old_cur" ]]; then
    if restart_services && wait_healthy; then
      printf 'ROLLED BACK to %s and it is healthy. Release %s is NOT live.\n' "$(basename "$old_cur")" "$name" >&2
    else
      printf 'ROLLBACK ALSO FAILED: services are unhealthy on %s. Investigate with: journalctl via sudo (runbook section 5).\n' "$(basename "$old_cur")" >&2
    fi
  else
    # First deployment: nothing to go back to. Leave nothing half-running.
    sc stop "$WEB_UNIT" || true
    sc stop "$API_UNIT" || true
    printf 'No previous release exists: services stopped, the current link removed. Fix and re-run activate.\n' >&2
  fi
  exit 1
}

# ---------------------------------------------------------------- rollback
cmd_rollback() {
  [[ -L "$BASE/previous" ]] || die "no previous release to roll back to"
  [[ -L "$BASE/current" ]] || die "no current release"
  local cur prev
  cur="$(readlink "$BASE/current")"
  prev="$(readlink "$BASE/previous")"
  verify_release "$prev"
  guard_release_mode "$prev"
  log "== rollback: current $(basename "$cur") -> $(basename "$prev")"
  switch_link "$BASE/current" "$prev"
  switch_link "$BASE/previous" "$cur"
  restart_services || die "restart failed after rollback"
  wait_healthy || die "healthcheck FAILED after rollback to $(basename "$prev"); run 'status' and inspect the journal"
  log "OK rolled back to $(basename "$prev"); previous now points at $(basename "$cur")"
}

# ---------------------------------------------------------------- list / prune / status
sorted_releases() {
  [[ -d "$BASE/releases" ]] || return 0
  local d
  for d in "$BASE/releases"/*; do
    [[ -d "$d" && ! -L "$d" && "$(basename "$d")" =~ $RELEASE_RE ]] && basename "$d"
  done | sort
}

cmd_list() {
  local cur prev n tag
  cur="$(link_target_name "$BASE/current")"; prev="$(link_target_name "$BASE/previous")"
  while read -r n; do
    [[ -n "$n" ]] || continue
    tag=""
    [[ "$n" == "$cur" ]] && tag=" [current]"
    [[ "$n" == "$prev" ]] && tag=" [previous]"
    printf '%s  mode=%s%s\n' "$n" "$(release_field "$BASE/releases/$n" mode)" "$tag"
  done < <(sorted_releases)
}

cmd_prune() {
  local keep=3 yes=0
  while (($#)); do
    case "$1" in
      --keep) keep="${2:-}"; shift 2 || die "--keep needs a number" ;;
      --yes) yes=1; shift ;;
      *) die "unknown option: $1" ;;
    esac
  done
  [[ "$keep" =~ ^[0-9]+$ ]] || die "--keep must be a number"
  local cur prev all n total removed=0 idx=0
  cur="$(link_target_name "$BASE/current")"; prev="$(link_target_name "$BASE/previous")"
  mapfile -t all < <(sorted_releases)
  total=${#all[@]}
  for n in "${all[@]}"; do
    idx=$((idx + 1))
    ((total - idx < keep)) && continue          # among the newest N
    [[ "$n" == "$cur" || "$n" == "$prev" ]] && continue
    if ((yes)); then
      safe_rm_release "$BASE/releases/$n" && { log "removed $n"; removed=$((removed + 1)); }
    else
      log "would remove $n"
    fi
  done
  ((yes)) || log "(dry run; add --yes to delete)"
  return 0
}

cmd_status() {
  if [[ -L "$BASE/current" ]]; then
    log "current  -> $(readlink "$BASE/current")"
    [[ -f "$BASE/current/RELEASE.json" ]] && cat "$BASE/current/RELEASE.json"
  else
    log "no current release"
  fi
  [[ -L "$BASE/previous" ]] && log "previous -> $(readlink "$BASE/previous")"
  local u
  for u in "$API_UNIT" "$WEB_UNIT" sportlens-demo-backup.timer sportlens-demo-health.timer; do
    echo "---- $u"
    sc status "$u" --no-pager 2>&1 | head -n 12 || true
  done
}

# ---------------------------------------------------------------- main
main() {
  local cmd="${1:-}"
  case "$cmd" in
    ""|-h|--help|help) usage; [[ -z "$cmd" ]] && exit 1; exit 0 ;;
  esac
  shift
  local a
  for a in "$@"; do
    if [[ "$a" == -h || "$a" == --help ]]; then usage; exit 0; fi
  done
  [[ "$EUID" -ne 0 ]] || die "run deploy.sh as sportlens-deploy, not root (root-owned releases would break updates)"
  case "$cmd" in
    fetch) cmd_fetch "$@" ;;
    build) cmd_build "$@" ;;
    activate) cmd_activate "$@" ;;
    seed) cmd_seed "$@" ;;
    rollback) cmd_rollback "$@" ;;
    list) cmd_list "$@" ;;
    prune) cmd_prune "$@" ;;
    status) cmd_status "$@" ;;
    *) usage >&2; die "unknown command: $cmd" ;;
  esac
}
main "$@"
