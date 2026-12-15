# ARM64 (aarch64) dependency review

Date: 2026-12-14. Versions are those pinned in `requirements.txt` (taken from `./venv/bin/pip freeze`, Python 3.11.15).

## Method
For each package:

```
./venv/bin/pip download --no-deps --only-binary=:all: --platform manylinux2014_aarch64 \
    [--platform manylinux_2_27_aarch64 --platform manylinux_2_28_aarch64  # Pillow 13 publishes these tags] \
    --python-version 3.11 -d <tmp dir> <pkg>==<ver>
```

Results below are what pip actually returned on this machine on 2026-12-14. Python 3.11 was tested for every package. For Pillow 13.0.0 only, the `cp312` aarch64 wheel was also downloaded (Ubuntu 24.04's default Python is 3.12); every other package on 3.12 is **UNVERIFIED**, and `pyftpdlib` (sdist only, imports `asyncore`, removed in Python 3.12) is a known risk on 3.12 (production FTP only, not the demo app). Wheels were downloaded only into a temp dir and were not installed or run on aarch64, so "wheel exists" does not mean "tested on ARM".

> **HISTORICAL (2026-12-14, Python 3.11): superseded by ARM64_WHEEL_EVIDENCE.md for the locked Python 3.12 set.**

| Package | Version | Result | Notes |
|---|---|---|---|
| fastapi | 0.136.3 | `py3-none-any` wheel | Pure Python. |
| starlette (transitive) | 1.2.1 | `py3-none-any` wheel | Pure Python. |
| anyio (transitive) | 4.13.0 | `py3-none-any` wheel | Pure Python. |
| uvicorn | 0.48.0 | `py3-none-any` wheel | Pure Python. Plain `uvicorn` only; the `[standard]` extras (uvloop, httptools) were NOT checked: **UNVERIFIED**. |
| pydantic | 2.13.4 | `py3-none-any` wheel | Pure Python. |
| pydantic-core (transitive) | 2.46.4 | `cp311 manylinux_2_17_aarch64 / manylinux2014_aarch64` wheel | Compiled; aarch64 wheel exists. |
| python-dotenv | 1.2.2 | `py3-none-any` wheel | Pure Python. |
| requests | 2.34.2 | `py3-none-any` wheel | Pure Python. Used only by production `api.py`, not by the demo app. |
| pillow | 13.0.0 | `cp311 manylinux_2_27_aarch64 / manylinux_2_28_aarch64` wheel (`pillow-13.0.0-cp311-cp311-manylinux_2_27_aarch64.manylinux_2_28_aarch64.whl`); also `cp312` (`pillow-13.0.0-cp312-cp312-manylinux_2_27_aarch64.manylinux_2_28_aarch64.whl`) | Compiled; bundles its own libjpeg etc. in the wheel. `Requires-Python >=3.11`. Bumped from 12.2.0 on 2026-12-14 to clear 67 pip-audit rows (55 unique IDs) (see `DEPENDENCY_SECURITY_GATE.md`). Downloaded only, not run on aarch64: **UNVERIFIED on real ARM hardware**. Needs a system font, see below. |
| iptcinfo3 | 2.3.0 | `py3-none-any` wheel | Pure Python. |
| pyftpdlib | 2.2.0 | **No wheel of any kind for the aarch64 query** (`from versions: none`) | Only an sdist (`pyftpdlib-2.2.0.tar.gz`) was available. It installs from source, so the VM needs `pip` + `setuptools` (and possibly a compiler: **UNVERIFIED**). Production FTP only; the demo app does not import it. |
| watchdog | 6.0.0 | `py3-none-manylinux2014_aarch64` wheel | aarch64 wheel exists. Production watcher only. |
| pytest / httpx (dev) | 9.1.1 / 0.28.1 | **UNVERIFIED** | Not queried; dev/test only. |

Not checked at all: other transitive pure-Python packages (h11, httpcore, idna, certifi, charset-normalizer, urllib3, click, typing-extensions, annotated-types, ...). They are expected to be pure Python or to have aarch64 wheels, but this is **UNVERIFIED**.

`python-multipart` is installed in the venv but no code in this repo imports it, so it is not pinned in `requirements.txt`.

### What the demo backend needs
`demo_app.py` needs: fastapi, uvicorn, pydantic (+ transitive), pillow and iptcinfo3 (the latter two for seeding/pipeline). It does NOT import requests, pyftpdlib, watchdog, database or api. All of these have aarch64-installable artifacts per the table above.

## Fonts (Pillow watermark)
`process_image._find_best_font` tries these paths in order and uses the first that exists:

1. `/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf`
2. `/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf`
3. `/usr/share/fonts/TTF/DejaVuSans-Bold.ttf`
4. `/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf`
5. `/usr/share/fonts/truetype/freefont/FreeSans.ttf`

Package to install on the VM:

- Debian/Ubuntu: `fonts-dejavu-core` (provides path 1/2). `fonts-liberation` or `fonts-freefont-ttf` also satisfy 4/5.
- Oracle Linux / RHEL family: the `dejavu-sans-fonts` package installs under a different directory that is **not** in the list above (believed to be `/usr/share/fonts/dejavu-sans-fonts/`; **UNVERIFIED** — not checked on a VM). Either symlink it to `/usr/share/fonts/truetype/dejavu/` or add the path to `candidate_paths`.

If no font is found, `_find_best_font` falls back to Pillow's built-in bitmap font (`ImageFont.load_default()`), so the pipeline and the seeder keep working. The watermark is then drawn at the built-in font's fixed small size, so it is much less prominent than intended. Both fallbacks are covered by `tests/test_demo_font_fallback.py`. Do not rely on the fallback for a real demo: install the font package.

## Security audit (2026-12-14)
`pip-audit -r requirements.txt` (full resolve and `--no-deps`) reports **No known vulnerabilities** with `pillow==13.0.0`; the previous pin `12.2.0` had 67 rows (55 unique IDs). Details, the installed-venv audit (stale unpinned transitive packages) and the end-to-end proof are in `DEPENDENCY_SECURITY_GATE.md`.

## Update 2026-12-15
- Hash-pinned lock files now exist in the repo root: `requirements.lock`, `requirements-dev.lock`, `requirements-build.lock` (generated for Python 3.12 with `uv pip compile --generate-hashes --universal`). The deployment package installs from them with `--require-hashes` (`deploy/oracle/deploy.sh build`).
- **Python 3.12 is the VM target** (Ubuntu 24.04 ships 3.12.x).
- Per-package aarch64 evidence is produced by `deploy/oracle/tools/aarch64_wheel_audit.py` and recorded in `ARM64_WHEEL_EVIDENCE.md`.
- The earlier claim that pyftpdlib imports `asyncore` (removed in Python 3.12) is **resolved** by the locked `pyasyncore` / `pyasynchat` backports, which are in `requirements.lock`. Status: tested on x86_64 Python 3.12, **aarch64 unproven** until the on-VM acceptance tests in `DEPLOYMENT_RUNBOOK.md` section 6 pass.
- pyftpdlib is sdist-only, so it is built with `--no-build-isolation` against the pinned setuptools/wheel from `requirements-build.lock`; no compiler is needed (pure Python).
