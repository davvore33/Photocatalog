"""Changes to the user's files (filemods.py): the Trash, a JPEG's date and keywords."""
import io
import os
import sys
from pathlib import Path
from unittest.mock import patch

import piexif
import pytest
from PIL import Image

from photocatalog import filemods
from photocatalog.filemods import FileChangeError
from jpeg_helpers import exif_with, make_jpeg

DATE = "2021:07:04 15:30:00"


def image_data(path: Path) -> bytes:
    return filemods._split_jpeg(path.read_bytes())[1]


XMP = (
    '<?xpacket begin="﻿" id="W5M0MpCehiHzreSzNTczkc9d"?>\n<x:xmpmeta xmlns:x="adobe:ns:meta/">'
    '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
    '<rdf:Description rdf:about="" xmlns:xmp="http://ns.adobe.com/xap/1.0/" xmp:Rating="4"%s'
)


def xmp_with(inner: str | None) -> str:
    """A Description with a rating (kept) and, optionally, children."""
    tail = "/>" if inner is None else f">{inner}</rdf:Description>"
    return (XMP % tail) + "</rdf:RDF></x:xmpmeta>\n<?xpacket end=\"w\"?>"


# ---- the date ----------------------------------------------------------------------------------


def test_a_date_is_patched_in_place_and_the_image_is_untouched(tmp_path):
    maker = bytes(range(40))
    path = make_jpeg(tmp_path / "a.jpg", exif_with(maker=maker))
    pixels = image_data(path)

    filemods.rewrite_jpeg(path, date=DATE)

    loaded = piexif.load(str(path))
    assert loaded["Exif"][piexif.ExifIFD.DateTimeOriginal] == DATE.encode()
    assert loaded["Exif"][piexif.ExifIFD.DateTimeDigitized] == DATE.encode()
    assert loaded["Exif"][piexif.ExifIFD.MakerNote] == maker  # nothing moved
    assert loaded["0th"][piexif.ImageIFD.Make] == b"ACME"
    assert image_data(path) == pixels
    assert not list(tmp_path.glob(".*tmp"))


def test_a_photo_with_no_exif_gets_a_date(tmp_path):
    path = make_jpeg(tmp_path / "a.jpg")
    filemods.rewrite_jpeg(path, date=DATE)
    assert piexif.load(str(path))["Exif"][piexif.ExifIFD.DateTimeOriginal] == DATE.encode()
    with Image.open(path) as image:
        assert image.size == (32, 24)


def test_exif_without_a_date_is_rebuilt_when_there_is_no_maker_note(tmp_path):
    path = make_jpeg(tmp_path / "a.jpg", exif_with(date=None))
    filemods.rewrite_jpeg(path, date=DATE)
    loaded = piexif.load(str(path))
    assert loaded["Exif"][piexif.ExifIFD.DateTimeOriginal] == DATE.encode()
    assert loaded["0th"][piexif.ImageIFD.Make] == b"ACME"


def test_a_maker_note_that_would_have_to_move_refuses_and_leaves_the_file(tmp_path):
    path = make_jpeg(tmp_path / "a.jpg", exif_with(date=None, maker=b"vendor-bytes"))
    before = path.read_bytes()
    with pytest.raises(FileChangeError) as err:
        filemods.rewrite_jpeg(path, date=DATE)
    assert err.value.code == "unsafe_exif"
    assert path.read_bytes() == before


def test_a_bad_date_is_refused(tmp_path):
    path = make_jpeg(tmp_path / "a.jpg")
    with pytest.raises(FileChangeError) as err:
        filemods.rewrite_jpeg(path, date="2021-07-04")
    assert err.value.code == "bad_date"


# ---- the keywords ------------------------------------------------------------------------------


def test_keywords_are_added_to_a_file_with_no_xmp(tmp_path):
    path = make_jpeg(tmp_path / "a.jpg", exif_with())
    pixels = image_data(path)
    filemods.rewrite_jpeg(path, keywords=["beach", "sun & sand"])
    assert filemods.read_keywords(path) == ["beach", "sun & sand"]
    assert piexif.load(str(path))["Exif"][piexif.ExifIFD.DateTimeOriginal] == b"2020:01:01 10:00:00"
    assert image_data(path) == pixels


def test_existing_keywords_are_replaced_and_the_rest_of_the_packet_is_kept(tmp_path):
    old = xmp_with(
        '<dc:subject xmlns:dc="http://purl.org/dc/elements/1.1/"><rdf:Bag><rdf:li>old</rdf:li></rdf:Bag></dc:subject>'
        '<xmp:Label xmlns:xmp="http://ns.adobe.com/xap/1.0/">Red</xmp:Label>'
    )
    path = make_jpeg(tmp_path / "a.jpg", xmp=old)
    assert filemods.read_keywords(path) == ["old"]
    filemods.rewrite_jpeg(path, keywords=["new", "tags"])
    assert filemods.read_keywords(path) == ["new", "tags"]
    text = path.read_bytes().decode("latin-1")
    assert 'xmp:Rating="4"' in text and "<xmp:Label" in text


def test_keywords_go_into_a_self_closing_description(tmp_path):
    path = make_jpeg(tmp_path / "a.jpg", xmp=xmp_with(None))
    filemods.rewrite_jpeg(path, keywords=["one"])
    assert filemods.read_keywords(path) == ["one"]
    assert 'xmp:Rating="4"' in path.read_bytes().decode("latin-1")


def test_an_empty_list_removes_the_keywords(tmp_path):
    path = make_jpeg(tmp_path / "a.jpg")
    filemods.rewrite_jpeg(path, keywords=["one"])
    filemods.rewrite_jpeg(path, keywords=[])
    assert filemods.read_keywords(path) == []


def test_a_damaged_xmp_packet_is_refused_and_left_alone(tmp_path):
    path = make_jpeg(tmp_path / "a.jpg", xmp="<x:xmpmeta><unclosed>")
    before = path.read_bytes()
    with pytest.raises(FileChangeError) as err:
        filemods.rewrite_jpeg(path, keywords=["x"])
    assert err.value.code == "unsafe_xmp"
    assert path.read_bytes() == before


def test_a_packet_that_declares_entities_is_refused(tmp_path):
    path = make_jpeg(tmp_path / "a.jpg", xmp='<!DOCTYPE x [<!ENTITY a "b">]><x:xmpmeta xmlns:x="adobe:ns:meta/"/>')
    with pytest.raises(FileChangeError) as err:
        filemods.rewrite_jpeg(path, keywords=["x"])
    assert err.value.code == "unsafe_xmp"


# ---- what is refused ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["a.png", "a.arw", "a.heic", "a.tif"])
def test_other_formats_are_refused(tmp_path, name):
    path = tmp_path / name
    path.write_bytes(b"not touched")
    with pytest.raises(FileChangeError) as err:
        filemods.rewrite_jpeg(path, date=DATE)
    assert err.value.code == "unsupported_format"
    assert path.read_bytes() == b"not touched"


def test_a_file_that_is_not_really_a_jpeg_is_refused(tmp_path):
    path = tmp_path / "a.jpg"
    path.write_bytes(b"GIF89a....")
    with pytest.raises(FileChangeError) as err:
        filemods.rewrite_jpeg(path, date=DATE)
    assert err.value.code == "unsupported_format"


@pytest.mark.skipif(sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0), reason="needs POSIX permissions")
def test_a_read_only_file_is_refused(tmp_path):
    path = make_jpeg(tmp_path / "a.jpg")
    path.chmod(0o444)
    with pytest.raises(FileChangeError) as err:
        filemods.rewrite_jpeg(path, date=DATE)
    assert err.value.code == "read_only"


def test_a_failed_write_leaves_the_original_and_no_temporary_file(tmp_path):
    path = make_jpeg(tmp_path / "a.jpg", exif_with())
    before = path.read_bytes()
    with patch("os.replace", side_effect=PermissionError("in use")):
        with pytest.raises(FileChangeError) as err:
            filemods.rewrite_jpeg(path, date=DATE)
    assert err.value.code == "write_failed"
    assert path.read_bytes() == before
    assert not list(tmp_path.glob(".*tmp"))


def test_the_file_mode_is_kept(tmp_path):
    path = make_jpeg(tmp_path / "a.jpg", exif_with())
    path.chmod(0o640)
    filemods.rewrite_jpeg(path, date=DATE)
    if sys.platform != "win32":
        assert path.stat().st_mode & 0o777 == 0o640


# ---- the Trash ---------------------------------------------------------------------------------


def test_the_file_goes_to_the_trash_not_into_a_permanent_delete(tmp_path):
    path = tmp_path / "a.jpg"
    path.write_bytes(b"x")
    with patch("send2trash.send2trash", side_effect=lambda p: Path(p).unlink()) as trash:
        filemods.move_to_trash(path)
    trash.assert_called_once_with(str(path))
    assert not path.exists()


def test_no_trash_means_no_delete(tmp_path):
    path = tmp_path / "a.jpg"
    path.write_bytes(b"x")
    with patch("send2trash.send2trash", side_effect=OSError("no trash on this volume")):
        with pytest.raises(FileChangeError) as err:
            filemods.move_to_trash(path)
    assert err.value.code == "trash_failed"
    assert path.exists()
