# Open questions for the parent / Charlé

No application source file was changed. Items below are things this package could not settle.

1. **RESOLVED on x86_64: `next start` with a pruned `node_modules`.** Tested in a scratch dir with
   the exact sequence `npm ci`, `npm run build`, `npm prune --omit=dev`, `chmod -R a-w`, `next start`
   (frontend `0fb14e4b`): `next.config.ts` loads and the three landing routes return 200. Still to be
   proven on ARM64 (runbook section 6).
2. **RESOLVED (no writable path needed for the demo): Next.js runtime writes.** On a read-only tree
   only the `next/image` optimiser tries to write `.next/cache/images`; the request still returns 200 and
   Next logs an `EACCES`. The demo pages use plain `<img>` tags (previews come straight from the API), and
   only the shop's `ImageWithFallback` uses `next/image`, so the web unit stays read-only. If a journal
   shows `EACCES`/`EROFS` on the VM, that is the optimiser being hit, not a demo failure.
3. **RESOLVED (npm): `npm ci --ignore-scripts`.** The build uses `--ignore-scripts`, a clean npm
   environment (empty user/global config, registry pinned to `https://registry.npmjs.org/`) and refuses
   a `package-lock.json` with any `resolved` URL outside that registry. Tested in a scratch copy of the
   frontend (`0fb14e4b`): `npm ci --ignore-scripts`, `npm run build` and `next start` all work with no
   `npm rebuild`; the only package with an install script is the dev-only `unrs-resolver`.
   **Still open (pip): `pyftpdlib` is sdist-only**, so its pure-Python `setup.py` runs as
   `sportlens-deploy` during `pip install` (hash-verified, pinned setuptools/wheel,
   `--no-build-isolation`). Building it with `pip wheel` first would still execute the same code, so it is
   left as an accepted, documented exposure. Not an ARM64 issue; production FTP only, not the demo.
4. **Frontend `images.remotePatterns`** allows `photos.olympusbot.cloud`. The web unit blocks all
   non-loopback egress (`IPAddressDeny=any`), so remote images would fail there. Fine for the demo; flag
   it if a page ever relies on it.
5. **Node tarball provenance.** The sha256 is pinned in `versions.env`, but the `SHASUMS256.txt`
   GPG signature was not verified.
6. **`pip download` for sdists.** The wheel audit confirms sdist availability through the PyPI JSON
   API and hashes the bytes; it deliberately does not run `pip download --no-binary` because that
   executes the project's build backend to read metadata.
7. **Backup restore-test source of truth.** It compares event counts with the live API (it does not
   read `data/` directly). A change of photo state after the backup shows up as a mismatch.
8. **Host firewall, Oracle idle reclamation thresholds, A1 capacity, Caddy package source** are
   listed in runbook section 9.
9. **Trust model (decision for Charlé).** `sportlens-deploy` controls the code that runs as
   `sportlens-api`/`sportlens-web`, so it is effectively trusted with those accounts (api.env incl. an
   operator key, data, backups). Splitting build and activation across two accounts would narrow this but
   needs a root-run activation step or an extra sudo rule; not done. See runbook section 0.
10. **Caddy admin socket.** `admin unix//run/caddy/admin.sock` is meant to make `systemctl reload caddy`
    work; `/run/caddy` ownership depends on the package chosen (runbook section 9). Unverified.
11. **Backup group.** Backups are group `sportlens-deploy` (setgid dir 2750). If the operator role is ever
    split from the deploy account, change the group, not the mode.
12. **ARM64 execution is unproven.** Everything here was tested on x86_64; runbook section 6 is the gate.
