#!/usr/bin/env bash
# proxy-enable.sh -- render and validate the Caddy reverse-proxy config for PUBLIC release.
# NEVER run by bootstrap.sh. Refuses to run until root has created
# /etc/sportlens/PUBLIC_RELEASE_APPROVED after Charlé's separate written release approval.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
APPROVAL=/etc/sportlens/PUBLIC_RELEASE_APPROVED
TEMPLATE="$SCRIPT_DIR/caddy/Caddyfile.template"
TARGET=/etc/caddy/Caddyfile

usage() {
  cat <<'USAGE'
Usage: proxy-enable.sh --web-host WEB.EXAMPLE.ORG --api-host API.EXAMPLE.ORG
       proxy-enable.sh --help

Run ONLY from the root/admin-owned copy of the package (refuses otherwise).
Gate: /etc/sportlens/PUBLIC_RELEASE_APPROVED must exist (created by root only after the
written public-release approval). Without it this script exits without doing anything.

Does: validate hostnames, require Caddy to be installed already (otherwise prints the
package-source decision needed and exits), render the template, run `caddy validate`,
install /etc/caddy/Caddyfile (backing up a different existing one).
Does NOT: install Caddy, start/enable/reload it, open ports (80/443 must also be opened in
the OCI network security group by Charlé), change DNS, or rebuild the frontend.
USAGE
}

die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

say() { printf '%-14s %s\n' "$1" "$2"; }

# ---- trust boundary (same logic as bootstrap.sh, duplicated INLINE on purpose: a sourced
# helper would be loaded before it is trusted). This script runs as root and installs the
# Caddyfile.template next to it, so the directory it lives in must not be writable by anyone
# but root/the invoking admin. SCRIPT_DIR is physical (pwd -P).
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
proxy-enable.sh refuses to run from here: this directory (or a parent, or a file inside it) is writable
by someone other than root/the invoking admin, or is owned by someone else. Because proxy-enable.sh runs
as root and installs files from its own directory, that would be a root escalation path.
Fix: copy the package to a root- or admin-owned directory that nobody else can write to, e.g.
  sudo install -d -m 0755 /root/sportlens-package   (then copy deploy/oracle into it), or
  ~/oracle-package of the initial admin account (chmod -R go-w, home dir not group-writable)
and run it from there. Never run it from /srv/sportlens/app/** or from sportlens-deploy's home.
MSG
    exit 1
  fi
}

WEB_HOST="" API_HOST=""
while (($#)); do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --web-host) WEB_HOST="${2:-}"; shift 2 || die "--web-host needs a value" ;;
    --api-host) API_HOST="${2:-}"; shift 2 || die "--api-host needs a value" ;;
    *) usage >&2; exit 1 ;;
  esac
done

# Trust boundary first (after --help handling), then the approval gate.
check_trusted_path

# Gate: nothing else is evaluated while public release is not approved.
[[ -f "$APPROVAL" ]] || die "public release is not approved ($APPROVAL is absent). Nothing was changed."
[[ "$EUID" -eq 0 ]] || die "run as root (sudo)"
[[ -d "$SCRIPT_DIR/caddy" && ! -L "$SCRIPT_DIR/caddy" ]] || die "$SCRIPT_DIR/caddy is missing or a symlink"
[[ -f "$TEMPLATE" && ! -L "$TEMPLATE" ]] || die "$TEMPLATE is missing or not a regular file (symlinks are refused)"

HOST_RE='^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$'
for h in "$WEB_HOST" "$API_HOST"; do
  [[ -n "$h" && ${#h} -le 253 && "$h" =~ $HOST_RE ]] || die "invalid hostname '$h' (lowercase DNS name required)"
done
[[ "$WEB_HOST" != "$API_HOST" ]] || die "web and API hosts must differ"

if ! command -v caddy >/dev/null 2>&1; then
  cat >&2 <<'MSG'
Caddy is not installed. Decision needed from Charlé before installing (this script will not):
  A) Ubuntu archive package `caddy` (universe): simplest, older version, security updates via Ubuntu.
  B) Caddy's official apt repository (cloudsmith): newer, but adds a third-party apt source + signing key.
Record the choice in the release approval, install it manually, then re-run this script.
MSG
  exit 1
fi

tmp="$(mktemp)"
trap 'rm -f -- "$tmp"' EXIT
# shellcheck disable=SC2016  # literal Caddy placeholders, not shell expansions
ph_web='{$WEB_HOST}' ph_api='{$API_HOST}'
content="$(cat "$TEMPLATE")"
content="${content//"$ph_web"/$WEB_HOST}"
content="${content//"$ph_api"/$API_HOST}"
printf '%s\n' "$content" > "$tmp"
caddy validate --config "$tmp" --adapter caddyfile >/dev/null || die "caddy validate failed; nothing installed"

install -d -m 0755 /etc/caddy
if [[ -f "$TARGET" ]] && ! cmp -s "$tmp" "$TARGET"; then
  cp -p "$TARGET" "$TARGET.bak-$(date -u +%Y%m%dT%H%M%SZ)"
fi
install -m 0644 -o root -g root "$tmp" "$TARGET"
echo "Rendered and validated $TARGET for $WEB_HOST and $API_HOST."
cat <<'NEXT'
Not done (manual, each needs its own approval):
  - DNS A/AAAA records for both hosts.
  - OCI network security group: open 80/443 (this script does not touch any firewall).
  - systemctl enable --now caddy   (only after the two points above)
  - The frontend must have been built with: deploy.sh build ... --api-url https://<api host>
NEXT
