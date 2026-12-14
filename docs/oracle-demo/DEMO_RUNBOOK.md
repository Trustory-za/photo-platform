# Demo runbook (local only)

This backend serves **synthetic** data and is intended to be run **locally** (loopback) or on a demo VM behind your own access controls. Do not point it at production data, do not expose it publicly without review, and do not use the production `uploads/` or any `photos.db`.

## 1. Seed
```
cd /home/trusty/projects/photo-platform
export DEMO_DATA_DIR=/tmp/demo_data       # anywhere outside uploads/ and the repo root
./venv/bin/python scripts/seed_demo.py     # or: --data-dir /tmp/demo_data
```
- Generates abstract Pillow images (no photographs, no real people), embeds IPTC, runs them through the real `process_image.process_image` with each tenant's watermark text, and stores them in per-tenant SQLite files.
- Idempotent: re-running reports `created=0` (SHA-256 dedup).
- Needs a system TTF font for a proper watermark; see `ARM64_DEPENDENCY_REVIEW.md`. Pillow is pinned at 13.0.0 (security gate: `DEPENDENCY_SECURITY_GATE.md`); run `pip install -r requirements.txt` so the old 12.2.0 is not kept.
- The repo's `.gitignore` ignores `demo_data/` if you place the data inside the checkout; `uploads/` and the repo root itself are refused.

## 2. Run
```
DEMO_DATA_DIR=/tmp/demo_data \
DEMO_CORS_ORIGINS=http://localhost:3000 \
./venv/bin/uvicorn demo_app:app --host 127.0.0.1 --port 8110
```
Optional operator mode: add `DEMO_OPERATOR_KEY=<some long random value>` and send it as `X-Operator-Key`.

### Health vs readiness
- `GET /health` -> `{"status":"ok"}`: the process is up (liveness; use for restart decisions).
- `GET /ready` -> `200 {"status":"ready"}` only when all three tenants have a safe, readable, correctly-shaped database and media dir; otherwise `503 {"status":"unavailable"}` with no detail. Use it as the load-balancer / deploy gate and after a restore. The failure reason is in the server log (`demo_app` logger, WARNING; tenant slug and cause, never paths), e.g. `journalctl -u <unit> | grep "not ready"`.
- A symlinked tenant dir, media dir, `demo.db` or `-wal`/`-shm`/`-journal` makes the app refuse to start and `/ready` return 503; fix the data tree (copy real files; `DEMO_DATA_DIR` itself may be a symlink).

### Requirements to keep in mind
- **Data is relocatable.** The databases store file basenames only, so `$DEMO_DATA_DIR` can be copied (`cp -a`/`rsync`/restore from backup) to another path or host and served by pointing `DEMO_DATA_DIR` at the copy; nothing needs rewriting. Preview files must live directly in `<tenant>/media/`. Databases seeded by an older build (absolute paths) must be re-seeded.
- **`NEXT_PUBLIC_DEMO_API_URL` must be set for production frontend builds** (`next build` with `NODE_ENV=production`), and must be `https://`. The frontend refuses to build/run without it. For a local production build/start against `http://127.0.0.1:8110` set `DEMO_ALLOW_LOCAL=1` (see the frontend `docs/oracle-demo/FRONTEND_NOTES.md`).
- `DEMO_CORS_ORIGINS` must list exact origins; `*` makes the backend refuse to start. Operator mode (`DEMO_OPERATOR_KEY`) is for `curl` on the server only.

## 3. Try it
```
curl -s localhost:8110/demo/tenants
curl -s localhost:8110/demo/pro-sportlens/home
curl -s 'localhost:8110/demo/school-sportlens/search?q=cricket&team=U15A%20Cricket'
curl -s -H "X-Operator-Key: $DEMO_OPERATOR_KEY" localhost:8110/demo/school-sportlens/operator/photos
```

## 4. Reset
Stop the server and delete `$DEMO_DATA_DIR`, then re-seed.

## 5. Tests
`./venv/bin/python -m pytest -q` (demo tests seed into temp dirs and never touch production data).
