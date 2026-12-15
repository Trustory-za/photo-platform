> Naming superseded 2026-12-15: accounts/paths in this manifest (demo, demo-deploy, /srv/demo) are replaced by sportlens-api/sportlens-web/sportlens-deploy and /srv/sportlens; see DEPLOYMENT_RUNBOOK.md appendix. Everything else unchanged.

# Oracle Always Free Deployment Manifest — SportLens Demos (revision 2, remediated)

Status: **PROPOSAL ONLY. NOTHING HAS BEEN CREATED OR EXECUTED.** Every step needs Charlé's separate approval (§15).
Date: 2026-12-14 · Home region (screenshot-verified by Charlé): South Africa Central (Johannesburg) `af-johannesburg-1` · Compartment `photography-demos` (tenancy `charlelombard`) · Account: non-upgraded Free Tier.
Code candidate: backend `feature/oracle-demo-experiences` @ `b603ea6a174660ccf78141fb7316dcc9c0bfa9ad` (last code commit; later commits are docs-only); frontend `feature/oracle-demo-experiences` @ `0fb14e4b6c2c196e8781e53dc74fab3001c6f099` (pinned after remediation; not merged to `dev`/`main`). Revision-2 SHAs superseded by the dependency gate: backend `bafc3066c887685bdc57d85f3988b4aeaaeba4d0`, frontend `07d43d89514f8223c734fb065e949c9d9fa01e90`. Revision 1 SHAs (superseded, blocked): backend `6d4aca8acbbf4f7263b81a48bcd1a9b27b26133c`, frontend `22823831631ebac63e41f5b919ef24013b2932ed`.

Legend: **[VERIFY]** = must be re-checked on live Oracle screens (Limits, Quotas and Usage; final creation screen) before use. I have no live Oracle access. Official sources to check against:
- https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm
- https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier.htm
- https://docs.oracle.com/en-us/iaas/Content/Identity/Tasks/managingregions.htm
- https://docs.oracle.com/en-us/iaas/Content/Identity/Concepts/commonpolicies.htm
- https://docs.oracle.com/en-us/iaas/Content/Network/Tasks/quickstartnetworking.htm
- https://docs.oracle.com/en-us/iaas/Content/Network/Concepts/securitylists.htm

## 0. Corrections in this revision
Revision 1 wrongly assumed a 4 OCPU / 24 GB A1 allowance; the current Always Free A1 allowance is **2 OCPUs / 12 GB RAM total**. IAM/OCI-API-key provisioning for Hephaestus is removed from the initial path. See §1, §5, §7.

## 1. Resources (exactly these, nothing else)
| # | Resource | Proposed spec | Basis |
|---|---|---|---|
| 1 | Compute instance | `VM.Standard.A1.Flex`, **2 OCPU / 12 GB RAM**, aarch64 (Oracle Linux 9 or Ubuntu 24.04) | Equals the **entire** Always Free A1 allowance (2 OCPU / 12 GB) [VERIFY on Limits, Quotas and Usage] |
| 2 | Boot volume | **50 GB** | Within the Always Free block-volume total (documented 200 GB incl. boot volumes) [VERIFY remaining tenancy-wide allowance live before creating] |
| 3 | VCN + components, created **manually** | 1 VCN `10.20.0.0/16`; 1 public subnet `10.20.1.0/24`; 1 Internet Gateway; 1 route table (`0.0.0.0/0` → IGW); 1 NSG (preferred) or the subnet's security list | Primitive list (exact) — VCN, subnet, internet gateway, route table, NSG/security list, DHCP options. Outbound data transfer allowance documented as 10 TB/month [VERIFY] |
| 4 | Public IP | 1 **ephemeral** public IPv4 on the VM's VNIC | Reserved IP not used |
| — | NOT used | NAT gateway, service gateway, load balancer, reserved public IP, DNS zone/records, Autonomous DB, Object Storage, extra block volumes, boot-volume backups, micro VMs, Vault/KMS, Bastion service, VPN/FastConnect | any of these may be non-free or out of scope |

Build the VCN components one by one in the Console. **Do NOT use the "Create VCN with Internet Connectivity" wizard**: it can add NAT and service gateways and extra subnets.

**This VM consumes the whole A1 allowance. No parallel A1 rebuild is possible inside the allowance.** A rebuild is *cold*: terminate, then recreate; Johannesburg A1 capacity may be unavailable at that moment, so a rebuild can be delayed with no workaround inside Free Tier. Johannesburg is verified as home region (screenshot); **A1 capacity is unverified until the final creation screen**.
Capacity budget (50 GB boot): OS+runtimes ≈ 12 GB, app+build ≈ 2 GB, demo data < 1 GB, 30+ GB headroom.
Eligibility rule: create a resource only if the final Console screen shows the Always Free-eligible label; abort otherwise. If A1 capacity is unavailable: stop and report; no paid shape, no other region, no upgrade without approval.

## 2. Software and ARM64
- Python 3.11+ venv from `requirements.txt`; aarch64 wheel evidence in `docs/oracle-demo/ARM64_DEPENDENCY_REVIEW.md` (items marked UNVERIFIED stay unverified). `pyftpdlib` (source-only) and `watchdog` are not used by the demo app.
- Node.js 22 LTS aarch64; Next.js 16.5.1 with `eslint-config-next` 16.5.1 (dependency security gate; lockfile includes linux-arm64 SWC and sharp binaries — see frontend `docs/oracle-demo/DEPENDENCY_SECURITY_GATE.md`); Pillow 13.0.0 (cp311/cp312 aarch64 wheel evidence in `ARM64_DEPENDENCY_REVIEW.md`). `npm ci` + `next build` on the VM, or build off-VM and ship artefacts (decision for review). `next build` needs outbound HTTPS to npm and Google Fonts.
- Fonts: install a TTF package (DejaVu) and confirm the watermark font lookup finds it (else a tested but weaker default font is used).
- Reverse proxy: Caddy; TLS issued **only after** a hostname is approved. No DNS is performed by this plan.
- **ARM64 execution remains UNPROVEN** until the acceptance tests in §11 pass on the VM. All current test evidence is x86_64.

## 3. Network (default deny; prefer NSG)
Ingress on the NSG attached to the VM VNIC:
- TCP 22 from the **admin source CIDR — UNRESOLVED value, to be supplied by Charlé at the later network gate**. Never `0.0.0.0/0`. Until supplied, no ingress rule is created.
- TCP 80/443: **closed** until separate public-release approval (then from `0.0.0.0/0` for 80/443 only).
- No other ingress. Backend `127.0.0.1:8110` and frontend `127.0.0.1:3110` bind loopback only; Caddy proxies to them.
Egress: Oracle's default security list/NSG typically includes an **allow-all egress rule. That rule must be reviewed and replaced** (not left in place) if we claim restricted egress. Proposed egress: TCP 443 and 80 (OS/npm/PyPI/ACME), UDP/TCP 53 (DNS), UDP 123 (NTP). If the default allow-all egress is left, the manifest and report must say egress is **unrestricted**.
No NAT gateway, service gateway, load balancer, DNS, reserved public IP. Host firewall mirrors the above. Remove/avoid the default security-list ingress rules that allow wide SSH/ICMP if present.

## 4. Process supervision, health and readiness
systemd units (OS user `demo`, no sudo, `NoNewPrivileges`, `ProtectSystem=strict`, `ReadWritePaths=/srv/demo/data`, `PrivateTmp`, `MemoryMax`):
- `sportlens-demo-api.service`: `uvicorn demo_app:app --host 127.0.0.1 --port 8110`; `EnvironmentFile=/etc/sportlens-demo/api.env` (root:demo 0640; `DEMO_DATA_DIR=/srv/demo/data` — a real directory, **no symlinks** beneath it: the app refuses symlinked tenant/media/DB paths —, `DEMO_CORS_ORIGINS` (never `*`; app refuses it), optional `DEMO_OPERATOR_KEY` generated on the VM, never in Git/chat).
- `sportlens-demo-web.service`: `next start -H 127.0.0.1 -p 3110`; `DEMO_API_URL=http://127.0.0.1:8110`; `NEXT_PUBLIC_DEMO_API_URL=<valid https URL, required at build time>` (inlined by `next build`; `DEMO_ALLOW_LOCAL=1` only for tunnel testing, loopback only).
- Caddy. `Restart=on-failure`.
**Monitoring (changed):** `GET /health` is liveness only. The monitor must call **`GET /ready`** (API) — it verifies all three tenant databases open read-only with the required schema and returns 200 `{"status":"ready"}` or 503 `{"status":"unavailable"}` with no data — plus a 200 check on the three landing routes. Timer every 5 min, results to journal; a 503 on `/ready` is an incident (restore per §6). No paid monitoring.
Seed on first deploy: `python scripts/seed_demo.py --data-dir /srv/demo/data` (synthetic, idempotent). No production DB, uploads, Paystack, FTP or `.env` is ever copied.

## 5. Access and identity (revised — no OCI IAM identity or API key in the initial path)
- **Charlé creates all infrastructure manually in the OCI Console** after each approval, using her own session. Hephaestus never receives owner credentials, MFA codes, recovery codes or an OCI API key. **The `hephaestus-demo-deployer` OCI user, its group, API key and broad policies are removed from the initial path.**
- After the VM exists, Hephaestus deploys by **SSH only**: key pair generated on the VPS under `/home/trusty/.config/oci-demo/` (0700/0600, passphrase-protected); **only the public key** is installed on the VM. Login is to a restricted non-owner OS account `demo-deploy` (no root login, password auth disabled, no general sudo) whose sudoers allows only narrowly scoped service control, e.g. `systemctl restart|status sportlens-demo-api sportlens-demo-web` and `journalctl -u sportlens-demo-*`, and write access limited to `/srv/demo/app` and `/srv/demo/data`. Package installs/OS changes are done by Charlé or under a separately approved maintenance step.
- Key lifecycle: generated on VPS; private key never in chat/Git/Obsidian/Library; rotate every 90 days or at project end; revoke by removing the public key from `authorized_keys` and deleting the private key.

### Appendix A (OPTIONAL — NOT part of the initial deployment; needs its own separate approval)
Only if OCI API automation is later approved: create it in the correct **identity domain**, using identity-domain-qualified syntax (`Allow group '<IdentityDomain>'/'<GroupName>' to …`), compartment-scoped to `photography-demos`, and narrower than "manage family" where possible (e.g. read/inspect instances and VNICs, `use` — not `manage` — on pre-created instance and NSG, no create/delete of networking, no volume or tenancy permissions, nothing on billing, users, groups, policies, domains, DNS, vault, object or database, no other compartment). Exact verbs to be taken from the commonpolicies page above [VERIFY]. API key stays on the VPS only.

## 6. Backup and restore (Oracle is never the sole copy)
Code: Git is the master. Demo data is regenerable from `seed_demo.py` (deterministic); operator state changes are demo-only. Nightly `sqlite3 .backup` of each tenant DB + tar of `media/` to `/srv/demo/backup`; weekly pull to the existing VPS (VPS → VM pull using a restricted key; the VM is never given VPS credentials). Restore test: restore into a temp dir, start the API on a scratch loopback port, check `/ready` = 200 and per-tenant event counts against the seed. Must pass once before any public approval. No boot-volume backups (allowance [VERIFY]).

## 7. Redeploy / delete (disposable)
- Redeploy: `git fetch` + checkout the approved SHAs → `pip install -r requirements.txt` → `npm ci && npm run build` → `systemctl restart` → §11 tests. This does not need a second A1 VM.
- **Cold rebuild only:** because the VM uses the full A1 allowance, there is no blue/green; rebuilding a *terminated* VM depends on A1 capacity in Johannesburg at that time.
- Teardown order (done by Charlé in the Console): remove public ingress rules → stop services → terminate instance **with** boot volume deletion → delete NSG/security list, subnet, route table, internet gateway, VCN. Verify with a resource search in `photography-demos` (zero items) and Cost Analysis (zero).

## 8. Provisioning order (each step needs separate approval first; all by Charlé in the Console)
1. Check Limits, Quotas and Usage for remaining A1 (needs 2 OCPU/12 GB) and block volume (needs 50 GB). 2. Create VCN components manually (no wizard). 3. NSG with no ingress; later add SSH from the supplied admin CIDR. 4. A1 VM with the **public** SSH key (final screen must show Always Free-eligible). 5. Install runtimes, deploy via SSH, seed, run tests through an SSH tunnel. 6. (Separate approval) open 80/443, hostname/DNS, TLS. 7. (Separate approval) publish.

## 9. Idle reclamation
Oracle may reclaim idle Always Free compute (documented 7-day utilisation thresholds [VERIFY]). Response: do not game utilisation; keep Git + seed + backups so the VM is disposable; monitor instance state weekly; on reclamation do a **cold rebuild** (§7), accepting capacity risk. Never hold sole copies on the VM. No upgrade to Pay As You Go without Charlé's decision.

## 10. Cost-risk review
Account stays non-upgraded; budgets are alerts only. No paid dependency: no NAT, service gateway, LB, DB, object storage, DNS, Vault. Create nothing whose Console screen is not labelled Always Free-eligible; re-verify trial/credit and eligibility wording [VERIFY]. Domain/DNS cost is outside this plan and unapproved. Egress allowance (10 TB/month [VERIFY]) far exceeds demo traffic.

## 11. Acceptance tests and rollback evidence (on the VM, through an SSH tunnel first)
1. Backend `pytest -q` and frontend `npm test` pass on aarch64 (**the ARM64 proof**). 2. `/health` 200 and **`/ready` 200**; three landing routes 200; CTA text/href exact; forbidden-phrase scan. 3. Per tenant: events, search, preview 200; cross-tenant id/slug/search/preview 404; private/do-not-publish 404 incl. direct preview URL; no original/download/purchase routes; JSON never contains `original_path`. 4. `ss -tlnp`: only 22 (admin CIDR) external, 80/443 only after approval; 8110/3110 loopback. 5. Backup→restore test. 6. Negative: replace a tenant DB with a symlink on a scratch copy → app refuses/`/ready` 503. Rollback = §7 or checkout previous SHA + restart.

## 12. Items still unverified (need live Oracle screens)
Remaining tenancy-wide A1 (2 OCPU/12 GB) and block-volume (200 GB) allowance on Limits, Quotas and Usage; Johannesburg A1 capacity; aarch64 image availability; default security-list contents (egress rule, SSH/ICMP rules); exact outbound transfer allowance wording; idle-reclamation thresholds; exact policy verbs/syntax for Appendix A; ARM wheels marked UNVERIFIED; Next.js build memory on 12 GB.

## 13. Boundaries confirmed
No Oracle resource, identity, credential, key, network, VM, storage, database, DNS record or public URL has been created. No production data, services, ports, Nginx, Paystack, FTP or environment variables were touched. Nothing is merged to `dev` or `main`.

## 14. Hermes review checklist
Verify §1 allowance on live Limits page; confirm manual-console path; confirm admin CIDR source (still unresolved); confirm hostname plan; confirm the pinned SHAs.

## 15. Approval gates (Charlé, separately for each)
Console resource creation (each of VCN components / NSG / VM) · SSH public-key installation · seeding on VM · SSH ingress with the admin CIDR · opening 80/443 · hostname/DNS/TLS · public URL · any real photograph · any OCI API automation (Appendix A) · any upgrade.
