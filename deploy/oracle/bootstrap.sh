#!/usr/bin/env bash
# bootstrap.sh -- one-time, bounded host preparation for the SportLens demo VM.
# Run as root:  sudo ./bootstrap.sh --check   then   sudo ./bootstrap.sh --apply
# Idempotent: safe to run again. It never touches SSH config, authorized_keys,
# the firewall, or any account other than sportlens-deploy/-api/-web.
set -euo pipefail

usage() {
  cat <<'USAGE'
Usage: bootstrap.sh --check | --apply | --help

  --check   Read-only. Prints OK / SKIP / WOULD-CHANGE per step. Exit 0 when
            nothing would change, exit 2 when there is drift, exit 1 on a hard
            error (wrong CPU/OS, bad package files).
  --apply   Performs the steps (must be root). Prints OK / SKIP / CHANGED.
  (no args) Prints this help and exits 1, so nothing happens by accident.

Refuses to run unless this directory and all its parents are root- or admin-owned and not
group/world-writable (run it from an admin-owned copy, never from /srv/sportlens/app/**).

Steps: aarch64 + Ubuntu 24.04 checks, apt packages, pinned Node tarball (sha256
verified), accounts + group, /srv/sportlens (root) with app/data/backup + /etc/sportlens, systemd
units (api/web enabled but NOT started; timers installed but NOT enabled),
sudoers file (validated with visudo -cf), env files from examples (only if
absent, values are never printed).

NOT done here (manual, see docs/oracle-demo/DEPLOYMENT_RUNBOOK.md): installing the
sportlens-deploy PUBLIC key, removing the bootstrap key from the broad account,
Caddy, firewall/NSG changes.
USAGE
}

MODE=""
case "${1:-}" in
  --check) MODE=check ;;
  --apply) MODE=apply ;;
  -h|--help) usage; exit 0 ;;
  *) usage; exit 1 ;;
esac
[[ $# -eq 1 ]] || { usage; exit 1; }

DRIFT=0
FAILED=0
say()     { printf '%-14s %s\n' "$1" "$2"; }
ok()      { say "OK" "$1"; }
skip()    { say "SKIP" "$1"; }
fail()    { say "FAIL" "$1" >&2; FAILED=1; }
die()     { say "FAIL" "$1" >&2; exit 1; }

# ---------------------------------------------------------------- 0. trust boundary
# This script runs as root and installs files from its OWN directory (units, sudoers, env
# examples) into /etc. If sportlens-deploy (or anyone else) could write to that directory
# or to any parent of it, running the script would hand them root. So, before anything else
# (even --check), refuse unless SCRIPT_DIR and EVERY parent up to / is owned by root or by the
# invoking admin, is not group/world-writable, and is not owned by sportlens-deploy.
# SCRIPT_DIR is resolved physically (pwd -P) so a symlinked path cannot hide a parent. Every file
# and directory inside SCRIPT_DIR must be root/admin-owned and not group/world-writable too.
# (This function is deliberately duplicated inline in proxy-enable.sh: a shared helper file would
# be loaded before it is trusted.)
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"

if [[ "$MODE" == apply && "$EUID" -ne 0 ]]; then
  die "--apply must run as root (use sudo)"
fi

check_trusted_path() {
  local admin_uid="${SUDO_UID:-$EUID}" d="$SCRIPT_DIR" uid uname mode bad=0 hits
  while :; do
    read -r uid uname mode < <(stat -c '%u %U %a' "$d")
    if [[ "$uname" == "sportlens-deploy" ]]; then
      say "FAIL" "$d is owned by sportlens-deploy" >&2; bad=1
    elif [[ "$uid" != 0 && "$uid" != "$admin_uid" ]]; then
      say "FAIL" "$d is owned by '$uname' (uid $uid), not root or the invoking admin (uid $admin_uid)" >&2; bad=1
    fi
    # mode is octal digits; the last two are group and other.
    if (( (8#$mode & 8#022) != 0 )); then
      say "FAIL" "$d is group- or world-writable (mode $mode)" >&2; bad=1
    fi
    [[ "$d" == "/" ]] && break
    d="$(dirname "$d")"
  done
  # Everything INSIDE the package dir too: any file or directory not owned by root/the admin,
  # or group/world-writable, could be swapped by that other user before root reads it.
  # Symlinks are exempt from the mode test (always 0777) but not from the owner test.
  hits="$(find "$SCRIPT_DIR" \( ! -uid 0 ! -uid "$admin_uid" \) -o \( -not -type l -perm /022 \) -print 2>&1)" \
    || { say "FAIL" "could not scan $SCRIPT_DIR" >&2; bad=1; }
  if [[ -n "$hits" ]]; then
    say "FAIL" "entries inside the package are not root/admin-owned or are group/world-writable (first 5):" >&2
    printf '%s\n' "$hits" | head -n 5 | sed 's/^/               /' >&2
    bad=1
  fi
  if ((bad)); then
    cat >&2 <<MSG
bootstrap.sh refuses to run from here: this directory (or a parent, or a file inside it) is writable
by someone other than root/the invoking admin, or is owned by someone else. Because bootstrap.sh runs
as root and installs files from its own directory, that would be a root escalation path.
Fix: copy the package to a root- or admin-owned directory that nobody else can write to, e.g.
  sudo install -d -m 0755 /root/sportlens-package   (then copy deploy/oracle into it), or
  ~/oracle-package of the initial admin account (chmod -R go-w, home dir not group-writable)
and run it from there. Never run it from /srv/sportlens/app/** or from sportlens-deploy's home.
MSG
    exit 1
  fi
}
check_trusted_path

require_regular() {  # require_regular <file>: a regular file, not a symlink
  [[ -f "$1" && ! -L "$1" ]] || die "$1 is missing or not a regular file (symlinks are refused)"
}
for _sub in systemd sudoers etc; do
  [[ -d "$SCRIPT_DIR/$_sub" && ! -L "$SCRIPT_DIR/$_sub" ]] || die "$SCRIPT_DIR/$_sub is missing or a symlink"
done

# Everything that will be installed as root must be a plain file (no symlink to somewhere else).
for _f in "$SCRIPT_DIR"/systemd/* "$SCRIPT_DIR"/sudoers/* "$SCRIPT_DIR"/etc/*; do
  require_regular "$_f"
done

# versions.env is DATA, not code: it is parsed, never sourced (a sourced file runs as root).
NODE_VERSION="" NODE_ARCH_SHA256_ARM64=""
parse_versions() {
  local f="$SCRIPT_DIR/versions.env" line k v
  require_regular "$f"
  while IFS= read -r line || [[ -n "$line" ]]; do
    if [[ -z "$line" || "$line" == \#* ]]; then continue; fi
    [[ "$line" =~ ^[A-Z0-9_]+=[A-Za-z0-9._-]+$ ]] || die "versions.env: rejected line (only KEY=VALUE allowed)"
    k="${line%%=*}"; v="${line#*=}"
    case "$k" in
      NODE_VERSION)
        [[ "$v" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "versions.env: NODE_VERSION is not x.y.z"
        NODE_VERSION="$v" ;;
      NODE_ARCH_SHA256_ARM64)
        [[ "$v" =~ ^[0-9a-f]{64}$ ]] || die "versions.env: NODE_ARCH_SHA256_ARM64 is not 64 lowercase hex"
        NODE_ARCH_SHA256_ARM64="$v" ;;
      *) die "versions.env: unknown key '$k'" ;;
    esac
  done < "$f"
  [[ -n "$NODE_VERSION" && -n "$NODE_ARCH_SHA256_ARM64" ]] || die "versions.env: NODE_VERSION / NODE_ARCH_SHA256_ARM64 missing"
}
parse_versions

# act "<description>" cmd args...  -- in check mode only reports the drift; in apply mode
# runs the command. WHY one helper: --check and --apply can never disagree about the plan.
act() {
  local desc="$1"; shift
  if [[ "$MODE" == check ]]; then
    say "WOULD-CHANGE" "$desc"; DRIFT=1
  else
    "$@"
    say "CHANGED" "$desc"
  fi
}

# ---------------------------------------------------------------- 1. platform
step_platform() {
  local arch
  arch="$(uname -m)"
  # Only aarch64: the pinned Node tarball and the wheel evidence are for ARM64.
  [[ "$arch" == "aarch64" ]] || die "unsupported CPU '$arch' (only aarch64 is supported)"
  ok "CPU is aarch64"
  [[ -r /etc/os-release ]] || die "/etc/os-release missing"
  local id="" ver=""
  id="$(. /etc/os-release && printf '%s' "${ID:-}")"
  ver="$(. /etc/os-release && printf '%s' "${VERSION_ID:-}")"
  [[ "$id" == "ubuntu" && "$ver" == "24.04" ]] || die "unsupported OS '$id $ver' (need Ubuntu 24.04)"
  ok "OS is Ubuntu 24.04"
}

# ---------------------------------------------------------------- 2. apt
# No python3-pip: the venv bundles its own pip. openssh-client is for the optional deploy-key fetch.
# python3 (system) is used by healthcheck.sh and backup.sh --restore-test for JSON parsing.
APT_PACKAGES=(ca-certificates curl git python3.12 python3.12-venv sqlite3
  openssl fonts-dejavu-core iproute2 xz-utils sudo openssh-client python3)

step_apt() {
  local missing=() p st
  for p in "${APT_PACKAGES[@]}"; do
    # Captured into a variable (not piped to grep -q): under pipefail an early-exiting
    # grep can SIGPIPE the writer and flip the result.
    st="$(dpkg-query -W -f='${Status}' "$p" 2>/dev/null || true)"
    [[ "$st" == *"install ok installed"* ]] || missing+=("$p")
  done
  if ((${#missing[@]} == 0)); then
    ok "apt packages present"
  else
    # shellcheck disable=SC2317  # invoked indirectly via act
    install_apt() {
      export DEBIAN_FRONTEND=noninteractive
      apt-get -o DPkg::Lock::Timeout=300 update -qq
      apt-get -o DPkg::Lock::Timeout=300 install -y --no-install-recommends "${missing[@]}"
    }
    act "apt install: ${missing[*]}" install_apt
  fi
  # The watermark code looks for this exact font; without it Pillow silently falls back
  # to a tiny bitmap font, so verify instead of trusting the package name.
  if [[ -f /usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf ]]; then
    ok "DejaVuSans-Bold.ttf present"
  elif [[ "$MODE" == check ]]; then
    say "WOULD-CHANGE" "DejaVuSans-Bold.ttf missing (comes with fonts-dejavu-core)"; DRIFT=1
  else
    fail "DejaVuSans-Bold.ttf still missing after install"
  fi
}

# ---------------------------------------------------------------- 3. node
step_node() {
  local want="v${NODE_VERSION}" have=""
  have="$(/opt/node/bin/node --version 2>/dev/null || true)"
  if [[ "$have" == "$want" ]]; then
    skip "Node $want already installed at /opt/node"
    return
  fi
  local name="node-v${NODE_VERSION}-linux-arm64"
  local target="/opt/${name}"
  # shellcheck disable=SC2317
  install_node() {
    # Own subshell with its own EXIT trap: the temp dir (under /opt) is removed on success,
    # on `die`, and on any error, and the trap cannot leak into the caller.
    (
      [[ -e /opt/node && ! -L /opt/node ]] && die "/opt/node exists and is not a symlink; refusing to replace it"
      [[ -e "$target" ]] && die "$target already exists but is not the expected Node; inspect it manually"
      tmp="$(mktemp -d /opt/.node-install.XXXXXX)"
      trap 'rm -rf -- "$tmp"' EXIT
      curl -fsSL --proto '=https' --tlsv1.2 --max-time 300 \
        -o "$tmp/${name}.tar.xz" "https://nodejs.org/dist/v${NODE_VERSION}/${name}.tar.xz"
      # Pinned hash: abort on mismatch, never extract an unverified archive.
      (cd "$tmp" && printf '%s  %s\n' "$NODE_ARCH_SHA256_ARM64" "${name}.tar.xz" | sha256sum -c --quiet -) \
        || die "Node tarball sha256 mismatch; aborting"
      tar -xJf "$tmp/${name}.tar.xz" -C "$tmp" --no-same-owner
      chown -R root:root "$tmp/$name"
      mv -T "$tmp/$name" "$target"
      ln -sfn "$target" /opt/node
    )
  }
  act "install Node $want (sha256-verified) to $target, symlink /opt/node" install_node
}

# ---------------------------------------------------------------- 4. users
ensure_group() {
  if getent group "$1" >/dev/null; then ok "group $1 exists"; else act "create group $1" groupadd --system "$1"; fi
}

ensure_service_user() {
  local u="$1"
  if id -u "$u" >/dev/null 2>&1; then
    local shell home
    shell="$(getent passwd "$u" | cut -d: -f7)"
    home="$(getent passwd "$u" | cut -d: -f6)"
    if [[ "$shell" == "/usr/sbin/nologin" && "$home" == "/nonexistent" ]]; then
      ok "service user $u (nologin)"
    else
      # Never silently edit an account that already exists with other properties.
      fail "user $u exists with shell '$shell' home '$home'; fix by hand (expected nologin, /nonexistent)"
    fi
  else
    act "create system user $u (nologin, no home)" \
      useradd --system --user-group --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin "$u"
  fi
}

ensure_member() {  # ensure_member user group
  local groups
  groups="$(id -nG "$1" 2>/dev/null || true)"
  if [[ " $groups " == *" $2 "* ]]; then
    ok "$1 is in group $2"
  elif id -u "$1" >/dev/null 2>&1; then
    act "add $1 to group $2" usermod -aG "$2" "$1"
  elif [[ "$MODE" == check ]]; then
    say "WOULD-CHANGE" "add $1 to group $2 (after user creation)"; DRIFT=1
  fi
}

step_users() {
  ensure_group sportlens-app
  ensure_service_user sportlens-api
  ensure_service_user sportlens-web
  if id -u sportlens-deploy >/dev/null 2>&1; then
    ok "operator user sportlens-deploy exists"
  else
    # No password is set (account stays locked for passwords); login is by SSH key only.
    act "create operator user sportlens-deploy (home, bash, no password)" \
      useradd --create-home --user-group --shell /bin/bash sportlens-deploy
  fi
  ensure_member sportlens-deploy sportlens-app
  ensure_member sportlens-api sportlens-app
  ensure_member sportlens-web sportlens-app
  # The operator must have NO general admin rights; only the narrow sudoers file below.
  local g groups
  for g in sudo admin adm lxd docker; do
    groups="$(id -nG sportlens-deploy 2>/dev/null || true)"
    if [[ " $groups " == *" $g "* ]]; then
      fail "sportlens-deploy is in group '$g'; remove it manually (this script will not edit it)"
    fi
  done
}

# ---------------------------------------------------------------- 5. dirs
# Re-runs should happen while sportlens-deploy is idle (no deploy.sh running, no login): the deploy
# account owns /srv/sportlens/app/**, so it could swap a path for a symlink between the check
# and the chown/chmod. Mitigation here: re-check [[ -L ]] immediately before each change, use
# chown -h, and chmod only when the path is still not a symlink.
ensure_dir() {  # ensure_dir path owner group mode
  local path="$1" owner="$2" group="$3" mode="$4"
  if [[ -L "$path" ]]; then
    fail "$path is a symlink; refusing to use it"
    return
  fi
  if [[ ! -d "$path" ]]; then
    # shellcheck disable=SC2317
    # chmod after install: setgid (2750) is not reliably applied by `install -d -m`.
    mk() {
      install -d -o "$owner" -g "$group" -m "$mode" "$path"
      [[ ! -L "$path" ]] || die "$path became a symlink during bootstrap; aborting"
      chown -h "$owner:$group" "$path"
      [[ ! -L "$path" ]] || die "$path became a symlink during bootstrap; aborting"
      chmod "$mode" "$path"
    }
    act "create $path ($owner:$group $mode)" mk
    return
  fi
  local cur
  cur="$(stat -c '%U:%G %a' "$path")"
  if [[ "$cur" == "$owner:$group ${mode#0}" || "$cur" == "$owner:$group $mode" ]]; then
    ok "$path ($cur)"
  else
    # shellcheck disable=SC2317
    fixperm() {
      [[ ! -L "$path" ]] || die "$path became a symlink during bootstrap; aborting"
      chown -h "$owner:$group" "$path"
      [[ ! -L "$path" ]] || die "$path became a symlink during bootstrap; aborting"
      chmod "$mode" "$path"
    }
    act "fix $path ($cur -> $owner:$group $mode)" fixperm
  fi
}

step_dirs() {
  # Trust model (see runbook section 0): /srv/sportlens is ROOT-owned, so sportlens-deploy can
  # never rename or replace data/ or backup/. The deploy account owns only the subtree
  # /srv/sportlens/app (releases, src and the current/previous symlinks), because swapping
  # the symlinks atomically needs write access to the directory that holds them.
  # data/ is sportlens-api only. backup/ is written by sportlens-api, group sportlens-deploy
  # with setgid (2750) so every new backup directory/file inherits group sportlens-deploy and
  # the operator can verify and copy backups off the box. It is NOT group sportlens-app
  # (sportlens-web is a member of that group and must not read backups).
  ensure_dir /srv/sportlens              root             root             0755
  ensure_dir /srv/sportlens/app          sportlens-deploy sportlens-app    0755
  ensure_dir /srv/sportlens/app/releases sportlens-deploy sportlens-app    0750
  ensure_dir /srv/sportlens/app/src      sportlens-deploy sportlens-deploy 0750
  # data/ must be a REAL directory without symlinks: the app refuses symlinks.
  ensure_dir /srv/sportlens/data         sportlens-api    sportlens-api    0750
  ensure_dir /srv/sportlens/backup       sportlens-api    sportlens-deploy 2750
  if [[ -d /srv/sportlens/data ]] && [[ -n "$(find /srv/sportlens/data -type l -print -quit 2>/dev/null)" ]]; then
    fail "symlink found under /srv/sportlens/data; the app will refuse it. Remove it."
  fi
  ensure_dir /etc/sportlens root root 0755
}

# ---------------------------------------------------------------- 6. units
UNITS_ENABLED=(sportlens-demo-api.service sportlens-demo-web.service)

step_units() {
  local changed=0 f name
  for f in "$SCRIPT_DIR"/systemd/*.service "$SCRIPT_DIR"/systemd/*.timer; do
    [[ -e "$f" || -L "$f" ]] || continue   # unmatched glob
    require_regular "$f"
    name="$(basename "$f")"
    if cmp -s "$f" "/etc/systemd/system/$name"; then
      ok "unit $name up to date"
    else
      act "install unit $name" install -m 0644 -o root -g root "$f" "/etc/systemd/system/$name"
      changed=1
    fi
  done
  if ((changed)) && [[ "$MODE" == apply ]]; then
    systemctl daemon-reload
    say "CHANGED" "systemctl daemon-reload"
  fi
  local u
  for u in "${UNITS_ENABLED[@]}"; do
    if systemctl is-enabled "$u" >/dev/null 2>&1; then
      ok "$u enabled"
    elif [[ "$MODE" == check && ! -f "/etc/systemd/system/$u" ]]; then
      say "WOULD-CHANGE" "enable $u (after install)"; DRIFT=1
    else
      # Enabled only; NOT started: no release exists yet. deploy.sh activate starts them.
      act "enable $u (not started)" systemctl enable "$u"
    fi
  done
  # Timers are installed disabled on purpose: enable after the first successful activate.
  skip "timers installed but not enabled (enable after first successful activate)"
}

# ---------------------------------------------------------------- 7. sudoers
step_sudoers() {
  local src="$SCRIPT_DIR/sudoers/sportlens-deploy" dst=/etc/sudoers.d/sportlens-deploy
  require_regular "$src"
  if ! grep -Eq '^[#@]includedir[[:space:]]+/etc/sudoers.d' /etc/sudoers 2>/dev/null; then
    fail "/etc/sudoers does not include /etc/sudoers.d; the operator rules would not apply"
  fi
  # Global + EXIT trap: the temp copy is removed on every exit path (success, die, set -e abort).
  SUDOERS_TMP="$(mktemp)"
  trap 'rm -f -- "${SUDOERS_TMP:-}"' EXIT
  local tmp="$SUDOERS_TMP"
  # Validate a private copy first: a broken file in /etc/sudoers.d can lock out sudo.
  cp "$src" "$tmp"
  chmod 0440 "$tmp"
  if [[ "$MODE" == apply ]]; then
    visudo -cf "$tmp" >/dev/null || die "sudoers template failed visudo -cf; nothing installed"
  elif command -v visudo >/dev/null 2>&1 && ! visudo -cf "$tmp" >/dev/null 2>&1; then
    die "sudoers template fails visudo -cf"
  fi
  if cmp -s "$tmp" "$dst" && [[ "$(stat -c '%U:%G %a' "$dst")" == "root:root 440" ]]; then
    ok "sudoers $dst up to date"
  else
    # shellcheck disable=SC2317
    inst() {
      # A name containing '.' is ignored by sudo's includedir, so the staged copy is inert
      # until the atomic mv puts it under the real name.
      install -m 0440 -o root -g root "$tmp" "$dst.new"
      mv -f "$dst.new" "$dst"
    }
    act "install $dst (0440 root:root, visudo-validated)" inst
  fi
  rm -f -- "$tmp"
  SUDOERS_TMP=""
}

# ---------------------------------------------------------------- 8. env files
ensure_env_file() {  # ensure_env_file example target group
  local example="$1" target="$2" group="$3"
  require_regular "$example"
  if [[ -e "$target" ]]; then
    # Content is never touched or printed; only permissions are checked.
    local cur
    cur="$(stat -c '%U:%G %a' "$target")"
    if [[ "$cur" == "root:$group 640" ]]; then
      ok "$target exists ($cur)"
    else
      # shellcheck disable=SC2317
      fixenv() { chown "root:$group" "$target"; chmod 0640 "$target"; }
      act "fix permissions of $target ($cur -> root:$group 640)" fixenv
    fi
  else
    act "create $target from example (root:$group 0640)" install -m 0640 -o root -g "$group" "$example" "$target"
  fi
}

step_env() {
  if [[ "$MODE" == check && ! -d /etc/sportlens ]]; then
    say "WOULD-CHANGE" "create /etc/sportlens env files from examples"; DRIFT=1
    return
  fi
  ensure_env_file "$SCRIPT_DIR/etc/api.env.example" /etc/sportlens/api.env sportlens-api
  ensure_env_file "$SCRIPT_DIR/etc/web.env.example" /etc/sportlens/web.env sportlens-web
  # Report only THAT a placeholder remains, never any value.
  if [[ -r /etc/sportlens/api.env ]] && grep -q 'CHANGE-ME' /etc/sportlens/api.env; then
    say "TODO" "/etc/sportlens/api.env still has the CHANGE-ME placeholder for DEMO_CORS_ORIGINS"
  fi
}

# ---------------------------------------------------------------- run
step_platform
step_apt
step_node
step_users
step_dirs
step_units
step_sudoers
step_env

echo
if ((FAILED)); then
  echo "RESULT: FAILED (see FAIL lines above)" >&2
  exit 1
fi
if [[ "$MODE" == check ]]; then
  if ((DRIFT)); then echo "RESULT: drift found (exit 2); run --apply to converge"; exit 2; fi
  echo "RESULT: no drift"; exit 0
fi
cat <<'NEXT'
RESULT: bootstrap applied.

Next manual steps (not done by this script):
  1. Charlé/Hermes installs the sportlens-deploy PUBLIC key:
       install -d -m 0700 -o sportlens-deploy -g sportlens-deploy /home/sportlens-deploy/.ssh
       (append the public key line to /home/sportlens-deploy/.ssh/authorized_keys, 0600, owner sportlens-deploy)
  2. From a SECOND terminal, test:  ssh sportlens-deploy@<vm>  and  sudo -n -l  (must list only the exact commands).
  3. Only after that works: remove the bootstrap/deployment key from the broad initial account.
  4. Edit /etc/sportlens/api.env: set DEMO_CORS_ORIGINS (tunnel test: http://127.0.0.1:3110).
  5. Operator mode stays OFF (DEMO_OPERATOR_KEY commented out). To enable later: generate with `openssl rand -hex 32` ON the VM.
  6. Continue with runbook section 3 (get code onto the VM) and section 4 (build/seed/activate).
Timers (backup, health) are installed but NOT enabled; enable after the first successful activate.
NEXT
