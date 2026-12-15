#!/usr/bin/env bash
# healthcheck.sh -- local acceptance probe for the SportLens demo (API + web).
# One line per check (PASS/FAIL); exit 0 only if every check passes.
# Uses only curl, ss and python3 (stdlib, for JSON). Every curl has a timeout.
set -euo pipefail

usage() {
  cat <<'USAGE'
Usage: healthcheck.sh [--local] [--external] [--help]

  --local      (default) Check the API and web through 127.0.0.1.
  --external   Additionally FAIL if any TCP listener other than SSH (22) and the
               systemd-resolved stub (53 on 127.0.0.53/.54) is bound to a
               non-loopback address. Use before public release is approved.

Environment: API_PORT (default 8110), WEB_PORT (default 3110).
Checks: API /health, /ready, /demo/tenants; the 3 web landing routes; one JPEG
preview per tenant; operator routes refuse requests without a key; the API/web
sockets are bound to 127.0.0.1 only.
USAGE
}

EXTERNAL=0
for arg in "$@"; do
  case "$arg" in
    --local) ;;
    --external) EXTERNAL=1 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown option: $arg" >&2; usage >&2; exit 1 ;;
  esac
done

API_PORT="${API_PORT:-8110}"
WEB_PORT="${WEB_PORT:-3110}"
API="http://127.0.0.1:${API_PORT}"
WEB="http://127.0.0.1:${WEB_PORT}"
TENANTS=(pro-sportlens school-sportlens government-media-archive)

for t in curl ss python3; do
  command -v "$t" >/dev/null 2>&1 || { echo "FAIL  missing tool: $t" >&2; exit 1; }
done

WORK="$(mktemp -d)"
trap 'rm -rf -- "$WORK"' EXIT

FAILS=0
pass() { printf 'PASS  %s\n' "$1"; }
fail() { printf 'FAIL  %s\n' "$1"; FAILS=$((FAILS + 1)); }

# get URL -> sets CODE and CTYPE, body in $WORK/body. Never aborts the script.
get() {
  local out
  out="$(curl -sS --connect-timeout 3 --max-time 10 -o "$WORK/body" \
        -w '%{http_code} %{content_type}' "$1" 2>/dev/null)" || out="000 "
  CODE="${out%% *}"
  CTYPE="${out#* }"
}

# json_eq FILE EXPECTED_JSON -> exit 0 when the parsed JSON equals the expected value.
json_eq() {
  python3 -I -c '
import json, sys
try:
    got = json.load(open(sys.argv[1]))
    sys.exit(0 if got == json.loads(sys.argv[2]) else 1)
except Exception:
    sys.exit(1)
' "$1" "$2"
}

# ---- API ------------------------------------------------------------
get "$API/health"
if [[ "$CODE" == 200 ]] && json_eq "$WORK/body" '{"status":"ok"}'; then pass "api /health 200 ok"; else fail "api /health (http $CODE)"; fi

get "$API/ready"
if [[ "$CODE" == 200 ]] && json_eq "$WORK/body" '{"status":"ready"}'; then pass "api /ready 200 ready"; else fail "api /ready (http $CODE)"; fi

get "$API/demo/tenants"
if [[ "$CODE" == 200 ]] && python3 -I -c '
import json, sys
slugs = {t.get("slug") for t in json.load(open(sys.argv[1])).get("tenants", [])}
sys.exit(0 if slugs == set(sys.argv[2:]) else 1)
' "$WORK/body" "${TENANTS[@]}"; then
  pass "api /demo/tenants lists the 3 tenants"
else
  fail "api /demo/tenants (http $CODE)"
fi

# ---- web landing routes ----------------------------------------------
for t in "${TENANTS[@]}"; do
  get "$WEB/$t"
  if [[ "$CODE" == 200 ]]; then pass "web /$t 200"; else fail "web /$t (http $CODE)"; fi
done

# ---- one preview per tenant ------------------------------------------
first_preview_url() {  # prints the first result's preview_url path, or nothing
  python3 -I -c '
import json, sys
res = json.load(open(sys.argv[1])).get("results", [])
print(res[0]["preview_url"] if res and str(res[0].get("preview_url", "")).startswith("/demo/") else "")
' "$WORK/body" 2>/dev/null || true
}
for t in "${TENANTS[@]}"; do
  url=""
  # q=a matches almost every caption; fall back to the unfiltered search if it does not.
  for q in "q=a" ""; do
    get "$API/demo/$t/search?$q"
    if [[ "$CODE" == 200 ]]; then url="$(first_preview_url)"; fi
    [[ -n "$url" ]] && break
  done
  if [[ -z "$url" ]]; then fail "preview $t: no search result to fetch"; continue; fi
  get "$API$url"
  if [[ "$CODE" == 200 && "$CTYPE" == image/jpeg* ]]; then pass "preview $t 200 image/jpeg"; else fail "preview $t (http $CODE $CTYPE)"; fi
done

# ---- operator surface must not be open --------------------------------
for t in "${TENANTS[@]}"; do
  get "$API/demo/$t/operator/photos"
  case "$CODE" in
    401|403|404) pass "operator/photos $t refused without key (http $CODE)" ;;
    *) fail "operator/photos $t returned http $CODE without a key (must be 401/403/404)" ;;
  esac
done

# ---- listener binding --------------------------------------------------
LISTEN="$(ss -ltnH 2>/dev/null || true)"
if [[ -z "$LISTEN" ]]; then fail "ss -ltnH returned nothing (cannot verify bindings)"; fi

# bound_only_loopback PORT -> 0 only if >=1 listener on PORT and all are 127.0.0.1
bound_only_loopback() {
  local port="$1" addrs
  addrs="$(awk -v p=":$port" '{ a=$4; n=length(a)-length(p); if (n>=0 && substr(a,n+1)==p) print substr(a,1,n) }' <<<"$LISTEN")"
  [[ -n "$addrs" ]] || return 1
  [[ "$(sort -u <<<"$addrs")" == "127.0.0.1" ]]
}
for pair in "api:$API_PORT" "web:$WEB_PORT"; do
  if bound_only_loopback "${pair#*:}"; then
    pass "${pair%%:*} port ${pair#*:} listens on 127.0.0.1 only"
  else
    fail "${pair%%:*} port ${pair#*:} is not bound exclusively to 127.0.0.1"
  fi
done

# ---- --external: nothing public except SSH ------------------------------
if ((EXTERNAL)); then
  bad="$(awk '
    { a=$4; i=0
      for (k=length(a); k>0; k--) if (substr(a,k,1)==":") { i=k; break }
      host=substr(a,1,i-1); port=substr(a,i+1)
      sub(/%.*/, "", host); gsub(/[\[\]]/, "", host)
      if (port=="22") next
      if (port=="53" && (host=="127.0.0.53" || host=="127.0.0.54")) next
      if (host ~ /^127\./ || host=="::1") next
      print $4 }' <<<"$LISTEN")"
  if [[ -z "$bad" ]]; then
    pass "external: no non-loopback listeners except SSH"
  else
    fail "external: unexpected non-loopback listener(s): $(tr '\n' ' ' <<<"$bad")"
  fi
fi

echo
if ((FAILS == 0)); then echo "RESULT: PASS"; exit 0; fi
echo "RESULT: FAIL ($FAILS failed)"
exit 1
