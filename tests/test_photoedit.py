"""Removing and editing photos: the catalog and the files stay in step (photoedit.py)."""
from pathlib import Path
from unittest.mock import patch

import piexif
import pytest
from PIL import Image

from photocatalog import config, db, filemods, photoedit, scanner, thumbnails
from photocatalog.filemods import FileChangeError
from photocatalog.hashing import sha256_file
from jpeg_helpers import exif_with, make_jpeg


@pytest.fixture
def allowed(monkeypatch):
    monkeypatch.setattr(config, "FILES_ALLOW_CHANGES", True)


@pytest.fixture
def library(tmp_path):
    folder = tmp_path / "photos"
    folder.mkdir()
    make_jpeg(folder / "a.jpg", exif_with(b"2020:01:01 10:00:00"))
    Image.new("RGB", (30, 20), (1, 2, 3)).save(folder / "b.jpg", "JPEG")  # a different picture
    conn = db.connect(tmp_path / "catalog.db")
    scanner.scan_stage_a(conn, folder, scanner.ScanSummary())
    for row in conn.execute("SELECT id FROM images").fetchall():
        db.update_image(conn, row["id"], {"tags_status": "done"})
    yield conn, folder
    conn.close()


def row_of(conn, folder, name):
    return db.get_image_by_path(conn, str((folder / name).resolve()))


def rescan(conn, folder):
    summary = scanner.ScanSummary()
    scanner.scan_stage_a(conn, folder, summary)
    return summary


# ---- remove from the catalog -------------------------------------------------------------------


def test_removing_from_the_catalog_keeps_the_file_and_scans_leave_it_out(library):
    conn, folder = library
    row = row_of(conn, folder, "a.jpg")
    photoedit.remove_from_catalog(conn, row)

    assert row_of(conn, folder, "a.jpg") is None
    assert (folder / "a.jpg").exists()
    summary = rescan(conn, folder)
    assert row_of(conn, folder, "a.jpg") is None and summary.added == 0

    assert db.forget_removed(conn, str((folder / "a.jpg").resolve())) == 1
    assert rescan(conn, folder).added == 1


def test_a_thumbnail_shared_with_a_copy_stays(library, tmp_path):
    conn, folder = library
    (folder / "copy.jpg").write_bytes((folder / "a.jpg").read_bytes())
    rescan(conn, folder)
    row = row_of(conn, folder, "a.jpg")
    assert thumbnails.thumbnail_path(row["file_hash"]).exists()
    photoedit.remove_from_catalog(conn, row)
    assert thumbnails.thumbnail_path(row["file_hash"]).exists()
    photoedit.remove_from_catalog(conn, row_of(conn, folder, "copy.jpg"))
    assert not thumbnails.thumbnail_path(row["file_hash"]).exists()


# ---- delete the file ---------------------------------------------------------------------------


def test_deleting_the_file_needs_the_switch(library):
    conn, folder = library
    row = row_of(conn, folder, "a.jpg")
    with pytest.raises(FileChangeError) as err:
        photoedit.delete_photo(conn, row)
    assert err.value.code == "disabled"
    assert (folder / "a.jpg").exists() and row_of(conn, folder, "a.jpg") is not None


def test_deleting_moves_the_file_to_the_trash_and_removes_the_row(library, allowed):
    conn, folder = library
    row = row_of(conn, folder, "a.jpg")
    with patch("send2trash.send2trash", side_effect=lambda p: Path(p).unlink()) as trash:
        photoedit.delete_photo(conn, row)
    trash.assert_called_once()
    assert not (folder / "a.jpg").exists()
    assert row_of(conn, folder, "a.jpg") is None
    assert not thumbnails.thumbnail_path(row["file_hash"]).exists()
    assert db.removed_paths(conn) == []  # the file is gone; nothing to keep scans away from


def test_when_the_trash_refuses_nothing_changes(library, allowed):
    conn, folder = library
    row = row_of(conn, folder, "a.jpg")
    with patch("send2trash.send2trash", side_effect=OSError("no trash here")):
        with pytest.raises(FileChangeError) as err:
            photoedit.delete_photo(conn, row)
    assert err.value.code == "trash_failed"
    assert (folder / "a.jpg").exists() and row_of(conn, folder, "a.jpg") is not None


def test_a_photo_whose_file_is_already_gone_can_still_be_deleted_from_the_catalog(library, allowed):
    conn, folder = library
    row = row_of(conn, folder, "a.jpg")
    (folder / "a.jpg").unlink()
    with patch("send2trash.send2trash") as trash:
        photoedit.delete_photo(conn, row)
    trash.assert_not_called()
    assert row_of(conn, folder, "a.jpg") is None


# ---- plan the edit -----------------------------------------------------------------------------


def test_a_date_alone_keeps_the_time_the_photo_has(library, allowed):
    conn, folder = library
    plan = photoedit.plan_edit(conn, row_of(conn, folder, "a.jpg"), "2019-05-06", None)
    assert plan.date_new == "2019:05:06 10:00:00"
    assert plan.date_old == "2020-01-01 10:00:00"
    assert plan.tags_new is None


def test_a_date_alone_on_a_photo_with_no_time_is_noon(library, allowed):
    conn, folder = library
    plan = photoedit.plan_edit(conn, row_of(conn, folder, "b.jpg"), "2019-05-06", None)
    assert plan.date_new == "2019:05:06 12:00:00"


@pytest.mark.parametrize("text", ["yesterday", "2019-13-40", "06/05/2019", "2019-05"])
def test_a_date_that_is_not_one_is_refused(library, allowed, text):
    conn, folder = library
    with pytest.raises(FileChangeError) as err:
        photoedit.plan_edit(conn, row_of(conn, folder, "a.jpg"), text, None)
    assert err.value.code == "bad_date"


def test_tags_are_normalised_like_the_catalog_does(library, allowed):
    conn, folder = library
    row = row_of(conn, folder, "a.jpg")
    db.set_tags(conn, row["id"], ["beach"])
    plan = photoedit.plan_edit(conn, row, "", "Beach, Sunset_glow\n beach ,sea")
    assert plan.tags_new == ["beach", "sunset glow", "sea"]
    assert plan.tags_old == ["beach"]


def test_a_tag_that_is_not_one_is_named_in_the_refusal(library, allowed):
    conn, folder = library
    with pytest.raises(FileChangeError) as err:
        photoedit.plan_edit(conn, row_of(conn, folder, "a.jpg"), "", "beach, 12345, ok?")
    assert err.value.code == "bad_tags" and "12345" in err.value.detail


def test_saving_the_form_unchanged_is_not_an_edit(library, allowed):
    conn, folder = library
    row = row_of(conn, folder, "a.jpg")
    db.set_tags(conn, row["id"], ["beach", "sea"])
    with pytest.raises(FileChangeError) as err:
        photoedit.plan_edit(conn, row, "2020-01-01 10:00:00", "sea, beach")
    assert err.value.code == "nothing_to_change"


def test_a_raw_file_cannot_be_edited(library, allowed):
    conn, folder = library
    row = row_of(conn, folder, "a.jpg")
    db.update_image(conn, row["id"], {"path": str(folder / "a.arw")})
    (folder / "a.arw").write_bytes(b"raw")
    with pytest.raises(FileChangeError) as err:
        photoedit.plan_edit(conn, db.get_image(conn, row["id"]), "2019-05-06", None)
    assert err.value.code == "unsupported_format"


def test_the_plan_shows_the_keywords_the_file_has_now(library, allowed):
    conn, folder = library
    filemods.rewrite_jpeg(folder / "a.jpg", keywords=["from lightroom"])
    rescan(conn, folder)
    row = row_of(conn, folder, "a.jpg")
    plan = photoedit.plan_edit(conn, row, "", "beach")
    assert plan.keywords_in_file == ["from lightroom"]


# ---- apply the edit ----------------------------------------------------------------------------


def test_an_edit_changes_the_file_and_the_row_together(library, allowed):
    conn, folder = library
    row = row_of(conn, folder, "a.jpg")
    db.update_image(conn, row["id"], {"date_inferred": "2018:01:01", "date_source": "filename"})
    plan = photoedit.plan_edit(conn, row, "2019-05-06 08:09:10", "beach, sunset")
    photoedit.apply_edit(conn, row, plan)

    after = row_of(conn, folder, "a.jpg")
    assert after["id"] == row["id"]
    assert after["exif_datetime_original"] == "2019:05:06 08:09:10"
    assert after["date_inferred"] is None and after["date_source"] is None
    assert after["file_hash"] == sha256_file(folder / "a.jpg") != row["file_hash"]
    assert after["file_size"] == (folder / "a.jpg").stat().st_size
    assert db.get_tags_for_image(conn, row["id"]) == ["beach", "sunset"]
    assert filemods.read_keywords(folder / "a.jpg") == ["beach", "sunset"]
    assert piexif.load(str(folder / "a.jpg"))["Exif"][piexif.ExifIFD.DateTimeOriginal] == b"2019:05:06 08:09:10"
    assert thumbnails.thumbnail_path(after["file_hash"]).exists()
    assert not thumbnails.thumbnail_path(row["file_hash"]).exists()


def test_a_scan_after_an_edit_sees_nothing_to_do_and_keeps_the_tags(library, allowed):
    conn, folder = library
    row = row_of(conn, folder, "a.jpg")
    photoedit.apply_edit(conn, row, photoedit.plan_edit(conn, row, "2019-05-06", "beach"))

    summary = rescan(conn, folder)
    assert summary.updated == 0 and summary.added == 0
    after = row_of(conn, folder, "a.jpg")
    assert after["tags_status"] == "done"
    assert db.get_tags_for_image(conn, row["id"]) == ["beach"]


def test_hand_written_tags_stop_a_pending_photo_from_being_tagged_over(library, allowed):
    conn, folder = library
    row = row_of(conn, folder, "a.jpg")
    db.update_image(conn, row["id"], {"tags_status": "error", "error_message": "boom"})
    row = db.get_image(conn, row["id"])
    photoedit.apply_edit(conn, row, photoedit.plan_edit(conn, row, "", "beach"))
    after = db.get_image(conn, row["id"])
    assert after["tags_status"] == "done" and after["error_message"] is None


def test_an_edit_that_is_refused_leaves_the_row_and_the_file_alone(library, allowed):
    conn, folder = library
    row = row_of(conn, folder, "a.jpg")
    plan = photoedit.plan_edit(conn, row, "2019-05-06", None)
    before = (folder / "a.jpg").read_bytes()
    with patch("os.replace", side_effect=PermissionError("in use")):
        with pytest.raises(FileChangeError) as err:
            photoedit.apply_edit(conn, row, plan)
    assert err.value.code == "write_failed"
    assert (folder / "a.jpg").read_bytes() == before
    assert row_of(conn, folder, "a.jpg")["file_hash"] == row["file_hash"]


def test_editing_needs_the_switch(library):
    conn, folder = library
    with pytest.raises(FileChangeError) as err:
        photoedit.plan_edit(conn, row_of(conn, folder, "a.jpg"), "2019-05-06", None)
    assert err.value.code == "disabled"


# ---- the command that lists what was left out -------------------------------------------------


def test_the_removed_command_lists_and_releases(library, tmp_path, capsys):
    from photocatalog import cli

    conn, folder = library
    photoedit.remove_from_catalog(conn, row_of(conn, folder, "a.jpg"))
    db_path = str(tmp_path / "catalog.db")

    assert cli.main(["removed", "--db", db_path]) == 0
    assert str((folder / "a.jpg").resolve()) in capsys.readouterr().out

    assert cli.main(["removed", "--db", db_path, "--release", str(folder / "a.jpg")]) == 0
    assert "1 path(s) released" in capsys.readouterr().out
    assert rescan(conn, folder).added == 1
    assert cli.main(["removed", "--db", db_path]) == 0
    assert "No photo" in capsys.readouterr().out
