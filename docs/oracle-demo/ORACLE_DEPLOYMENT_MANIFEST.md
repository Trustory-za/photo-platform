# Oracle Always Free Deployment Manifest — SportLens Demos

Status: **PROPOSAL ONLY. NOTHING HAS BEEN CREATED OR EXECUTED.** Every step below needs Charlé's separate approval (see §15).
Date: 2026-12-14 · Region `af-johannesburg-1` · Compartment `photography-demos` (tenancy `charlelombard`) · Account: non-upgraded Free Tier.
Code candidate: backend `feature/oracle-demo-experiences` (HEAD = the commit containing this file's parent; see handoff report for exact SHA), frontend `feature/oracle-demo-experiences` @ `22823831631ebac63e41f5b919ef24013b2932ed`. Backend 181 tests, frontend 55 tests pass on x86_64 only; ARM64 execution is unproven until VM tests (§11).

Legend: **[VERIFY]** = figure taken from Oracle's published Always Free documentation as I know it; it MUST be re-checked against the live console/limits page by Hermes/Charlé before use. I have no live Oracle access and have not verified any of these on screen.

## 1. Resources (exactly these, nothing else)
| # | Resource | Proposed spec | Always Free basis [VERIFY] |
|---|---|---|---|
| 1 | Compute instance | `VM.Standard.A1.Flex`, **2 OCPU / 12 GB RAM**, Oracle Linux 9 or Ubuntu 24.04 aarch64 | Tenancy allowance 4 OCPU / 24 GB total for A1; use half so a rebuild never needs capacity beyond allowance |
| 2 | Boot volume | **50 GB** (console minimum is ~47 GB) | Total Always Free block storage 200 GB incl. boot volumes |
| 3 | VCN | 1 VCN `10.20.0.0/16`, 1 public subnet `10.20.1.0/24`, Internet Gateway, route table, 1 security list or NSG | Networking is free |
| 4 | Reserved/ephemeral public IP | 1 ephemeral public IPv4 on the VM VNIC (no reserved IP, no LB) | Ephemeral IP is free; reserved only if confirmed free |
| — | NOT used | Load balancer, NAT gateway, Autonomous DB, Object Storage buckets, extra volumes, micro VMs, DNS zone, Vault/KMS | avoid any non-free path |

Media is tiny (~3 tenants × ~12 JPEG previews + originals ≈ well under 1 GB). Capacity budget on 50 GB boot: OS+runtimes ≈ 12 GB, app+node_modules+.next ≈ 2 GB, demo data < 1 GB, 30+ GB headroom. No extra block volume needed.
If A1 capacity is unavailable in Johannesburg: **stop and report**; do not switch to a paid shape or another region without approval. A fallback to one AMD micro (1 GB RAM) is NOT adequate for `next build`; build elsewhere and ship artefacts, only with separate approval.
Eligibility rule: create a resource only if the final console screen shows the "Always Free-eligible" label; abort otherwise.

## 2. Software and ARM64 compatibility
- Python 3.11+ venv: dependencies per `requirements.txt`; aarch64 wheel evidence in `docs/oracle-demo/ARM64_DEPENDENCY_REVIEW.md` (Pillow, pydantic-core, uvicorn etc. verified there; items marked UNVERIFIED stay unverified until tested on the VM). `pyftpdlib`/`watchdog` are NOT run in the demo.
- Node.js 22 LTS aarch64 (official tarball); Next.js 16.2.7 ships linux-arm64 SWC binaries (lockfile contains `@next/swc-linux-arm64-gnu`). `npm ci` + `next build` on the VM (needs outbound HTTPS to npm and Google Fonts at build, or pre-build elsewhere with `output: standalone` — decision for review).
- Fonts: install a TTF font package (DejaVu) and confirm `_find_best_font` locates it; otherwise watermark falls back to Pillow's default font (tested but visually weaker).
- Reverse proxy: Caddy (aarch64 binary in distro/GitHub release) — automatic TLS **only after** a hostname is approved; no DNS is performed by this plan.

## 3. Network (default deny)
Ingress (security list/NSG on the single subnet):
- TCP 22 from **Charlé-approved admin source CIDR only** (never 0.0.0.0/0). Preferred alternative: no public SSH; use OCI Bastion/Instance Console only if free [VERIFY].
- TCP 80 and 443 from 0.0.0.0/0 — **opened only at the public-deployment approval step**; until then, ports 80/443 stay closed and access is via SSH tunnel.
- No other ingress. Backend 127.0.0.1:8110 and frontend 127.0.0.1:3110 bind loopback only; Caddy proxies `/` → 3110 and `/api-demo/*` → 8110 (path rewrite so the browser uses a same-origin demo API).
Egress: allow 443 (package repos, npm, Let's Encrypt), 80 (repos), 53 (DNS), 123 (NTP); deny rest where practical.
Host firewall (`firewalld`/`ufw`) mirrors the above. OS image's default iptables rules reviewed.

## 4. Process supervision and health
Two systemd units (user `demo`, no sudo, `NoNewPrivileges`, `ProtectSystem=strict`, `ReadWritePaths=/srv/demo/data`, `PrivateTmp`, `MemoryMax`):
- `sportlens-demo-api.service`: `uvicorn demo_app:app --host 127.0.0.1 --port 8110`, `EnvironmentFile=/etc/sportlens-demo/api.env` (root:demo 0640; holds `DEMO_DATA_DIR=/srv/demo/data`, `DEMO_CORS_ORIGINS` (never `*`; app refuses it), optional `DEMO_OPERATOR_KEY` — **generated on the VM, never in Git/chat**).
- `sportlens-demo-web.service`: `next start -H 127.0.0.1 -p 3110`, env `DEMO_API_URL=http://127.0.0.1:8110`, `NEXT_PUBLIC_DEMO_API_URL=<https URL, REQUIRED at build time; production guard fails without it>` (inlined at `next build`, so build after the public path/hostname is approved; for tunnel-only testing use `DEMO_ALLOW_LOCAL=1`). Demo data dir is relocatable (basename-only paths), or simply re-seed.
- Caddy service. `Restart=on-failure`.
Health: `GET /health` (API; returns no data), landing routes return 200; cron/systemd timer curl check every 5 min writing to journal; failed-check alert = journal + manual review (no paid monitoring).
Seed on first deploy: `python scripts/seed_demo.py --data-dir /srv/demo/data` (synthetic, idempotent). **No production DB, uploads, Paystack, FTP or `.env` from the VPS is ever copied.**

## 5. IAM (compartment-scoped; created only after approval, by Charlé in the console)
No API keys for Hephaestus are needed to *run* the demo; provisioning is done by Charlé in the console from this manifest. If Hephaestus provisioning is later approved, use:
- Group `photography-demos-deployers`; user `hephaestus-demo-deployer` (no console password, API-key-only, member of that group only; not in Administrators, no tenancy admin, no billing, no identity-domain admin).
- Policies in compartment `photography-demos` (statements, verify exact syntax in console [VERIFY]):
  - `Allow group photography-demos-deployers to manage instance-family in compartment photography-demos`
  - `Allow group photography-demos-deployers to manage virtual-network-family in compartment photography-demos`
  - `Allow group photography-demos-deployers to manage volume-family in compartment photography-demos`
  - `Allow group photography-demos-deployers to read app-catalog-listing in tenancy` (only if image lookup needs it)
  - `Allow group photography-demos-deployers to read compartments in tenancy`
  - **Explicitly absent:** `manage all-resources`, anything on `tenancy`, billing/usage/budgets, `manage users/groups/policies/domains`, object-family, database-family, dns, vault, other compartments.
- No dynamic group / instance principal is needed (VM makes no OCI API calls).
Credential lifecycle: API signing key and SSH key pairs are generated **on the VPS under `/home/trusty/.config/oci-demo/` with 0700/0600**, passphrase-protected for SSH; only the *public* halves are uploaded. Private keys never go to chat, Git, Obsidian or Library. Rotation every 90 days or at project end; revocation = delete key in console, delete local file, delete user. A tenancy-level kill switch: Charlé can disable the user at any time.

## 6. Backup and restore (Oracle is never the sole copy)
- Code: Git remote is the master.
- Demo data is regenerable from `seed_demo.py` (deterministic). Operator state changes (publication toggles) are demo-only; nightly `sqlite3 .backup` of each tenant DB + tar of `media/` to `/srv/demo/backup`, and a weekly pull to the existing VPS via `scp` with a restricted key (VPS → VM pull, VM never gets VPS credentials).
- Restore test: restore tarball into a temp dir, start API on a scratch port, compare `/demo/{tenant}/events` counts to the manifest in seed code. Must pass once before approval of public deployment.
- No boot-volume backups needed (within free allowance limits [VERIFY]).

## 7. Redeploy / delete (disposable by design)
- Redeploy: `git pull` both repos at the approved SHAs → `pip install -r requirements.txt` → `npm ci && npm run build` → `systemctl restart` → acceptance tests (§11).
- Full teardown, in order: remove public ingress rules → stop services → terminate instance **with** boot volume deletion → delete subnet, route table, security list/NSG, internet gateway, VCN → disable/delete deployer API key, user, group, policies. Verification: console resource search in `photography-demos` returns zero items; Cost Analysis shows 0.
- Rebuild from nothing is the same procedure from §8 on.

## 8. Provisioning order (each step needs approval first)
1. Approve + create IAM group/user/policies (if Hephaestus will provision). 2. Register public API/SSH keys. 3. VCN/subnet/IGW/security rules (22 from admin CIDR only). 4. A1 VM. 5. Install runtimes, deploy code, seed, tunnel-only tests. 6. (Separate approval) open 80/443, hostname/DNS, TLS. 7. (Separate approval) publish URL.

## 9. Idle reclamation
Oracle may reclaim idle Always Free compute (documented thresholds: 95th-percentile CPU, network and memory all below ~20% over 7 days — [VERIFY]). Response: a small systemd timer making a handful of demo-route requests is NOT enough to rely on and is not used to game limits; instead accept reclamation risk because the VM is disposable: keep git+seed+backup, monitor the instance state weekly, and on reclamation run the §7 redeploy. Never keep sole copies on the VM. Do not upgrade to PAYG to avoid reclamation (needs Charlé's decision).

## 10. Cost-risk review
- Account stays non-upgraded; budgets are alert-only, not caps (as recorded in the Library handoff). A non-upgraded Free Tier account cannot silently bill but trial credits/expiry rules apply [VERIFY]. Create no resource whose console screen is not labelled Always Free-eligible.
- No paid dependency: no Oracle DB, LB, object storage, NAT, DNS, Vault. External: Let's Encrypt (free), npm/PyPI (free). Domain/DNS cost is outside this plan and unapproved.
- Egress allowance (10 TB/month [VERIFY]) is far above demo traffic.

## 11. Acceptance tests and rollback evidence (run on the VM, tunnel first)
1. `pytest -q` (126+ tests) and `npm test` pass on the VM (ARM proof).
2. Three landing routes 200; CTA text/href exact; no forbidden phrases (`grep` scan).
3. Per-tenant: events list, search, preview 200; cross-tenant id/slug/search/preview → 404; DNP/private → 404 (non-operator) incl. direct preview URL; no `original`/`download`/`purchase` routes; JSON never contains `original_path`.
4. `ss -tlnp` shows only 22 (admin CIDR), 80/443 (after approval) externally; 8110/3110 loopback.
5. Backup → restore test (§6). 6. Teardown dry-run on paper reviewed; actual teardown rehearsal after the first deploy.
Rollback = §7 teardown, or `git checkout` previous SHA + restart.

## 12. Items still unverified (need live Oracle screens)
Exact Always Free A1/boot-volume/egress limits and labels; Johannesburg A1 capacity; image availability (Oracle Linux 9 aarch64 vs Ubuntu 24.04); free availability of OCI Bastion; exact IAM policy verbs; idle-reclamation thresholds; Next.js build memory on 12 GB (expected fine); ARM wheels for items marked UNVERIFIED.

## 13. Boundaries confirmed
No Oracle resource, credential, key, network, VM, storage, database, DNS record or public URL has been created. No production data, services, ports, Nginx, Paystack, FTP or environment variables were touched.

## 14. Hermes review checklist
Verify §1 numbers on the Oracle limits page; confirm policy statements; confirm admin source CIDR; confirm hostname plan; confirm reviewed SHAs.

## 15. Approval gates (Charlé, separately for each)
IAM objects · key registration · VCN/subnet/rules · VM/volume · seeding on VM · opening 80/443 · hostname/DNS/TLS · public URL · any real photograph · any upgrade.
