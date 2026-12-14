"""B3: GET /ready readiness probe (and /health stays minimal liveness)."""

import logging
import re
import shutil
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

TENANTS = ("pro-sportlens", "school-sportlens", "government-media-archive")
UNAVAILABLE = {"status": "unavailable"}


@pytest.fixture(scope="module")
def seeded(tmp_path_factory):
    d = tmp_path_factory.mktemp("readyseed").resolve() / "demo_data"
    seed_demo.seed_all(d)
    return d


@pytest.fixture
def data(seeded, tmp_path, monkeypatch):
    d = tmp_path.resolve() / "demo_data"
    shutil.copytree(seeded, d, symlinks=True)
    monkeypatch.setenv("DEMO_DATA_DIR", str(d))
    return d


def get_ready(caplog=None):
    return TestClient(demo_app.app).get("/ready")


def assert_unavailable(r, data):
    assert r.status_code == 503
    assert r.json() == UNAVAILABLE
    assert r.headers["cache-control"] == "no-store"
    assert str(data) not in r.text and "/" not in r.text
    assert not re.search(r"\d", r.text)


def test_ready_when_seeded_has_no_data(data):
    r = get_ready()
    assert r.status_code == 200
    assert r.json() == {"status": "ready"}
    assert r.headers["cache-control"] == "no-store"
    assert str(data) not in r.text and not re.search(r"\d", r.text)


def test_health_is_still_minimal_liveness_even_when_not_ready(tmp_path, monkeypatch):
    monkeypatch.setenv("DEMO_DATA_DIR", str(tmp_path.resolve() / "nothing"))
    c = TestClient(demo_app.app)
    r = c.get("/health")
    assert r.status_code == 200 and r.json() == {"status": "ok"}
    assert c.get("/ready").status_code == 503


@pytest.mark.parametrize("tenant", TENANTS)
def test_unavailable_when_a_tenant_db_is_missing(tenant, data):
    (data / tenant / "demo.db").unlink()
    assert_unavailable(get_ready(), data)


def test_unavailable_when_a_tenant_dir_is_missing(data):
    shutil.rmtree(data / TENANTS[1])
    assert_unavailable(get_ready(), data)


def test_unavailable_when_media_dir_is_missing(data):
    shutil.rmtree(data / TENANTS[0] / "media")
    assert_unavailable(get_ready(), data)


def test_unavailable_when_data_dir_unset(monkeypatch):
    monkeypatch.delenv("DEMO_DATA_DIR", raising=False)
    r = TestClient(demo_app.app).get("/ready")
    assert r.status_code == 503 and r.json() == UNAVAILABLE


@pytest.mark.parametrize("table", ["photos", "audit_events"])
def test_unavailable_when_a_table_is_missing(table, data):
    con = sqlite3.connect(data / TENANTS[2] / "demo.db")
    con.execute("PRAGMA foreign_keys = OFF")
    con.execute(f"DROP TABLE {table}")
    con.commit()
    con.close()
    assert_unavailable(get_ready(), data)


@pytest.mark.parametrize("table,column", [
    ("photos", "publication_state"), ("photos", "do_not_publish"), ("photos", "preview_path"),
    ("audit_events", "actor_role"), ("audit_events", "action"), ("audit_events", "photo_id"),
])
def test_unavailable_when_a_required_column_is_missing(table, column, data):
    con = sqlite3.connect(data / TENANTS[0] / "demo.db")
    con.execute("PRAGMA foreign_keys = OFF")
    cols = [r[1] for r in con.execute(f"PRAGMA table_info({table})") if r[1] != column]
    con.execute(f"ALTER TABLE {table} RENAME TO old_{table}")
    con.execute(f"CREATE TABLE {table} ({', '.join(cols)})")
    con.commit()
    con.close()
    assert_unavailable(get_ready(), data)


def test_unavailable_when_db_is_symlinked(data, tmp_path):
    db = data / TENANTS[1] / "demo.db"
    outside = tmp_path / "outside.db"
    shutil.move(db, outside)
    db.symlink_to(outside)
    assert_unavailable(get_ready(), data)


def test_unavailable_when_tenant_dir_is_symlinked(data, tmp_path):
    outside = tmp_path / "elsewhere"
    shutil.move(data / TENANTS[2], outside)
    (data / TENANTS[2]).symlink_to(outside, target_is_directory=True)
    assert_unavailable(get_ready(), data)


def test_unavailable_when_db_is_corrupt(data):
    (data / TENANTS[0] / "demo.db").write_bytes(b"this is not a sqlite database" * 50)
    assert_unavailable(get_ready(), data)


def test_ready_never_creates_or_modifies_anything(data):
    (data / TENANTS[1] / "demo.db").unlink()
    def snap():
        return {str(p.relative_to(data)): (p.stat().st_size, p.stat().st_mtime_ns)
                for p in sorted(data.rglob("*"))}
    before = snap()
    assert get_ready().status_code == 503
    assert snap() == before
    (data / TENANTS[1] / "demo.db").touch()  # empty file => no tables => still unavailable, still no writes
    before = snap()
    assert get_ready().status_code == 503
    assert snap() == before


def test_reason_is_logged_server_side_only_without_paths(data, caplog):
    (data / TENANTS[1] / "demo.db").unlink()
    with caplog.at_level(logging.WARNING):
        r = get_ready()
    assert_unavailable(r, data)
    assert any("school-sportlens" in rec.getMessage() for rec in caplog.records)
    assert str(data) not in caplog.text
