"""Saved selections: the list of photos, its order, and copying the files."""

import os
import re
import shutil
import sqlite3
from pathlib import Path

import pytest

from photocatalog import db, selections
from photocatalog.selections import SelectionError


def _photo(conn, path, **extra):
    row = {"path": str(path), "file_hash": str(path), "file_size": 1, "mtime": 1.0, "added_at": "x",
           "updated_at": "x", "tags_status": "done", **extra}
    return db.insert_image(conn, row)


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "catalog.db")
    yield c
    c.close()


@pytest.fixture
def photos(conn, tmp_path):
    """Five photos whose files exist, in three folders."""
    ids = []
    for folder, name in [("a", "IMG_1.jpg"), ("a", "IMG_2.jpg"), ("b", "IMG_1.jpg"), ("b", "DSC_9.arw"), ("c", "x.png")]:
        path = tmp_path / "shots" / folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(f"{folder}/{name}".encode() * 100)
        os.utime(path, (1_700_000_000, 1_700_000_000))
        ids.append(_photo(conn, path))
    return ids


# ---- names -------------------------------------------------------------------------------------------


def test_a_name_is_trimmed_and_squeezed(conn):
    sid = selections.create(conn, "  Mostra   2026 \n")
    assert selections.get(conn, sid)["name"] == "Mostra 2026"


@pytest.mark.parametrize("name,code", [("", "name_empty"), ("   ", "name_empty"), (None, "name_empty"), ("x" * 81, "name_long")])
def test_a_name_that_is_empty_or_too_long_is_refused(conn, name, code):
    with pytest.raises(SelectionError) as err:
        selections.create(conn, name)
    assert err.value.code == code


def test_names_are_unique_whatever_the_case(conn):
    selections.create(conn, "Edit finale")
    with pytest.raises(SelectionError) as err:
        selections.create(conn, "EDIT FINALE")
    assert err.value.code == "name_taken"
    assert len(selections.list_all(conn)) == 1


def test_rename_and_note_and_the_taken_name(conn):
    a, b = selections.create(conn, "A"), selections.create(conn, "B")
    selections.update(conn, a, "A2", " una nota ")
    assert (selections.get(conn, a)["name"], selections.get(conn, a)["note"]) == ("A2", "una nota")
    with pytest.raises(SelectionError) as err:
        selections.update(conn, b, "a2", "")
    assert err.value.code == "name_taken"
    with pytest.raises(SelectionError) as err:
        selections.update(conn, 999, "Z", "")
    assert err.value.code == "not_found"


# ---- adding, order, removing ---------------------------------------------------------------------------


def test_photos_are_added_in_the_order_given_and_kept_there(conn, photos):
    sid = selections.create(conn, "S")
    assert selections.add(conn, sid, [photos[3], photos[0], photos[2]]) == (3, 0)
    assert selections.member_ids(conn, sid) == [photos[3], photos[0], photos[2]]
    assert selections.add(conn, sid, [photos[1], photos[0]]) == (1, 1)  # one was already there: it keeps its place
    assert selections.member_ids(conn, sid) == [photos[3], photos[0], photos[2], photos[1]]
    assert [r["position"] for r in selections.members(conn, sid)] == [1, 2, 3, 4]


def test_duplicates_in_one_call_and_unknown_ids_are_ignored(conn, photos):
    sid = selections.create(conn, "S")
    assert selections.add(conn, sid, [photos[0], photos[0], 99999, photos[1]]) == (2, 0)
    assert selections.member_ids(conn, sid) == [photos[0], photos[1]]


def test_adding_to_a_selection_that_does_not_exist_says_so(conn, photos):
    with pytest.raises(SelectionError) as err:
        selections.add(conn, 12345, [photos[0]])
    assert err.value.code == "not_found"


def test_taking_photos_out_closes_the_gap(conn, photos):
    sid = selections.create(conn, "S")
    selections.add(conn, sid, photos)
    assert selections.remove(conn, sid, [photos[1], photos[3], 99999]) == 2
    assert selections.member_ids(conn, sid) == [photos[0], photos[2], photos[4]]
    assert [r["position"] for r in selections.members(conn, sid)] == [1, 2, 3]
    assert conn.execute("SELECT COUNT(*) FROM images").fetchone()[0] == 5  # the photos are still in the catalog


def test_move_swaps_with_the_neighbour_and_stops_at_the_ends(conn, photos):
    sid = selections.create(conn, "S")
    selections.add(conn, sid, photos[:3])
    assert selections.move(conn, sid, photos[2], -1) is True
    assert selections.member_ids(conn, sid) == [photos[0], photos[2], photos[1]]
    assert selections.move(conn, sid, photos[0], -1) is False  # already first
    assert selections.move(conn, sid, photos[1], +1) is False  # already last
    assert selections.move(conn, sid, photos[4], +1) is False  # not in it
    assert selections.move(conn, sid, photos[0], +1) is True
    assert selections.member_ids(conn, sid) == [photos[2], photos[0], photos[1]]


def test_a_photo_can_be_in_several_selections(conn, photos):
    a, b = selections.create(conn, "A"), selections.create(conn, "B")
    selections.add(conn, a, [photos[0]])
    selections.add(conn, b, [photos[0], photos[1]])
    assert [m["name"] for m in selections.memberships(conn, photos[0])] == ["A", "B"]
    assert [m["name"] for m in selections.memberships(conn, photos[1])] == ["B"]
    assert selections.memberships(conn, photos[2]) == []


def test_deleting_a_selection_keeps_the_photos(conn, photos):
    sid = selections.create(conn, "S")
    selections.add(conn, sid, photos)
    selections.delete(conn, sid)
    assert selections.get(conn, sid) is None
    assert conn.execute("SELECT COUNT(*) FROM selection_images").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM images").fetchone()[0] == 5


def test_a_photo_removed_from_the_catalog_leaves_its_selections_and_the_rest_renumber(conn, photos):
    sid = selections.create(conn, "S")
    selections.add(conn, sid, photos[:3])
    conn.execute("DELETE FROM images WHERE id = ?", (photos[1],))
    conn.commit()
    assert selections.member_ids(conn, sid) == [photos[0], photos[2]]
    assert selections.get(conn, sid)["n"] == 2


def test_the_list_has_sizes_and_covers_newest_first(conn, photos):
    a = selections.create(conn, "A")
    b = selections.create(conn, "B")
    selections.add(conn, b, photos)
    items = selections.list_all(conn, covers=3)
    assert [i["name"] for i in items][0] in ("A", "B")
    by_name = {i["name"]: i for i in items}
    assert by_name["B"]["n"] == 5 and by_name["B"]["covers"] == photos[:3]
    assert by_name["A"]["n"] == 0 and by_name["A"]["covers"] == []


# ---- the catalog: the tables are there on a new one and on one made before them ---------------------------


def test_a_catalog_made_before_selections_gets_the_tables(tmp_path):
    path = tmp_path / "old.db"
    c = db.connect(path)
    _photo(c, "/p/a.jpg")
    c.executescript("DROP TABLE selection_images; DROP TABLE selections; PRAGMA user_version = 4;")
    c.close()
    c = db.connect(path)
    assert db.schema_version(c) == db.SCHEMA_VERSION == 5
    sid = selections.create(c, "Nuova")
    assert selections.add(c, sid, [1]) == (1, 0)
    assert any("pre-schema-5" in p.name for p in tmp_path.iterdir())  # a copy was made before the step (INV-3)
    c.close()


# ---- copying the files -------------------------------------------------------------------------------------


def _selection_of(conn, photos, order):
    sid = selections.create(conn, "S")
    selections.add(conn, sid, [photos[i] for i in order])
    return sid


def test_copy_numbers_the_files_in_the_selection_s_order_and_keeps_them_intact(conn, photos, tmp_path):
    sid = _selection_of(conn, photos, [3, 0, 2])  # DSC_9.arw, a/IMG_1.jpg, b/IMG_1.jpg: two with the same name
    dest = tmp_path / "out"
    report = selections.copy_files(conn, sid, dest)
    assert sorted(p.name for p in dest.iterdir()) == ["01_DSC_9.arw", "02_IMG_1.jpg", "03_IMG_1.jpg"]
    assert [p.name for p in report.copied] == ["01_DSC_9.arw", "02_IMG_1.jpg", "03_IMG_1.jpg"]
    assert (dest / "02_IMG_1.jpg").read_bytes() == b"a/IMG_1.jpg" * 100  # the right original
    assert (dest / "03_IMG_1.jpg").read_bytes() == b"b/IMG_1.jpg" * 100
    assert os.stat(dest / "01_DSC_9.arw").st_mtime == 1_700_000_000  # the date is kept
    assert not report.existing and not report.missing and not report.failed
    for i in (3, 0, 2):  # the originals are untouched
        assert Path(conn.execute("SELECT path FROM images WHERE id = ?", (photos[i],)).fetchone()[0]).exists()


def test_copy_never_overwrites_a_file(conn, photos, tmp_path):
    sid = _selection_of(conn, photos, [0, 1])
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "01_IMG_1.jpg").write_bytes(b"mine")
    report = selections.copy_files(conn, sid, dest)
    assert (dest / "01_IMG_1.jpg").read_bytes() == b"mine"
    assert [p.name for p in report.existing] == ["01_IMG_1.jpg"]
    assert [p.name for p in report.copied] == ["02_IMG_2.jpg"]


def test_copy_twice_copies_nothing_new_and_overwrites_nothing(conn, photos, tmp_path):
    sid = _selection_of(conn, photos, [0, 1, 2])
    selections.copy_files(conn, sid, tmp_path / "out")
    again = selections.copy_files(conn, sid, tmp_path / "out")
    assert again.copied == [] and len(again.existing) == 3


def test_copy_reports_an_original_that_cannot_be_seen_and_copies_the_rest(conn, photos, tmp_path):
    sid = _selection_of(conn, photos, [0, 1, 2])
    Path(conn.execute("SELECT path FROM images WHERE id = ?", (photos[1],)).fetchone()[0]).unlink()  # a disk unplugged
    report = selections.copy_files(conn, sid, tmp_path / "out")
    assert [p.name for p in report.copied] == ["01_IMG_1.jpg", "03_IMG_1.jpg"]
    assert [p.name for p in report.missing] == ["IMG_2.jpg"]


def test_a_copy_that_fails_half_way_leaves_no_partial_file(conn, photos, tmp_path, monkeypatch):
    sid = _selection_of(conn, photos, [0, 1])
    real = shutil.copyfileobj
    calls = []

    def flaky(src, dst, length=0):
        calls.append(1)
        if len(calls) == 1:
            dst.write(b"half")
            raise OSError("disk full")
        return real(src, dst, length)

    monkeypatch.setattr(shutil, "copyfileobj", flaky)
    report = selections.copy_files(conn, sid, tmp_path / "out")
    assert [p.name for p in (tmp_path / "out").iterdir()] == ["02_IMG_2.jpg"]  # nothing of the first
    assert len(report.failed) == 1 and "disk full" in report.failed[0][1]


@pytest.mark.parametrize("dest,code", [
    ("", "dest_relative"), ("out", "dest_relative"), ("../out", "dest_relative"),
])
def test_copy_needs_a_full_path(conn, photos, dest, code):
    sid = _selection_of(conn, photos, [0])
    with pytest.raises(SelectionError) as err:
        selections.copy_files(conn, sid, dest)
    assert err.value.code == code


def test_copy_refuses_a_file_and_a_missing_parent_and_creates_only_the_last_folder(conn, photos, tmp_path):
    sid = _selection_of(conn, photos, [0])
    (tmp_path / "afile").write_text("x")
    with pytest.raises(SelectionError) as err:
        selections.copy_files(conn, sid, tmp_path / "afile")
    assert err.value.code == "dest_not_folder"
    with pytest.raises(SelectionError) as err:
        selections.copy_files(conn, sid, tmp_path / "no" / "such" / "out")
    assert err.value.code == "dest_parent_missing"
    assert not (tmp_path / "no").exists()  # no tree was made
    selections.copy_files(conn, sid, tmp_path / "fresh")
    assert (tmp_path / "fresh" / "01_IMG_1.jpg").exists()


def test_copy_of_a_selection_that_does_not_exist(conn, tmp_path):
    with pytest.raises(SelectionError) as err:
        selections.copy_files(conn, 5, tmp_path / "out")
    assert err.value.code == "not_found"


# ---- code review of PR #14 ---------------------------------------------------------------------------


def test_places_have_no_gaps_when_a_photo_leaves_the_catalog_and_the_copies_are_named_by_them(conn, photos, tmp_path):
    sid = selections.create(conn, "Edit")
    selections.add(conn, sid, photos)
    conn.execute("DELETE FROM images WHERE id = ?", (photos[1],))  # the cascade leaves a hole in the stored numbers
    conn.execute("UPDATE selection_images SET position = 150 WHERE image_id = ?", (photos[4],))
    conn.commit()
    rows = selections.members(conn, sid)
    assert [r["position"] for r in rows] == [1, 2, 3, 4]
    assert [r["id"] for r in rows] == [photos[0], photos[2], photos[3], photos[4]]
    selections.copy_files(conn, sid, tmp_path / "out")
    assert sorted(p.name for p in (tmp_path / "out").iterdir()) == ["01_IMG_1.jpg", "02_IMG_1.jpg", "03_DSC_9.arw", "04_x.png"]


def test_two_adds_at_the_same_time_do_not_collide(tmp_path, photos, conn):
    import threading

    sid = selections.create(conn, "Edit")
    errors, results = [], []

    def work():
        mine = db.connect(tmp_path / "catalog.db")
        try:
            results.append(selections.add(mine, sid, photos))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            mine.close()

    threads = [threading.Thread(target=work) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert sorted(results)[-1] == (5, 0) and sum(r[0] for r in results) == 5  # each photo went in once
    assert selections.member_ids(conn, sid) == photos or sorted(selections.member_ids(conn, sid)) == sorted(photos)
    assert [r["position"] for r in selections.members(conn, sid)] == [1, 2, 3, 4, 5]


def test_a_new_selection_and_its_photos_are_made_together(conn, photos):
    sid, added, already = selections.create_with(conn, " Nuova ", photos[:3])
    assert (added, already) == (3, 0) and selections.member_ids(conn, sid) == photos[:3]
    assert selections.get(conn, sid)["name"] == "Nuova"


def test_a_name_in_use_leaves_nothing_behind(conn, photos):
    selections.create(conn, "Edit")
    with pytest.raises(SelectionError) as err:
        selections.create_with(conn, "edit", photos)
    assert err.value.code == "name_taken" and len(selections.list_all(conn)) == 1


def test_a_failure_while_adding_does_not_leave_an_empty_selection(conn, photos, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("disk is locked")

    monkeypatch.setattr(selections, "_append", boom)
    with pytest.raises(RuntimeError):
        selections.create_with(conn, "Edit", photos)
    assert selections.list_all(conn) == [] and not conn.in_transaction
    monkeypatch.undo()
    assert selections.create_with(conn, "Edit", photos)[1] == 5  # the name is free again


def test_add_to_a_selection_that_does_not_exist_releases_the_lock(conn, photos):
    with pytest.raises(SelectionError):
        selections.add(conn, 999, photos)
    assert not conn.in_transaction


def test_a_copy_whose_date_cannot_be_kept_is_still_a_good_copy(conn, photos, tmp_path, monkeypatch):
    def refuse(*args, **kwargs):
        raise PermissionError("not permitted")

    monkeypatch.setattr(shutil, "copystat", refuse)
    sid = selections.create(conn, "Edit")
    selections.add(conn, sid, photos[:2])
    report = selections.copy_files(conn, sid, tmp_path / "share")
    assert len(report.copied) == 2 and not report.failed
    assert sorted(p.name for p in (tmp_path / "share").iterdir()) == ["01_IMG_1.jpg", "02_IMG_2.jpg"]
    assert (tmp_path / "share" / "01_IMG_1.jpg").read_bytes() == b"a/IMG_1.jpg" * 100


def test_names_is_a_light_list_for_the_menus(conn):
    first = selections.create(conn, "Prima")
    second = selections.create(conn, "Seconda")
    assert selections.names(conn) == [{"id": second, "name": "Seconda"}, {"id": first, "name": "Prima"}]
