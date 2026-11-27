"""NFR-8: path handling must not depend on the OS's idea of "the same name".

macOS and Windows are case-insensitive by default, and macOS/Windows/Linux disagree on whether
"é" typed as one code point (NFC) and as "e" + accent (NFD) are the same name. A file that is
only *respelled* must stay one catalog row, never turn into a "copy" of itself.
"""
import unicodedata
from pathlib import Path

from PIL import Image

from photocatalog import db, scanner


def _scan(conn, folder: Path) -> scanner.ScanSummary:
    summary = scanner.ScanSummary()
    assert scanner.scan_stage_a(conn, folder, summary) is True
    return summary


def _jpeg(path: Path, shade: int = 10) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (10, 10), (shade, 50, 50)).save(path, "JPEG")


def _rows(conn) -> list[str]:
    return [r["path"] for r in conn.execute("SELECT path FROM images ORDER BY id")]


def test_case_only_rename_is_a_move_not_a_copy(tmp_path: Path):
    folder = tmp_path / "photos"
    _jpeg(folder / "IMG_0001.JPG")
    conn = db.connect(tmp_path / "catalog.db")
    _scan(conn, folder)

    (folder / "IMG_0001.JPG").rename(folder / "img_0001.jpg")
    summary = _scan(conn, folder)

    assert summary.added == 0
    assert len(_rows(conn)) == 1
    assert _rows(conn)[0].endswith("img_0001.jpg")


def test_unicode_respelling_is_a_move_not_a_copy(tmp_path: Path):
    nfc = unicodedata.normalize("NFC", "perché.jpg")
    nfd = unicodedata.normalize("NFD", "perché.jpg")
    assert nfc != nfd
    folder = tmp_path / "photos"
    _jpeg(folder / nfc)
    conn = db.connect(tmp_path / "catalog.db")
    _scan(conn, folder)

    (folder / nfc).rename(folder / nfd)
    summary = _scan(conn, folder)

    assert summary.added == 0
    assert len(_rows(conn)) == 1


def test_accented_folders_in_either_form_scan_cleanly_and_rescan_unchanged(tmp_path: Path):
    folder = tmp_path / "photos"
    _jpeg(folder / unicodedata.normalize("NFC", "caffè") / "a.jpg", shade=10)
    _jpeg(folder / unicodedata.normalize("NFD", "perché") / "b.jpg", shade=90)
    conn = db.connect(tmp_path / "catalog.db")

    first = _scan(conn, folder)
    second = _scan(conn, folder)

    assert first.added == 2 and first.skipped == []
    assert second.unchanged == 2 and second.added == 0 and second.moved == 0
    assert len(_rows(conn)) == 2


def test_hard_links_are_two_copies_not_a_respelling(tmp_path: Path):
    """Same inode, different names: both paths exist and both belong in the catalog."""
    import os

    folder = tmp_path / "photos"
    _jpeg(folder / "a.jpg")
    try:
        os.link(folder / "a.jpg", folder / "b.jpg")
    except (OSError, NotImplementedError, AttributeError):
        return  # filesystem without hard links
    conn = db.connect(tmp_path / "catalog.db")

    first = _scan(conn, folder)
    second = _scan(conn, folder)

    assert first.added == 2 and len(_rows(conn)) == 2
    assert second.unchanged == 2 and second.moved == 0  # no flip-flopping between the two names


def test_two_names_that_differ_only_in_case_stay_two_photos_where_the_fs_allows_it(tmp_path: Path):
    """On a case-sensitive filesystem (Linux) these are two real files: not a rename, two rows."""
    folder = tmp_path / "photos"
    _jpeg(folder / "a.jpg", shade=10)
    probe = folder / "A.jpg"
    _jpeg(probe, shade=200)
    if len(list(folder.iterdir())) < 2:  # case-insensitive filesystem: the second write replaced the first
        return
    conn = db.connect(tmp_path / "catalog.db")

    summary = _scan(conn, folder)

    assert summary.added == 2
    assert len(_rows(conn)) == 2
