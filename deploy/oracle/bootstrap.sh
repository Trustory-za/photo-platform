#!/usr/bin/env bash
# bootstrap.sh -- one-time, bounded host preparation for the SportLens demo VM.
# Run as root:  sudo ./bootstrap.sh --check   then   sudo ./bootstrap.sh --apply
# Idempotent: safe to run again. It never touches SSH config, authorized_keys,
# the firewall, or any account other than sportlens-deploy/-api/-web.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

usage() {
  cat <<'USAGE'
Usage: bootstrap.sh --check | --apply | --help

  --check   Read-only. Prints OK / SKIP / WOULD-CHANGE per step. Exit 0 when
            nothing would change, exit 2 when there is drift, exit 1 on a hard
            error (wrong CPU/OS, bad package files).
  --apply   Performs the steps (must be root). Prints OK / SKIP / CHANGED.
  (no args) Prints this help and exits 1, so nothing happens by accident.

Steps: aarch64 + Ubuntu 24.04 checks, apt packages, pinned Node tarball (sha256
verified), accounts + group, /srv/sportlens + /etc/sportlens layout, systemd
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

# shellcheck source=versions.env
source "$SCRIPT_DIR/versions.env"

DRIFT=0
FAILED=0
say()     { printf '%-14s %s\n' "$1" "$2"; }
ok()      { say "OK" "$1"; }
skip()    { say "SKIP" "$1"; }
fail()    { say "FAIL" "$1" >&2; FAILED=1; }
die()     { say "FAIL" "$1" >&2; exit 1; }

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

if [[ "$MODE" == apply && "$EUID" -ne 0 ]]; then
  die "--apply must run as root (use sudo)"
fi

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
APT_PACKAGES=(ca-certificates curl git python3.12 python3.12-venv python3-pip sqlite3
  openssl fonts-dejavu-core iproute2 xz-utils sudo)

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
      apt-get update -qq
      apt-get install -y --no-install-recommends "${missing[@]}"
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
    [[ -e /opt/node && ! -L /opt/node ]] && die "/opt/node exists and is not a symlink; refusing to replace it"
    [[ -e "$target" ]] && die "$target already exists but is not the expected Node; inspect it manually"
    local tmp
    tmp="$(mktemp -d /opt/.node-install.XXXXXX)"
    # Remove exactly this temp dir on any exit path from this function.
    trap 'rm -rf -- "$tmp"' RETURN
    curl -fsSL --proto '=https' --tlsv1.2 --max-time 300 \
      -o "$tmp/${name}.tar.xz" "https://nodejs.org/dist/v${NODE_VERSION}/${name}.tar.xz"
    # Pinned hash: abort on mismatch, never extract an unverified archive.
    (cd "$tmp" && printf '%s  %s\n' "$NODE_ARCH_SHA256_ARM64" "${name}.tar.xz" | sha256sum -c --quiet -) \
      || die "Node tarball sha256 mismatch; aborting"
    tar -xJf "$tmp/${name}.tar.xz" -C "$tmp" --no-same-owner
    chown -R root:root "$tmp/$name"
    mv -T "$tmp/$name" "$target"
    ln -sfn "$target" /opt/node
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
ensure_dir() {  # ensure_dir path owner group mode
  local path="$1" owner="$2" group="$3" mode="$4"
  if [[ -L "$path" ]]; then
    fail "$path is a symlink; refusing to use it"
    return
  fi
  if [[ ! -d "$path" ]]; then
    # shellcheck disable=SC2317
    mk() { install -d -o "$owner" -g "$group" -m "$mode" "$path"; }
    act "create $path ($owner:$group $mode)" mk
    return
  fi
  local cur
  cur="$(stat -c '%U:%G %a' "$path")"
  if [[ "$cur" == "$owner:$group ${mode#0}" || "$cur" == "$owner:$group $mode" ]]; then
    ok "$path ($cur)"
  else
    # shellcheck disable=SC2317
    fixperm() { chown "$owner:$group" "$path"; chmod "$mode" "$path"; }
    act "fix $path ($cur -> $owner:$group $mode)" fixperm
  fi
}

step_dirs() {
  # Why sportlens-deploy owns /srv/sportlens (0755): replacing the `current`/`previous`
  # symlinks atomically needs write access to the DIRECTORY that contains them. A
  # root-owned dir would force a sudo rule for ln/mv, which we refuse to grant. The
  # blast radius is small: services have read-only views, data/backup are separate
  # sub-directories owned by sportlens-api (0750), and deploy cannot read them.
  # setgid is not used: group is set explicitly by deploy.sh on each release.
  ensure_dir /srv/sportlens          sportlens-deploy sportlens-app 0755
  ensure_dir /srv/sportlens/releases sportlens-deploy sportlens-app 0750
  ensure_dir /srv/sportlens/src      sportlens-deploy sportlens-deploy 0750
  # data/ must be a REAL directory without symlinks: the app refuses symlinks.
  ensure_dir /srv/sportlens/data     sportlens-api sportlens-api 0750
  ensure_dir /srv/sportlens/backup   sportlens-api sportlens-app 0750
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
    [[ -f "$f" ]] || continue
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
  [[ -f "$src" ]] || die "missing $src"
  if ! grep -Eq '^[#@]includedir[[:space:]]+/etc/sudoers.d' /etc/sudoers 2>/dev/null; then
    fail "/etc/sudoers does not include /etc/sudoers.d; the operator rules would not apply"
  fi
  local tmp
  tmp="$(mktemp)"
  # Validate a private copy first: a broken file in /etc/sudoers.d can lock out sudo.
  cp "$src" "$tmp"
  chmod 0440 "$tmp"
  if [[ "$MODE" == apply ]]; then
    visudo -cf "$tmp" >/dev/null || { rm -f -- "$tmp"; die "sudoers template failed visudo -cf; nothing installed"; }
  elif command -v visudo >/dev/null 2>&1 && ! visudo -cf "$tmp" >/dev/null 2>&1; then
    rm -f -- "$tmp"; die "sudoers template fails visudo -cf"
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
}

# ---------------------------------------------------------------- 8. env files
ensure_env_file() {  # ensure_env_file example target group
  local example="$1" target="$2" group="$3"
  [[ -f "$example" ]] || die "missing $example"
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
