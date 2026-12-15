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

### Trust model (read this before approving anything)

| Account | Can do | Cannot do |
|---|---|---|
| `sportlens-deploy` (operator, SSH key) | build releases, switch `current`, and through the exact sudoers lines: start seed/backup, restart/stop the two services, read their status and journals | become root; edit sudoers, units or `/etc/sportlens`; install packages |
| `sportlens-api` (no login) | run the API, read/write `/srv/sportlens/data`, write `/srv/sportlens/backup` | anything outside its sandbox |
| `sportlens-web` (no login) | run the Next.js server | write anywhere; reach the network beyond loopback |

**`sportlens-deploy` is effectively trusted with the privileges of `sportlens-api` and `sportlens-web`.** It writes the code (the release trees under `/srv/sportlens/app`) that systemd then runs as those two accounts, and it may start the seed, start the backup and restart the services through sudo. Code it controls can therefore read `/etc/sportlens/api.env` (including `DEMO_OPERATOR_KEY` when that is set), and read and write the data directory and the backups. The 0750 modes on `data/` stop a *direct* read by the deploy account; they do not stop it from running code as `sportlens-api`.

What it **cannot** do is become root: the sudoers file is exact-match (no wildcards, no shell, `!setenv`, `use_pty`), and every unit has `NoNewPrivileges=yes` and empty capability sets. `/srv/sportlens` itself is `root:root`, so the deploy account cannot rename or replace `data/` or `backup/`; it owns only the `/srv/sportlens/app` subtree (releases, git mirrors, the `current`/`previous` links).

Consequences:

- The operator key (`DEMO_OPERATOR_KEY`) protects against **the public**, not against the deploy account. Keep operator mode off unless a supervised session needs it.
- Treat the `sportlens-deploy` SSH key like access to the demo data and `api.env`. Keep no other secrets in `/etc/sportlens/*.env`.
- `bootstrap.sh` runs as root, so it must only ever be run from a root- or admin-owned copy (section 2); it refuses otherwise. Never run it from `/srv/sportlens/app/**` or from the deploy account's home.

## 1. Prerequisites

- The VM exists (Ubuntu 24.04 Minimal, aarch64, Always Free A1, 2 OCPU / 12 GB), created by Charlé.
- SSH key rules (from the approved brief): only the **public** key goes to Oracle. The private key stays on the VPS and is never printed, pasted or copied. The key given to Oracle at creation is the temporary *bootstrap* key on the broad initial account (`ubuntu`).
- Network security group: SSH (22) only, from the admin CIDR only. **Ports 80/443 stay closed.**
- Local copy of this repo at the approved commits (section 3).

## 2. Bootstrap

Run as the initial account, with sudo (this is the only time broad rights are used).

**Run bootstrap only from an admin- or root-owned copy of the package**, e.g. `~/oracle-package` in the initial account's home, or `/root/sportlens-package`. Never run it from `/srv/sportlens/app/**` (the deploy account can write there) or from `sportlens-deploy`'s home. Because bootstrap runs as root and installs the unit and sudoers files that sit next to it, it refuses to start unless its directory and every parent up to `/` is owned by root or by the invoking admin, is not group- or world-writable, and is not owned by `sportlens-deploy`. It also refuses to start if **any file or directory inside the package** is not owned by root or the invoking admin, or is group- or world-writable (it prints the first offenders), refuses symlinked package files, and it *parses* `versions.env` (strict `KEY=VALUE`, 64-hex hash) instead of sourcing it. If it refuses, copy the package somewhere trusted and `chmod -R go-w` it. **Re-run bootstrap only while `sportlens-deploy` is idle** (no `deploy.sh` running, no active login): that account owns `/srv/sportlens/app/**`, and bootstrap re-checks for symlinks and uses `chown -h`, but a quiet account removes the race entirely.

```bash
# From the VPS: copy the package (small; no secrets in it)
scp -r deploy/oracle ubuntu@<VM>:~/oracle-package
ssh ubuntu@<VM>
chmod -R go-w ~/oracle-package        # REQUIRED after scp: the umask may leave group-write set on files and dirs; bootstrap checks every file
cd ~/oracle-package
sudo ./bootstrap.sh --check      # read-only: lists what WOULD change; exit 2 = drift (expected the first time)
sudo ./bootstrap.sh --apply      # idempotent; safe to run again
sudo ./bootstrap.sh --check      # now must say "no drift" (exit 0)
```

What `--apply` does: checks aarch64 + Ubuntu 24.04; installs the apt packages (`ca-certificates curl git python3.12 python3.12-venv sqlite3 openssl fonts-dejavu-core iproute2 xz-utils sudo openssh-client python3`; no compiler, no Caddy, no `python3-pip` because the venv bundles its own pip; `apt-get` waits up to 300 s for the dpkg lock); installs Node 22.24.0 from the official tarball after checking its pinned sha256; creates `sportlens-deploy` (login by key only), `sportlens-api`, `sportlens-web` (no login) and group `sportlens-app`; creates the layout below and `/etc/sportlens`; installs the systemd units (api/web *enabled but not started*, timers installed but *not enabled*); installs `/etc/sudoers.d/sportlens-deploy` after `visudo -cf`; creates `/etc/sportlens/api.env` and `web.env` from the examples **only if absent**.

Layout (owner:group mode):

| Path | Owner:group | Mode | Why |
|---|---|---|---|
| `/srv/sportlens` | `root:root` | 0755 | root-owned, so the deploy account cannot rename or replace `data/` or `backup/` |
| `/srv/sportlens/app` | `sportlens-deploy:sportlens-app` | 0755 | the only deploy-writable subtree: `releases/`, `src/` and the `current`/`previous` links (swapping a link atomically needs write access to its directory; a root-owned directory would need a sudo rule for `ln`/`mv`, which we refuse to grant) |
| `/srv/sportlens/app/releases` | `sportlens-deploy:sportlens-app` | 0750 | read by the services through group `sportlens-app` |
| `/srv/sportlens/app/src` | `sportlens-deploy:sportlens-deploy` | 0750 | bare git mirrors |
| `/srv/sportlens/data` | `sportlens-api:sportlens-api` | 0750 | tenant databases and media |
| `/srv/sportlens/backup` | `sportlens-api:sportlens-deploy` | 2750 (setgid) | new backup dirs/files inherit group `sportlens-deploy`, so the operator can verify and copy them off. Deliberately **not** group `sportlens-app`: `sportlens-web` is a member of that group and must not read backups |

See the trust model in section 0 for what the deploy account can still do through the code it controls.

Verify accounts (as the initial account):

```bash
id sportlens-deploy sportlens-api sportlens-web            # deploy is in group sportlens-app, NOT in sudo/admin
getent passwd sportlens-api sportlens-web | cut -d: -f1,6,7   # home /nonexistent, shell /usr/sbin/nologin
stat -c '%U:%G %a %n' /srv/sportlens /srv/sportlens/* /srv/sportlens/app/* /etc/sportlens /etc/sportlens/*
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

Only full 40-hex commit SHAs are accepted (never `main`, `dev` or any branch name), so every deploy is reproducible and reviewable. The repos are `Trustory-za/photo-platform` (backend, carries `deploy/oracle/`) and `Trustory-za/photo-platform-frontend`.

### 3.1 Which SHAs

On the VPS:

```bash
BACKEND_SHA=$(git -C /home/trusty/projects/photo-platform rev-parse feature/oracle-deployment-prep)
FRONTEND_SHA=0fb14e4b6c2c196e8781e53dc74fab3001c6f099    # frontend dev; needs no change in this work
echo "$BACKEND_SHA" "$FRONTEND_SHA"
```

The backend deploy SHA must be a commit that **contains `deploy/oracle/` and the three lock files** (`requirements.lock`, `requirements-build.lock`, `requirements-dev.lock`); `deploy.sh build` refuses a commit without them. Today that is the tip of `feature/oracle-deployment-prep`, a child of backend `dev` `c40a00ebd6532f66eef18a785a05675f08a97fa4` that only adds files plus doc edits. Plain `dev` at `c40a00e` does **not** contain the package, so do not deploy it. After Hermes review and Charlé's approval to merge the feature branch into `dev`, the backend SHA becomes the `dev` tip (`git -C /home/trusty/projects/photo-platform rev-parse dev`); recompute `BACKEND_SHA` then. Shell variables do not travel to the VM: on the VM, set them again with the same 40-hex values (`BACKEND_SHA=<40 hex>`; check them by eye against the VPS output).

### 3.2 Recommended: git bundle (no credential anywhere on the VM)

The brief offered two options (3.3 deploy key, 3.4 HTTPS token). The bundle is **Hephaestus's recommended addition**: it needs no GitHub credential on the VM and no outward action on GitHub (the feature branch does not even have to be pushed). The cost is one extra `scp` per release.

On the VPS:

```bash
cd /home/trusty/projects/photo-platform
git bundle create /tmp/backend.bundle feature/oracle-deployment-prep     # must contain $BACKEND_SHA
cd /home/trusty/projects/photo-platform-frontend
git bundle create /tmp/frontend.bundle dev                               # must contain $FRONTEND_SHA
scp /tmp/backend.bundle /tmp/frontend.bundle sportlens-deploy@<VM>:/home/sportlens-deploy/
# the first fetch needs the scripts: copy the same directory once (later releases carry their own
# copy under /srv/sportlens/app/current/backend/deploy/oracle). This is NOT the bootstrap copy.
scp -r /home/trusty/projects/photo-platform/deploy/oracle sportlens-deploy@<VM>:/home/sportlens-deploy/oracle
```

On the VM, as `sportlens-deploy`:

```bash
BACKEND_SHA=<40 hex from the VPS>
FRONTEND_SHA=0fb14e4b6c2c196e8781e53dc74fab3001c6f099
~/oracle/deploy.sh fetch backend  "$BACKEND_SHA"  --bundle ~/backend.bundle
~/oracle/deploy.sh fetch frontend "$FRONTEND_SHA" --bundle ~/frontend.bundle
```

`fetch` verifies the bundle, imports it into `/srv/sportlens/app/src/<name>.git`, and requires `git rev-parse --verify <sha>^{commit}` to equal the SHA you gave.

### 3.3 Option A: read-only GitHub deploy key (designed, not executed)

Use only if you accept a credential on the VM. One deploy key belongs to exactly one repo, so you need **two keys**. A private-repo deploy key without write access can read that one repo and nothing else.

1. **Generate on the VPS** (never on the VM, never print the private key):

   ```bash
   install -d -m 0700 /home/trusty/.config/sportlens-github-deploy
   cd /home/trusty/.config/sportlens-github-deploy
   ssh-keygen -t ed25519 -f backend  -C "sportlens-demo-backend-readonly"      # asks for a passphrase: set one
   ssh-keygen -t ed25519 -f frontend -C "sportlens-demo-frontend-readonly"
   chmod 0600 backend frontend; chmod 0644 backend.pub frontend.pub; ls -l
   ```

   *Passphrase tradeoff:* a **passphrase-less key is NOT recommended**. It lets `deploy.sh` run unattended, but anyone who gets the deploy account can then fetch the private source. With a passphrase, load the key into an agent for the fetch session only (step 4); the cost is typing the passphrase on the terminal (never into chat) once per session.

2. **Register the PUBLIC key only** (Charlé, in the browser): repo `Trustory-za/photo-platform` → Settings → Deploy keys → Add deploy key; paste the single line from `backend.pub`; title "SportLens demo VM (read-only)"; **leave "Allow write access" UNCHECKED**. Repeat with `frontend.pub` on `Trustory-za/photo-platform-frontend`. Adding a key changes GitHub settings, so it needs Charlé's go-ahead. The branch/commit you deploy must exist on GitHub (a feature branch must be pushed first, which is another approval); if it is not pushed, use the bundle (3.2).

3. **Install the private keys for `sportlens-deploy` only**, straight from the VPS (no copy in chat, no echo):

   ```bash
   scp -p /home/trusty/.config/sportlens-github-deploy/backend  sportlens-deploy@<VM>:/home/sportlens-deploy/.ssh/sportlens_github_backend
   scp -p /home/trusty/.config/sportlens-github-deploy/frontend sportlens-deploy@<VM>:/home/sportlens-deploy/.ssh/sportlens_github_frontend
   ssh sportlens-deploy@<VM> 'chmod 0700 ~/.ssh; chmod 0600 ~/.ssh/sportlens_github_*; ls -l ~/.ssh'
   ```

   On the VM, create `~/.ssh/config` (mode 0600) with one host alias per repo, so each key is only offered to its own repo:

   ```
   Host gh-sportlens-backend
       HostName github.com
       User git
       IdentityFile ~/.ssh/sportlens_github_backend
       IdentitiesOnly yes
   Host gh-sportlens-frontend
       HostName github.com
       User git
       IdentityFile ~/.ssh/sportlens_github_frontend
       IdentitiesOnly yes
   ```

   Record GitHub's host key once and **compare its fingerprint with the one GitHub publishes** before trusting it: `ssh-keyscan -t ed25519 github.com > /tmp/gh.key; ssh-keygen -lf /tmp/gh.key`, then append it to `~/.ssh/known_hosts` only if it matches.

4. **Fetch** (on the VM, as `sportlens-deploy`):

   ```bash
   eval "$(ssh-agent -s)"; ssh-add ~/.ssh/sportlens_github_backend ~/.ssh/sportlens_github_frontend   # passphrase prompts on the terminal
   ~/oracle/deploy.sh fetch backend  "$BACKEND_SHA"  --remote git@gh-sportlens-backend:Trustory-za/photo-platform.git
   ~/oracle/deploy.sh fetch frontend "$FRONTEND_SHA" --remote git@gh-sportlens-frontend:Trustory-za/photo-platform-frontend.git
   ssh-agent -k
   ```

5. **Remove at the end** (do not leave a standing credential): delete both deploy keys in GitHub (Settings → Deploy keys → Delete; this is the real revocation), then on the VM `rm ~/.ssh/sportlens_github_* ~/.ssh/config` (and the `known_hosts` line if you added it), and on the VPS `rm -r /home/trusty/.config/sportlens-github-deploy`.

### 3.4 Option B: HTTPS pull with a fine-grained read-only token (designed, not executed)

1. **Create the token** (Charlé, in the browser): GitHub → Settings → Developer settings → Fine-grained personal access tokens → Generate. Resource owner `Trustory-za`; repository access: **only** `photo-platform` and `photo-platform-frontend`; permissions: Repository → **Contents: Read-only** (Metadata read-only is added automatically); nothing else; shortest useful expiry (e.g. 7 days). Never paste the token into chat or a ticket.

2. **Store it on the VM** in a mode-0600 file read by a git credential helper. **Never put the token in the URL**: `deploy.sh` refuses URLs with embedded credentials. As `sportlens-deploy` on the VM, typed on the terminal without echo:

   ```bash
   umask 077; install -d -m 0700 ~/.config/sportlens-git
   read -rs -p 'token: ' T; echo
   printf 'https://sportlens-deploy:%s@github.com\n' "$T" > ~/.config/sportlens-git/credentials; unset T
   git config --global credential.helper "store --file $HOME/.config/sportlens-git/credentials"
   ls -l ~/.config/sportlens-git/credentials        # -rw-------
   ```

3. **Fetch** (the URL has no credentials; `deploy.sh` turns terminal prompts off, so a missing token fails instead of hanging):

   ```bash
   ~/oracle/deploy.sh fetch backend  "$BACKEND_SHA"  --remote https://github.com/Trustory-za/photo-platform.git
   ~/oracle/deploy.sh fetch frontend "$FRONTEND_SHA" --remote https://github.com/Trustory-za/photo-platform-frontend.git
   ```

4. **Remove at the end:** revoke the token in GitHub (Settings → Developer settings → the token → Delete), then `rm -r ~/.config/sportlens-git; git config --global --unset credential.helper`.

Both options need the commit to be on a pushed branch or tag of the GitHub repo (`fetch --remote` fetches `refs/heads/*` and tags and then checks the SHA).

## 4. Build, seed, activate (tunnel-test), verify

```bash
~/oracle/deploy.sh build "$BACKEND_SHA" "$FRONTEND_SHA" --tunnel-test
~/oracle/deploy.sh list                                    # shows the new release name
~/oracle/deploy.sh activate <release-name>                 # (backup if a release is live), switch, seed, restart, health-check; auto-rollback of the CODE on failure
~/oracle/deploy.sh status
```

What `build` does: exports both commits with `git archive`; builds the Python 3.12 venv from the hash-pinned lock files (`--require-hashes`; build tooling first because `pyftpdlib` is sdist-only and is built with the *pinned* setuptools/wheel); `pip check`; checks that every `resolved` URL in `package-lock.json` is on `https://registry.npmjs.org/`; then `npm ci --ignore-scripts` (no dependency lifecycle script runs as the operator), `npm run build` (the project's own script), `npm prune --omit=dev --ignore-scripts`; writes `RELEASE.json` (SHAs, UTC time, mode, tool versions, lock hashes); makes the release read-only. It runs in a clean environment (`env -i`) with empty npm user/global config, `npm_config_registry=https://registry.npmjs.org/`, `PIP_CONFIG_FILE=/dev/null` and `PIP_INDEX_URL=https://pypi.org/simple`, so no `~/.npmrc`, proxy or alternate index can influence a release.

Why `--ignore-scripts` is safe here: on the pinned frontend (`0fb14e4b`) the build and `next start` were tested in a scratch copy on x86_64 without any lifecycle script; the only package with an install script is the dev-only `unrs-resolver`, which is not needed. No `npm rebuild` is required. If a future dependency needs one, add an explicit `npm rebuild <package>` for exactly that package and document it. **Remaining exposure:** `pyftpdlib` is sdist-only, so its pure-Python `setup.py` runs as `sportlens-deploy` during `pip install` (hash-verified, built with the pinned setuptools/wheel and `--no-build-isolation`). It is left as is; see `OPEN_QUESTIONS.md`.

`activate` on any machine that already has a live release first runs the backup unit (`sudo systemctl start sportlens-demo-backup.service`) and **aborts without switching or restarting anything** if it fails ("pre-activate backup failed"). The first deployment has no `current` link, so no backup is attempted. The backup exits 0 with "nothing to back up yet" only when `data/` holds no tenant directory at all.

`--tunnel-test` builds the frontend against `http://127.0.0.1:8110` and records `"mode": "tunnel-test"`. **Such a release must never be public**: `activate` refuses it once `/etc/sportlens/PUBLIC_RELEASE_APPROVED` exists. For the tunnel test `/etc/sportlens/web.env` needs `DEMO_ALLOW_LOCAL=1` uncommented (admin edit, then `deploy.sh activate` again).

Verify through an SSH tunnel from the VPS (or Charlé's laptop):

```bash
ssh -N -L 3110:127.0.0.1:3110 -L 8110:127.0.0.1:8110 sportlens-deploy@<VM>
# then in a browser on that machine: http://127.0.0.1:3110/pro-sportlens
```

**CORS and `api.env`:** `api.env` ships with `DEMO_CORS_ORIGINS=https://CHANGE-ME-web-host`. That does **not** block the tunnel test and `healthcheck.sh` passes regardless: CORS is not involved in this demo's browser path, because the preview images are plain `<img>` tags (not CORS-checked) and the SSR pages fetch the API server-side (see the frontend repo's `docs/oracle-demo/FRONTEND_NOTES.md`: "CORS is not involved"). The value only has to be syntactically valid for the API to start (no `*` anywhere in it); setting it to `http://127.0.0.1:3110` for the tunnel test is harmless but not required. It matters only if something later makes direct browser `fetch` calls to the API, and for the public release (section 8).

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
REL=/srv/sportlens/app/releases/<release-name>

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
mkdir fe-copy && git --git-dir=/srv/sportlens/app/src/frontend.git archive "$FRONTEND_SHA" | tar -x -C fe-copy
(cd fe-copy && PATH=/opt/node/bin:$PATH npm ci --ignore-scripts && PATH=/opt/node/bin:$PATH npm test 2>&1 | tail -15)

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
/srv/sportlens/app/current/backend/deploy/oracle/healthcheck.sh --external

# 7. Symlink negative test on a SCRATCH copy of the data (never on /srv/sportlens/data)
mkdir -p sym/data && ln -s /etc sym/data/pro-sportlens
(cd backend-copy && DEMO_DATA_DIR=$PWD/../sym/data ../test-venv/bin/python scripts/seed_demo.py --data-dir $PWD/../sym/data; echo "exit=$?")   # must REFUSE, non-zero
ls /etc >/dev/null    # sanity: nothing in /etc was modified

# 8. Backup -> restore. The backup is written by sportlens-api; sportlens-deploy reads it through
#    group sportlens-deploy (backup/ is 2750 setgid; backup dirs 0750, files 0640).
sudo -n /usr/bin/systemctl start sportlens-demo-backup.service
LATEST="$(ls -d /srv/sportlens/backup/2* | tail -1)"
stat -c '%U:%G %a %n' /srv/sportlens/backup "$LATEST" "$LATEST/SHA256SUMS"   # expect sportlens-api:sportlens-deploy 2750 / 750 / 640
(cd "$LATEST" && sha256sum --quiet -c SHA256SUMS && echo "operator can read + verify the backup")
$REL/backend/deploy/oracle/backup.sh --restore-test "$LATEST"

# 9. Does Next.js need to write at runtime? Demo routes must work; EACCES lines about .next/cache/images are the unused image optimiser and are acceptable
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:3110/pro-sportlens
sudo -n /usr/bin/journalctl -u sportlens-demo-web.service --no-pager -n 100 | grep -iE 'EROFS|EACCES|read-only' || echo "no write errors"   # list anything you see in the results
```

```bash
# 10. Trust layout: the deploy account must NOT be able to touch the root-owned parent
stat -c '%U:%G %a %n' /srv/sportlens /srv/sportlens/app /srv/sportlens/data /srv/sportlens/backup
touch /srv/sportlens/probe 2>&1 | tail -1                                   # must fail (permission denied)
mv /srv/sportlens/data /srv/sportlens/data.moved 2>&1 | tail -1             # must fail
ls /srv/sportlens/data 2>&1 | tail -1                                       # must fail (0750 sportlens-api)
sudo -n /usr/bin/id 2>&1 | tail -1                                          # must be refused
```

Note for the web unit: it deliberately has **no** `ProcSubset=pid` (Node/libuv read `/proc/cpuinfo` and `/proc/meminfo`; whether `pid` breaks that on ARM64 was not verified). If you later re-add `ProcSubset=pid` to `sportlens-demo-web.service`, check `journalctl -u sportlens-demo-web.service` for startup errors. The other units keep it.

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
8 backup -> restore-test:      <PASS/FAIL; backup readable by the operator? modes as expected?>
9 Next.js runtime writes:      <none / list of errors>
10 trust layout:               <touch/mv/ls on /srv/sportlens all refused? sudo id refused? yes/no>
Notes / anything unexpected:   <...>
```

## 7. Rollback, restore, rebuild

- **Automatic:** `activate` waits up to 60 s for `healthcheck.sh --local`. On failure it switches `current` back, restarts both services, re-checks, and exits non-zero loudly. On a first-ever deployment there is nothing to roll back to, so it stops the services and removes `current`.
- **Rollback restores CODE only, never data.** If a release changed data (the seed is idempotent, but a future release could migrate), rolling back leaves the data as the newer release left it. That is why `activate` takes a backup **before** switching whenever a release is already live, and aborts if the backup fails. Restoring data is the backup restore procedure below.
- **Manual:** `deploy.sh rollback` swaps `current` and `previous`, restarts, health-checks. It refuses if there is no `previous`. Code only, as above.
- **Releases:** `deploy.sh list`; `deploy.sh prune --keep 3` shows what would go; add `--yes` to delete (never `current` or `previous`).
- **Data restore:** backups are in `/srv/sportlens/backup/<UTC>/<tenant>/{demo.db,media.tar}` with `SHA256SUMS`; the last 7 are kept; directories 0750 and files 0640, group `sportlens-deploy`. The operator can run `backup.sh --restore-test <dir>` on any of them. To restore a tenant, an admin stops the API, replaces that tenant's directory in `/srv/sportlens/data` from the backup (keeping owner `sportlens-api:sportlens-api`, mode 0750, real directories only), and starts the API. The demo data is synthetic, so the simplest recovery is also to re-run the seed on empty data.
- **Oracle is never the only copy:** copy backups and the release list off the VM regularly (the deploy user reads backups through group `sportlens-deploy`; `sportlens-web` cannot).
- **Cold rebuild:** the A1 allowance is the whole budget; there is no spare VM. Rebuilding means re-running section 2 to 4 on a fresh VM from the same SHAs. Tearing down or recreating the VM is Charlé's console job, in this order: stop services, copy backups off, delete the instance, then the boot volume, then check that no billable leftovers remain.

## 8. Public release is a SEPARATE approval

None of the following is in this package's authority. It needs Charlé's separate written approval:

1. Two DNS names (one for the web host, one for the API host; they must be different origins).
2. Rebuild the frontend with `deploy.sh build <backend-sha> <frontend-sha> --api-url https://<api host>`, then `activate`. A `--tunnel-test` release is refused after approval.
3. Admin creates `/etc/sportlens/PUBLIC_RELEASE_APPROVED`, sets `DEMO_CORS_ORIGINS=https://<web host>` in `api.env`, and removes `DEMO_ALLOW_LOCAL` from `web.env`.
4. Decide the Caddy package source (section 9), install it, then, **only from the admin/root-owned copy of the package** (`~/oracle-package`, or `/root/sportlens-package` if that is where it was placed; the same copy bootstrap ran from, re-copied and `chmod -R go-w` if it was updated): `cd ~/oracle-package && sudo ./proxy-enable.sh --web-host <web> --api-host <api>`. Never run it from `~/oracle` of `sportlens-deploy` (deploy-writable) or from `/srv/sportlens/app/**`: it runs as root and installs `caddy/Caddyfile.template` from beside itself, so it applies the same trust check as bootstrap (directory, every parent and every file inside must be root/admin-owned and not group/world-writable) and refuses otherwise.
5. Open 80/443 in the OCI network security group (the script does not touch any firewall); then `systemctl enable --now caddy`.
6. Enable HSTS in the Caddyfile only after HTTPS is verified on both hosts.
7. Run `healthcheck.sh --external` and the external check list below.

The Caddyfile declares its admin API on a unix socket (`admin unix//run/caddy/admin.sock`) so that `systemctl reload caddy` works; confirm that `/run/caddy` exists and is writable by the `caddy` user with the package you pick (not verified here), and run `caddy validate` (the proxy script does).

### 8.1 External check list (from a machine OUTSIDE the VM, API host)

Every request below must return **404** (blocked at the edge), none may reach the API. The matcher is a case-insensitive regexp on the decoded path (`path_regexp`), so duplicate slashes, trailing slashes, case changes and percent-encoding are covered:

```bash
H=https://<api host>
for p in //demo/x/operator/photos /demo/x/%6Fperator/photos /DEMO/x/operator/photos /demo/x/operator /demo/pro-sportlens/operator/photos \
         /docs/ /docs /redoc /openapi.json /ready/ /ready; do
  printf '%s  ' "$p"; curl -s -o /dev/null -w '%{http_code}\n' "$H$p"
done
curl -s -o /dev/null -w 'POST: %{http_code} (expect 405)\n' -X POST "$H/demo/tenants"
curl -s -o /dev/null -w 'health: %{http_code} (expect 200)\n' "$H/health"
curl -s -o /dev/null -w 'tenants: %{http_code} (expect 200)\n' "$H/demo/tenants"
```

The regexp itself is tested offline in `tests/test_deploy_package.py` (Python `re`); the Caddy behaviour on a real instance is **not verified** until this list is run.

## 9. Open items and unverified

- **Idle reclamation:** Oracle may reclaim idle Always Free instances; the exact thresholds were not verified. A low-traffic demo may qualify; check the console notifications.
- **A1 capacity:** A1 capacity is often unavailable in a region; the VM may not be creatable on demand.
- **Host firewall:** Ubuntu OCI images ship `iptables` rules. Verify with `ss -tlnp` and `sudo iptables -S`. Do **not** enable `ufw` without a console-recovery path (it can lock out SSH).
- **Egress:** the default security list allows all outbound traffic; tighten later if wanted. The services themselves are limited to loopback by systemd (`IPAddressDeny=any`).
- **Caddy package source:** undecided (Ubuntu archive `caddy` vs Caddy's official apt repo). `proxy-enable.sh` prints this decision and does not choose.
- **Node tarball:** sha256 is pinned, but the GPG signature of `SHASUMS256.txt` was not verified.
- **`pyftpdlib` sdist:** it is sdist-only, so its pure-Python `setup.py` is executed as `sportlens-deploy` during `pip install` (hash-verified; built with the pinned setuptools/wheel). Every other Python package is a wheel and runs no build code. Not mitigated (a `pip wheel` pre-build would still execute it); accepted exposure, see `OPEN_QUESTIONS.md`.
- **Caddy admin socket and reload:** `systemctl reload caddy` with `admin unix//run/caddy/admin.sock` is designed, not tested on the chosen package.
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
| `/srv/demo` | `/srv/sportlens` (root-owned) with `app/` (deploy-writable: `releases`, `src`, `current`, `previous`), `data/` (`sportlens-api`) and `backup/` (`sportlens-api:sportlens-deploy` 2750) |
| units `demo-*` | `sportlens-demo-{api,web,seed,backup,health}` |
| config under `/srv/demo` or env in unit | `/etc/sportlens/{api,web}.env` (root-owned, 0640) |
