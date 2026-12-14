"""Negative / security tests for the demo backend. All data is seeded into
tmp_path; the production database and uploads are never touched."""

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))

import demo_app  # noqa: E402
import demo_store  # noqa: E402
import seed_demo  # noqa: E402

PRO, SCHOOL, GOV = "pro-sportlens", "school-sportlens", "government-media-archive"
KEY = "test-operator-key"
PROD_DBS = [REPO / "photos.db", REPO / "photo_platform.db"]


def _stat(p):
    return (p.stat().st_mtime_ns, p.stat().st_size) if p.exists() else None


@pytest.fixture(scope="module", autouse=True)
def _prod_db_untouched():
    before = [_stat(p) for p in PROD_DBS]
    yield
    assert [_stat(p) for p in PROD_DBS] == before


@pytest.fixture(scope="module")
def data_dir(tmp_path_factory):
    d = tmp_path_factory.mktemp("appdata") / "demo_data"
    seed_demo.seed_all(d)
    return d


def _add_school_only_photos(root, ids=(5001, 5002)):
    """Give school-sportlens published photos whose ids exist in NO other tenant
    (seeded tenants all start at id 1 and have similar counts, so ranges overlap)."""
    media = root / SCHOOL / "media"
    src = next(media.rglob("*preview_*.jpg"))
    with sqlite3.connect(root / SCHOOL / "demo.db") as con:
        for n, pid in enumerate(ids):
            name = f"preview_extra_{pid}.jpg"
            shutil.copy(src, media / name)
            con.execute(
                "INSERT INTO photos (id, content_sha256, original_path, preview_path, headline, "
                "caption, publication_state, created_at) VALUES (?,?,?,?,?,?,?,?)",
                (pid, f"{pid:064x}", f"original_extra_{pid}.jpg", name, "Extra Event",
                 "School only extra", "published", "2026-01-01T00:00:00+00:00"),
            )
    con.close()
    return list(ids)


@pytest.fixture(scope="module")
def skew_dir(data_dir, tmp_path_factory):
    """Copy of the seeded data where some school ids exist ONLY in school."""
    d = tmp_path_factory.mktemp("skew") / "demo_data"
    shutil.copytree(data_dir, d)
    _add_school_only_photos(d)
    return d


@pytest.fixture
def skew_client(skew_dir, monkeypatch):
    monkeypatch.setenv("DEMO_DATA_DIR", str(skew_dir))
    monkeypatch.setenv("DEMO_OPERATOR_KEY", KEY)
    with TestClient(demo_app.app) as c:
        yield c


@pytest.fixture
def client(data_dir, monkeypatch):
    monkeypatch.setenv("DEMO_DATA_DIR", str(data_dir))
    monkeypatch.delenv("DEMO_OPERATOR_KEY", raising=False)
    with TestClient(demo_app.app) as c:
        yield c


@pytest.fixture
def op(client, monkeypatch):
    monkeypatch.setenv("DEMO_OPERATOR_KEY", KEY)
    return client


H = {"X-Operator-Key": KEY}


def _by(client, tenant, pred):
    photos = client.get(f"/demo/{tenant}/operator/photos", headers=H).json()["photos"]
    return next(p for p in photos if pred(p))


def _dnp(op, tenant):
    return _by(op, tenant, lambda p: p["do_not_publish"])


def _private(op, tenant):
    return _by(op, tenant, lambda p: p["publication_state"] == "private")


# (a)
def test_search_does_not_cross_tenants(client):
    assert client.get(f"/demo/{PRO}/search", params={"q": "Fernbrook"}).json()["results"] == []
    assert len(client.get(f"/demo/{SCHOOL}/search", params={"q": "Fernbrook"}).json()["results"]) > 0
    assert client.get(f"/demo/{SCHOOL}/search", params={"q": "Harbour Hawks"}).json()["results"] == []
    assert client.get(f"/demo/{GOV}/search", params={"q": "Capeview"}).json()["results"] == []


# (b)
def test_event_slug_of_other_tenant_404(client):
    slug = client.get(f"/demo/{SCHOOL}/events").json()["events"][0]["slug"]
    assert client.get(f"/demo/{SCHOOL}/events/{slug}").status_code == 200
    assert client.get(f"/demo/{PRO}/events/{slug}").status_code == 404


# (c) + (d)
def test_cross_tenant_photo_and_preview_404_identical(skew_client):
    c = skew_client
    ids = {p["id"] for t in (PRO, GOV) for p in c.get(f"/demo/{t}/search").json()["results"]}
    only_school = 5001
    assert only_school not in ids
    assert c.get(f"/demo/{SCHOOL}/photos/{only_school}").status_code == 200
    assert c.get(f"/demo/{SCHOOL}/photos/{only_school}/preview").status_code == 200
    missing = c.get(f"/demo/{GOV}/photos/987654")
    for t in (PRO, GOV):
        crossed = c.get(f"/demo/{t}/photos/{only_school}")
        assert crossed.status_code == missing.status_code == 404
        assert crossed.content == missing.content
        assert c.get(f"/demo/{t}/photos/{only_school}/preview").status_code == 404
        assert c.get(f"/demo/{t}/photos/{only_school}/history").status_code == 404


# (e)
@pytest.mark.parametrize("tenant", [PRO, SCHOOL, GOV])
def test_do_not_publish_hidden_everywhere(op, tenant, data_dir):
    dnp = _dnp(op, tenant)
    pid = dnp["id"]
    missing = op.get(f"/demo/{tenant}/photos/987654")
    for suffix in ("", "/preview", "/history"):
        r = op.get(f"/demo/{tenant}/photos/{pid}{suffix}")
        assert r.status_code == 404 and r.content == missing.content
    pub = op.get(f"/demo/{tenant}/search").json()["results"]
    assert pid not in {p["id"] for p in pub}
    ev = op.get(f"/demo/{tenant}/events").json()["events"]
    published_total = sum(e["photo_count"] for e in ev)
    assert published_total == len(pub)
    home = op.get(f"/demo/{tenant}/home").json()
    assert home["stats"]["photos"] == len(pub)
    detail = op.get(f"/demo/{tenant}/events/{dnp['event_slug']}").json()
    assert pid not in {p["id"] for p in detail["photos"]}
    assert dnp["caption"] not in json.dumps([pub, ev, home])
    # operator with key sees it
    assert op.get(f"/demo/{tenant}/operator/photos/{pid}/preview", headers=H).status_code == 200


# (f) + (g)
def test_private_then_published_then_dnp_toggle(op, data_dir):
    t = SCHOOL
    p = _private(op, t)
    pid, url = p["id"], f"/demo/{t}/photos/{p['id']}"
    assert op.get(url).status_code == 404
    r = op.post(f"/demo/{t}/operator/photos/{pid}/state", headers=H,
                json={"publication_state": "published", "do_not_publish": False})
    assert r.status_code == 200
    try:
        assert op.get(url).status_code == 200
        assert op.get(url + "/preview").status_code == 200
        assert pid in {x["id"] for x in op.get(f"/demo/{t}/search").json()["results"]}
        hist = op.get(url + "/history").json()["history"]
        assert [h["action"] for h in hist][-1] == "published"
        # (g) DNP re-hides immediately
        op.post(f"/demo/{t}/operator/photos/{pid}/state", headers=H,
                json={"publication_state": "published", "do_not_publish": True})
        assert op.get(url).status_code == 404
        assert op.get(url + "/preview").status_code == 404
        assert pid not in {x["id"] for x in op.get(f"/demo/{t}/search").json()["results"]}
    finally:
        op.post(f"/demo/{t}/operator/photos/{pid}/state", headers=H,
                json={"publication_state": "private", "do_not_publish": False})
    assert op.get(url).status_code == 404


# (h)
def test_no_internal_fields_or_paths_leak(op, data_dir):
    bodies = []
    for t in (PRO, SCHOOL, GOV):
        bodies += [op.get("/demo/tenants").text, op.get(f"/demo/{t}/home").text,
                   op.get(f"/demo/{t}/events").text, op.get(f"/demo/{t}/search").text]
        for e in op.get(f"/demo/{t}/events").json()["events"]:
            bodies.append(op.get(f"/demo/{t}/events/{e['slug']}").text)
        for p in op.get(f"/demo/{t}/search").json()["results"]:
            bodies.append(op.get(f"/demo/{t}/photos/{p['id']}").text)
            bodies.append(op.get(f"/demo/{t}/photos/{p['id']}/history").text)
        bodies.append(op.get(f"/demo/{t}/operator/photos", headers=H).text)
    allowed = {"id", "tenant", "caption", "event_headline", "event_slug", "event_date", "location",
               "people", "team", "department", "rights_holder", "usage_terms", "release_status",
               "photographer", "keywords", "publication_state", "preview_url"}
    for b in bodies:
        for forbidden in ("original_path", "preview_path", "content_sha256", str(data_dir), ".jpg"):
            assert forbidden not in b
        assert not re.search(r"\b[0-9a-f]{64}\b", b)
    one = op.get(f"/demo/{PRO}/search").json()["results"][0]
    assert set(one) == allowed
    assert one["preview_url"] == f"/demo/{PRO}/photos/{one['id']}/preview"


# (i)
def test_no_commerce_or_original_routes():
    pat = re.compile(r"pay|purchase|basket|download|upload|original", re.I)
    for route in demo_app.app.routes:
        assert not pat.search(getattr(route, "path", "")), route.path
    posts = [r.path for r in demo_app.app.routes if "POST" in getattr(r, "methods", ())]
    assert posts == ["/demo/{tenant}/operator/photos/{photo_id}/state"]


# (j)
def test_import_isolation_subprocess():
    before = [_stat(p) for p in PROD_DBS]
    code = (
        "import sys, demo_app\n"
        "bad = [m for m in ('database','api','requests','ftp_server','watcher') if m in sys.modules]\n"
        "print(','.join(bad))\n"
    )
    env = {k: v for k, v in os.environ.items() if k not in ("DEMO_DATA_DIR", "PHOTO_PLATFORM_DB_PATH")}
    out = subprocess.run([sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {str(REPO)!r})\n" + code],
                         capture_output=True, text=True, env=env, cwd="/tmp", timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == ""
    # importing demo_app must not create or modify any production database
    assert [_stat(p) for p in PROD_DBS] == before


# (k)
@pytest.mark.parametrize("name", ["..", "%2e%2e", "pro-sportlens/../x", "pro-sportlens%2F..%2Fx",
                                  "PRO-SPORTLENS", "pro-sportlens%00", "unknown", "demo_data"])
def test_tenant_traversal_404(client, data_dir, name):
    before = sorted(p.name for p in data_dir.parent.iterdir())
    for tail in ("home", "events", "search", "photos/1", "photos/1/preview"):
        assert client.get(f"/demo/{name}/{tail}").status_code == 404
    assert sorted(p.name for p in data_dir.parent.iterdir()) == before


# (l)
def test_operator_disabled_and_auth(client, monkeypatch):
    assert client.get(f"/demo/{PRO}/operator/photos", headers=H).status_code == 404
    assert client.post(f"/demo/{PRO}/operator/photos/1/state", headers=H,
                       json={"publication_state": "published", "do_not_publish": False}).status_code == 404
    monkeypatch.setenv("DEMO_OPERATOR_KEY", KEY)
    assert client.get(f"/demo/{PRO}/operator/photos").status_code == 401
    assert client.get(f"/demo/{PRO}/operator/photos", headers={"X-Operator-Key": "wrong"}).status_code == 401
    assert client.get(f"/demo/{PRO}/operator/photos", headers=H).status_code == 200
    assert client.get("/demo/nope/operator/photos", headers=H).status_code == 404


def test_operator_never_crosses_tenants(skew_client):
    c = skew_client
    pid = 5002  # exists ONLY in school-sportlens
    assert c.get(f"/demo/{SCHOOL}/operator/photos/{pid}/preview", headers=H).status_code == 200
    for t in (PRO, GOV):
        listed = {p["id"] for p in c.get(f"/demo/{t}/operator/photos", headers=H).json()["photos"]}
        assert pid not in listed
        assert c.get(f"/demo/{t}/operator/photos/{pid}/preview", headers=H).status_code == 404
        r = c.post(f"/demo/{t}/operator/photos/{pid}/state", headers=H,
                   json={"publication_state": "private", "do_not_publish": True})
        assert r.status_code == 404
    # the failed cross-tenant writes changed nothing in school
    row = c.get(f"/demo/{SCHOOL}/photos/{pid}")
    assert row.status_code == 200 and row.json()["publication_state"] == "published"


def test_operator_state_writes_audit(op):
    t = PRO
    p = _private(op, t)
    op.post(f"/demo/{t}/operator/photos/{p['id']}/state", headers=H,
            json={"publication_state": "published", "do_not_publish": False})
    try:
        h = demo_store.list_audit(t, p["id"], operator=True)
        assert h[-1]["action"] == "published" and h[-1]["actor_role"] == "Operator"
    finally:
        op.post(f"/demo/{t}/operator/photos/{p['id']}/state", headers=H,
                json={"publication_state": "private", "do_not_publish": False})


def test_state_body_validation(op):
    r = op.post(f"/demo/{PRO}/operator/photos/1/state", headers=H,
                json={"publication_state": "bogus", "do_not_publish": False})
    assert r.status_code == 422


# (m)
@pytest.mark.parametrize("q", ["' OR '1'='1", "'; DROP TABLE photos;--", "%", "_", "%%", "\\", "a%b", "\"", "😀"])
def test_search_injection_and_wildcards(client, q):
    r = client.get(f"/demo/{PRO}/search", params={"q": q})
    assert r.status_code == 200
    assert r.json()["results"] == []
    assert client.get(f"/demo/{PRO}/search").json()["count"] > 0  # table intact


def test_search_filters_and_bad_dates(client):
    base = client.get(f"/demo/{SCHOOL}/search").json()["count"]
    team = client.get(f"/demo/{SCHOOL}/search", params={"team": "U15A Cricket"}).json()
    assert 0 < team["count"] < base
    assert client.get(f"/demo/{SCHOOL}/search", params={"date_from": "2026-04-01"}).json()["count"] < base
    assert client.get(f"/demo/{SCHOOL}/search", params={"date_from": "x'; --"}).status_code == 422


def test_preview_headers_and_cors(client):
    pid = client.get(f"/demo/{PRO}/search").json()["results"][0]["id"]
    r = client.get(f"/demo/{PRO}/photos/{pid}/preview")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/jpeg"
    assert r.headers["cache-control"] == "no-cache"
    assert r.headers.get("etag") and r.headers.get("last-modified")
    assert r.headers["x-robots-tag"] == "noindex, nofollow"
    assert r.content[:2] == b"\xff\xd8"
    ok = client.get("/health", headers={"Origin": "http://localhost:3000"})
    assert ok.headers.get("access-control-allow-origin") == "http://localhost:3000"
    bad = client.get("/health", headers={"Origin": "http://evil.example"})
    assert "access-control-allow-origin" not in bad.headers
    assert client.get("/health").json() == {"status": "ok"}


def test_history_is_sanitised(client):
    pid = client.get(f"/demo/{PRO}/search").json()["results"][0]["id"]
    hist = client.get(f"/demo/{PRO}/photos/{pid}/history").json()["history"]
    assert hist and all(set(h) == {"action", "at", "actor_role"} for h in hist)


def test_home_shape_and_tenants(client):
    home = client.get(f"/demo/{SCHOOL}/home").json()
    assert home["tenant"] == SCHOOL
    assert set(home["stats"]) == {"events", "photos"}
    assert home["stats"]["events"] == len(home["events"]) == 3
    assert {t["slug"] for t in client.get("/demo/tenants").json()["tenants"]} == {PRO, SCHOOL, GOV}
    for bad in ("abc", "-1", "1.5", "999999999999999999999"):
        r = client.get(f"/demo/{PRO}/photos/{bad}")
        assert r.status_code == 404


# (n)
def test_app_refuses_uploads_dir(monkeypatch):
    monkeypatch.setenv("DEMO_DATA_DIR", str(REPO / "uploads"))
    with pytest.raises(demo_store.DemoConfigError):
        with TestClient(demo_app.app):
            pass
    monkeypatch.delenv("DEMO_DATA_DIR")
    with pytest.raises(demo_store.DemoConfigError):
        with TestClient(demo_app.app):
            pass


def test_search_matches_people_and_department(client):
    assert client.get(f"/demo/{PRO}/search", params={"q": "ayanda"}).json()["count"] >= 2
    assert client.get(f"/demo/{GOV}/search", params={"q": "public works"}).json()["count"] >= 1
    assert client.get(f"/demo/{GOV}/search", params={"q": "lerato sample"}).json()["count"] >= 1
