# Hash-pinned lock files: generation and audit evidence

Date: 2026-12-15. Host: Mount Olympus VPS (x86_64). Target: Ubuntu 24.04 aarch64, CPython 3.12.

## Files (repo root)
| File | Built from | Purpose |
|---|---|---|
| `requirements.lock` | `requirements.txt` | Runtime closure (24 packages), every pin has sha256 hashes for ALL published artefacts (all platforms, including aarch64) |
| `requirements-dev.lock` | `requirements-dev.txt`, constrained by `requirements.lock` | pytest/httpx closure; used only in a throwaway test venv for ARM64 acceptance |
| `requirements-build.lock` | `pip`, `setuptools`, `wheel` | Pinned build tooling. Ubuntu 24.04 ships pip 24.0, which has known advisories; the deploy replaces it first. Needed so the sdist-only `pyftpdlib` builds with `--no-build-isolation` against PINNED setuptools/wheel |

Generated with (uv 0.11.2; the `--universal` form keeps pins identical across platforms):

    uv pip compile requirements.txt --generate-hashes --universal --python-version 3.12 --no-header -o requirements.lock
    uv pip compile requirements-dev.txt --constraint requirements.lock --generate-hashes --universal --python-version 3.12 --no-header -o requirements-dev.lock
    uv pip compile requirements-build.in --generate-hashes --universal --python-version 3.12 --no-header -o requirements-build.lock

Install (this is exactly what `deploy/oracle/deploy.sh build` does):

    python3.12 -m venv venv
    venv/bin/python -m pip install --require-hashes --only-binary=:all: -r requirements-build.lock
    venv/bin/python -m pip install --require-hashes --no-build-isolation --no-deps -r requirements.lock
    venv/bin/python -m pip check

## Transitive versions that replace the vulnerable ones in the old `./venv`
| Package | Old venv (unpinned) | Locked | Advisories in old version |
|---|---|---|---|
| starlette | 1.2.1 | **1.10.0** | PYSEC-2026-248, PYSEC-2026-249 |
| anyio | 4.13.0 | **4.16.0** | PYSEC-2026-4024, -4025 |
| urllib3 | 2.7.0 | **2.8.0** | PYSEC-2026-4175, -4176, -4177 |
| certifi | 2026.5.20 | **2026.11.20** | PYSEC-2026-4320 |
| pip (venv tooling) | 24.0 | **26.3.1** | six PYSEC-2026 IDs |
| setuptools | 79.0.1 | **84.2.1** | PYSEC-2026-3447, GHSA-xmj3-9gf7-h52w |
`python-multipart` is not imported by this repo and is not in the lock. The old `./venv` must not be reused for any deployment.

## Audit results (pip-audit 2.10.1, run 2026-12-15)
    pip-audit -r requirements.lock       --require-hashes --disable-pip   -> No known vulnerabilities found
    pip-audit -r requirements-dev.lock   --require-hashes --disable-pip   -> No known vulnerabilities found
    pip-audit -r requirements-build.lock --require-hashes --disable-pip   -> No known vulnerabilities found
    pip-audit --path <fresh venv built from the three locks>/lib/python3.12/site-packages -> No known vulnerabilities found

The fresh venv was built from the three locks with `--require-hashes` on CPython 3.12.3 (x86_64), `pip check` printed "No broken requirements found", and the full backend suite ran there:

    python -m pytest -q  ->  297 passed   (234 pre-existing tests + 63 deployment-package tests)

## Limits of this evidence
- pip-audit only reports advisories known to its database on the day it was run; re-run before every deployment (`pip-audit -r requirements.lock --require-hashes --disable-pip`).
- Tests ran on x86_64. aarch64 execution is NOT proven; see `ARM64_WHEEL_EVIDENCE.md` (artefact availability, not execution).
- The lock files must be regenerated and re-audited whenever `requirements*.txt` change; `tests/test_deploy_package.py` fails if a pin in `requirements*.txt` is missing from or differs in the lock.
