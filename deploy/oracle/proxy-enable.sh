#!/usr/bin/env bash
# proxy-enable.sh -- render and validate the Caddy reverse-proxy config for PUBLIC release.
# NEVER run by bootstrap.sh. Refuses to run until root has created
# /etc/sportlens/PUBLIC_RELEASE_APPROVED after Charlé's separate written release approval.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APPROVAL=/etc/sportlens/PUBLIC_RELEASE_APPROVED
TEMPLATE="$SCRIPT_DIR/caddy/Caddyfile.template"
TARGET=/etc/caddy/Caddyfile

usage() {
  cat <<'USAGE'
Usage: proxy-enable.sh --web-host WEB.EXAMPLE.ORG --api-host API.EXAMPLE.ORG
       proxy-enable.sh --help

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

WEB_HOST="" API_HOST=""
while (($#)); do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --web-host) WEB_HOST="${2:-}"; shift 2 || die "--web-host needs a value" ;;
    --api-host) API_HOST="${2:-}"; shift 2 || die "--api-host needs a value" ;;
    *) usage >&2; exit 1 ;;
  esac
done

# Gate first: nothing else is evaluated while public release is not approved.
[[ -f "$APPROVAL" ]] || die "public release is not approved ($APPROVAL is absent). Nothing was changed."
[[ "$EUID" -eq 0 ]] || die "run as root (sudo)"
[[ -f "$TEMPLATE" ]] || die "missing $TEMPLATE"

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
