import sys
from pathlib import Path

import pytest
from PIL import Image

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))

import demo_store  # noqa: E402
import demo_tenants  # noqa: E402
import seed_demo  # noqa: E402


@pytest.fixture(scope="module")
def seeded(tmp_path_factory):
    root = tmp_path_factory.mktemp("seed") / "demo_data"
    summary = seed_demo.seed_all(root)
    return root, summary


def test_seed_counts_and_isolation(seeded):
    root, summary = seeded
    for t in demo_tenants.list_tenants():
        assert 9 <= summary[t.slug]["created"] <= 12
        assert (root / t.slug / "demo.db").is_file()
        events = demo_store.list_events(t.slug, operator=True, data_dir=root)
        assert len(events) == 3


def test_seed_states_per_tenant(seeded):
    root, _ = seeded
    for t in demo_tenants.list_tenants():
        photos = demo_store.list_operator_photos(t.slug, data_dir=root)
        assert any(p["publication_state"] == "private" for p in photos)
        assert any(p["do_not_publish"] for p in photos)
        assert sum(1 for p in photos if p["publication_state"] == "published" and not p["do_not_publish"]) >= 6


def test_seed_media_synthetic_and_watermarked(seeded):
    root, _ = seeded
    for t in demo_tenants.list_tenants():
        photos = demo_store.list_operator_photos(t.slug, data_dir=root)
        previews = [demo_store.get_preview_file(t.slug, p["id"], True, data_dir=root) for p in photos]
        assert all(p is not None for p in previews)
        assert len({p.read_bytes() for p in previews}) == len(previews)
        with Image.open(previews[0]) as im:
            assert im.size[0] == 1600


def test_seed_year_and_fields(seeded):
    root, _ = seeded
    pro = demo_store.list_operator_photos("pro-sportlens", data_dir=root)
    assert all(p["event_date"].startswith("2026-") for p in pro)
    assert all(p["location"] is None for p in pro)  # location is not enabled for pro
    assert all(p["department"] is None for p in pro)
    assert any(p["rights_holder"] and p["usage_terms"] for p in pro)
    gov = demo_store.list_operator_photos("government-media-archive", data_dir=root)
    assert all(p["department"] and p["release_status"] and p["location"] for p in gov)
    assert all(p["team"] is None for p in gov)  # team is not enabled for government
    school = demo_store.list_operator_photos("school-sportlens", data_dir=root)
    assert any(p["team"] == "U15A Cricket" for p in school)


def test_seed_audit_events(seeded):
    root, _ = seeded
    p = demo_store.list_operator_photos("pro-sportlens", data_dir=root)[0]
    actions = [(e["action"], e["actor_role"]) for e in demo_store.list_audit("pro-sportlens", p["id"], True, data_dir=root)]
    assert ("ingested", "Archive operator") in actions
    assert ("published", "Communications officer") in actions


def test_seed_is_idempotent(tmp_path):
    root = tmp_path / "d"
    first = seed_demo.seed_all(root)
    second = seed_demo.seed_all(root)
    assert all(v["created"] == 0 for v in second.values())
    assert all(second[k]["existing"] == first[k]["created"] for k in first)
    for t in demo_tenants.list_tenants():
        assert len(demo_store.list_operator_photos(t.slug, data_dir=root)) == first[t.slug]["created"]


def test_seed_refuses_uploads_dir():
    with pytest.raises(demo_store.DemoConfigError):
        seed_demo.seed_all(REPO / "uploads" / "demo")
    assert seed_demo.main(["--data-dir", str(REPO / "uploads" / "demo")]) == 2


def test_seed_has_multiple_photographers_per_tenant(seeded):
    root, _ = seeded
    for t in demo_tenants.list_tenants():
        names = demo_store.list_photographers(t.slug, data_dir=root)
        assert len(names) >= 2, t.slug
        # and they shot different events (continuity across photographers)
        by_event = {}
        for p in demo_store.list_operator_photos(t.slug, data_dir=root):
            by_event.setdefault(p["event_headline"], set()).add(p["photographer"])
        assert len({next(iter(v)) for v in by_event.values()}) >= 2


def test_seed_stores_basenames_only(seeded):
    import sqlite3
    root, _ = seeded
    for t in demo_tenants.list_tenants():
        con = sqlite3.connect(root / t.slug / "demo.db")
        for orig, prev in con.execute("SELECT original_path, preview_path FROM photos"):
            assert "/" not in orig and "/" not in prev
            assert (root / t.slug / "media" / prev).is_file()
        con.close()
