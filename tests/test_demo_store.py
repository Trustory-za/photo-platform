import sqlite3
from pathlib import Path

import pytest

import demo_store

REPO = Path(__file__).resolve().parent.parent


def fake_result(tmp_path, n, tenant="pro-sportlens", headline="Alpha Cup Final", date="20260301", keywords=None, **iptc):
    d = demo_store.tenant_media_dir(tenant)
    d.mkdir(parents=True, exist_ok=True)
    orig = d / f"o{n}.jpg"
    prev = d / f"p{n}.jpg"
    orig.write_bytes(b"o%d" % n)
    prev.write_bytes(b"p%d" % n)
    data = {
        "caption/abstract": f"Caption {n}",
        "keywords": keywords or ["rugby", "person:Ayanda Test", "team:Blue Bulls (Demo)", "dept:Works", "rights:Demo Rights", "usage:Editorial", "release:Cleared"],
        "headline": headline,
    }
    data.update(iptc)
    return {
        "success": True,
        "content_sha256": f"{n:064x}",
        "original_path": str(orig),
        "preview_path": str(prev),
        "photographer": "Fiona Fictional",
        "headline": headline,
        "date_created": date,
        "iptc": data,
    }


def raw_value(root, column, pid, tenant="pro-sportlens"):
    con = sqlite3.connect(root / tenant / "demo.db")
    try:
        return con.execute(f"SELECT {column} FROM photos WHERE id=?", (pid,)).fetchone()[0]
    finally:
        con.close()


@pytest.fixture
def root(tmp_path, monkeypatch):
    r = tmp_path / "demo_data"
    monkeypatch.setenv("DEMO_DATA_DIR", str(r))
    return r


def test_data_root_required(monkeypatch):
    monkeypatch.delenv("DEMO_DATA_DIR", raising=False)
    with pytest.raises(demo_store.DemoConfigError):
        demo_store.data_root()


@pytest.mark.parametrize("sub", ["uploads", "uploads/x/y"])
def test_data_root_refuses_uploads(monkeypatch, sub):
    monkeypatch.setenv("DEMO_DATA_DIR", str(REPO / sub))
    with pytest.raises(demo_store.DemoConfigError):
        demo_store.data_root()


def test_data_root_refuses_repo_dir_and_db_dirs(monkeypatch, tmp_path):
    monkeypatch.setenv("DEMO_DATA_DIR", str(REPO))
    with pytest.raises(demo_store.DemoConfigError):
        demo_store.data_root()
    (tmp_path / "photos.db").write_bytes(b"")
    monkeypatch.setenv("DEMO_DATA_DIR", str(tmp_path))
    with pytest.raises(demo_store.DemoConfigError):
        demo_store.data_root()


def test_unknown_tenant_never_touches_fs(root):
    with pytest.raises(KeyError):
        demo_store.list_events("../x")
    assert not root.exists()


def test_per_tenant_files(root, tmp_path):
    demo_store.ingest_from_pipeline_result("pro-sportlens", fake_result(tmp_path, 1))
    assert (root / "pro-sportlens" / "demo.db").is_file()
    assert not (root / "school-sportlens" / "demo.db").exists()


def test_ingest_parses_prefixes_and_dedups(root, tmp_path):
    pid = demo_store.ingest_from_pipeline_result("pro-sportlens", fake_result(tmp_path, 1))
    assert demo_store.ingest_from_pipeline_result("pro-sportlens", fake_result(tmp_path, 1)) == pid
    p = demo_store.get_photo("pro-sportlens", pid, operator=True)
    assert p["people"] == ["Ayanda Test"]
    assert p["team"] == "Blue Bulls (Demo)"
    assert p["department"] is None  # department is not enabled for pro-sportlens
    assert raw_value(root, "department", pid) == "Works"
    assert p["rights_holder"] == "Demo Rights"
    assert p["usage_terms"] == "Editorial"
    assert p["release_status"] is None  # not enabled for pro-sportlens
    assert raw_value(root, "release_status", pid) == "Cleared"
    assert p["keywords"] == ["rugby"]
    assert p["event_date"] == "2026-03-01"
    assert p["publication_state"] == "private"


def test_ingest_rejects_failed_result(root):
    with pytest.raises(ValueError):
        demo_store.ingest_from_pipeline_result("pro-sportlens", {"success": False})


def test_visibility_everywhere(root, tmp_path):
    t = "pro-sportlens"
    a = demo_store.ingest_from_pipeline_result(t, fake_result(tmp_path, 1))
    b = demo_store.ingest_from_pipeline_result(t, fake_result(tmp_path, 2))
    demo_store.set_state(t, a, "published", False, "Operator")
    demo_store.set_state(t, b, "published", True, "Operator")
    assert demo_store.stats(t) == {"events": 1, "photos": 1}
    assert demo_store.stats(t, operator=True) == {"events": 1, "photos": 2}
    ev = demo_store.list_events(t)
    assert ev[0]["photo_count"] == 1 and ev[0]["cover_photo_id"] == a
    slug = ev[0]["slug"]
    assert [p["id"] for p in demo_store.get_event(t, slug, False)["photos"]] == [a]
    assert [p["id"] for p in demo_store.search(t, q="caption")] == [a]
    assert demo_store.get_photo(t, b, False) is None
    assert demo_store.get_preview_file(t, b, False) is None
    assert demo_store.list_audit(t, b) is None
    assert demo_store.get_preview_file(t, b, True) is not None
    demo_store.set_state(t, b, "published", False, "Operator")
    assert demo_store.stats(t)["photos"] == 2
    demo_store.set_state(t, b, "published", True, "Operator")
    assert demo_store.stats(t)["photos"] == 1


def test_search_filters_and_escaping(root, tmp_path):
    t = "school-sportlens"
    ids = []
    for n, (hl, date, team) in enumerate(
        [("Cup A", "20260101", "U15A Cricket"), ("Cup B", "20260301", "U14B Hockey")], 1
    ):
        r = fake_result(tmp_path, n, tenant=t, headline=hl, date=date, keywords=[f"team:{team}", "x_y"])
        pid = demo_store.ingest_from_pipeline_result(t, r)
        demo_store.set_state(t, pid, "published", False, "Op")
        ids.append(pid)
    assert [p["id"] for p in demo_store.search(t, team="u15a cricket")] == [ids[0]]
    assert [p["id"] for p in demo_store.search(t, date_from="2026-02-01")] == [ids[1]]
    assert [p["id"] for p in demo_store.search(t, date_to="2026-02-01")] == [ids[0]]
    assert [p["id"] for p in demo_store.search(t, event="Cup B")] == [ids[1]]
    assert demo_store.search(t, q="%") == []
    assert demo_store.search(t, q="C_p") == []  # unescaped would match "Cap"tion
    assert len(demo_store.search(t, q="x_y")) == 2
    assert demo_store.search(t, q="' OR 1=1 --") == []
    with pytest.raises(ValueError):
        demo_store.search(t, date_from="not-a-date")


def test_audit_trail(root, tmp_path):
    t = "pro-sportlens"
    pid = demo_store.ingest_from_pipeline_result(t, fake_result(tmp_path, 1))
    demo_store.set_state(t, pid, "published", False, "Communications officer")
    h = demo_store.list_audit(t, pid, operator=True)
    assert [e["action"] for e in h] == ["ingested", "published"]
    pub = demo_store.list_audit(t, pid)
    assert all(set(e) == {"action", "at", "actor_role"} for e in pub)


def test_set_state_validation(root, tmp_path):
    t = "pro-sportlens"
    pid = demo_store.ingest_from_pipeline_result(t, fake_result(tmp_path, 1))
    with pytest.raises(ValueError):
        demo_store.set_state(t, pid, "bogus", False, "Op")
    assert demo_store.set_state(t, 9999, "published", False, "Op") is False


def test_check_constraint_in_db(root, tmp_path):
    t = "pro-sportlens"
    demo_store.ingest_from_pipeline_result(t, fake_result(tmp_path, 1))
    con = sqlite3.connect(root / t / "demo.db")
    with pytest.raises(sqlite3.IntegrityError):
        con.execute("UPDATE photos SET publication_state='weird'")
    con.close()
