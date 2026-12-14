"""Review-fix regression tests for the demo backend (paths, caching, slugs,
read-only reads, tenant field governance, operator surface, CORS)."""

import os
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
H = {"X-Operator-Key": KEY}
VIS_SQL = "publication_state='published' AND do_not_publish=0"


@pytest.fixture(scope="module")
def seeded_master(tmp_path_factory):
    d = tmp_path_factory.mktemp("master") / "demo_data"
    seed_demo.seed_all(d)
    return d


@pytest.fixture
def root(seeded_master, tmp_path, monkeypatch):
    """A private writable copy of the seeded data for each test."""
    d = tmp_path / "demo_data"
    shutil.copytree(seeded_master, d)
    monkeypatch.setenv("DEMO_DATA_DIR", str(d))
    monkeypatch.delenv("DEMO_OPERATOR_KEY", raising=False)
    return d


@pytest.fixture
def client(root):
    with TestClient(demo_app.app) as c:
        yield c


def sql(root, tenant, query, params=()):
    con = sqlite3.connect(root / tenant / "demo.db")
    try:
        with con:
            cur = con.execute(query, params)
            return cur.fetchall()
    finally:
        con.close()


def first_visible(client, tenant=PRO):
    return client.get(f"/demo/{tenant}/search").json()["results"][0]


# ── 1. preview path safety ───────────────────────────────────────────

@pytest.mark.parametrize("bad", [
    "/etc/passwd", "../x.jpg", "..", ".", "a/b.jpg", "a\\b.jpg", "x\x00.jpg", "",
    "../../../../etc/passwd", "sub/../../x.jpg",
])
def test_tampered_preview_name_is_404(root, client, bad, monkeypatch):
    pid = first_visible(client)["id"]
    sql(root, PRO, "UPDATE photos SET preview_path=? WHERE id=?", (bad, pid))
    assert client.get(f"/demo/{PRO}/photos/{pid}/preview").status_code == 404
    monkeypatch.setenv("DEMO_OPERATOR_KEY", KEY)
    assert client.get(f"/demo/{PRO}/operator/photos/{pid}/preview", headers=H).status_code == 404


def test_preview_symlink_outside_media_is_404(root, client, tmp_path):
    pid = first_visible(client)["id"]
    name = sql(root, PRO, "SELECT preview_path FROM photos WHERE id=?", (pid,))[0][0]
    outside = tmp_path / "outside.jpg"
    outside.write_bytes(b"\xff\xd8secret")
    target = root / PRO / "media" / name
    assert client.get(f"/demo/{PRO}/photos/{pid}/preview").status_code == 200
    target.unlink()
    target.symlink_to(outside)
    assert client.get(f"/demo/{PRO}/photos/{pid}/preview").status_code == 404


def test_db_holds_basenames_and_data_dir_is_relocatable(root, tmp_path, monkeypatch):
    for tenant in (PRO, SCHOOL, GOV):
        for orig, prev in sql(root, tenant, "SELECT original_path, preview_path FROM photos"):
            assert "/" not in orig and "/" not in prev
    with TestClient(demo_app.app) as c:
        pid = first_visible(c)["id"]
        before = c.get(f"/demo/{PRO}/photos/{pid}/preview").content
    moved = tmp_path / "elsewhere" / "copy_of_data"
    shutil.copytree(root, moved)
    shutil.rmtree(root)
    monkeypatch.setenv("DEMO_DATA_DIR", str(moved))
    with TestClient(demo_app.app) as c:
        r = c.get(f"/demo/{PRO}/photos/{pid}/preview")
        assert r.status_code == 200 and r.content == before


def test_ingest_converts_absolute_and_nested_pipeline_paths(tmp_path, monkeypatch):
    d = tmp_path / "demo_data"
    monkeypatch.setenv("DEMO_DATA_DIR", str(d))
    demo_store.init_tenant(SCHOOL)
    nested = demo_store.tenant_media_dir(SCHOOL) / "Some_Photog" / "2026-01-01-event"
    nested.mkdir(parents=True)
    (nested / "original_a.jpg").write_bytes(b"o")
    (nested / "preview_a.jpg").write_bytes(b"\xff\xd8p")
    pid = demo_store.ingest_from_pipeline_result(SCHOOL, {
        "success": True, "content_sha256": "a" * 64, "headline": "H",
        "original_path": str(nested / "original_a.jpg"),
        "preview_path": str(nested / "preview_a.jpg"), "iptc": {},
    })
    prev, orig = sql(d, SCHOOL, "SELECT preview_path, original_path FROM photos")[0]
    assert (prev, orig) == ("a" * 16 + "_preview_a.jpg", "original_a.jpg")
    path = demo_store.get_preview_file(SCHOOL, pid, operator=True)
    assert path == (d / SCHOOL / "media" / ("a" * 16 + "_preview_a.jpg")).resolve()


def _result(src_dir, sha, body):
    src_dir.mkdir(parents=True, exist_ok=True)
    (src_dir / "original.jpg").write_bytes(b"o" + body)
    (src_dir / "preview.jpg").write_bytes(body)
    return {"success": True, "content_sha256": sha, "headline": "H", "iptc": {},
            "original_path": str(src_dir / "original.jpg"),
            "preview_path": str(src_dir / "preview.jpg")}


def test_same_preview_basename_does_not_collide(tmp_path, monkeypatch):
    d = tmp_path / "demo_data"
    monkeypatch.setenv("DEMO_DATA_DIR", str(d))
    r1 = _result(tmp_path / "p1", "1" * 64, b"\xff\xd8ONE")
    r2 = _result(tmp_path / "p2", "2" * 64, b"\xff\xd8TWO")
    id1 = demo_store.ingest_from_pipeline_result(SCHOOL, r1)
    id2 = demo_store.ingest_from_pipeline_result(SCHOOL, r2)
    assert id1 != id2
    f1 = demo_store.get_preview_file(SCHOOL, id1, operator=True)
    f2 = demo_store.get_preview_file(SCHOOL, id2, operator=True)
    assert f1 != f2
    assert f1.read_bytes() == b"\xff\xd8ONE" and f2.read_bytes() == b"\xff\xd8TWO"
    assert f1.name == "1" * 16 + "_preview.jpg"
    assert demo_store._safe_name(f1.name) == f1.name


def test_insert_failure_leaves_pipeline_file_in_place(tmp_path, monkeypatch):
    d = tmp_path / "demo_data"
    monkeypatch.setenv("DEMO_DATA_DIR", str(d))
    r = _result(tmp_path / "p1", "3" * 64, b"\xff\xd8X")

    def boom(*a, **k):
        raise RuntimeError("insert failed")

    monkeypatch.setattr(demo_store, "_add_audit", boom)
    with pytest.raises(RuntimeError):
        demo_store.ingest_from_pipeline_result(SCHOOL, r)
    assert Path(r["preview_path"]).read_bytes() == b"\xff\xd8X"
    assert not list(demo_store.tenant_media_dir(SCHOOL).glob("*_preview.jpg"))
    assert sql(d, SCHOOL, "SELECT COUNT(*) FROM photos")[0][0] == 0


# ── 2. cache headers ─────────────────────────────────────────────────

def test_json_no_store_and_preview_no_cache(client):
    for url in ("/health", "/demo/tenants", f"/demo/{PRO}/home", f"/demo/{PRO}/search",
                f"/demo/{PRO}/photos/987654", "/demo/unknown/home"):
        assert client.get(url).headers["cache-control"] == "no-store", url
    pid = first_visible(client)["id"]
    r = client.get(f"/demo/{PRO}/photos/{pid}/preview")
    assert r.headers["cache-control"] == "no-cache"
    assert r.headers["etag"] and r.headers["last-modified"]


def test_dnp_takes_effect_on_the_very_next_preview_request(root, client, monkeypatch):
    pid = first_visible(client)["id"]
    url = f"/demo/{PRO}/photos/{pid}/preview"
    r = client.get(url)
    assert r.status_code == 200
    monkeypatch.setenv("DEMO_OPERATOR_KEY", KEY)
    assert client.post(f"/demo/{PRO}/operator/photos/{pid}/state", headers=H,
                       json={"publication_state": "published", "do_not_publish": True}).status_code == 200
    # a revalidation carrying the old ETag must not be answered from cache
    assert client.get(url, headers={"If-None-Match": r.headers["etag"]}).status_code == 404
    assert client.get(url).status_code == 404


# ── 4. slugs computed from visible headlines only ────────────────────

def _fake(root, n, headline):
    media = demo_store.tenant_media_dir(SCHOOL)
    media.mkdir(parents=True, exist_ok=True)
    (media / f"p{n}.jpg").write_bytes(b"\xff\xd8%d" % n)
    return {"success": True, "content_sha256": f"{n:064x}", "headline": headline,
            "original_path": str(media / f"o{n}.jpg"), "preview_path": str(media / f"p{n}.jpg"),
            "iptc": {"caption/abstract": f"c{n}"}}


def test_private_headline_never_changes_public_slug(tmp_path, monkeypatch):
    monkeypatch.setenv("DEMO_DATA_DIR", str(tmp_path / "d"))
    pub = demo_store.ingest_from_pipeline_result(SCHOOL, _fake(tmp_path, 1, "AB"))
    demo_store.set_state(SCHOOL, pub, "published", False, "Op")
    alone = demo_store.list_events(SCHOOL)[0]["slug"]
    assert alone == "ab"
    priv = demo_store.ingest_from_pipeline_result(SCHOOL, _fake(tmp_path, 2, "A/B"))  # stays private
    ev = demo_store.list_events(SCHOOL)
    assert [e["slug"] for e in ev] == ["ab"]
    assert demo_store.get_event(SCHOOL, "ab")["photos"][0]["event_slug"] == "ab"
    assert demo_store.get_photo(SCHOOL, pub)["event_slug"] == "ab"
    assert [p["id"] for p in demo_store.search(SCHOOL, event="ab")] == [pub]
    # operators see every headline, so the colliding pair is disambiguated
    op_slugs = {e["headline"]: e["slug"] for e in demo_store.list_events(SCHOOL, operator=True)}
    assert op_slugs["AB"] != "ab" and op_slugs["A/B"] != op_slugs["AB"]
    # publishing the second one is what changes the public slug
    demo_store.set_state(SCHOOL, priv, "published", False, "Op")
    slugs = [e["slug"] for e in demo_store.list_events(SCHOOL)]
    assert len(set(slugs)) == 2 and "ab" not in slugs


def test_event_detail_with_hidden_slug_is_404(tmp_path, monkeypatch):
    monkeypatch.setenv("DEMO_DATA_DIR", str(tmp_path / "d"))
    pid = demo_store.ingest_from_pipeline_result(SCHOOL, _fake(tmp_path, 1, "Only Private"))
    assert demo_store.get_event(SCHOOL, "only-private") is None
    assert demo_store.get_event(SCHOOL, "only-private", operator=True) is not None
    assert pid


# ── 5. strict id / date matching ─────────────────────────────────────

@pytest.mark.parametrize("bad", ["12%0A", "1%0A", "%0A12", "12%20", "١٢", "1_2", "+12"])
def test_trailing_newline_and_odd_ids_are_404(client, bad):
    pid = first_visible(client)["id"]
    assert client.get(f"/demo/{PRO}/photos/{pid}").status_code == 200
    for suffix in ("", "/preview", "/history"):
        assert client.get(f"/demo/{PRO}/photos/{bad}{suffix}").status_code == 404


def test_store_regexes_use_fullmatch():
    assert demo_store._coerce_id("12\n") is None
    assert demo_store._coerce_id("١٢") is None
    assert demo_store._coerce_id("12") == 12
    with pytest.raises(ValueError):  # validated before any DB access
        demo_store.search(PRO, date_from="2026-01-01\n")
    assert demo_store._ISO_DATE_RE.fullmatch("2026-01-01\n") is None
    assert demo_store._ISO_DATE_RE.fullmatch("٢٠٢٦-01-01") is None


# ── 6. reads do not write ────────────────────────────────────────────

def _snapshot(root):
    return sorted((str(p.relative_to(root)), p.stat().st_mtime_ns, p.stat().st_size)
                  for p in root.rglob("*") if p.is_file() or p.is_dir())


def test_public_reads_do_not_modify_data_dir(root, client):
    before = _snapshot(root)
    pid = first_visible(client)["id"]
    for t in (PRO, SCHOOL, GOV):
        for tail in ("home", "events", "search", "search?q=a&photographer=x"):
            client.get(f"/demo/{t}/{tail}")
    for tail in ("", "/preview", "/history"):
        client.get(f"/demo/{PRO}/photos/{pid}{tail}")
    assert _snapshot(root) == before


def test_read_with_missing_tenant_db_does_not_create_it(root, client):
    shutil.rmtree(root / PRO)
    r = client.get(f"/demo/{PRO}/home")
    assert r.status_code == 503 and str(root) not in r.text
    assert not (root / PRO).exists()


def test_public_connection_is_read_only(root):
    con = demo_store._connect(PRO)
    with pytest.raises(sqlite3.OperationalError):
        con.execute("UPDATE photos SET caption='x'")
    con.close()


# ── 7. tenant enabled_fields ─────────────────────────────────────────

ALLOWED = {"id", "tenant", "caption", "event_headline", "event_slug", "event_date", "location",
           "people", "team", "department", "rights_holder", "usage_terms", "release_status",
           "photographer", "keywords", "publication_state", "preview_url"}
GOVERNED = ("people", "team", "department", "rights_holder", "usage_terms", "release_status", "location")


@pytest.mark.parametrize("tenant", [PRO, SCHOOL, GOV])
def test_disabled_fields_are_blank_and_key_set_is_stable(client, tenant):
    enabled = set(client.get("/demo/tenants").json()["tenants"][
        [t["slug"] for t in client.get("/demo/tenants").json()["tenants"]].index(tenant)]["enabled_fields"])
    seen_value = set()
    for p in client.get(f"/demo/{tenant}/search").json()["results"]:
        assert set(p) == ALLOWED
        for f in GOVERNED:
            if f in enabled:
                seen_value.add(f) if p[f] else None
            else:
                assert p[f] in (None, []), (tenant, f)
    assert seen_value, "enabled fields should carry data"
    for e in client.get(f"/demo/{tenant}/events").json()["events"]:
        if "location" not in enabled:
            assert e["location"] is None


def test_search_ignores_disabled_fields(tmp_path, monkeypatch):
    d = tmp_path / "d"
    monkeypatch.setenv("DEMO_DATA_DIR", str(d))
    res = {"success": True, "headline": "Event One", "iptc": {
        "caption/abstract": "plain", "keywords": ["person:Zed Fictional", "team:Red Team",
                                                  "dept:Roads Dept", "release:Cleared"]}}
    for tenant, n in ((PRO, 1), (GOV, 2)):
        media = demo_store.tenant_media_dir(tenant)
        media.mkdir(parents=True, exist_ok=True)
        (media / f"p{n}.jpg").write_bytes(b"\xff\xd8")
        r = dict(res, content_sha256=f"{n:064x}", original_path=str(media / f"o{n}.jpg"),
                 preview_path=str(media / f"p{n}.jpg"))
        pid = demo_store.ingest_from_pipeline_result(tenant, r)
        demo_store.set_state(tenant, pid, "published", False, "Op")
    # pro: department/release_status/team? -> department disabled, team enabled
    assert demo_store.search(PRO, q="Roads") == []
    assert len(demo_store.search(PRO, q="Red")) == 1
    assert len(demo_store.search(PRO, q="Zed")) == 1
    # government: team and people disabled, department enabled
    assert demo_store.search(GOV, q="Red") == []
    assert demo_store.search(GOV, q="Zed") == []
    assert len(demo_store.search(GOV, q="Roads")) == 1
    # a filter on a disabled field is ignored, not applied
    assert len(demo_store.search(GOV, team="Nonexistent")) == 1
    assert demo_store.search(PRO, team="Nonexistent") == []


# ── photographer filter / facet ──────────────────────────────────────

@pytest.mark.parametrize("tenant", [PRO, SCHOOL, GOV])
def test_photographer_facet_and_filter(client, tenant):
    names = client.get(f"/demo/{tenant}/home").json()["photographers"]
    assert len(names) >= 2
    everything = client.get(f"/demo/{tenant}/search").json()["results"]
    for name in names:
        got = client.get(f"/demo/{tenant}/search", params={"photographer": name.lower()}).json()
        assert got["count"] > 0
        assert {p["photographer"] for p in got["results"]} == {name}
        assert got["count"] == sum(1 for p in everything if p["photographer"] == name)
    assert client.get(f"/demo/{tenant}/search", params={"photographer": "Nobody"}).json()["count"] == 0


def test_photographer_facet_hides_photographers_with_only_hidden_photos(tmp_path, monkeypatch):
    monkeypatch.setenv("DEMO_DATA_DIR", str(tmp_path / "d"))
    r = _fake(tmp_path, 1, "E")
    r["photographer"] = "Hidden Person"
    pid = demo_store.ingest_from_pipeline_result(SCHOOL, r)
    assert demo_store.list_photographers(SCHOOL) == []
    assert demo_store.list_photographers(SCHOOL, operator=True) == ["Hidden Person"]
    demo_store.set_state(SCHOOL, pid, "published", False, "Op")
    assert demo_store.list_photographers(SCHOOL) == ["Hidden Person"]


# ── 8. covers / counts exclude hidden photos ─────────────────────────

def test_cover_and_count_never_include_hidden_photos(root, monkeypatch):
    # Make the LOWEST id of every event hidden, then check independently via SQL.
    for tenant in (PRO, SCHOOL, GOV):
        rows = sql(root, tenant, "SELECT headline, MIN(id) FROM photos GROUP BY headline")
        for n, (_h, low) in enumerate(rows):
            if n % 2 == 0:
                sql(root, tenant, "UPDATE photos SET do_not_publish=1 WHERE id=?", (low,))
            else:
                sql(root, tenant, "UPDATE photos SET publication_state='private' WHERE id=?", (low,))
    with TestClient(demo_app.app) as c:
        for tenant in (PRO, SCHOOL, GOV):
            expected = {h: (cnt, cover) for h, cnt, cover in sql(
                root, tenant,
                f"SELECT headline, COUNT(*), MIN(id) FROM photos WHERE {VIS_SQL} GROUP BY headline")}
            hidden = {i for (i,) in sql(root, tenant, f"SELECT id FROM photos WHERE NOT ({VIS_SQL})")}
            events = c.get(f"/demo/{tenant}/events").json()["events"]
            assert {e["headline"] for e in events} == set(expected)
            for e in events:
                cnt, cover = expected[e["headline"]]
                assert e["photo_count"] == cnt
                assert e["cover_photo_id"] == cover and cover not in hidden
                assert c.get(e["cover_preview_url"]).status_code == 200
            total = sum(v[0] for v in expected.values())
            assert c.get(f"/demo/{tenant}/home").json()["stats"] == {"events": len(expected), "photos": total}


# ── 8b. operator surface: consistent 404 / 401 ───────────────────────

OP_ROUTES = [
    ("get", f"/demo/{PRO}/operator/photos", None),
    ("get", f"/demo/{PRO}/operator/photos/1/preview", None),
    ("post", f"/demo/{PRO}/operator/photos/1/state", {"publication_state": "bogus"}),
    ("post", f"/demo/{PRO}/operator/photos/999999/state", {"publication_state": "published", "do_not_publish": False}),
    ("post", f"/demo/{PRO}/operator/photos/abc/state", {}),
]


def _call(c, method, url, body, headers=None):
    return getattr(c, method)(url, headers=headers or {}, **({"json": body} if body is not None else {}))


@pytest.mark.parametrize("method,url,body", OP_ROUTES)
def test_operator_routes_404_when_key_unset(client, method, url, body):
    for headers in (None, H, {"X-Operator-Key": ""}):
        assert _call(client, method, url, body, headers).status_code == 404


@pytest.mark.parametrize("method,url,body", OP_ROUTES)
def test_operator_routes_401_when_key_set_and_wrong(client, monkeypatch, method, url, body):
    monkeypatch.setenv("DEMO_OPERATOR_KEY", KEY)
    for headers in (None, {"X-Operator-Key": "wrong"}, {"X-Operator-Key": ""}, {"X-Operator-Key": KEY + "x"}):
        assert _call(client, method, url, body, headers).status_code == 401


# ── 8c. CORS wildcard refusal ────────────────────────────────────────

@pytest.mark.parametrize("value", ["*", "http://localhost:3000,*", "https://*.example.com"])
def test_wildcard_cors_refused_at_startup(root, monkeypatch, value):
    monkeypatch.setenv("DEMO_CORS_ORIGINS", value)
    with pytest.raises(demo_store.DemoConfigError):
        with TestClient(demo_app.app):
            pass


def test_wildcard_cors_refused_at_import(tmp_path):
    env = {k: v for k, v in os.environ.items() if k != "DEMO_DATA_DIR"}
    env["DEMO_CORS_ORIGINS"] = "*"
    out = subprocess.run(
        [sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {str(REPO)!r}); import demo_app"],
        capture_output=True, text=True, env=env, cwd=str(tmp_path), timeout=60)
    assert out.returncode != 0 and "DEMO_CORS_ORIGINS" in out.stderr
