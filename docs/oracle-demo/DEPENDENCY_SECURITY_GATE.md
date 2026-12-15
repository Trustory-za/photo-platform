# Dependency security gate: backend (Pillow 13.0.0)

Date: 2026-12-14. Branch `feature/oracle-demo-experiences`, base `bafc306`. Python 3.11.15 venv. `pip-audit` was run from a separate tool venv, never installed into `./venv`.

## Result
`pillow==12.2.0` was the only vulnerable package in `requirements.txt`: pip-audit printed **67 rows = 55 unique advisory IDs** (some IDs repeat), all with fix version **13.0.0**. `pillow==13.0.0` is the newest stable release on the registry (`pip index versions pillow`: 13.0.0, 12.3.0, 12.2.0, ...). With it, the audit of `requirements.txt` and of `requirements-dev.txt` reports "No known vulnerabilities found", and 234/234 tests pass with no code change.

## Before / after
| Command | Before (pillow 12.2.0) | After (pillow 13.0.0) |
|---|---|---|
| `pip-audit -r requirements.txt --no-deps --disable-pip` | 67 rows / 55 IDs, 1 package (pillow), fix 13.0.0 | none |
| `pip-audit -r requirements.txt` (resolves deps) | 67 rows / 55 IDs, 1 package, fix 13.0.0 | none |
| `pip-audit -r requirements-dev.txt` (dev only: pytest, httpx) | not run | none |
| `pip-audit --path ./venv/lib/python3.11/site-packages` | not run | 17 unique IDs in 7 packages, **none in pillow** (see Remaining items) |

## Advisory IDs cleared by the upgrade (pillow 12.2.0, fixed in 13.0.0)
- **CVE-2026-** (22): 112390 112391 112393 112395 112399 112400 112401 112404 112406 112891 112892 112893 112894 112895 112897 112899 112900 128066 128067 96638 96640 96778
- **GHSA** (1): GHSA-78g4-xqwv-q3g8
- **PYSEC-2026-** (32): 2253 2254 2255 2256 2257 3451 3452 3453 3454 3493 3494 3495 3496 4326 4327 4328 4329 4330 4331 4332 4333 4334 4335 4336 4337 4338 4339 4340 4341 4342 4343 4363

## Upgrade rationale
- 13.0.0 is the lowest (and newest stable) version that clears every ID; no newer stable exists.
- `Requires-Python >=3.11` (PyPI metadata), which matches our 3.11 venv and Ubuntu 24.04's 3.12.
- Pillow is only used for the watermark/preview/seed pipeline (`watermark.py`, `process_image.py`, `scripts/seed_demo.py`); the demo app serves already-rendered JPEGs. Image parsing of untrusted uploads is not part of the demo, but the pin is bumped regardless so the Oracle build is audit-clean.

## aarch64 wheel evidence (downloaded only; NOT run on ARM hardware)
Command (tags Pillow actually publishes; `manylinux_2_28`/`2_27` are needed, the plain `manylinux2014`/`2_17` tags alone returned "from versions: none"):
```
./venv/bin/pip download --no-deps --only-binary=:all: --platform manylinux_2_28_aarch64 \
  --platform manylinux_2_27_aarch64 --platform manylinux2014_aarch64 --platform manylinux_2_17_aarch64 \
  --python-version 3.11 --implementation cp --abi cp311 -d <fresh tmp dir> pillow==13.0.0
```
| Python | Real file found |
|---|---|
| 3.11 | `pillow-13.0.0-cp311-cp311-manylinux_2_27_aarch64.manylinux_2_28_aarch64.whl` |
| 3.12 (Ubuntu 24.04 default) | `pillow-13.0.0-cp312-cp312-manylinux_2_27_aarch64.manylinux_2_28_aarch64.whl` |

Both exist on PyPI (musllinux aarch64 wheels also exist). Whether they import and render correctly on a real aarch64 VM is **UNVERIFIED**. Pillow on 3.12 was not exercised either; the test suite and end-to-end run below used Python 3.11 on x86_64.

## Tests
`./venv/bin/python -m pytest -q`: **234 passed** (baseline 234), 3 warnings (pyftpdlib `asyncore`/`asynchat` deprecation). Subset selected with `-k "watermark or seed or preview or atomic or ingest or symlink"`: **82 passed** (covers watermark text, synthetic seed, preview naming, atomic no-overwrite ingest, symlink guards). No Pillow-13 incompatibility was found, so no code was changed.

## End-to-end proof (synthetic data, throwaway directory)
Fresh `mktemp -d` directory (deleted afterwards); `scripts/seed_demo.py --data-dir <tmp>` created 9 photos in each of 3 tenants (`pro-sportlens`, `school-sportlens`, `government-media-archive`). `uvicorn demo_app:app --host 127.0.0.1 --port 8110` was started in the background with `DEMO_DATA_DIR=<tmp>`, queried with a Python script using urllib, stopped by its own PID, and the port was confirmed closed. Results (all PASS):
- `/health` 200 `{"status":"ok"}`; `/ready` 200 `{"status":"ready"}`; `/demo/tenants` lists the 3 tenants.
- Per tenant: `/home` 200, `/events` 200 (3 events), one event 200, `/search?q=a` 200 (7 results), one photo 200.
- Per tenant preview: 200, `Content-Type: image/jpeg`, bytes start with `FF D8 FF`, Pillow opens it, size 1600x1067 (long edge <= 1920).
- Watermark check: the preview is compared with an un-watermarked render of the stored original resized to the same size. Fraction of pixels with luminance difference > 40: 0.0012 / 0.0006 / 0.0034 for the three tenants, versus 0.00000 for a control that differs only by resampling filter. This proves the preview contains overlaid content absent from the original (consistent with the thin 50 % white tiled text); it does not prove the text reads "© The Sport Collective" or its position. The 0.0003 threshold was chosen after a first run with a too-strict guess (0.002) failed on thin text; the control makes the check meaningful.
- Isolation and visibility: unknown tenant 404; non-existent photo preview 404; id beyond the tenant's range 404; the same photo id in another tenant returns that tenant's own, different record; all 3 private (unpublished) photos 404 on preview; the do-not-publish photo (government-media-archive, id 7) 404 on detail, preview and history and is absent from search.
- Cleanup: server stopped by PID (not by pattern), temp directories removed by exact path.

## Remaining items
1. **Installed venv has stale, unpinned transitive packages** (found by `pip-audit --path` on `./venv`; none in `requirements.txt`, and a fresh resolve of `requirements.txt` audits clean, so a clean Oracle install should pick fixed versions, but see item 2):
   - anyio 4.13.0: PYSEC-2026-4024, PYSEC-2026-4025 (fix 4.14.2)
   - certifi 2026.5.20: PYSEC-2026-4320 (fix 2026.10.18)
   - python-multipart 0.0.30: PYSEC-2026-3040 (fix 0.0.31); installed but not imported by this repo
   - starlette 1.2.1: PYSEC-2026-248 (fix 1.3.0), PYSEC-2026-249 (fix 1.3.1); pulled in by fastapi 0.136.3
   - urllib3 2.7.0: PYSEC-2026-4175, PYSEC-2026-4176, PYSEC-2026-4177 (fix 2.8.0); pulled in by requests
   - pip 24.0 (venv tooling): PYSEC-2026-196, 1795, 1796, 2875, 2876, 3721 (fix up to 26.2)
   - setuptools 79.0.1 (venv tooling): PYSEC-2026-3447 (fix 83.0.0), GHSA-xmj3-9gf7-h52w (fix 84.1.0)
   These were deliberately **not** upgraded in this gate (no forced upgrades; independent review checked the cap: fastapi 0.136.3 requires `starlette>=0.46.0` with no upper cap, and a fresh dry-run resolve of `requirements.txt` on Python 3.11 yields starlette 1.10.0, anyio 4.16.0, urllib3 2.8.0 and certifi 2026.11.20, all above the fix versions, so `pip-audit -r requirements.txt` reports none. That result depends on what PyPI serves on build day because transitive packages are unpinned. Required before the Oracle build: a reviewed hash-pinned lock/constraints file, audited, and a freshly built venv with current pip/setuptools. The existing local `./venv` stays vulnerable and must not be reused). Not a blocker for the Pillow merge, but starlette is the framework serving the demo, so decide before exposing it.
2. Transitive dependencies are unpinned, so builds are not reproducible. Recommend a constraints/lock file generated after the transitive bumps above.
3. aarch64 and Python 3.12 runtime behaviour is **UNVERIFIED** (wheels exist; nothing executed). `pyftpdlib` imports `asyncore`, removed in Python 3.12; production FTP only, not the demo.
4. `requirements-dev.txt` (pytest, httpx): clean.

## Merge recommendation
The Pillow pin change should merge: it clears all 67 reported rows, needs no code change, and passes the full suite plus a live end-to-end run. Item 1 (starlette/urllib3/anyio/certifi in the existing venv) is a separate follow-up that should be resolved or consciously accepted before the Oracle build.


## Independent review notes (2026-12-14)
- Minor: Pillow `DecompressionBombError` is not caught in `_apply_watermark` (unchanged by the upgrade; the demo ingests no untrusted uploads). Handle before any real upload path.
- Minor: a tracked junk file under frontend `app/` (name ending `.tsx"}`) broke Tailwind's glob detection; left in place; the `source(none)` workaround was verified not to drop classes.

## Update 2026-12-15
- The "transitive dependencies are unpinned" item (point 2 above) is **resolved** by the hash-pinned `requirements.lock` (starlette 1.10.0, anyio 4.16.0, urllib3 2.8.0, certifi 2026.11.20, plus build and dev locks). See `docs/oracle-demo/LOCKFILE_AUDIT.md` for the audit of the locks.
- The old `./venv` (Python 3.11, unpinned transitives) described in this gate **must not be reused** for the deployment; releases build a fresh Python 3.12 venv from the locks (`deploy.sh build`).
- Still open: aarch64 / Python 3.12 *execution* is unproven until the VM acceptance tests (runbook section 6) pass.
