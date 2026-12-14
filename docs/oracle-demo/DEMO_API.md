# Demo API contract (`demo_app.py`)

Read-only, multi-tenant, synthetic-data backend. Separate FastAPI app from the production `api.py`; it never imports `api`, `database`, `ftp_server`, `watcher` or `requests`. All people, teams, schools, departments and organisations in the data are **fictional** (learners in `school-sportlens` included).

Tenants (fixed allow-list): `pro-sportlens`, `school-sportlens`, `government-media-archive`. An unknown tenant is a 404 before any filesystem access.

## Environment
| Variable | Meaning |
|---|---|
| `DEMO_DATA_DIR` | Required. Holds `<tenant>/demo.db` and `<tenant>/media/`. Must not be inside `uploads/`, the repo directory, or a directory containing `photos.db` / `photo_platform.db`. The app refuses to start (and returns a generic 503) otherwise. |
| `DEMO_OPERATOR_KEY` | Optional. Operator routes exist only when non-empty; otherwise they return 404. |
| `DEMO_CORS_ORIGINS` | Comma-separated origins, default `http://localhost:3000`. GET only, no credentials. **Must never be `*`** (nor contain a `*`): the app refuses to start (`DemoConfigError`) if it does, both at import and at startup. |

## Data layout and relocatability
Each tenant has `<DEMO_DATA_DIR>/<tenant>/demo.db` and `<tenant>/media/`. The database stores **file basenames only** (`original_path`, `preview_path` columns hold e.g. `preview_x__abc.jpg`, never a directory). The media directory is rebuilt from `DEMO_DATA_DIR` on every read, so the whole data directory can be copied or moved (backup, restore, new VM) without rewriting rows. A name containing `/`, `\`, `..` or NUL, or one that resolves (e.g. through a symlink) outside `<tenant>/media/`, is treated as a missing file (404). The ingest step (`demo_store.ingest_from_pipeline_result`) converts the pipeline's absolute paths to basenames and moves the preview directly into `<tenant>/media/`.

**Preview identity and atomic ingest.** `content_sha256` is normalised (strip + lowercase) and must then fully match `[0-9a-f]{64}`, otherwise ingest raises `ValueError` before anything is touched. The stored preview name is `<full sha256>_<basename>`. Ingest holds a `BEGIN IMMEDIATE` write transaction, copies the preview to a temp name in the media dir, publishes it with `os.link` (which never overwrites), inserts the row and commits. If the destination already exists it is reused only when its SHA-256 equals the incoming file's (identical bytes); different bytes, a symlink or a non-regular file raise `DemoIngestError` and the existing file is left untouched. Any failure (including a failed commit) rolls the DB back and removes only the file this call placed; the pipeline's source file is removed only after a successful commit. The media directory must therefore support hard links.

**Symlinks are refused.** `DEMO_DATA_DIR` is canonicalised once (a symlinked `DEMO_DATA_DIR` pointing at a real directory is allowed; everything is then resolved beneath the canonical target). Beneath it, the tenant directory, `media/`, `demo.db` and its `-wal`/`-shm`/`-journal` siblings must not be symlinks and must resolve inside the root, otherwise `demo_store` raises `DemoConfigError` (startup and seeder fail; request-time access returns a generic 503 and creates nothing). A symlinked preview file is a 404.

Reads never write: tenant databases and directories are created once at startup (and by the seeder), public/operator reads open SQLite with `mode=ro`, and a missing tenant database returns a generic 503 instead of being created. Only the operator state change opens a writable connection.

## Visibility rule
Non-operators see a photo only if `publication_state = 'published' AND do_not_publish = 0`. It is enforced in one SQL helper used by events, event counts/covers, event photos, search, photo, preview, history and stats. An invisible photo (private, do-not-publish, or an id from another tenant) returns a 404 whose body is identical to a nonexistent id: `{"detail":"Not found"}`.

## Public routes (GET)
| Route | Response |
|---|---|
| `/health` | `{"status":"ok"}` — liveness only; touches no data and says nothing about the databases |
| `/ready` | Readiness. For each of the three tenants: tenant dir, `media/` dir and `demo.db` exist, pass the symlink/root guards, open read-only, and have `photos` and `audit_events` with every required column (incl. `publication_state`, `do_not_publish`). `200 {"status":"ready"}` or `503 {"status":"unavailable"}`; `Cache-Control: no-store`. The body never contains counts, data or paths; the reason (tenant slug + what is missing, no paths) is logged server-side only. Read-only: creates and writes nothing. |
| `/demo/tenants` | `{"tenants":[{slug,name,segment,tagline,accent,enabled_fields}]}` |
| `/demo/{tenant}/home` | `{tenant, profile, stats:{events,photos}, photographers:[string], events:[Event]}` (`photographers` = distinct photographers of visible photos) |
| `/demo/{tenant}/events` | `{tenant, events:[Event]}` |
| `/demo/{tenant}/events/{slug}` | `{event: Event, photos:[PublicPhoto]}` |
| `/demo/{tenant}/search?q&team&event&date_from&date_to&photographer` | `{tenant, count, results:[PublicPhoto]}` (max 200) |
| `/demo/{tenant}/photos/{id}` | `PublicPhoto` |
| `/demo/{tenant}/photos/{id}/preview` | watermarked `image/jpeg`; `Cache-Control: no-cache` (clients must revalidate; `ETag`/`Last-Modified` are sent); `X-Robots-Tag: noindex, nofollow` |
| `/demo/{tenant}/photos/{id}/history` | `{photo_id, history:[{action,at,actor_role}]}` (lifecycle actions only) |

`Event` = `{slug, headline, date, location, photo_count, cover_photo_id, cover_preview_url}` (counts and covers use visible photos only; `location` is null for tenants that do not enable it).

**Caching:** every JSON response, including errors, carries `Cache-Control: no-store`. Previews use `no-cache`, so a do-not-publish toggle takes effect on the very next request (an old `ETag` cannot resurrect a hidden preview: it returns 404). The operator preview is `no-store`.

**Event slugs** are computed per request from the headlines visible to the caller (published, not do-not-publish) using `event_slugs.build_event_slug_map`. A hidden event therefore never influences a public slug; operator reads compute slugs over all headlines, so a slug seen by an operator can differ from the public one only when a hidden headline collides with a visible one. The `events.event_slug` column is legacy and unused.

Search: `q` is whitespace-split; every term must match (case-insensitive substring) one of caption, people, team, event headline, location, department or keywords. `team` and `photographer` are exact case-insensitive matches, `event` matches slug or headline, `date_from`/`date_to` are `YYYY-MM-DD` (otherwise 422). `%`, `_` and `\` are matched literally; all SQL is parameterised.

**Tenant field governance:** a tenant's `enabled_fields` (see `/demo/tenants`) decide which of `people, team, department, rights_holder, usage_terms, release_status, location` are returned and searchable. A field that is not enabled is returned as `null` (`[]` for `people`), is not searched by `q`, and a `team` filter on a tenant without `team` is ignored. The response key set never changes.

### PublicPhoto
Exactly these fields: `id, tenant, caption, event_headline, event_slug, event_date, location, people, team, department, rights_holder, usage_terms, release_status, photographer, keywords, publication_state, preview_url` (`preview_url` is relative: `/demo/{tenant}/photos/{id}/preview`). Never exposed: `original_path`, `preview_path`, `content_sha256`, on-disk filenames, full IPTC, the data directory.

## Operator routes (need `DEMO_OPERATOR_KEY`)
Header `X-Operator-Key` (constant-time comparison). Consistent for **every** operator route (including POST with an invalid body or unknown photo): key unset on the server => **404**; key set and header missing/wrong => **401**. Operator access is scoped to the tenant in the URL.

**Operator access is curl / server-side only.** No browser UI sends the key, the CORS policy allows `GET` only with no credentials and no custom headers, and `DEMO_CORS_ORIGINS` must never be `*` (startup refuses it). Do not put the key in any `NEXT_PUBLIC_*` variable or client bundle.

| Route | Notes |
|---|---|
| `GET /demo/{tenant}/operator/photos` | All photos incl. private/do-not-publish; adds `do_not_publish`, `operator_preview_url`. |
| `GET /demo/{tenant}/operator/photos/{id}/preview` | Preview of any photo in the tenant; `Cache-Control: no-store`. |
| `POST /demo/{tenant}/operator/photos/{id}/state` | Body `{"publication_state":"private"|"published","do_not_publish":bool}`; writes audit events (actor role `Operator`); returns the operator photo. |

## Not present by design
No payment, purchase, basket, download, upload or original-serving route; no docs/openapi endpoints. Verified by `tests/test_demo_app.py`.
