"""The watermark/seed pipeline must keep working when no system TTF exists."""

import random
import sys
from pathlib import Path

from PIL import Image

import process_image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import seed_demo  # noqa: E402


class _NoFontPath:
    """Stand-in for pathlib.Path whose .exists() is always False."""

    def __init__(self, *_a):
        pass

    def exists(self):
        return False


def test_watermark_falls_back_without_system_fonts(tmp_path, monkeypatch):
    src = tmp_path / "a.jpg"
    Image.new("RGB", (800, 600), (10, 80, 120)).save(src, "JPEG")
    monkeypatch.setattr(process_image, "Path", _NoFontPath)
    out = tmp_path / "preview.jpg"
    process_image._apply_watermark(str(src), str(out), text="© Pro SportLens DEMO")
    monkeypatch.undo()
    assert out.is_file() and out.stat().st_size > 0
    with Image.open(out) as im:
        assert im.size == (800, 600)


def test_seed_image_falls_back_without_system_fonts(tmp_path, monkeypatch):
    monkeypatch.setattr(process_image, "Path", _NoFontPath)
    out = tmp_path / "s.jpg"
    seed_demo.synth_jpeg(out, random.Random("x"), "#0B6E4F", "#001")
    monkeypatch.undo()
    with Image.open(out) as im:
        assert im.size == (seed_demo.WIDTH, seed_demo.HEIGHT)
