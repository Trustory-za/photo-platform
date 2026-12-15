# deploy/oracle: SportLens demo VM deployment package

Preparation only. Nothing in here has been run against any server. Full instructions:
[`docs/oracle-demo/DEPLOYMENT_RUNBOOK.md`](../../docs/oracle-demo/DEPLOYMENT_RUNBOOK.md).

## Files

| Path | What it is |
|---|---|
| `bootstrap.sh` | Root, one-time. `--check` (read-only) / `--apply`. Accounts, dirs, Node, units, sudoers, env files. |
| `deploy.sh` | As `sportlens-deploy`. `fetch`, `build`, `activate`, `seed`, `rollback`, `list`, `prune`, `status`. |
| `healthcheck.sh` | Local acceptance probe (`--local`, `--external`). Also run every 5 min by a timer. |
| `backup.sh` | Daily sqlite `.backup` + media tar + checksums; `--restore-test`. |
| `proxy-enable.sh` | Public release only. Refuses to run without `/etc/sportlens/PUBLIC_RELEASE_APPROVED`. |
| `versions.env` | Pinned Node version + sha256 (arm64). |
| `systemd/` | api, web, seed, backup(+timer), health(+timer) units, sandboxed. |
| `sudoers/sportlens-deploy` | Exact-command sudo rules for the operator account. No shell. |
| `etc/*.env.example` | Templates for `/etc/sportlens/{api,web}.env` (no secrets). |
| `caddy/Caddyfile.template` | Reverse proxy template, inactive until public release. |
| `tools/aarch64_wheel_audit.py` | Proves each locked package has an aarch64 wheel (or hash-matching sdist). |
| `tests/e2e_sandbox.sh` | Full rehearsal as a normal user in a temp dir (not run by pytest). |
| `OPEN_QUESTIONS.md` | Things that need a decision or a real VM to settle. |

## Order of operations

1. Bootstrap (root): `./bootstrap.sh --check`, then `--apply`.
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
- `activate` rolls back automatically if the health check fails within 60 s.
- A `--tunnel-test` release is refused as soon as `/etc/sportlens/PUBLIC_RELEASE_APPROVED` exists.
- Operator mode (`DEMO_OPERATOR_KEY`) is off unless an admin sets a key on the VM.
- `sportlens-deploy` has no shell-capable sudo; see `sudoers/sportlens-deploy`.
