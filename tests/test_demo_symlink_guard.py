"""B1: symlink-escape guards for the demo data tree.

Every scenario builds a data tree under tmp_path whose tenant dir / media dir /
DB file / -wal / -shm / -journal is a symlink pointing at an OUTSIDE location,
then proves that init, seed, ingest, public reads and operator state changes
either fail closed or are refused, and that the outside location is byte- and
mtime-identical afterwards.
"""

import hashlib
import os
import sqlite3
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))

import demo_app  # noqa: E402
import demo_store  # noqa: E402
import seed_demo  # noqa: E402

SCHOOL = "school-sportlens"
KEY = "symlink-test-key"
SENTINEL_BYTES = b"do not touch\n"


def snapshot(directory: Path) -> dict:
    """Listing + sizes + mtimes_ns + content hashes of everything under directory."""
    out = {}
    entries = [directory, *sorted(directory.rglob("*"))]
    for p in entries:
        st = p.lstat()
        digest = None
        if p.is_file() and not p.is_symlink():
            digest = hashlib.sha256(p.read_bytes()).hexdigest()
        out[str(p.relative_to(directory))] = (p.is_dir(), st.st_size, st.st_mtime_ns, digest)
    return out


def make_outside_db(path: Path) -> None:
    con = sqlite3.connect(path)
    con.executescript(demo_store._SCHEMA)
    con.execute(
        "INSERT INTO photos (content_sha256, original_path, preview_path, headline, "
        "publication_state, created_at) VALUES (?,?,?,?,?,?)",
        ("f" * 64, "o.jpg", "p.jpg", "Outside", "published", "2026-01-01T00:00:00+00:00"),
    )
    con.commit()
    con.close()


def fake_result(src_dir: Path, n: int = 1) -> dict:
    src_dir.mkdir(parents=True, exist_ok=True)
    (src_dir / f"o{n}.jpg").write_bytes(b"o%d" % n)
    (src_dir / f"p{n}.jpg").write_bytes(b"\xff\xd8p%d" % n)
    return {
        "success": True, "content_sha256": f"{n:064x}", "headline": "H", "iptc": {},
        "original_path": str(src_dir / f"o{n}.jpg"),
        "preview_path": str(src_dir / f"p{n}.jpg"),
    }


@pytest.fixture
def env(tmp_path, monkeypatch):
    base = tmp_path.resolve()
    root = base / "demo_data"
    root.mkdir()
    outside = base / "outside"
    outside.mkdir()
    (outside / "sentinel.txt").write_bytes(SENTINEL_BYTES)
    monkeypatch.setenv("DEMO_DATA_DIR", str(root))
    monkeypatch.setenv("DEMO_OPERATOR_KEY", KEY)
    return base, root, outside


def _case_tenant_dir(root, outside):
    make_outside_db(outside / "demo.db")
    (outside / "media").mkdir()
    (root / SCHOOL).symlink_to(outside, target_is_directory=True)


def _case_media_dir(root, outside):
    (root / SCHOOL).mkdir()
    (outside / "media-target").mkdir()
    (root / SCHOOL / "media").symlink_to(outside / "media-target", target_is_directory=True)


def _case_db_file(root, outside):
    (root / SCHOOL / "media").mkdir(parents=True)
    make_outside_db(outside / "outside.db")
    (root / SCHOOL / "demo.db").symlink_to(outside / "outside.db")


def _sibling_case(suffix):
    def build(root, outside):
        (root / SCHOOL / "media").mkdir(parents=True)
        demo_store.init_tenant(SCHOOL)  # a legitimate, real DB
        target = outside / f"target{suffix}"
        target.write_bytes(b"outside sibling")
        (root / SCHOOL / f"demo.db{suffix}").symlink_to(target)
    return build


CASES = {
    "tenant_dir": _case_tenant_dir,
    "media_dir": _case_media_dir,
    "db_file": _case_db_file,
    "wal": _sibling_case("-wal"),
    "shm": _sibling_case("-shm"),
    "journal": _sibling_case("-journal"),
}


@pytest.mark.parametrize("case", list(CASES))
def test_symlink_escape_is_refused_and_outside_untouched(case, env):
    base, root, outside = env
    CASES[case](root, outside)
    before = snapshot(outside)
    src = base / "src"
    result = fake_result(src)

    with pytest.raises(demo_store.DemoConfigError):
        demo_store.init_tenant(SCHOOL)
    with pytest.raises(demo_store.DemoConfigError):
        seed_demo.seed_tenant(SCHOOL, root)
    with pytest.raises(demo_store.DemoConfigError):
        demo_store.ingest_from_pipeline_result(SCHOOL, result)
    assert Path(result["preview_path"]).read_bytes() == b"\xff\xd8p1"  # source untouched
    with pytest.raises(demo_store.DemoConfigError):
        demo_store.list_events(SCHOOL)
    with pytest.raises(demo_store.DemoConfigError):
        demo_store.set_state(SCHOOL, 1, "published", False, "Operator")
    with pytest.raises(demo_store.DemoConfigError):
        demo_store.add_audit_event(SCHOOL, 1, "x", "Operator")

    # Request time (no lifespan): fail closed, never create.
    client = TestClient(demo_app.app)
    headers = {"X-Operator-Key": KEY}
    for url in (f"/demo/{SCHOOL}/home", f"/demo/{SCHOOL}/events", f"/demo/{SCHOOL}/search",
                f"/demo/{SCHOOL}/photos/1", f"/demo/{SCHOOL}/photos/1/preview"):
        assert client.get(url).status_code in (404, 503), url
    assert client.get(f"/demo/{SCHOOL}/operator/photos", headers=headers).status_code in (404, 503)
    r = client.post(f"/demo/{SCHOOL}/operator/photos/1/state", headers=headers,
                    json={"publication_state": "published", "do_not_publish": False})
    assert r.status_code in (404, 503)

    # Startup refuses too.
    with pytest.raises(demo_store.DemoConfigError):
        with TestClient(demo_app.app):
            pass

    assert (outside / "sentinel.txt").read_bytes() == SENTINEL_BYTES
    assert snapshot(outside) == before


def test_request_time_swapped_media_dir_never_serves_outside_file(env):
    base, root, outside = env
    pid = demo_store.ingest_from_pipeline_result(SCHOOL, fake_result(base / "src"))
    demo_store.set_state(SCHOOL, pid, "published", False, "Operator")
    name = demo_store._safe_name(
        sqlite3.connect(root / SCHOOL / "demo.db").execute("SELECT preview_path FROM photos").fetchone()[0])
    (outside / name).write_bytes(b"OUTSIDE SECRET")
    media = root / SCHOOL / "media"
    for child in media.iterdir():
        child.unlink()
    media.rmdir()
    media.symlink_to(outside, target_is_directory=True)
    before_root, before_out = snapshot(root), snapshot(outside)
    client = TestClient(demo_app.app)
    r = client.get(f"/demo/{SCHOOL}/photos/{pid}/preview")
    assert r.status_code in (404, 503)
    assert b"OUTSIDE SECRET" not in r.content
    assert snapshot(root) == before_root and snapshot(outside) == before_out


def test_data_dir_symlink_is_canonicalised_and_allowed(env, tmp_path):
    base, root, outside = env
    real = base / "real_data"
    real.mkdir()
    link = base / "link_data"
    link.symlink_to(real, target_is_directory=True)
    os.environ["DEMO_DATA_DIR"] = str(link)  # restored by monkeypatch fixture teardown
    canonical = real.resolve()

    assert demo_store.data_root() == canonical
    db = demo_store.init_tenant(SCHOOL)
    assert db == canonical / SCHOOL / "demo.db"
    assert demo_store.tenant_media_dir(SCHOOL) == canonical / SCHOOL / "media"

    pid = demo_store.ingest_from_pipeline_result(SCHOOL, fake_result(base / "src"))
    demo_store.set_state(SCHOOL, pid, "published", False, "Operator")
    preview = demo_store.get_preview_file(SCHOOL, pid)
    assert preview is not None and preview.is_relative_to(canonical)
    assert "link_data" not in str(preview)
    assert all(p.resolve().is_relative_to(canonical) for p in canonical.rglob("*"))

    with TestClient(demo_app.app) as client:
        assert client.get(f"/demo/{SCHOOL}/photos/{pid}/preview").content == b"\xff\xd8p1"
