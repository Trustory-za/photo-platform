# Oracle Demo Experiences — Build Plan (2026-12-14)

Branch: `feature/oracle-demo-experiences` (both repos, from `dev`).
Baseline: backend `dev` 6b04d12312b3e2d40b7584242e9453d28f7c57bb (59 tests pass); frontend `dev` 1a826c3673b1fbac6d2793ff329fe57c4a17e43f.

## Reuse map
| Stage | Status | Plan |
|---|---|---|
| FTP ingest (`ftp_server.py`, `watcher.py`) | reusable as-is for production | Demo seeding calls the pipeline directly; demo app has NO FTP/watcher. |
| IPTC read (`process_image._extract_iptc`) | reusable as-is | Seed writes IPTC into synthetic JPEGs, pipeline reads them back. |
| Event key = IPTC Headline, slug helpers (`api.py`) | refactor required | Move slug helpers to `event_slugs.py`; `api.py` re-exports (tests unchanged). |
| SHA-256 dedup (`process_image`, `database`) | reusable | Pipeline unchanged; demo store has per-tenant unique hash index. |
| Watermark + preview (`process_image._apply_watermark`) | small refactor | Optional `watermark_text` arg, default unchanged. |
| DB (`database.py`, single global SQLite, no tenant/publication) | missing | New `demo_store.py`: one SQLite file per tenant (physical isolation) with publication_state / do_not_publish / segment fields. |
| API (`api.py`: Paystack, basket, downloads, `/photos` listing all) | not safe for demos | New `demo_app.py` (separate FastAPI app) mounting only read-only tenant routes. No payment, download or original routes exist in it. |
| Free-text search | refactor | Tenant-scoped search over structured fields, published-only for public. |
| Frontend | missing | Route groups; shared tenant config + components; 3 landing routes + `/demo/[tenant]`. |

## Gaps preventing demos
Institution/tenant concept, publication state, do-not-publish, structured name/team/date/department/rights fields, tenant isolation, synthetic media, read-only no-payment app, buyer-specific landing pages, ARM dependency inventory (requirements.txt lists only iptcinfo3).

## Architecture
```
demo_app.py (FastAPI, read-only)  ->  demo_store.py (per-tenant SQLite)  ->  process_image (IPTC+watermark)
  /demo/{tenant}/home | events | events/{slug} | search | photos/{id} | photos/{id}/preview | operator/*
Next.js: /pro-sportlens  /school-sportlens  /government-media-archive  /demo/[tenant]  /demo/[tenant]/events/[slug]  /demo/[tenant]/photos/[id]
```
Tenants: `pro-sportlens`, `school-sportlens`, `government-media-archive` (ids fixed in an allow-list; unknown tenant => 404).

## Tasks (TDD, small commits)
1. B1 `event_slugs.py` extraction (tests: existing 59 stay green).
2. B2 watermark_text param + test.
3. B3 `demo_tenants.py` registry + `demo_store.py` schema/query + isolation tests.
4. B4 `scripts/seed_demo.py` synthetic media + IPTC + pipeline ingest + test.
5. B5 `demo_app.py` routes + negative cross-tenant/DNP/original tests.
6. B6 `requirements.txt` completed + ARM inventory doc.
7. F1 route groups, tenant config, shared components, node tests.
8. F2 three landing pages; F3 demo pages; F4 lint/tsc/build.
9. Independent spec review, then code-quality/security review; fix; commit; push to origin feature branch only.
10. Oracle manifest (no provisioning); vault write-back.

## Test plan
pytest (existing + `tests/test_demo_*.py`), `node --test`, eslint, `tsc --noEmit`, `next build`, `git diff --check`, secret scan (gitleaks-style regex).
