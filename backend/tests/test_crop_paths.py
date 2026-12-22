import os

import numpy as np
from PIL import Image

from backend.pipeline import (
    _crop_paths,
    _dataset_line,
    _resume_img_count,
    _save_crop,
    list_input_files,
)


def test_crop_paths_first_folder():
    relative, absolute = _crop_paths(1, "/out")
    assert relative == "crops/0/image_00001.webp"
    assert absolute == os.path.join("/out", "crops", "0", "image_00001.webp")


def test_crop_paths_last_of_first_folder():
    relative, _ = _crop_paths(9999, "/out")
    assert relative == "crops/0/image_09999.webp"


def test_crop_paths_rolls_over_to_next_folder_at_10000():
    relative, _ = _crop_paths(10000, "/out")
    assert relative == "crops/1/image_10000.webp"


def test_resume_img_count_starts_at_one_when_no_crops_dir(tmp_path):
    assert _resume_img_count(str(tmp_path)) == 1


def test_resume_img_count_starts_at_one_when_crops_dir_empty(tmp_path):
    (tmp_path / "crops").mkdir()
    assert _resume_img_count(str(tmp_path)) == 1


def test_resume_img_count_continues_from_max_across_folders(tmp_path):
    (tmp_path / "crops" / "0").mkdir(parents=True)
    (tmp_path / "crops" / "0" / "image_00001.webp").write_bytes(b"x")
    (tmp_path / "crops" / "0" / "image_09999.webp").write_bytes(b"x")
    (tmp_path / "crops" / "1").mkdir()
    (tmp_path / "crops" / "1" / "image_10042.webp").write_bytes(b"x")

    assert _resume_img_count(str(tmp_path)) == 10043


def test_resume_img_count_ignores_files_from_the_old_uuid_scheme(tmp_path):
    """Папки, размеченные до перехода на сквозную нумерацию, могут содержать
    старые crop_<uuid>.webp — они не должны ломать резюмирование или
    учитываться в максимуме."""
    crops_dir = tmp_path / "crops"
    crops_dir.mkdir()
    (crops_dir / "crop_deadbeefcafe.webp").write_bytes(b"x")

    assert _resume_img_count(str(tmp_path)) == 1


def test_save_crop_creates_parent_dirs_and_writes_file(tmp_path):
    absolute = str(tmp_path / "crops" / "0" / "image_00001.webp")
    crop = np.zeros((4, 4, 3), dtype=np.uint8)

    _save_crop(crop, absolute)

    assert os.path.exists(absolute)
    assert Image.open(absolute).size == (4, 4)


def test_save_crop_is_pixel_exact_lossless_webp(tmp_path):
    absolute = str(tmp_path / "crops" / "0" / "image_00001.webp")
    deg_path = str(tmp_path / "crops" / "0" / "image_00002.webp")
    crop = np.random.default_rng(0).integers(0, 256, (20, 60, 3), dtype=np.uint8)

    _save_crop(crop, absolute)
    _save_crop(crop, deg_path, degraded=True)

    assert open(absolute, "rb").read()[12:16] == b"VP8L"
    assert (np.array(Image.open(absolute).convert("RGB")) == crop).all()
    assert open(deg_path, "rb").read()[12:16] == b"VP8 "
    assert os.path.getsize(deg_path) < os.path.getsize(absolute)


def test_list_input_files_matches_extensions_case_insensitively_and_sorts(tmp_path):
    for name in ("b.JPG", "a.png", "c.TIF", "d.Pdf", "notes.txt"):
        (tmp_path / name).write_bytes(b"x")
    (tmp_path / "sub.png").mkdir()

    images, pdfs = list_input_files(str(tmp_path))

    assert [os.path.basename(p) for p in images] == ["a.png", "b.JPG", "c.TIF"]
    assert [os.path.basename(p) for p in pdfs] == ["d.Pdf"]


def test_list_input_files_handles_glob_metacharacters_in_dir_name(tmp_path):
    folder = tmp_path / "scan [2026]"
    folder.mkdir()
    (folder / "a.png").write_bytes(b"x")

    images, _ = list_input_files(str(folder))

    assert [os.path.basename(p) for p in images] == ["a.png"]


def test_dataset_line_without_crop_size():
    crop = np.zeros((32, 120, 3), dtype=np.uint8)
    assert _dataset_line("crops/0/a.webp", "текст", crop, False) == "crops/0/a.webp\tтекст\n"


def test_dataset_line_appends_width_then_height():
    crop = np.zeros((32, 120, 3), dtype=np.uint8)
    line = _dataset_line("crops/0/a.webp", "текст", crop, True)
    assert line == "crops/0/a.webp\tтекст\t120\t32\n"


def test_dataset_writer_thread_pool_writes_all_crops_in_order(tmp_path):
    from backend.dataset_io import DatasetWriter

    rng = np.random.default_rng(123)
    crops = [rng.integers(0, 256, (16, 48, 3), dtype=np.uint8) for _ in range(40)]

    with DatasetWriter(str(tmp_path), append_crop_size=True, crop_save_workers=4) as writer:
        for i, crop in enumerate(crops):
            writer.save_line(crop, "good", f"line_{i}")

    lines = (tmp_path / "good.txt").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 40
    for i, line in enumerate(lines):
        rel, text, w, h = line.split("\t")
        assert text == f"line_{i}"
        assert (w, h) == ("48", "16")
        img_path = tmp_path / rel
        assert img_path.exists()
        assert (np.array(Image.open(img_path).convert("RGB")) == crops[i]).all()


def test_dataset_writer_thread_pool_propagates_save_error(tmp_path, monkeypatch):
    import pytest

    from backend import dataset_io
    from backend.dataset_io import DatasetWriter

    def _boom(_crop, _path):
        raise OSError("disk full")

    monkeypatch.setattr(dataset_io, "save_crop", _boom)
    crop = np.zeros((16, 32, 3), dtype=np.uint8)

    with pytest.raises(OSError, match="disk full"):
        with DatasetWriter(str(tmp_path), crop_save_workers=2) as writer:
            writer.save_line(crop, "good", "hello")
