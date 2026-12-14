import inspect

from PIL import Image, ImageChops

import process_image


def _make_jpg(path):
    Image.new("RGB", (800, 600), (30, 90, 160)).save(path, "JPEG")


def test_default_watermark_text_signature():
    sig = inspect.signature(process_image._apply_watermark)
    assert sig.parameters["text"].default == "© The Sport Collective"
    assert inspect.signature(process_image.process_image).parameters["watermark_text"].default is None


def test_default_and_explicit_default_are_byte_identical(tmp_path):
    src = tmp_path / "a.jpg"
    _make_jpg(src)
    process_image._apply_watermark(str(src), str(tmp_path / "d1.jpg"))
    process_image._apply_watermark(str(src), str(tmp_path / "d2.jpg"), text="© The Sport Collective")
    assert (tmp_path / "d1.jpg").read_bytes() == (tmp_path / "d2.jpg").read_bytes()


def test_custom_text_changes_preview(tmp_path):
    src = tmp_path / "a.jpg"
    _make_jpg(src)
    process_image._apply_watermark(str(src), str(tmp_path / "d.jpg"))
    process_image._apply_watermark(str(src), str(tmp_path / "c.jpg"), text="© Pro SportLens DEMO")
    assert (tmp_path / "d.jpg").read_bytes() != (tmp_path / "c.jpg").read_bytes()


def test_process_image_custom_watermark_runs(tmp_path):
    src = tmp_path / "IMG_1.jpg"
    _make_jpg(src)
    out_default = process_image.process_image(str(src), str(tmp_path / "o1"))
    out_custom = process_image.process_image(str(src), str(tmp_path / "o2"), watermark_text="© X DEMO")
    assert out_default["success"] and out_custom["success"]
    assert (
        open(out_default["preview_path"], "rb").read()
        != open(out_custom["preview_path"], "rb").read()
    )
    assert out_default["content_sha256"] == out_custom["content_sha256"]
