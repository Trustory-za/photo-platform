# Demo API contract (`demo_app.py`)

Read-only, multi-tenant, synthetic-data backend. Separate FastAPI app from the production `api.py`; it never imports `api`, `database`, `ftp_server`, `watcher` or `requests`. All people, teams, schools, departments and organisations in the data are **fictional** (learners in `school-sportlens` included).

Tenants (fixed allow-list): `pro-sportlens`, `school-sportlens`, `government-media-archive`. An unknown tenant is a 404 before any filesystem access.

## Environment
| Variable | Meaning |
|---|---|
| `DEMO_DATA_DIR` | Required. Holds `<tenant>/demo.db` and `<tenant>/media/`. Must not be inside `uploads/`, the repo directory, or a directory containing `photos.db` / `photo_platform.db`. The app refuses to start (and returns a generic 503) otherwise. |
| `DEMO_OPERATOR_KEY` | Optional. Operator routes exist only when non-empty; otherwise they return 404. |
| `DEMO_CORS_ORIGINS` | Comma-separated origins, default `http://localhost:3000`. GET only, no credentials. |

## Visibility rule
Non-operators see a photo only if `publication_state = 'published' AND do_not_publish = 0`. It is enforced in one SQL helper used by events, event counts/covers, event photos, search, photo, preview, history and stats. An invisible photo (private, do-not-publish, or an id from another tenant) returns a 404 whose body is identical to a nonexistent id: `{"detail":"Not found"}`.

## Public routes (GET)
| Route | Response |
|---|---|
| `/health` | `{"status":"ok"}` |
| `/demo/tenants` | `{"tenants":[{slug,name,segment,tagline,accent,enabled_fields}]}` |
| `/demo/{tenant}/home` | `{tenant, profile, stats:{events,photos}, events:[Event]}` |
| `/demo/{tenant}/events` | `{tenant, events:[Event]}` |
| `/demo/{tenant}/events/{slug}` | `{event: Event, photos:[PublicPhoto]}` |
| `/demo/{tenant}/search?q&team&event&date_from&date_to` | `{tenant, count, results:[PublicPhoto]}` (max 200) |
| `/demo/{tenant}/photos/{id}` | `PublicPhoto` |
| `/demo/{tenant}/photos/{id}/preview` | watermarked `image/jpeg`; `Cache-Control: private, max-age=300`; `X-Robots-Tag: noindex, nofollow` |
| `/demo/{tenant}/photos/{id}/history` | `{photo_id, history:[{action,at,actor_role}]}` (lifecycle actions only) |

`Event` = `{slug, headline, date, location, photo_count, cover_photo_id, cover_preview_url}` (counts and covers use visible photos only).

Search: `q` is whitespace-split; every term must match (case-insensitive substring) one of caption, people, team, event headline, location, department or keywords. `team` is an exact case-insensitive match, `event` matches slug or headline, `date_from`/`date_to` are `YYYY-MM-DD` (otherwise 422). `%`, `_` and `\` are matched literally; all SQL is parameterised.

### PublicPhoto
Exactly these fields: `id, tenant, caption, event_headline, event_slug, event_date, location, people, team, department, rights_holder, usage_terms, release_status, photographer, keywords, publication_state, preview_url` (`preview_url` is relative: `/demo/{tenant}/photos/{id}/preview`). Never exposed: `original_path`, `preview_path`, `content_sha256`, on-disk filenames, full IPTC, the data directory.

## Operator routes (need `DEMO_OPERATOR_KEY`)
Header `X-Operator-Key` (constant-time comparison). Key unset on the server => 404. Missing/wrong key => 401. Operator access is scoped to the tenant in the URL.

| Route | Notes |
|---|---|
| `GET /demo/{tenant}/operator/photos` | All photos incl. private/do-not-publish; adds `do_not_publish`, `operator_preview_url`. |
| `GET /demo/{tenant}/operator/photos/{id}/preview` | Preview of any photo in the tenant; `Cache-Control: no-store`. |
| `POST /demo/{tenant}/operator/photos/{id}/state` | Body `{"publication_state":"private"|"published","do_not_publish":bool}`; writes audit events (actor role `Operator`); returns the operator photo. |

## Not present by design
No payment, purchase, basket, download, upload or original-serving route; no docs/openapi endpoints. Verified by `tests/test_demo_app.py`.
