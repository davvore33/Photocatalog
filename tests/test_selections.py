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
    c.executescript("DROP TABLE selection_history; DROP TABLE selection_images; DROP TABLE selections; PRAGMA user_version = 4;")
    c.close()
    c = db.connect(path)
    assert db.schema_version(c) == db.SCHEMA_VERSION == 7
    sid = selections.create(c, "Nuova")
    assert selections.add(c, sid, [1]) == (1, 0)
    assert any("pre-schema-7" in p.name for p in tmp_path.iterdir())  # a copy was made before the step (INV-3)
    c.close()


def test_a_catalog_with_selections_but_no_history_gets_the_history_table(tmp_path):
    path = tmp_path / "v5.db"
    c = db.connect(path)
    pid = _photo(c, "/p/a.jpg")
    sid = selections.create(c, "Edit")
    selections.add(c, sid, [pid])
    c.executescript("DROP TABLE selection_history; PRAGMA user_version = 5;")
    c.close()
    c = db.connect(path)
    assert db.schema_version(c) == 7 and selections.member_ids(c, sid) == [pid]  # the list is untouched
    assert selections.history(c, sid) == []  # the past before the table is not known
    selections.remove(c, sid, [pid])
    assert selections.undo(c, sid)["kind"] == "remove" and selections.member_ids(c, sid) == [pid]
    assert any("pre-schema-7" in p.name for p in tmp_path.iterdir())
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


# ---- undo and redo ---------------------------------------------------------------------------------------------


@pytest.fixture
def edit(conn, photos):
    """A selection of the first three photos."""
    sid = selections.create(conn, "Edit")
    selections.add(conn, sid, photos[:3])
    return sid


def test_every_change_to_the_list_is_a_step_with_what_it_was(conn, photos, edit):
    selections.add(conn, edit, photos[3:5])
    selections.move(conn, edit, photos[0], +1)
    selections.remove(conn, edit, [photos[2]])
    steps = selections.history(conn, edit)
    assert [(s["kind"], s["n"]) for s in steps] == [("remove", 1), ("move", 1), ("add", 2), ("add", 3)]
    assert steps[0]["detail"] == "IMG_1.jpg" and steps[1]["detail"] == "IMG_1.jpg"  # one photo: its file name
    assert steps[2]["detail"] == "" and not any(s["undone"] for s in steps)
    assert steps[2]["image_id"] == photos[3]  # the first photo added, to show afterwards


def test_a_change_that_changes_nothing_is_not_a_step(conn, photos, edit):
    before = len(selections.history(conn, edit))
    assert selections.add(conn, edit, photos[:3]) == (0, 3)  # all already in
    assert selections.remove(conn, edit, [photos[4]]) == 0  # not in
    assert selections.move(conn, edit, photos[0], -1) is False  # first: cannot go earlier
    assert len(selections.history(conn, edit)) == before


def test_undo_takes_the_last_step_back_and_redo_does_it_again(conn, photos, edit):
    selections.add(conn, edit, photos[3:5])
    assert selections.member_ids(conn, edit) == photos[:5]
    step = selections.undo(conn, edit)
    assert step["kind"] == "add" and step["undone"] and selections.member_ids(conn, edit) == photos[:3]
    assert step["focus"] is None  # the photos it took out are not there to show
    again = selections.redo(conn, edit)
    assert again["kind"] == "add" and selections.member_ids(conn, edit) == photos[:5]
    assert again["focus"] == photos[3] and not again["undone"]


def test_undoing_a_removal_puts_the_photo_back_in_its_place(conn, photos, edit):
    selections.remove(conn, edit, [photos[1]])
    assert selections.member_ids(conn, edit) == [photos[0], photos[2]]
    step = selections.undo(conn, edit)
    assert selections.member_ids(conn, edit) == photos[:3] and step["focus"] == photos[1]
    assert [r["position"] for r in selections.members(conn, edit)] == [1, 2, 3]


def test_undoing_a_move_and_the_steps_before_it_one_by_one(conn, photos, edit):
    selections.move(conn, edit, photos[2], -1)
    selections.remove(conn, edit, [photos[0]])
    assert selections.member_ids(conn, edit) == [photos[2], photos[1]]
    assert selections.undo(conn, edit)["kind"] == "remove"
    assert selections.member_ids(conn, edit) == [photos[0], photos[2], photos[1]]
    assert selections.undo(conn, edit)["kind"] == "move"
    assert selections.member_ids(conn, edit) == photos[:3]
    assert selections.undo(conn, edit)["kind"] == "add"  # the first add, that made the list: the list is empty
    assert selections.member_ids(conn, edit) == []
    with pytest.raises(SelectionError) as err:
        selections.undo(conn, edit)
    assert err.value.code == "nothing_to_undo"
    for kind in ("add", "move", "remove"):  # and back up, oldest first
        assert selections.redo(conn, edit)["kind"] == kind
    assert selections.member_ids(conn, edit) == [photos[2], photos[1]]
    with pytest.raises(SelectionError) as err:
        selections.redo(conn, edit)
    assert err.value.code == "nothing_to_redo"


def test_a_new_change_after_an_undo_ends_the_redo(conn, photos, edit):
    selections.add(conn, edit, [photos[3]])
    selections.undo(conn, edit)
    assert selections.next_redo(conn, edit)["kind"] == "add"
    selections.remove(conn, edit, [photos[0]])  # a different change: the undone add can no longer come back
    assert selections.next_redo(conn, edit) is None
    assert [s["kind"] for s in selections.history(conn, edit)] == ["remove", "add"]  # the undone step is forgotten


def test_the_steps_the_person_saw_are_checked_before_undoing(conn, photos, edit):
    selections.add(conn, edit, [photos[3]])
    seen = selections.next_undo(conn, edit)["id"]
    selections.remove(conn, edit, [photos[0]])  # done in another tab since
    with pytest.raises(SelectionError) as err:
        selections.undo(conn, edit, expect=seen)
    assert err.value.code == "history_changed"
    assert selections.member_ids(conn, edit) == [photos[1], photos[2], photos[3]]  # nothing was done
    selections.undo(conn, edit, expect=selections.next_undo(conn, edit)["id"])  # the right one works
    assert selections.member_ids(conn, edit) == photos[:4]


def test_only_the_last_steps_are_kept(conn, photos, edit, monkeypatch):
    from photocatalog import config

    monkeypatch.setattr(config, "SELECTION_HISTORY_KEPT", 3)
    for _ in range(3):
        selections.move(conn, edit, photos[0], +1)
        selections.move(conn, edit, photos[0], -1)
    assert len(selections.history(conn, edit)) == 3
    for _ in range(3):
        selections.undo(conn, edit)
    with pytest.raises(SelectionError):
        selections.undo(conn, edit)  # the older ones are gone


def test_a_photo_that_left_the_catalog_is_not_put_back(conn, photos, edit):
    selections.remove(conn, edit, [photos[1]])
    conn.execute("DELETE FROM images WHERE id = ?", (photos[1],))
    conn.commit()
    step = selections.undo(conn, edit)
    assert selections.member_ids(conn, edit) == [photos[0], photos[2]] and step["focus"] is None
    assert [r["position"] for r in selections.members(conn, edit)] == [1, 2]


def test_undo_keeps_the_day_the_other_photos_were_added(conn, photos, edit):
    conn.execute("UPDATE selection_images SET added_at = '2020-01-01' WHERE selection_id = ?", (edit,))
    conn.commit()
    selections.remove(conn, edit, [photos[1]])
    selections.undo(conn, edit)
    days = dict(conn.execute("SELECT image_id, added_at FROM selection_images WHERE selection_id = ?", (edit,)).fetchall())
    assert days[photos[0]] == days[photos[2]] == "2020-01-01" and days[photos[1]] != "2020-01-01"


def test_a_big_selection_can_be_undone(conn, tmp_path):
    ids = [_photo(conn, tmp_path / f"big{i}.jpg") for i in range(1200)]
    sid = selections.create(conn, "Big")
    selections.add(conn, sid, ids)
    selections.remove(conn, sid, ids[:600])
    selections.undo(conn, sid)
    assert selections.member_ids(conn, sid) == ids
    selections.undo(conn, sid)
    assert selections.member_ids(conn, sid) == []


def test_the_history_goes_with_the_selection_and_stays_per_selection(conn, photos, edit):
    other = selections.create(conn, "Other")
    selections.add(conn, other, [photos[4]])
    assert len(selections.history(conn, other)) == 1 and selections.next_undo(conn, edit)["n"] == 3
    selections.delete(conn, edit)
    assert conn.execute("SELECT COUNT(*) FROM selection_history WHERE selection_id = ?", (edit,)).fetchone()[0] == 0
    assert len(selections.history(conn, other)) == 1


def test_a_new_selection_made_with_photos_can_be_undone_to_empty(conn, photos):
    sid, added, _ = selections.create_with(conn, "Nuova", photos[:2])
    assert selections.undo(conn, sid)["kind"] == "add" and selections.member_ids(conn, sid) == []
    assert selections.get(conn, sid) is not None  # the selection itself stays: only its photos went


def test_undo_of_a_selection_that_does_not_exist(conn):
    for walk in (selections.undo, selections.redo):
        with pytest.raises(SelectionError) as err:
            walk(conn, 999)
        assert err.value.code == "not_found" and not conn.in_transaction


# ---- code review of PR #17 -----------------------------------------------------------------------------------


def test_taking_out_many_ids_scans_the_members_once_not_once_per_id(conn, photos, edit, monkeypatch):
    """It was quadratic (the set of members rebuilt for every id): minutes for 23,000 ids."""
    scans = []

    class Counting(list):
        def __iter__(self):
            scans.append(1)
            return super().__iter__()

    real = selections.member_ids
    monkeypatch.setattr(selections, "member_ids", lambda c, sid: Counting(real(c, sid)))
    asked = photos[:3] * 40 + list(range(10**6, 10**6 + 200))  # many ids, repeated ones, ones that are not in it
    assert selections.remove(conn, edit, asked) == 3
    assert len(scans) <= 6, len(scans)  # a few passes over the list in all, whatever the number of ids
    monkeypatch.undo()
    assert selections.member_ids(conn, edit) == []


def test_move_reads_the_order_only_after_it_holds_the_write_lock(conn, photos, edit, monkeypatch):
    seen = []
    real = selections.member_ids

    def watching(c, selection_id):
        seen.append(c.in_transaction)  # True once BEGIN IMMEDIATE has run
        return real(c, selection_id)

    monkeypatch.setattr(selections, "member_ids", watching)
    assert selections.move(conn, edit, photos[0], +1) is True
    assert seen and all(seen), seen
    seen.clear()
    assert selections.move(conn, edit, photos[0], -1) is True  # back: a step like any other
    assert selections.move(conn, edit, photos[0], -1) is False  # now first: nothing to do, and the lock is let go
    assert not conn.in_transaction and all(seen)


def test_a_move_of_a_photo_that_is_not_in_the_selection_does_nothing(conn, photos, edit):
    before = len(selections.history(conn, edit))
    assert selections.move(conn, edit, photos[4], +1) is False
    assert len(selections.history(conn, edit)) == before and not conn.in_transaction


# ---- sorting the selection, and a disk that is not connected --------------------------------------------------


def _varied(conn):
    """Four photos with different dates, sizes and names, and one with no date taken."""
    rows = [
        ("/p/b_second.jpg", "2026:03:02 10:00:00", 300, "2026-04-03"),
        ("/p/A_first.jpg", "2026:03:01 10:00:00", 100, "2026-04-04"),
        ("/p/c_third.jpg", "2026:03:03 10:00:00", 200, "2026-04-01"),
        ("/q/D_nodate.jpg", None, 400, "2026-04-02"),
    ]
    return [_photo(conn, path, exif_datetime_original=when, file_size=size, added_at=added) for path, when, size, added in rows]


@pytest.mark.parametrize("by,expected", [
    ("date-asc", [1, 0, 2, 3]),    # the photo with no date goes last, whichever way
    ("date-desc", [2, 0, 1, 3]),
    ("name-asc", [1, 0, 2, 3]),    # a, b, c, d: case does not matter
    ("name-desc", [3, 2, 0, 1]),
    ("size-asc", [1, 2, 0, 3]),
    ("size-desc", [3, 0, 2, 1]),
    ("added-asc", [2, 3, 0, 1]),   # added to the catalog
    ("added-desc", [1, 0, 3, 2]),
])
def test_sorting_puts_the_selection_in_the_order_asked(conn, by, expected):
    ids = _varied(conn)
    sid = selections.create(conn, "S")
    selections.add(conn, sid, ids)
    assert selections.sort_order(conn, sid, by) is True
    assert selections.member_ids(conn, sid) == [ids[i] for i in expected]
    assert [r["position"] for r in selections.members(conn, sid)] == [1, 2, 3, 4]


def test_sorting_is_one_step_that_undo_and_redo_take_back_and_do_again(conn):
    ids = _varied(conn)
    sid = selections.create(conn, "S")
    selections.add(conn, sid, [ids[2], ids[0], ids[3], ids[1]])  # a hand-made order
    by_hand = selections.member_ids(conn, sid)
    selections.sort_order(conn, sid, "name-asc")
    assert selections.member_ids(conn, sid) != by_hand
    step = selections.next_undo(conn, sid)
    assert step["kind"] == "sort" and step["detail"] == "name-asc" and step["n"] == 4
    selections.undo(conn, sid)
    assert selections.member_ids(conn, sid) == by_hand  # the hand-made order is back
    selections.redo(conn, sid)
    assert selections.member_ids(conn, sid) == [ids[1], ids[0], ids[2], ids[3]]


def test_sorting_a_selection_already_in_that_order_changes_and_records_nothing(conn):
    ids = _varied(conn)
    sid = selections.create(conn, "S")
    selections.add(conn, sid, ids)
    selections.sort_order(conn, sid, "size-asc")
    steps = len(selections.history(conn, sid))
    assert selections.sort_order(conn, sid, "size-asc") is False
    assert len(selections.history(conn, sid)) == steps


def test_photos_that_tie_keep_the_order_they_had(conn):
    ids = [_photo(conn, f"/p/{n}.jpg", file_size=10) for n in "cab"]  # three of the same size
    sid = selections.create(conn, "S")
    selections.add(conn, sid, ids)
    assert selections.sort_order(conn, sid, "size-asc") is False  # all equal: nothing moves
    assert selections.member_ids(conn, sid) == ids
    selections.move(conn, sid, ids[2], -1)
    moved = selections.member_ids(conn, sid)
    assert selections.sort_order(conn, sid, "size-desc") is False and selections.member_ids(conn, sid) == moved


def test_the_order_of_arrival_comes_back_after_moving_things_about(conn):
    ids = _varied(conn)
    sid = selections.create(conn, "S")
    selections.add(conn, sid, [ids[0]])
    selections.add(conn, sid, [ids[1], ids[2]])
    selections.move(conn, sid, ids[2], -1)
    selections.move(conn, sid, ids[2], -1)
    assert selections.member_ids(conn, sid)[0] == ids[2]
    selections.sort_order(conn, sid, "joined-asc")
    assert selections.member_ids(conn, sid) == [ids[0], ids[1], ids[2]]  # the first that was added is first again
    selections.sort_order(conn, sid, "joined-desc")
    assert selections.member_ids(conn, sid) == [ids[2], ids[1], ids[0]]


def test_photos_added_in_one_go_arrive_in_the_order_given_not_all_at_once(conn):
    """"Select all results" adds hundreds of photos at one instant: their order of arrival is still the
    order they were given in, so it can be put back after they were sorted another way."""
    ids = [_photo(conn, f"/p/{name}.jpg", file_size=n) for n, name in enumerate("mzakqbwd", start=1)]
    sid = selections.create(conn, "S")
    selections.add(conn, sid, ids)
    selections.sort_order(conn, sid, "name-asc")
    assert selections.member_ids(conn, sid) != ids
    assert selections.sort_order(conn, sid, "joined-asc") is True
    assert selections.member_ids(conn, sid) == ids
    selections.add(conn, sid, [_photo(conn, "/p/late.jpg")])  # a later add arrives after all of those
    selections.sort_order(conn, sid, "name-asc")
    selections.sort_order(conn, sid, "joined-asc")
    assert selections.member_ids(conn, sid)[:-1] == ids


def test_a_photo_put_back_by_undo_keeps_the_arrival_of_the_ones_that_stayed(conn):
    ids = _varied(conn)
    sid = selections.create(conn, "S")
    selections.add(conn, sid, ids)
    selections.remove(conn, sid, [ids[1]])
    assert selections.sort_order(conn, sid, "name-desc") is True  # a different order: a step of its own
    selections.undo(conn, sid)  # the sort
    selections.undo(conn, sid)  # the take-out: the photo is back, and arrives again, after the others
    selections.sort_order(conn, sid, "joined-asc")
    assert selections.member_ids(conn, sid) == [ids[0], ids[2], ids[3], ids[1]]


def test_a_catalog_from_before_the_order_of_arrival_gets_it_from_the_day_and_the_order(tmp_path):
    path = tmp_path / "v6.db"
    c = db.connect(path)
    ids = [_photo(c, f"/p/{i}.jpg") for i in range(4)]
    sid = selections.create(c, "Old")
    selections.add(c, sid, ids)
    c.executescript(
        "DROP TABLE selection_images;"
        "CREATE TABLE selection_images (selection_id INTEGER NOT NULL REFERENCES selections(id) ON DELETE CASCADE,"
        " image_id INTEGER NOT NULL REFERENCES images(id) ON DELETE CASCADE, position INTEGER NOT NULL,"
        " added_at TEXT NOT NULL, PRIMARY KEY (selection_id, image_id));"
        "PRAGMA user_version = 6;"
    )
    for position, (image_id, day) in enumerate([(ids[2], "2026-05-01"), (ids[0], "2026-05-02"), (ids[3], "2026-05-02"), (ids[1], "2026-04-30")], 1):
        c.execute("INSERT INTO selection_images VALUES (?, ?, ?, ?)", (sid, image_id, position, day))
    c.commit()
    c.close()
    c = db.connect(path)
    assert db.schema_version(c) == 7
    assert any("pre-schema-7" in p.name for p in tmp_path.iterdir())
    came = dict(c.execute("SELECT image_id, arrival FROM selection_images WHERE selection_id = ?", (sid,)).fetchall())
    assert came == {ids[1]: 1, ids[2]: 2, ids[0]: 3, ids[3]: 4}  # by day, then by place in the list
    assert selections.member_ids(c, sid) == [ids[2], ids[0], ids[3], ids[1]]  # the list itself is untouched
    selections.add(c, sid, [_photo(c, "/p/new.jpg")])
    assert c.execute("SELECT MAX(arrival) FROM selection_images WHERE selection_id = ?", (sid,)).fetchone()[0] == 5
    c.close()


def test_sorting_refuses_an_unknown_order_and_a_missing_selection(conn):
    ids = _varied(conn)
    sid = selections.create(conn, "S")
    selections.add(conn, sid, ids)
    with pytest.raises(SelectionError) as err:
        selections.sort_order(conn, sid, "rating-asc")
    assert err.value.code == "bad_request"
    with pytest.raises(SelectionError) as err:
        selections.sort_order(conn, 99, "date-asc")
    assert err.value.code == "not_found"


def test_a_disk_is_recognised_by_the_folder_it_appears_as():
    from pathlib import PurePosixPath, PureWindowsPath
    root = selections._mount_root
    assert root(PurePosixPath("/Volumes/NAS/Photos/a.jpg")) == PurePosixPath("/Volumes/NAS")
    assert root(PurePosixPath("/mnt/backup/x")) == PurePosixPath("/mnt/backup")
    assert root(PurePosixPath("/media/me/DISK/x")) == PurePosixPath("/media/me/DISK")
    assert root(PurePosixPath("/run/media/me/DISK/x")) == PurePosixPath("/run/media/me/DISK")
    assert root(PurePosixPath("/Users/me/Pictures/a.jpg")) is None  # the machine's own disk
    assert root(PurePosixPath("/Volumes")) is None
    assert root(PureWindowsPath("D:/Photos/a.jpg")) == PureWindowsPath("D:/")
    assert root(PureWindowsPath("//nas/share/a/b.jpg")) == PureWindowsPath("//nas/share/")


def _gone_disk(monkeypatch, tmp_path, *names):
    """Make the folders under tmp_path/<name> count as a disk that is not connected."""
    real = selections._mount_root
    gone = {str(tmp_path / n): tmp_path / n for n in names}

    def fake(path):
        for prefix, root in gone.items():
            if str(path).startswith(prefix):
                return type(path)(root)
        return real(path)

    monkeypatch.setattr(selections, "_mount_root", fake)


def test_a_destination_on_a_disk_that_is_not_connected_says_so(conn, photos, tmp_path, monkeypatch):
    sid = _selection_of(conn, photos, [0, 1])
    _gone_disk(monkeypatch, tmp_path, "Delivery")
    with pytest.raises(SelectionError) as err:
        selections.copy_files(conn, sid, tmp_path / "Delivery" / "job")
    assert err.value.code == "disk_unreachable" and err.value.detail == "Delivery"
    assert not (tmp_path / "Delivery").exists()  # nothing was made


def test_originals_on_a_disk_that_is_not_connected_copy_nothing_and_make_no_folder(conn, tmp_path, monkeypatch):
    ids = [_photo(conn, tmp_path / "NAS" / f"IMG_{i}.jpg") for i in range(3)]
    sid = selections.create(conn, "S")
    selections.add(conn, sid, ids)
    _gone_disk(monkeypatch, tmp_path, "NAS")
    with pytest.raises(SelectionError) as err:
        selections.copy_files(conn, sid, tmp_path / "out")
    assert err.value.code == "source_unreachable" and err.value.detail == "NAS"
    assert not (tmp_path / "out").exists()


def test_only_some_originals_on_a_disk_that_is_not_connected_still_copies_the_rest(conn, photos, tmp_path, monkeypatch):
    gone = _photo(conn, tmp_path / "NAS" / "lost.jpg")
    sid = selections.create(conn, "S")
    selections.add(conn, sid, [photos[0], gone, photos[1]])
    _gone_disk(monkeypatch, tmp_path, "NAS")
    report = selections.copy_files(conn, sid, tmp_path / "out")
    assert len(report.copied) == 2 and report.missing == [tmp_path / "NAS" / "lost.jpg"]


def test_a_new_folder_named_like_a_disk_is_made_not_taken_for_a_disk_that_is_missing(conn, photos, tmp_path, monkeypatch):
    """`/mnt/export` is a folder to make on Linux, however much it looks like a mount point."""
    sid = _selection_of(conn, photos, [0])
    mnt = tmp_path / "mnt"
    mnt.mkdir()
    real = selections._mount_root
    monkeypatch.setattr(selections, "_mount_root", lambda p: type(p)(mnt / p.relative_to(mnt).parts[0]) if str(p).startswith(str(mnt)) else real(p))
    report = selections.copy_files(conn, sid, mnt / "export")  # the folder itself is the "root": made as usual
    assert len(report.copied) == 1 and (mnt / "export" / "01_IMG_1.jpg").exists()
    with pytest.raises(SelectionError) as err:  # but a folder INSIDE a disk that is not there is still the disk
        selections.copy_files(conn, sid, mnt / "gone" / "job")
    assert err.value.code == "disk_unreachable" and err.value.detail == "gone"


def test_each_disk_is_looked_at_once_whatever_the_number_of_photos(tmp_path, monkeypatch):
    """23,000 photos on one NAS must not mean 23,000 looks at the NAS: on a share that no longer answers, each
    look can wait. The disk is a stand-in that is not there, so the test is the same on every system."""
    conn = db.connect(tmp_path / "catalog.db")
    ids = [_photo(conn, tmp_path / "nas" / f"IMG_{i}.jpg") for i in range(30)]
    sid = selections.create(conn, "Edit")
    selections.add(conn, sid, ids)
    disk = tmp_path / "disk-that-is-not-there"
    monkeypatch.setattr(selections, "_mount_root", lambda path: disk if "nas" in path.parts else None)
    looked = []
    real_exists = Path.exists

    def counting(self, *a, **k):
        if self == disk:
            looked.append(self)
        return real_exists(self, *a, **k)

    monkeypatch.setattr(Path, "exists", counting)
    with pytest.raises(selections.SelectionError) as err:
        selections.copy_files(conn, sid, tmp_path / "out")
    assert err.value.code == "source_unreachable"
    assert len(looked) == 1
