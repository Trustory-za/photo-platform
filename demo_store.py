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

import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import demo_tenants
from event_slugs import build_event_slug_map

REPO_DIR = Path(__file__).resolve().parent
_FORBIDDEN_DB_NAMES = ("photos.db", "photo_platform.db")

PUBLICATION_STATES = ("private", "published")
_SEARCH_LIMIT = 200
_ISO_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")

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

# Metadata fields a tenant may switch on or off via demo_tenants.enabled_fields.
# A field that is not enabled for a tenant is neither returned nor searchable.
_GOVERNED_FIELDS = (
    "people", "team", "department", "rights_holder", "usage_terms",
    "release_status", "location",
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS photos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    content_sha256 TEXT NOT NULL UNIQUE,
    original_path TEXT NOT NULL,  -- basename only
    preview_path TEXT NOT NULL,   -- basename only, inside <tenant>/media/
    headline TEXT NOT NULL,
    event_slug TEXT NOT NULL DEFAULT '',  -- legacy/unused: slugs are computed at read time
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


class DemoIngestError(RuntimeError):
    """Raised when an ingest would overwrite or alias different content."""


_SHA256_RE = re.compile(r"[0-9a-f]{64}")


def _norm_sha(value) -> str:
    """Normalise (strip + lowercase) and strictly validate a SHA-256 hex digest.
    Raises ValueError for anything else; called before any filesystem/DB use."""
    if not isinstance(value, str):
        raise ValueError("content_sha256 must be a string")
    sha = value.strip().lower()
    if not _SHA256_RE.fullmatch(sha):
        raise ValueError("content_sha256 must be 64 lowercase hex characters")
    return sha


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


def _reject_symlinks(root: Path, path: Path) -> None:
    """Fail closed unless ``path`` is beneath the canonical ``root`` and no
    existing component between them is a symlink. Never creates anything."""
    try:
        rel = path.relative_to(root)
    except ValueError:
        raise DemoConfigError("path is outside the demo data directory") from None
    cur = root
    for part in rel.parts:
        cur = cur / part
        try:
            mode = os.lstat(cur).st_mode
        except FileNotFoundError:
            return  # nothing beneath a missing component exists
        except OSError:
            raise DemoConfigError("demo data path is not accessible") from None
        if stat.S_ISLNK(mode):
            raise DemoConfigError("symbolic links are not allowed in the demo data tree")
    real = Path(os.path.realpath(path))
    if real != root and root not in real.parents:
        raise DemoConfigError("path resolves outside the demo data directory")


def _guarded(tenant: str, data_dir, *parts: str) -> Path:
    """<root>/<tenant>/<parts...>, with symlink/containment checks on the
    tenant directory and every part. ``root`` is canonical (see data_root)."""
    cfg = demo_tenants.require_tenant(tenant)  # KeyError before any fs access
    root = data_root(data_dir)
    path = root / cfg.slug
    _reject_symlinks(root, path)
    for part in parts:
        path = path / part
    if parts:
        _reject_symlinks(root, path)
    return path


_DB_SIBLINGS = ("-wal", "-shm", "-journal")


def _tenant_dir(tenant: str, data_dir=None) -> Path:
    return _guarded(tenant, data_dir)


def tenant_media_dir(tenant: str, data_dir=None) -> Path:
    return _guarded(tenant, data_dir, "media")


def init_tenant(tenant: str, data_dir=None) -> Path:
    """Create the tenant directory and schema (idempotent). Returns db path.

    All symlink/containment checks run BEFORE anything is created."""
    tdir = _tenant_dir(tenant, data_dir)
    media = tenant_media_dir(tenant, data_dir)
    db_path = _db_path(tenant, data_dir)
    media.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path)) as con:
        con.executescript(_SCHEMA)
        con.commit()
    return db_path


def _db_path(tenant: str, data_dir=None) -> Path:
    path = _guarded(tenant, data_dir, "demo.db")
    root = data_root(data_dir)
    for suffix in _DB_SIBLINGS:
        _reject_symlinks(root, path.with_name(path.name + suffix))
    return path


def _connect(tenant: str, data_dir=None, *, write: bool = False) -> sqlite3.Connection:
    """Open an existing tenant DB. Never creates directories, files or schema.

    Reads use SQLite URI ``mode=ro``; ``write=True`` is for state changes only.
    A missing DB raises DemoConfigError (run init_tenant / the seeder first).
    """
    db_path = _db_path(tenant, data_dir)
    if not db_path.is_file():
        raise DemoConfigError("tenant database is not initialised")
    if write:
        con = sqlite3.connect(db_path)
    else:
        con = sqlite3.connect(f"file:{quote(str(db_path))}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    return con


# ── Readiness ────────────────────────────────────────────────────────

_REQUIRED_COLUMNS = {
    "photos": frozenset({
        "id", "content_sha256", "original_path", "preview_path", "headline",
        "event_date", "location", "caption", "photographer", "keywords", "people",
        "team", "department", "rights_holder", "usage_terms", "release_status",
        "publication_state", "do_not_publish", "created_at",
    }),
    "audit_events": frozenset({"id", "photo_id", "action", "actor_role", "at", "note"}),
}


def check_ready(data_dir=None) -> None:
    """Raise DemoConfigError unless every tenant is servable. Read-only: never
    creates or writes anything. Messages name the tenant slug but never a path,
    so they are safe to log."""
    data_root(data_dir)
    for tenant in demo_tenants.list_tenants():
        slug = tenant.slug
        if not _tenant_dir(slug, data_dir).is_dir():
            raise DemoConfigError(f"{slug}: tenant directory missing")
        if not tenant_media_dir(slug, data_dir).is_dir():
            raise DemoConfigError(f"{slug}: media directory missing")
        if not _db_path(slug, data_dir).is_file():
            raise DemoConfigError(f"{slug}: database missing")
        try:
            with closing(_connect(slug, data_dir)) as con:
                for table, required in _REQUIRED_COLUMNS.items():
                    have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
                    if not have:
                        raise DemoConfigError(f"{slug}: table {table} missing")
                    absent = required - have
                    if absent:
                        raise DemoConfigError(
                            f"{slug}: table {table} lacks columns {sorted(absent)}")
        except sqlite3.Error as exc:
            raise DemoConfigError(f"{slug}: database unreadable ({type(exc).__name__})") from None


# ── Visibility (single source of truth) ──────────────────────────────

def _vis(operator: bool) -> str:
    """SQL condition for photo visibility. Used by EVERY read path."""
    if operator:
        return "1 = 1"
    return "(publication_state = 'published' AND do_not_publish = 0)"


# ── Media file names ─────────────────────────────────────────────────
# The DB stores BASENAMES only; the directory is rebuilt at read time so a data
# directory can be copied or moved without rewriting rows.

def _safe_name(name) -> str | None:
    """Return ``name`` if it is a plain single path component, else None."""
    if not isinstance(name, str) or not name or name in (".", ".."):
        return None
    if "\x00" in name or "/" in name or "\\" in name or ".." in name:
        return None
    if Path(name).name != name:
        return None
    return name


def _enabled(tenant: str) -> frozenset[str]:
    return frozenset(demo_tenants.require_tenant(tenant).enabled_fields)


def _slug_map(con: sqlite3.Connection, operator: bool) -> dict[str, str]:
    """headline -> slug, computed ONLY from headlines visible to the caller so
    hidden events can never influence a public slug."""
    headlines = [r[0] for r in con.execute(
        f"SELECT DISTINCT headline FROM photos WHERE {_vis(operator)}")]
    return build_event_slug_map(headlines)


# ── Serialisation ────────────────────────────────────────────────────

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _split_keywords(text: str) -> list[str]:
    return [k.strip() for k in (text or "").split(",") if k.strip()]


def _public_photo(tenant: str, row: sqlite3.Row, slugs: dict[str, str],
                  operator: bool = False) -> dict:
    on = _enabled(tenant)

    def gov(field, value, empty=None):
        return value if field in on else empty

    out = {
        "id": row["id"],
        "tenant": tenant,
        "caption": row["caption"],
        "event_headline": row["headline"],
        "event_slug": slugs.get(row["headline"], ""),
        "event_date": row["event_date"],
        "location": gov("location", row["location"]),
        "people": gov("people", json.loads(row["people"] or "[]"), []),
        "team": gov("team", row["team"]),
        "department": gov("department", row["department"]),
        "rights_holder": gov("rights_holder", row["rights_holder"]),
        "usage_terms": gov("usage_terms", row["usage_terms"]),
        "release_status": gov("release_status", row["release_status"]),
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

    sha = _norm_sha(result.get("content_sha256"))  # validate before any fs/DB use
    src_preview = Path(str(result["preview_path"]))
    # The pipeline's absolute (and possibly nested) paths are reduced to
    # basenames; the preview is placed directly in the tenant media dir so a
    # basename is all that is needed to find it again.
    base_name = _safe_name(src_preview.name)
    original_name = _safe_name(Path(str(result["original_path"])).name)
    if base_name is None or original_name is None:
        raise ValueError("pipeline result has an unsafe file name")
    # The FULL content hash is part of the name, so two different photos can
    # never share a destination, however similar their hashes or basenames.
    preview_name = _safe_name(f"{sha}_{base_name}")
    if preview_name is None or len(preview_name.encode("utf-8")) > 255:
        raise ValueError("pipeline result has an unsafe file name")

    init_tenant(tenant, data_dir)  # ingest is an offline write path (guards run first)
    already = photo_id_by_hash(tenant, sha, data_dir=data_dir)
    if already is not None:  # idempotent: nothing to place, source no longer needed
        return already
    if src_preview.is_symlink() or not src_preview.is_file():
        raise ValueError("pipeline preview is not a regular file")
    media = tenant_media_dir(tenant, data_dir)
    dest = media / preview_name
    incoming_digest = _file_sha256(src_preview)

    con = _connect(tenant, data_dir, write=True)
    con.isolation_level = None  # explicit transaction control below
    tmp: Path | None = None
    placed = False
    try:
        # The write lock is held from here to COMMIT, so the existence check,
        # the placement and the row insert are one atomic unit.
        con.execute("BEGIN IMMEDIATE")
        existing = con.execute(
            "SELECT id FROM photos WHERE content_sha256 = ?", (sha,)
        ).fetchone()
        if existing:
            con.execute("ROLLBACK")
            return existing["id"]

        tmp = media / f".ingest-{os.getpid()}-{os.urandom(6).hex()}.tmp"
        shutil.copyfile(src_preview, tmp)
        try:
            os.link(tmp, dest)  # never overwrites: fails if dest exists
            placed = True
        except FileExistsError:
            _require_identical(dest, incoming_digest)  # reuse only identical bytes

        cur = con.execute(
            """INSERT INTO photos (content_sha256, original_path, preview_path, headline,
                   event_date, location, caption, photographer, keywords, people, team,
                   department, rights_holder, usage_terms, release_status, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                sha,
                original_name,
                preview_name,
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
        _add_audit(con, photo_id, "ingested", actor_role)
        _commit(con)
    except BaseException:
        try:
            if con.in_transaction:
                con.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        if placed:
            try:
                dest.unlink()
            except OSError:
                pass
        raise
    finally:
        con.close()
        if tmp is not None:
            try:
                tmp.unlink()
            except OSError:
                pass

    # Committed. The pipeline's copy is now redundant (move semantics); failing
    # to remove it must not undo a successful ingest.
    try:
        if not os.path.samefile(src_preview, dest):
            src_preview.unlink()
    except OSError:
        pass
    return photo_id


def _commit(con: sqlite3.Connection) -> None:
    """Commit hook (a single seam so tests can inject a commit failure)."""
    con.execute("COMMIT")


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _require_identical(dest: Path, digest: str) -> None:
    """An existing destination may be reused only if it is a regular, non-symlink
    file whose bytes hash to ``digest``. Anything else is refused untouched."""
    try:
        fd = os.open(dest, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        raise DemoIngestError("preview destination exists and cannot be reused") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise DemoIngestError("preview destination is not a regular file")
        h = hashlib.sha256()
        with os.fdopen(fd, "rb", closefd=False) as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
    finally:
        os.close(fd)
    if h.hexdigest() != digest:
        raise DemoIngestError("preview destination exists with different content")


# ── Reads ────────────────────────────────────────────────────────────

def _event_summary(tenant: str, row: sqlite3.Row, slugs: dict[str, str]) -> dict:
    return {
        "slug": slugs.get(row["headline"], ""),
        "headline": row["headline"],
        "date": row["event_date"],
        "location": row["location"] if "location" in _enabled(tenant) else None,
        "photo_count": row["n"],
        "cover_photo_id": row["cover_id"],
        "cover_preview_url": f"/demo/{tenant}/photos/{row['cover_id']}/preview",
    }


# Counts and covers come from the visible rows only (same _vis condition).
_EVENT_SELECT = """
    SELECT headline, MIN(event_date) AS event_date, MIN(location) AS location,
           COUNT(*) AS n, MIN(id) AS cover_id
    FROM photos WHERE {vis} {extra}
    GROUP BY headline
    ORDER BY MIN(event_date) DESC, headline
"""


def list_events(tenant: str, operator: bool = False, *, data_dir=None) -> list[dict]:
    with closing(_connect(tenant, data_dir)) as con:
        slugs = _slug_map(con, operator)
        rows = con.execute(_EVENT_SELECT.format(vis=_vis(operator), extra="")).fetchall()
    return [_event_summary(tenant, r, slugs) for r in rows]


def stats(tenant: str, operator: bool = False, *, data_dir=None) -> dict:
    with closing(_connect(tenant, data_dir)) as con:
        row = con.execute(
            f"SELECT COUNT(*) AS photos, COUNT(DISTINCT headline) AS events FROM photos WHERE {_vis(operator)}"
        ).fetchone()
    return {"events": row["events"], "photos": row["photos"]}


def list_photographers(tenant: str, operator: bool = False, *, data_dir=None) -> list[str]:
    """Distinct photographer names across photos visible to the caller."""
    with closing(_connect(tenant, data_dir)) as con:
        rows = con.execute(
            f"SELECT DISTINCT photographer FROM photos WHERE {_vis(operator)} "
            "AND photographer IS NOT NULL AND photographer != '' ORDER BY photographer"
        ).fetchall()
    return [r[0] for r in rows]


def get_event(tenant: str, slug: str, operator: bool = False, *, data_dir=None) -> dict | None:
    with closing(_connect(tenant, data_dir)) as con:
        slugs = _slug_map(con, operator)
        headline = next((h for h, s in slugs.items() if s == slug), None)
        if headline is None:
            return None
        ev = con.execute(
            _EVENT_SELECT.format(vis=_vis(operator), extra="AND headline = ?"), (headline,)
        ).fetchone()
        if ev is None:
            return None
        rows = con.execute(
            f"SELECT * FROM photos WHERE {_vis(operator)} AND headline = ? ORDER BY id", (headline,)
        ).fetchall()
    return {
        "event": _event_summary(tenant, ev, slugs),
        "photos": [_public_photo(tenant, r, slugs, operator) for r in rows],
    }


def _like(term: str) -> str:
    esc = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{esc}%"


def search(tenant: str, q: str | None = None, team: str | None = None,
           event: str | None = None, date_from: str | None = None,
           date_to: str | None = None, photographer: str | None = None,
           operator: bool = False, *, data_dir=None) -> list[dict]:
    for label, value in (("date_from", date_from), ("date_to", date_to)):
        if value and not _ISO_DATE_RE.fullmatch(value):
            raise ValueError(f"{label} must be YYYY-MM-DD")

    on = _enabled(tenant)
    columns = [c for c in _SEARCH_COLUMNS if c not in _GOVERNED_FIELDS or c in on]
    where = [_vis(operator)]
    params: list = []
    terms = (q or "").strip()[:200].split()[:8]
    for term in terms:
        parts = [f"{col} LIKE ? ESCAPE '\\'" for col in columns]
        n = len(parts)
        # people is a JSON list: match its elements, not the JSON punctuation.
        if "people" in on:
            parts.append(
                "EXISTS (SELECT 1 FROM json_each(photos.people) "
                "WHERE json_each.value LIKE ? ESCAPE '\\')"
            )
            n += 1
        where.append("(" + " OR ".join(parts) + ")")
        params.extend([_like(term)] * n)
    if team and "team" in on:  # a disabled field is ignored, never searched
        where.append("team = ? COLLATE NOCASE")
        params.append(team.strip())
    if photographer and photographer.strip():
        where.append("photographer = ? COLLATE NOCASE")
        params.append(photographer.strip())
    if date_from:
        where.append("event_date >= ?")
        params.append(date_from)
    if date_to:
        where.append("event_date <= ?")
        params.append(date_to)

    with closing(_connect(tenant, data_dir)) as con:
        slugs = _slug_map(con, operator)
        if event and event.strip():
            ev = event.strip()
            matched = [h for h, sl in slugs.items() if sl == ev or h.lower() == ev.lower()]
            if matched:
                where.append("headline IN (%s)" % ",".join("?" * len(matched)))
                params.extend(matched)
            else:
                where.append("0 = 1")
        sql = (
            "SELECT * FROM photos WHERE " + " AND ".join(where)
            + " ORDER BY event_date DESC, id LIMIT ?"
        )
        rows = con.execute(sql, [*params, _SEARCH_LIMIT]).fetchall()
        return [_public_photo(tenant, r, slugs, operator) for r in rows]


_ID_RE = re.compile(r"[0-9]{1,18}")


def _coerce_id(photo_id) -> int | None:
    """Strict photo id parsing: plain ASCII digits only (no signs, spaces,
    underscores, unicode digits) and within SQLite's integer range."""
    if isinstance(photo_id, bool):
        return None
    if isinstance(photo_id, int):
        return photo_id if 0 < photo_id < 2**62 else None
    if isinstance(photo_id, str) and _ID_RE.fullmatch(photo_id):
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
        if row is None:
            return None
        return _public_photo(tenant, row, _slug_map(con, operator), operator)


def get_preview_file(tenant: str, photo_id, operator: bool = False, *, data_dir=None) -> Path | None:
    """Path of the watermarked preview, only if visible and inside the tenant
    media dir. Originals are never returned by any function here.

    The DB holds a basename; the directory is rebuilt here (relocatable data).
    Anything that is not a plain file name, or that resolves (e.g. through a
    symlink) outside the media dir, is treated as missing."""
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
    name = _safe_name(row["preview_path"])
    if name is None:
        return None
    if (media / name).is_symlink():
        return None
    path = (media / name).resolve()
    if path.parent != media or not path.is_file():
        return None
    return path


def list_operator_photos(tenant: str, *, data_dir=None) -> list[dict]:
    with closing(_connect(tenant, data_dir)) as con:
        slugs = _slug_map(con, True)
        rows = con.execute(f"SELECT * FROM photos WHERE {_vis(True)} ORDER BY id").fetchall()
        return [_public_photo(tenant, r, slugs, True) for r in rows]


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
    with closing(_connect(tenant, data_dir, write=True)) as con:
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
    try:
        content_sha256 = _norm_sha(content_sha256)
    except ValueError:
        return None
    with closing(_connect(tenant, data_dir)) as con:
        row = con.execute(
            "SELECT id FROM photos WHERE content_sha256 = ?", (content_sha256,)
        ).fetchone()
    return row["id"] if row else None


def add_audit_event(tenant: str, photo_id, action: str, actor_role: str,
                    note: str | None = None, *, data_dir=None) -> bool:
    """Append a (synthetic or real) audit event. False if the photo is unknown."""
    pid = _coerce_id(photo_id)
    with closing(_connect(tenant, data_dir, write=True)) as con:
        if pid is None or con.execute("SELECT 1 FROM photos WHERE id = ?", (pid,)).fetchone() is None:
            return False
        with con:
            _add_audit(con, pid, action, actor_role, note)
    return True
