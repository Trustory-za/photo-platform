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
3. **`npm ci` runs lifecycle scripts** (no `--ignore-scripts`), as specified. A malicious
   transitive install script would run as `sportlens-deploy` with network access. The lockfile pins
   integrity hashes; consider `--ignore-scripts` if no dependency needs a postinstall step.
4. **Frontend `images.remotePatterns`** allows `photos.olympusbot.cloud`. The web unit blocks all
   non-loopback egress (`IPAddressDeny=any`), so remote images would fail there. Fine for the demo; flag
   it if a page ever relies on it.
5. **Node tarball provenance.** The sha256 is pinned in `versions.env`, but the `SHASUMS256.txt`
   GPG signature was not verified.
6. **`pip download` for sdists.** The wheel audit confirms sdist availability through the PyPI JSON
   API and hashes the bytes; it deliberately does not run `pip download --no-binary` because that
   executes the project's build backend to read metadata.
7. **Backup restore-test source of truth.** It compares event counts with the live API (the
   deploy user cannot read `data/`). A change of photo state after the backup shows up as a mismatch.
8. **Host firewall, Oracle idle reclamation thresholds, A1 capacity, Caddy package source** are
   listed in runbook section 9.
