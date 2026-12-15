# deploy/oracle: SportLens demo VM deployment package

Preparation only. Nothing in here has been run against any server. Full instructions:
[`docs/oracle-demo/DEPLOYMENT_RUNBOOK.md`](../../docs/oracle-demo/DEPLOYMENT_RUNBOOK.md).

## Files

| Path | What it is |
|---|---|
| `bootstrap.sh` | Root, one-time. `--check` (read-only) / `--apply`. Accounts, dirs, Node, units, sudoers, env files. Refuses to run from a directory (or parent) that is not root/admin-owned and non-writable by others. |
| `deploy.sh` | As `sportlens-deploy`. `fetch`, `build`, `activate`, `seed`, `rollback`, `list`, `prune`, `status`. |
| `healthcheck.sh` | Local acceptance probe (`--local`, `--external`). Also run every 5 min by a timer. |
| `backup.sh` | Daily sqlite `.backup` + media tar + checksums; `--restore-test`. |
| `proxy-enable.sh` | Public release only. Runs as root: run it ONLY from the root/admin-owned copy of the package (same trust check as bootstrap), never from `~/oracle` or `/srv/sportlens/app/**`. Refuses to run without `/etc/sportlens/PUBLIC_RELEASE_APPROVED`. |
| `versions.env` | Pinned Node version + sha256 (arm64). |
| `systemd/` | api, web, seed, backup(+timer), health(+timer) units, sandboxed. |
| `sudoers/sportlens-deploy` | Exact-command sudo rules for the operator account. No shell. |
| `etc/*.env.example` | Templates for `/etc/sportlens/{api,web}.env` (no secrets). |
| `caddy/Caddyfile.template` | Reverse proxy template, inactive until public release. |
| `tools/aarch64_wheel_audit.py` | Proves each locked package has an aarch64 wheel (or hash-matching sdist). |
| `tests/e2e_sandbox.sh` | Full rehearsal as a normal user in a temp dir (not run by pytest). |
| `OPEN_QUESTIONS.md` | Things that need a decision or a real VM to settle. |

## Order of operations

1. Bootstrap (root), **from an admin- or root-owned copy of this directory, never from `/srv/sportlens/app/**`**: `./bootstrap.sh --check`, then `--apply`. APT packages: `ca-certificates curl git python3.12 python3.12-venv sqlite3 openssl fonts-dejavu-core iproute2 xz-utils sudo openssh-client python3`.
2. Charlé/Hermes installs the `sportlens-deploy` public key; remove the bootstrap key afterwards.
3. `deploy.sh fetch` backend and frontend by full 40-hex SHA (git bundle recommended).
4. `deploy.sh build <backend-sha> <frontend-sha> --tunnel-test`.
5. `deploy.sh activate <release>`; verify through an SSH tunnel.
6. Run the ARM64 acceptance tests (runbook section 6) and paste the results back.
7. Enable the backup and health timers (admin, not `sportlens-deploy`).
8. Public release is a separate approval (runbook section 8).

## Safety gates

- Services bind to `127.0.0.1` only; ports 80/443 stay closed; Caddy is not installed.
- Only full commit SHAs can be deployed; builds use hash-pinned lock files.
- `activate` takes a backup first when a release is already live (and aborts if it fails), then rolls back the **code** automatically if the health check fails within 60 s. Data is never rolled back; restore it from a backup (runbook section 7).
- A `--tunnel-test` release is refused as soon as `/etc/sportlens/PUBLIC_RELEASE_APPROVED` exists.
- Operator mode (`DEMO_OPERATOR_KEY`) is off unless an admin sets a key on the VM.
- `sportlens-deploy` has no shell-capable sudo; see `sudoers/sportlens-deploy`.

## Layout and trust model

`/srv/sportlens` is `root:root` 0755. Below it: `app/` (`sportlens-deploy:sportlens-app` 0755: `releases/`, `src/`, and the `current`/`previous` symlinks; the only deploy-writable tree), `data/` (`sportlens-api` 0750) and `backup/` (`sportlens-api:sportlens-deploy` 2750, setgid, so the operator can read and copy backups).

**`sportlens-deploy` is effectively trusted with the privileges of `sportlens-api` and `sportlens-web`.** It controls the code that systemd runs as those accounts and may start the seed and backup and restart the services through sudo, so that code can read `/etc/sportlens/api.env` (including the operator key when set) and the data directory. It cannot become root: the sudoers file is exact-match (`!setenv`, `use_pty`, no wildcards) and the units have `NoNewPrivileges` and empty capability sets. The operator key therefore protects against the public, not against the deploy account. Details: runbook section 0 ("Trust model").
