"""demo_store.py — per-tenant SQLite store for the read-only demo backend.

Physical isolation: every tenant gets its own SQLite file at
``<DEMO_DATA_DIR>/<tenant>/demo.db`` and its own media dir at
``<DEMO_DATA_DIR>/<tenant>/media/``. There is no shared table and no tenant
column. A tenant slug is only ever used to build a path after it has been
validated against the demo_tenants allow-list.

Visibility: non-operators may only see photos where
``publication_state = 'published' AND do_not_publish = 0``. That rule lives in
ONE helper (``_vis``) which every read path uses.

This module deliberately imports neither ``database`` nor ``api``.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import demo_tenants
from event_slugs import build_event_slug_map

REPO_DIR = Path(__file__).resolve().parent
_FORBIDDEN_DB_NAMES = ("photos.db", "photo_platform.db")

PUBLICATION_STATES = ("private", "published")
_SEARCH_LIMIT = 200
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Keyword prefixes understood by ingest.
_PREFIXES = {
    "person:": "people",
    "team:": "team",
    "dept:": "department",
    "rights:": "rights_holder",
    "usage:": "usage_terms",
    "release:": "release_status",
}

# Actions that may be shown in the public (sanitised) history.
_PUBLIC_AUDIT_ACTIONS = (
    "ingested", "metadata_reviewed", "rights_cleared", "published", "unpublished",
)

# Fixed column whitelist for free-text search (never user supplied).
_SEARCH_COLUMNS = (
    "caption", "team", "headline", "location", "department", "keywords",
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS photos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    content_sha256 TEXT NOT NULL UNIQUE,
    original_path TEXT NOT NULL,
    preview_path TEXT NOT NULL,
    headline TEXT NOT NULL,
    event_slug TEXT NOT NULL DEFAULT '',
    event_date TEXT,
    location TEXT,
    caption TEXT,
    photographer TEXT,
    keywords TEXT NOT NULL DEFAULT '',
    people TEXT NOT NULL DEFAULT '[]',
    team TEXT,
    department TEXT,
    rights_holder TEXT,
    usage_terms TEXT,
    release_status TEXT,
    publication_state TEXT NOT NULL DEFAULT 'private'
        CHECK (publication_state IN ('private', 'published')),
    do_not_publish INTEGER NOT NULL DEFAULT 0 CHECK (do_not_publish IN (0, 1)),
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_photos_event_slug ON photos(event_slug);
CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    photo_id INTEGER NOT NULL REFERENCES photos(id),
    action TEXT NOT NULL,
    actor_role TEXT NOT NULL,
    at TEXT NOT NULL,
    note TEXT
);
CREATE INDEX IF NOT EXISTS idx_audit_photo ON audit_events(photo_id);
"""


class DemoConfigError(RuntimeError):
    """Raised when DEMO_DATA_DIR is missing or unsafe."""


# ── Paths ────────────────────────────────────────────────────────────

def data_root(data_dir=None) -> Path:
    """Resolve and validate the demo data root. Never creates anything."""
    raw = str(data_dir) if data_dir is not None else os.environ.get("DEMO_DATA_DIR", "")
    if not raw.strip():
        raise DemoConfigError("DEMO_DATA_DIR is required")
    root = Path(raw).expanduser().resolve()
    uploads = (REPO_DIR / "uploads").resolve()
    if root == uploads or uploads in root.parents:
        raise DemoConfigError("DEMO_DATA_DIR must not be inside uploads/")
    if root == REPO_DIR:
        raise DemoConfigError("DEMO_DATA_DIR must not be the application directory")
    for name in _FORBIDDEN_DB_NAMES:
        if (root / name).exists():
            raise DemoConfigError("DEMO_DATA_DIR must not hold a production database")
    return root


def _tenant_dir(tenant: str, data_dir=None) -> Path:
    cfg = demo_tenants.require_tenant(tenant)  # KeyError before any fs access
    return data_root(data_dir) / cfg.slug


def tenant_media_dir(tenant: str, data_dir=None) -> Path:
    return _tenant_dir(tenant, data_dir) / "media"


def init_tenant(tenant: str, data_dir=None) -> Path:
    """Create the tenant directory and schema (idempotent). Returns db path."""
    tdir = _tenant_dir(tenant, data_dir)
    (tdir / "media").mkdir(parents=True, exist_ok=True)
    db_path = tdir / "demo.db"
    with closing(sqlite3.connect(db_path)) as con:
        con.executescript(_SCHEMA)
        con.commit()
    return db_path


def _connect(tenant: str, data_dir=None) -> sqlite3.Connection:
    db_path = init_tenant(tenant, data_dir)
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    return con


# ── Visibility (single source of truth) ──────────────────────────────

def _vis(operator: bool) -> str:
    """SQL condition for photo visibility. Used by EVERY read path."""
    if operator:
        return "1 = 1"
    return "(publication_state = 'published' AND do_not_publish = 0)"


# ── Serialisation ────────────────────────────────────────────────────

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _split_keywords(text: str) -> list[str]:
    return [k.strip() for k in (text or "").split(",") if k.strip()]


def _public_photo(tenant: str, row: sqlite3.Row, operator: bool = False) -> dict:
    out = {
        "id": row["id"],
        "tenant": tenant,
        "caption": row["caption"],
        "event_headline": row["headline"],
        "event_slug": row["event_slug"],
        "event_date": row["event_date"],
        "location": row["location"],
        "people": json.loads(row["people"] or "[]"),
        "team": row["team"],
        "department": row["department"],
        "rights_holder": row["rights_holder"],
        "usage_terms": row["usage_terms"],
        "release_status": row["release_status"],
        "photographer": row["photographer"],
        "keywords": _split_keywords(row["keywords"]),
        "publication_state": row["publication_state"],
        "preview_url": f"/demo/{tenant}/photos/{row['id']}/preview",
    }
    if operator:
        out["do_not_publish"] = bool(row["do_not_publish"])
        out["operator_preview_url"] = f"/demo/{tenant}/operator/photos/{row['id']}/preview"
    return out


# ── Ingest ───────────────────────────────────────────────────────────

def _as_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    return [str(value).strip()] if str(value).strip() else []


def _first(value) -> str | None:
    items = _as_list(value)
    return items[0] if items else None


def _read_city(result: dict) -> str | None:
    """IPTC city is not part of the pipeline's standard field list, so read it
    straight from the (untouched) original file."""
    city = _first((result.get("iptc") or {}).get("city"))
    if city:
        return city
    try:
        from iptcinfo3 import IPTCInfo

        info = IPTCInfo(str(result["original_path"]), force=True)
        raw = info["city"]
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="replace")
        return (str(raw).strip() or None) if raw else None
    except Exception:
        return None


def _iso_date(raw: str | None) -> str | None:
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) < 8:
        return None
    iso = f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
    try:
        datetime.strptime(iso, "%Y-%m-%d")
    except ValueError:
        return None
    return iso


def _reslug(con: sqlite3.Connection) -> None:
    headlines = [r[0] for r in con.execute("SELECT DISTINCT headline FROM photos")]
    slug_map = build_event_slug_map(headlines)
    for headline, slug in slug_map.items():
        con.execute("UPDATE photos SET event_slug = ? WHERE headline = ?", (slug, headline))


def _add_audit(con, photo_id, action, actor_role, note=None) -> None:
    con.execute(
        "INSERT INTO audit_events (photo_id, action, actor_role, at, note) VALUES (?,?,?,?,?)",
        (photo_id, action, actor_role, _now(), note),
    )


def ingest_from_pipeline_result(tenant: str, result: dict, *, data_dir=None,
                                actor_role: str = "Archive operator") -> int:
    """Store the result of process_image.process_image. Photos start private.

    Returns the photo id; an already-ingested content hash returns the
    existing id without creating anything.
    """
    if not result or not result.get("success"):
        raise ValueError("pipeline result is not successful")
    iptc = result.get("iptc") or {}

    people: list[str] = []
    fields: dict[str, str | None] = {v: None for v in _PREFIXES.values() if v != "people"}
    plain: list[str] = []
    for kw in _as_list(iptc.get("keywords")):
        lowered = kw.lower()
        for prefix, field in _PREFIXES.items():
            if lowered.startswith(prefix):
                value = kw[len(prefix):].strip()
                if not value:
                    break
                if field == "people":
                    people.append(value)
                elif fields[field] is None:
                    fields[field] = value
                break
        else:
            plain.append(kw)

    headline = (result.get("headline") or _first(iptc.get("headline")) or "Unknown Event").strip()

    with closing(_connect(tenant, data_dir)) as con:
        existing = con.execute(
            "SELECT id FROM photos WHERE content_sha256 = ?", (result["content_sha256"],)
        ).fetchone()
        if existing:
            return existing["id"]
        with con:
            cur = con.execute(
                """INSERT INTO photos (content_sha256, original_path, preview_path, headline,
                       event_date, location, caption, photographer, keywords, people, team,
                       department, rights_holder, usage_terms, release_status, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    result["content_sha256"],
                    str(result["original_path"]),
                    str(result["preview_path"]),
                    headline,
                    _iso_date(result.get("date_created")),
                    _read_city(result),
                    _first(iptc.get("caption/abstract")),
                    result.get("photographer") or _first(iptc.get("by-line")),
                    ", ".join(plain),
                    json.dumps(people),
                    fields["team"],
                    fields["department"],
                    fields["rights_holder"],
                    fields["usage_terms"],
                    fields["release_status"],
                    _now(),
                ),
            )
            photo_id = cur.lastrowid
            _reslug(con)
            _add_audit(con, photo_id, "ingested", actor_role)
        return photo_id


# ── Reads ────────────────────────────────────────────────────────────

def _event_summary(row: sqlite3.Row) -> dict:
    return {
        "slug": row["event_slug"],
        "headline": row["headline"],
        "date": row["event_date"],
        "location": row["location"],
        "photo_count": row["n"],
        "cover_photo_id": row["cover_id"],
    }


_EVENT_SELECT = """
    SELECT event_slug, headline, MIN(event_date) AS event_date, MIN(location) AS location,
           COUNT(*) AS n, MIN(id) AS cover_id
    FROM photos WHERE {vis} {extra}
    GROUP BY event_slug, headline
    ORDER BY MIN(event_date) DESC, headline
"""


def list_events(tenant: str, operator: bool = False, *, data_dir=None) -> list[dict]:
    with closing(_connect(tenant, data_dir)) as con:
        rows = con.execute(_EVENT_SELECT.format(vis=_vis(operator), extra="")).fetchall()
    out = []
    for r in rows:
        ev = _event_summary(r)
        ev["cover_preview_url"] = f"/demo/{tenant}/photos/{ev['cover_photo_id']}/preview"
        out.append(ev)
    return out


def stats(tenant: str, operator: bool = False, *, data_dir=None) -> dict:
    with closing(_connect(tenant, data_dir)) as con:
        row = con.execute(
            f"SELECT COUNT(*) AS photos, COUNT(DISTINCT event_slug) AS events FROM photos WHERE {_vis(operator)}"
        ).fetchone()
    return {"events": row["events"], "photos": row["photos"]}


def get_event(tenant: str, slug: str, operator: bool = False, *, data_dir=None) -> dict | None:
    with closing(_connect(tenant, data_dir)) as con:
        ev = con.execute(
            _EVENT_SELECT.format(vis=_vis(operator), extra="AND event_slug = ?"), (slug,)
        ).fetchone()
        if ev is None:
            return None
        rows = con.execute(
            f"SELECT * FROM photos WHERE {_vis(operator)} AND event_slug = ? ORDER BY id", (slug,)
        ).fetchall()
    event = _event_summary(ev)
    event["cover_preview_url"] = f"/demo/{tenant}/photos/{event['cover_photo_id']}/preview"
    return {"event": event, "photos": [_public_photo(tenant, r, operator) for r in rows]}


def _like(term: str) -> str:
    esc = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{esc}%"


def search(tenant: str, q: str | None = None, team: str | None = None,
           event: str | None = None, date_from: str | None = None,
           date_to: str | None = None, operator: bool = False, *, data_dir=None) -> list[dict]:
    for label, value in (("date_from", date_from), ("date_to", date_to)):
        if value and not _ISO_DATE_RE.match(value):
            raise ValueError(f"{label} must be YYYY-MM-DD")

    where = [_vis(operator)]
    params: list = []
    terms = (q or "").strip()[:200].split()[:8]
    for term in terms:
        clause = " OR ".join(f"{col} LIKE ? ESCAPE '\\'" for col in _SEARCH_COLUMNS)
        # people is a JSON list: match its elements, not the JSON punctuation.
        clause += (
            " OR EXISTS (SELECT 1 FROM json_each(photos.people) "
            "WHERE json_each.value LIKE ? ESCAPE '\\')"
        )
        where.append(f"({clause})")
        params.extend([_like(term)] * (len(_SEARCH_COLUMNS) + 1))
    if team:
        where.append("team = ? COLLATE NOCASE")
        params.append(team.strip())
    if event:
        where.append("(event_slug = ? OR headline = ? COLLATE NOCASE)")
        params.extend([event.strip(), event.strip()])
    if date_from:
        where.append("event_date >= ?")
        params.append(date_from)
    if date_to:
        where.append("event_date <= ?")
        params.append(date_to)

    sql = (
        "SELECT * FROM photos WHERE " + " AND ".join(where)
        + " ORDER BY event_date DESC, id LIMIT ?"
    )
    params.append(_SEARCH_LIMIT)
    with closing(_connect(tenant, data_dir)) as con:
        rows = con.execute(sql, params).fetchall()
    return [_public_photo(tenant, r, operator) for r in rows]


_ID_RE = re.compile(r"^[0-9]{1,18}$")


def _coerce_id(photo_id) -> int | None:
    """Strict photo id parsing: plain ASCII digits only (no signs, spaces,
    underscores, unicode digits) and within SQLite's integer range."""
    if isinstance(photo_id, bool):
        return None
    if isinstance(photo_id, int):
        return photo_id if 0 < photo_id < 2**62 else None
    if isinstance(photo_id, str) and _ID_RE.match(photo_id):
        return int(photo_id)
    return None


def get_photo(tenant: str, photo_id, operator: bool = False, *, data_dir=None) -> dict | None:
    pid = _coerce_id(photo_id)
    with closing(_connect(tenant, data_dir)) as con:
        if pid is None:
            return None
        row = con.execute(
            f"SELECT * FROM photos WHERE id = ? AND {_vis(operator)}", (pid,)
        ).fetchone()
    return _public_photo(tenant, row, operator) if row else None


def get_preview_file(tenant: str, photo_id, operator: bool = False, *, data_dir=None) -> Path | None:
    """Path of the watermarked preview, only if visible and inside the tenant
    media dir. Originals are never returned by any function here."""
    pid = _coerce_id(photo_id)
    if pid is None:
        return None
    media = tenant_media_dir(tenant, data_dir).resolve()
    with closing(_connect(tenant, data_dir)) as con:
        row = con.execute(
            f"SELECT preview_path FROM photos WHERE id = ? AND {_vis(operator)}", (pid,)
        ).fetchone()
    if row is None:
        return None
    path = Path(row["preview_path"]).resolve()
    if media not in path.parents or not path.is_file():
        return None
    return path


def list_operator_photos(tenant: str, *, data_dir=None) -> list[dict]:
    with closing(_connect(tenant, data_dir)) as con:
        rows = con.execute(f"SELECT * FROM photos WHERE {_vis(True)} ORDER BY id").fetchall()
    return [_public_photo(tenant, r, True) for r in rows]


# ── Audit / state ────────────────────────────────────────────────────

def list_audit(tenant: str, photo_id, operator: bool = False, *, data_dir=None) -> list[dict] | None:
    """Audit trail for a photo; None if the photo is not visible to the caller.

    Public callers get only action/at/actor_role, and only for lifecycle
    actions (do-not-publish toggles are internal)."""
    pid = _coerce_id(photo_id)
    if pid is None:
        return None
    with closing(_connect(tenant, data_dir)) as con:
        row = con.execute(
            f"SELECT id FROM photos WHERE id = ? AND {_vis(operator)}", (pid,)
        ).fetchone()
        if row is None:
            return None
        rows = con.execute(
            "SELECT action, at, actor_role, note FROM audit_events WHERE photo_id = ? ORDER BY id",
            (pid,),
        ).fetchall()
    out = []
    for r in rows:
        if operator:
            out.append({"action": r["action"], "at": r["at"], "actor_role": r["actor_role"], "note": r["note"]})
        elif r["action"] in _PUBLIC_AUDIT_ACTIONS:
            out.append({"action": r["action"], "at": r["at"], "actor_role": r["actor_role"]})
    return out


def set_state(tenant: str, photo_id, publication_state: str | None,
              do_not_publish: bool | None, actor_role: str, *, data_dir=None,
              note: str | None = None) -> bool:
    """Change publication state / do-not-publish flag; records audit events.
    Returns False if the photo does not exist in this tenant."""
    if publication_state is not None and publication_state not in PUBLICATION_STATES:
        raise ValueError("invalid publication_state")
    pid = _coerce_id(photo_id)
    with closing(_connect(tenant, data_dir)) as con:
        if pid is None:
            return False
        row = con.execute("SELECT * FROM photos WHERE id = ?", (pid,)).fetchone()
        if row is None:
            return False
        with con:
            if publication_state is not None and publication_state != row["publication_state"]:
                con.execute("UPDATE photos SET publication_state = ? WHERE id = ?", (publication_state, pid))
                _add_audit(con, pid, "published" if publication_state == "published" else "unpublished",
                           actor_role, note)
            if do_not_publish is not None and int(bool(do_not_publish)) != row["do_not_publish"]:
                flag = int(bool(do_not_publish))
                con.execute("UPDATE photos SET do_not_publish = ? WHERE id = ?", (flag, pid))
                _add_audit(con, pid, "do_not_publish_set" if flag else "do_not_publish_cleared",
                           actor_role, note)
    return True


def photo_id_by_hash(tenant: str, content_sha256: str, *, data_dir=None) -> int | None:
    with closing(_connect(tenant, data_dir)) as con:
        row = con.execute(
            "SELECT id FROM photos WHERE content_sha256 = ?", (content_sha256,)
        ).fetchone()
    return row["id"] if row else None


def add_audit_event(tenant: str, photo_id, action: str, actor_role: str,
                    note: str | None = None, *, data_dir=None) -> bool:
    """Append a (synthetic or real) audit event. False if the photo is unknown."""
    pid = _coerce_id(photo_id)
    with closing(_connect(tenant, data_dir)) as con:
        if pid is None or con.execute("SELECT 1 FROM photos WHERE id = ?", (pid,)).fetchone() is None:
            return False
        with con:
            _add_audit(con, pid, action, actor_role, note)
    return True
