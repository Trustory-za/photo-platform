"""B2: preview identity. Full-hash validation, full-hash preview names, no
overwrite / aliasing of different content, atomic ingest (file + DB)."""

import hashlib
import sqlite3
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))

import demo_app  # noqa: E402
import demo_store  # noqa: E402

T = "school-sportlens"
KEY = "identity-test-key"


@pytest.fixture
def root(tmp_path, monkeypatch):
    d = tmp_path.resolve() / "demo_data"
    monkeypatch.setenv("DEMO_DATA_DIR", str(d))
    monkeypatch.setenv("DEMO_OPERATOR_KEY", KEY)
    return d


def result(src_dir: Path, sha: str, body: bytes, name: str = "preview.jpg") -> dict:
    src_dir.mkdir(parents=True, exist_ok=True)
    (src_dir / "original.jpg").write_bytes(b"o" + body)
    (src_dir / name).write_bytes(body)
    return {"success": True, "content_sha256": sha, "headline": "H", "iptc": {},
            "original_path": str(src_dir / "original.jpg"),
            "preview_path": str(src_dir / name)}


def rows(root):
    con = sqlite3.connect(root / T / "demo.db")
    try:
        return con.execute("SELECT id, content_sha256, preview_path FROM photos ORDER BY id").fetchall()
    finally:
        con.close()


def media_files(root):
    m = root / T / "media"
    return sorted(p.name for p in m.iterdir()) if m.exists() else []


# ── hash validation ──────────────────────────────────────────────────

BAD_HASHES = [
    "a" * 63,
    "a" * 65,
    "g" * 64,
    "a" * 32 + " " + "a" * 31,
    "a" * 63 + "\x00",
    "\x00" + "a" * 63,
    "٠" * 64,            # Arabic-indic digits
    "０" * 64,            # fullwidth digits
    "a" * 60 + "/../",
    "",
    "   ",
    None,
    12345,
    b"a" * 64,
]


@pytest.mark.parametrize("bad", BAD_HASHES)
def test_malformed_hash_is_rejected_before_any_filesystem_or_db_use(bad, root, tmp_path):
    r = result(tmp_path / "src", "0" * 64, b"\xff\xd8X")
    r["content_sha256"] = bad
    with pytest.raises(ValueError):
        demo_store.ingest_from_pipeline_result(T, r)
    assert not root.exists()  # nothing created at all (not even the tenant dir)
    assert Path(r["preview_path"]).read_bytes() == b"\xff\xd8X"


def test_uppercase_and_edge_whitespace_are_normalised(root, tmp_path):
    sha = "ABCDEF0123456789" * 4
    pid = demo_store.ingest_from_pipeline_result(T, result(tmp_path / "s", f"  {sha}\n", b"\xff\xd8U"))
    [(rid, stored, prev)] = rows(root)
    assert stored == sha.lower() and prev == f"{sha.lower()}_preview.jpg"
    assert demo_store.photo_id_by_hash(T, sha) == pid
    assert demo_store.photo_id_by_hash(T, sha.lower()) == pid


def test_photo_id_by_hash_rejects_malformed(root):
    demo_store.init_tenant(T)
    for bad in ("a" * 63, "g" * 64, None, "a" * 63 + "\x00"):
        assert demo_store.photo_id_by_hash(T, bad) is None


# ── full-hash preview names / collisions ─────────────────────────────

def test_same_16_char_prefix_and_same_basename_do_not_alias(root, tmp_path):
    prefix = "0123456789abcdef"
    sha1, sha2 = prefix + "0" * 48, prefix + "1" * 48
    id1 = demo_store.ingest_from_pipeline_result(T, result(tmp_path / "a", sha1, b"\xff\xd8ONE"))
    id2 = demo_store.ingest_from_pipeline_result(T, result(tmp_path / "b", sha2, b"\xff\xd8TWO"))
    rs = rows(root)
    assert len(rs) == 2 and id1 != id2
    p1, p2 = rs[0][2], rs[1][2]
    assert p1 != p2
    assert p1 == f"{sha1}_preview.jpg" and p2 == f"{sha2}_preview.jpg"
    assert (root / T / "media" / p1).read_bytes() == b"\xff\xd8ONE"
    assert (root / T / "media" / p2).read_bytes() == b"\xff\xd8TWO"

    client = TestClient(demo_app.app)
    h = {"X-Operator-Key": KEY}
    for pid in (id1, id2):
        demo_store.set_state(T, pid, "published", False, "Operator")
    assert client.get(f"/demo/{T}/photos/{id1}/preview").content == b"\xff\xd8ONE"
    assert client.get(f"/demo/{T}/photos/{id2}/preview").content == b"\xff\xd8TWO"
    assert client.get(f"/demo/{T}/operator/photos/{id1}/preview", headers=h).content == b"\xff\xd8ONE"
    assert client.get(f"/demo/{T}/operator/photos/{id2}/preview", headers=h).content == b"\xff\xd8TWO"


def test_existing_destination_with_different_bytes_is_refused_and_untouched(root, tmp_path):
    sha = "ab" * 32
    demo_store.init_tenant(T)
    dest = root / T / "media" / f"{sha}_preview.jpg"
    dest.write_bytes(b"SOMEONE ELSE'S BYTES")
    before = dest.stat().st_mtime_ns
    r = result(tmp_path / "src", sha, b"\xff\xd8MINE")
    with pytest.raises(demo_store.DemoIngestError):
        demo_store.ingest_from_pipeline_result(T, r)
    assert dest.read_bytes() == b"SOMEONE ELSE'S BYTES" and dest.stat().st_mtime_ns == before
    assert rows(root) == []
    assert media_files(root) == [dest.name]  # no temp leftovers
    assert Path(r["preview_path"]).read_bytes() == b"\xff\xd8MINE"


def test_existing_destination_with_identical_bytes_is_reused(root, tmp_path):
    sha = "cd" * 32
    demo_store.init_tenant(T)
    dest = root / T / "media" / f"{sha}_preview.jpg"
    dest.write_bytes(b"\xff\xd8SAME")
    before = dest.stat().st_mtime_ns
    pid = demo_store.ingest_from_pipeline_result(T, result(tmp_path / "src", sha, b"\xff\xd8SAME"))
    assert [r[0] for r in rows(root)] == [pid]
    assert dest.read_bytes() == b"\xff\xd8SAME" and dest.stat().st_mtime_ns == before
    assert media_files(root) == [dest.name]


def test_symlink_at_destination_is_refused(root, tmp_path):
    sha = "ef" * 32
    demo_store.init_tenant(T)
    target = tmp_path / "elsewhere.jpg"
    target.write_bytes(b"\xff\xd8MINE")  # even identical bytes must not be accepted via a link
    dest = root / T / "media" / f"{sha}_preview.jpg"
    dest.symlink_to(target)
    with pytest.raises(demo_store.DemoIngestError):
        demo_store.ingest_from_pipeline_result(T, result(tmp_path / "src", sha, b"\xff\xd8MINE"))
    assert rows(root) == [] and dest.is_symlink() and target.read_bytes() == b"\xff\xd8MINE"


# ── atomicity (failpoints) ───────────────────────────────────────────

def test_failure_after_placement_rolls_back_db_and_removes_placed_file(root, tmp_path, monkeypatch):
    sha = "12" * 32
    r = result(tmp_path / "src", sha, b"\xff\xd8F1")
    dest = root / T / "media" / f"{sha}_preview.jpg"
    seen = {}

    def boom(*a, **k):
        seen["placed"] = dest.exists()  # the file really was placed first
        raise RuntimeError("failpoint after placement")

    monkeypatch.setattr(demo_store, "_add_audit", boom)
    with pytest.raises(RuntimeError, match="failpoint"):
        demo_store.ingest_from_pipeline_result(T, r)
    assert seen == {"placed": True}
    assert not dest.exists() and media_files(root) == []
    assert rows(root) == []
    assert Path(r["preview_path"]).read_bytes() == b"\xff\xd8F1"
    monkeypatch.undo()
    monkeypatch.setenv("DEMO_DATA_DIR", str(root))
    assert demo_store.ingest_from_pipeline_result(T, r) > 0  # retry works


def test_failure_on_commit_rolls_back_db_and_removes_placed_file(root, tmp_path, monkeypatch):
    sha = "34" * 32
    r = result(tmp_path / "src", sha, b"\xff\xd8F2")
    dest = root / T / "media" / f"{sha}_preview.jpg"
    seen = {}

    def boom(con):
        seen["placed"] = dest.exists()
        raise sqlite3.OperationalError("failpoint on commit")

    monkeypatch.setattr(demo_store, "_commit", boom)
    with pytest.raises(sqlite3.OperationalError):
        demo_store.ingest_from_pipeline_result(T, r)
    assert seen == {"placed": True}
    assert not dest.exists() and media_files(root) == []
    assert rows(root) == []
    assert Path(r["preview_path"]).read_bytes() == b"\xff\xd8F2"


def test_failure_does_not_remove_a_preexisting_identical_destination(root, tmp_path, monkeypatch):
    sha = "56" * 32
    demo_store.init_tenant(T)
    dest = root / T / "media" / f"{sha}_preview.jpg"
    dest.write_bytes(b"\xff\xd8KEEP")
    monkeypatch.setattr(demo_store, "_add_audit", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    with pytest.raises(RuntimeError):
        demo_store.ingest_from_pipeline_result(T, result(tmp_path / "src", sha, b"\xff\xd8KEEP"))
    assert dest.read_bytes() == b"\xff\xd8KEEP"
    assert rows(root) == []


def test_success_moves_source_and_leaves_no_temp_files(root, tmp_path):
    sha = "78" * 32
    r = result(tmp_path / "src", sha, b"\xff\xd8OK")
    pid = demo_store.ingest_from_pipeline_result(T, r)
    assert media_files(root) == [f"{sha}_preview.jpg"]
    assert not Path(r["preview_path"]).exists()  # moved, as before
    assert hashlib.sha256((root / T / "media" / media_files(root)[0]).read_bytes()).hexdigest() == \
        hashlib.sha256(b"\xff\xd8OK").hexdigest()
    assert demo_store.ingest_from_pipeline_result(T, r) == pid  # idempotent by hash
