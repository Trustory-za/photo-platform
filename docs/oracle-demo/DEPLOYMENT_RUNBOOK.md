# Oracle demo VM deployment runbook

Status: **prepared, not executed.** Nothing in this package has been run against any server.
Audience: Charlé (owner, non-developer) for the plain-language parts; Hermes / the operator for the commands.
Package: `deploy/oracle/` in the backend repo. Naming follows the approved 2026-12-15 brief.

## 0. Gates and what this does NOT do

In plain words: this package puts a **private** demo on a small Oracle server. Only someone with an SSH key can see it, through an SSH tunnel. Nothing is public.

Each step below needs its own go-ahead from Charlé:

1. Create the VM (Charlé, in the Oracle console).
2. Bootstrap the server (bounded, root, one time).
3. Install the operator's SSH public key.
4. Build, seed and activate the demo (tunnel test only).
5. Run the ARM64 acceptance tests and report the results.
6. **Public release is a separate approval** (section 8).

This package does **not**:

- open ports 80/443, install or start Caddy, or change DNS;
- touch SSH configuration, `authorized_keys`, the firewall or any account other than `sportlens-deploy`, `sportlens-api`, `sportlens-web`;
- store or print any secret, or contain any GitHub credential;
- change any application source file;
- deal with payments (out of scope for the demo);
- use production data: the demo has synthetic data only (created by the seed).

## 1. Prerequisites

- The VM exists (Ubuntu 24.04 Minimal, aarch64, Always Free A1, 2 OCPU / 12 GB), created by Charlé.
- SSH key rules (from the approved brief): only the **public** key goes to Oracle. The private key stays on the VPS and is never printed, pasted or copied. The key given to Oracle at creation is the temporary *bootstrap* key on the broad initial account (`ubuntu`).
- Network security group: SSH (22) only, from the admin CIDR only. **Ports 80/443 stay closed.**
- Local copy of this repo at the approved commits (section 3).

## 2. Bootstrap

Run as the initial account, with sudo (this is the only time broad rights are used).

```bash
# From the VPS: copy the package (small; no secrets in it)
scp -r deploy/oracle ubuntu@<VM>:~/oracle-package
ssh ubuntu@<VM>
cd ~/oracle-package
sudo ./bootstrap.sh --check      # read-only: lists what WOULD change; exit 2 = drift (expected the first time)
sudo ./bootstrap.sh --apply      # idempotent; safe to run again
sudo ./bootstrap.sh --check      # now must say "no drift" (exit 0)
```

What `--apply` does: checks aarch64 + Ubuntu 24.04; installs the apt packages (no compiler, no Caddy); installs Node 22.24.0 from the official tarball after checking its pinned sha256; creates `sportlens-deploy` (login by key only), `sportlens-api`, `sportlens-web` (no login) and group `sportlens-app`; creates `/srv/sportlens/{releases,src,data,backup}` and `/etc/sportlens`; installs the systemd units (api/web *enabled but not started*, timers installed but *not enabled*); installs `/etc/sudoers.d/sportlens-deploy` after `visudo -cf`; creates `/etc/sportlens/api.env` and `web.env` from the examples **only if absent**.

Why `/srv/sportlens` is owned by `sportlens-deploy` (0755): replacing the `current`/`previous` symlinks atomically needs write access to the directory that holds them. A root-owned directory would need a sudo rule for `ln`/`mv`, which we refuse to grant. `data/` and `backup/` are separate, owned by `sportlens-api` (0750), and the deploy user cannot read `data/`.

Verify accounts (as the initial account):

```bash
id sportlens-deploy sportlens-api sportlens-web            # deploy is in group sportlens-app, NOT in sudo/admin
getent passwd sportlens-api sportlens-web | cut -d: -f1,6,7   # home /nonexistent, shell /usr/sbin/nologin
stat -c '%U:%G %a %n' /srv/sportlens /srv/sportlens/* /etc/sportlens /etc/sportlens/*
sudo visudo -c
```

Install the operator key (manual; the script never does this). Charlé/Hermes provides the **public** key line:

```bash
sudo install -d -m 0700 -o sportlens-deploy -g sportlens-deploy /home/sportlens-deploy/.ssh
echo '<ssh-ed25519 AAAA... public key line>' | sudo tee /home/sportlens-deploy/.ssh/authorized_keys >/dev/null
sudo chown sportlens-deploy:sportlens-deploy /home/sportlens-deploy/.ssh/authorized_keys
sudo chmod 0600 /home/sportlens-deploy/.ssh/authorized_keys
```

Test login **from a second terminal while the first is still open**:

```bash
ssh sportlens-deploy@<VM> 'id; sudo -n -l'    # sudo -l must list only the exact systemctl/journalctl lines
ssh sportlens-deploy@<VM> 'sudo -n /usr/bin/id'   # must be refused
```

Only after both work: remove the deployment key from the broad bootstrap account's `~/.ssh/authorized_keys` (or retire that account) so the broad account can no longer be used remotely.

Edit `/etc/sportlens/api.env` (as the initial account, with sudo) and set `DEMO_CORS_ORIGINS`. For the tunnel test it is `http://127.0.0.1:3110`. A `*` is refused by the app. Operator mode stays **off**: `DEMO_OPERATOR_KEY` is commented out. To turn it on for a supervised session, an admin generates a key on the VM with `openssl rand -hex 32`, puts it in the file and restarts the API; never paste the key into chat.

## 3. Getting the code onto the VM

The VM never holds a GitHub credential. Only full 40-hex commit SHAs are accepted (never `main`, `dev` or any branch name), so every deploy is reproducible and reviewable.

Approved SHAs at time of writing:

| Repo | Branch | SHA |
|---|---|---|
| backend | `dev` | `c40a00ebd6532f66eef18a785a05675f08a97fa4` |
| frontend | `dev` | `0fb14e4b6c2c196e8781e53dc74fab3001c6f099` |
| backend + deployment package | `feature/oracle-deployment-prep` | `<DEPLOY_PREP_SHA>` |

The deploy scripts ride in the backend repo, so the **backend SHA you deploy must include `deploy/oracle/`** (and the three lock files). Use `<DEPLOY_PREP_SHA>`, not the plain `dev` SHA.

### Primary: git bundle (no credential anywhere on the VM)

On the VPS, in each repo:

```bash
# backend (the commit must contain deploy/oracle and requirements*.lock)
cd <backend repo>
git rev-parse feature/oracle-deployment-prep          # confirm it equals <DEPLOY_PREP_SHA>
git bundle create /tmp/backend.bundle feature/oracle-deployment-prep
# frontend
cd /home/trusty/projects/photo-platform-frontend
git bundle create /tmp/frontend.bundle dev
scp /tmp/backend.bundle /tmp/frontend.bundle sportlens-deploy@<VM>:/home/sportlens-deploy/
```

On the VM, as `sportlens-deploy` (the first `fetch` needs the scripts: copy the same `deploy/oracle` directory once, e.g. `scp -r deploy/oracle sportlens-deploy@<VM>:~/oracle`; later releases carry their own copy under `/srv/sportlens/current/backend/deploy/oracle`):

```bash
~/oracle/deploy.sh fetch backend  <DEPLOY_PREP_SHA>  --bundle ~/backend.bundle
~/oracle/deploy.sh fetch frontend 0fb14e4b6c2c196e8781e53dc74fab3001c6f099 --bundle ~/frontend.bundle
```

`fetch` verifies the bundle, imports it into `/srv/sportlens/src/<name>.git`, and requires `git rev-parse --verify <sha>^{commit}` to equal the SHA you gave.

### Alternatives (not recommended)

| Option | Trade-offs |
|---|---|
| Read-only GitHub **deploy key**, one per repo | Secret key lives on the VM; deploy keys are per repo, so two keys; must be created read-only. Larger blast radius if the VM is compromised. |
| HTTPS **fine-grained token**, read-only | Token on the VM or typed per session; expires; scoped per repo but still a bearer secret. |
| **Recommended: bundle** | No credential on the VM at all; one extra `scp` per release. |

For the alternatives use `fetch ... --remote <https-or-ssh-url>`. The script never stores credentials and refuses URLs with embedded passwords.

## 4. Build, seed, activate (tunnel-test), verify

```bash
~/oracle/deploy.sh build <DEPLOY_PREP_SHA> 0fb14e4b6c2c196e8781e53dc74fab3001c6f099 --tunnel-test
~/oracle/deploy.sh list                                    # shows the new release name
~/oracle/deploy.sh activate <release-name>                 # seeds first if no data, restarts, health-checks, auto-rollback on failure
~/oracle/deploy.sh status
```

What `build` does: exports both commits with `git archive`; builds the Python 3.12 venv from the hash-pinned lock files (`--require-hashes`; build tooling first because `pyftpdlib` is sdist-only and is built with the *pinned* setuptools/wheel); `pip check`; `npm ci`, `npm run build`, `npm prune --omit=dev`; writes `RELEASE.json` (SHAs, UTC time, mode, tool versions, lock hashes); makes the release read-only. It runs in a clean environment (`env -i`).

`--tunnel-test` builds the frontend against `http://127.0.0.1:8110` and records `"mode": "tunnel-test"`. **Such a release must never be public**: `activate` refuses it once `/etc/sportlens/PUBLIC_RELEASE_APPROVED` exists. For the tunnel test `/etc/sportlens/web.env` needs `DEMO_ALLOW_LOCAL=1` uncommented (admin edit, then `deploy.sh activate` again).

Verify through an SSH tunnel from the VPS (or Charlé's laptop):

```bash
ssh -N -L 3110:127.0.0.1:3110 -L 8110:127.0.0.1:8110 sportlens-deploy@<VM>
# then in a browser on that machine: http://127.0.0.1:3110/pro-sportlens
```

**Both ports are needed.** The page itself comes from port 3110 (web). The browser then loads the photo previews directly from the API at `http://127.0.0.1:8110` (that address is baked into the page at build time), so without the second tunnel the page loads but every image is broken.

## 5. Health and readiness

| Endpoint | Meaning |
|---|---|
| API `/health` | The process is up (`{"status":"ok"}`). Says nothing about data. |
| API `/ready` | Every tenant database exists, is safe and has the right schema (`{"status":"ready"}`, else 503). Never shown publicly. |
| `/demo/tenants` | The 3 tenants are configured. |

`healthcheck.sh --local` prints one PASS/FAIL line per check (API health/ready/tenants, three web routes, one JPEG preview per tenant, operator routes refuse without a key, API and web listen on 127.0.0.1 only) and exits 0 only if all pass. `--external` additionally fails if any listener other than SSH (22) and the resolver stub is bound to a non-loopback address; use it before public release.

After the first successful `activate`, an admin enables the timers:

```bash
sudo systemctl enable --now sportlens-demo-health.timer sportlens-demo-backup.timer
```

The health probe runs every 5 minutes; a failure exits non-zero and is visible in the journal. As `sportlens-deploy`:

```bash
sudo -n /usr/bin/journalctl -u sportlens-demo-health.service --no-pager -n 100
sudo -n /usr/bin/journalctl -u sportlens-demo-api.service --no-pager -n 100
sudo -n /usr/bin/journalctl -u sportlens-demo-web.service --no-pager -n 100
```

## 6. ARM64 acceptance tests (run on the real VM)

ARM64 execution is **unproven until these pass**. Everything so far was tested on x86_64 Python 3.12 only. Run as `sportlens-deploy` in `~/acceptance` (not in a release directory). Paste the results template below back to Charlé/Hermes.

```bash
mkdir -p ~/acceptance && cd ~/acceptance
REL=/srv/sportlens/releases/<release-name>

# 1. Platform
uname -m                                   # expect aarch64

# 2. Backend tests in a THROWAWAY venv built from the dev lock (never the release venv)
python3.12 -m venv test-venv
test-venv/bin/python -m pip install --require-hashes --only-binary=:all: -r $REL/backend/requirements-build.lock
test-venv/bin/python -m pip install --require-hashes --no-build-isolation --no-deps -r $REL/backend/requirements.lock
test-venv/bin/python -m pip install --require-hashes --no-deps -r $REL/backend/requirements-dev.lock
cp -r $REL/backend ./backend-copy && chmod -R u+w ./backend-copy      # tests write temp files
(cd backend-copy && ../test-venv/bin/python -m pytest -q 2>&1 | tail -15)

# 3. Frontend tests (needs dev dependencies, so rebuild a scratch copy)
mkdir fe-copy && git --git-dir=/srv/sportlens/src/frontend.git archive <frontend-sha> | tar -x -C fe-copy
(cd fe-copy && PATH=/opt/node/bin:$PATH npm ci && PATH=/opt/node/bin:$PATH npm test 2>&1 | tail -15)

# 4. Wheel evidence: compare with docs/oracle-demo/ARM64_WHEEL_EVIDENCE.md
python3.12 $REL/backend/deploy/oracle/tools/aarch64_wheel_audit.py \
  --lock $REL/backend/requirements.lock --lock $REL/backend/requirements-dev.lock \
  --lock $REL/backend/requirements-build.lock --out wheel-audit.md; echo "exit=$?"

# 5. Pillow font + watermark
ls -l /usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf
$REL/venv/bin/python -I -c "import sys; sys.path.insert(0,'$REL/backend'); import process_image as p; print(p._find_best_font(48))"
# (the seed itself exercises the watermark; confirm a preview shows it through the tunnel)

# 6. Listening sockets
ss -tlnp 2>/dev/null     # 127.0.0.1:8110, 127.0.0.1:3110, SSH on :22; nothing on 80/443
/srv/sportlens/current/backend/deploy/oracle/healthcheck.sh --external

# 7. Symlink negative test on a SCRATCH copy of the data (never on /srv/sportlens/data)
mkdir -p sym/data && ln -s /etc sym/data/pro-sportlens
(cd backend-copy && DEMO_DATA_DIR=$PWD/../sym/data ../test-venv/bin/python scripts/seed_demo.py --data-dir $PWD/../sym/data; echo "exit=$?")   # must REFUSE, non-zero
ls /etc >/dev/null    # sanity: nothing in /etc was modified

# 8. Backup -> restore
sudo -n /usr/bin/systemctl start sportlens-demo-backup.service
$REL/backend/deploy/oracle/backup.sh --restore-test "$(ls -d /srv/sportlens/backup/2* | tail -1)"

# 9. Does Next.js need to write at runtime? Demo routes must work; EACCES lines about .next/cache/images are the unused image optimiser and are acceptable
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:3110/pro-sportlens
sudo -n /usr/bin/journalctl -u sportlens-demo-web.service --no-pager -n 100 | grep -iE 'EROFS|EACCES|read-only' || echo "no write errors"   # list anything you see in the results
```

Results template to paste back:

```
ARM64 ACCEPTANCE RESULTS  (release <name>, date <UTC>)
1 uname -m:                    <aarch64?>
2 backend pytest -q:           <passed/failed counts, last line>
3 frontend npm test:           <pass/fail counts>
4 wheel audit:                 <exit code; n/n OK; any row that differs from ARM64_WHEEL_EVIDENCE.md>
5 font + watermark:            <font path found? watermark visible in preview? yes/no>
6 ss -tlnp:                    <only 22 + 127.0.0.1:8110 + 127.0.0.1:3110 ? yes/no> ; healthcheck --external: <PASS/FAIL>
7 symlink negative test:       <refused? exit code>
8 backup -> restore-test:      <PASS/FAIL>
9 Next.js runtime writes:      <none / list of errors>
Notes / anything unexpected:   <...>
```

## 7. Rollback, restore, rebuild

- **Automatic:** `activate` waits up to 60 s for `healthcheck.sh --local`. On failure it switches `current` back, restarts both services, re-checks, and exits non-zero loudly. On a first-ever deployment there is nothing to roll back to, so it stops the services and removes `current`.
- **Manual:** `deploy.sh rollback` swaps `current` and `previous`, restarts, health-checks. It refuses if there is no `previous`.
- **Releases:** `deploy.sh list`; `deploy.sh prune --keep 3` shows what would go; add `--yes` to delete (never `current` or `previous`).
- **Data restore:** backups are in `/srv/sportlens/backup/<UTC>/<tenant>/{demo.db,media.tar}` with `SHA256SUMS`; the last 7 are kept. To restore a tenant, an admin stops the API, replaces that tenant's directory in `/srv/sportlens/data` from the backup (keeping owner `sportlens-api:sportlens-api`, mode 0750, real directories only), and starts the API. The demo data is synthetic, so the simplest recovery is also to re-run the seed on empty data.
- **Oracle is never the only copy:** copy backups and the release list off the VM regularly (the deploy user can read backups through group `sportlens-app`).
- **Cold rebuild:** the A1 allowance is the whole budget; there is no spare VM. Rebuilding means re-running section 2 to 4 on a fresh VM from the same SHAs. Tearing down or recreating the VM is Charlé's console job, in this order: stop services, copy backups off, delete the instance, then the boot volume, then check that no billable leftovers remain.

## 8. Public release is a SEPARATE approval

None of the following is in this package's authority. It needs Charlé's separate written approval:

1. Two DNS names (one for the web host, one for the API host; they must be different origins).
2. Rebuild the frontend with `deploy.sh build <backend-sha> <frontend-sha> --api-url https://<api host>`, then `activate`. A `--tunnel-test` release is refused after approval.
3. Admin creates `/etc/sportlens/PUBLIC_RELEASE_APPROVED`, sets `DEMO_CORS_ORIGINS=https://<web host>` in `api.env`, and removes `DEMO_ALLOW_LOCAL` from `web.env`.
4. Decide the Caddy package source (section 9), install it, then `sudo ./proxy-enable.sh --web-host <web> --api-host <api>`.
5. Open 80/443 in the OCI network security group (the script does not touch any firewall); then `systemctl enable --now caddy`.
6. Enable HSTS in the Caddyfile only after HTTPS is verified on both hosts.
7. Run `healthcheck.sh --external` and check from outside that `/ready`, `/docs` and `/demo/*/operator/*` return 404 on the API host.

## 9. Open items and unverified

- **Idle reclamation:** Oracle may reclaim idle Always Free instances; the exact thresholds were not verified. A low-traffic demo may qualify; check the console notifications.
- **A1 capacity:** A1 capacity is often unavailable in a region; the VM may not be creatable on demand.
- **Host firewall:** Ubuntu OCI images ship `iptables` rules. Verify with `ss -tlnp` and `sudo iptables -S`. Do **not** enable `ufw` without a console-recovery path (it can lock out SSH).
- **Egress:** the default security list allows all outbound traffic; tighten later if wanted. The services themselves are limited to loopback by systemd (`IPAddressDeny=any`).
- **Caddy package source:** undecided (Ubuntu archive `caddy` vs Caddy's official apt repo). `proxy-enable.sh` prints this decision and does not choose.
- **Node tarball:** sha256 is pinned, but the GPG signature of `SHASUMS256.txt` was not verified.
- **ARM64 execution is unproven until section 6 passes.** Wheels were checked by tag, not run.
- **Next.js runtime writes:** tested on x86_64 on a read-only tree: demo routes work; only the `next/image` optimiser (not used by the demo pages) tries to write `.next/cache/images` and logs `EACCES`. The unit therefore stays read-only. Section 6 step 9 confirms this on ARM64.
- See `deploy/oracle/OPEN_QUESTIONS.md` for build-time questions.

## Appendix: names in this package versus `ORACLE_DEPLOYMENT_MANIFEST.md`

The approved 2026-12-15 brief supersedes the naming in the manifest.

| Manifest | This package |
|---|---|
| service account `demo` (one account) | `sportlens-api` and `sportlens-web` (separate, non-login) |
| operator `demo-deploy` | `sportlens-deploy` (key login, no general sudo) |
| shared group (unnamed) | `sportlens-app` |
| `/srv/demo` | `/srv/sportlens` |
| units `demo-*` | `sportlens-demo-{api,web,seed,backup,health}` |
| config under `/srv/demo` or env in unit | `/etc/sportlens/{api,web}.env` (root-owned, 0640) |
