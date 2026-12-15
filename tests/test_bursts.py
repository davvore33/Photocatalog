"""Burst detection: from the camera, the EXIF time and the file name; derived data, no image read."""

import sqlite3
from pathlib import Path
from datetime import datetime

import pytest

from photocatalog import bursts, cli, config, db, profile, scanner
from photocatalog.viewer.app import create_app

CAM = "ILCE-7M3"


def _add(conn, path, time, camera=CAM, **extra) -> int:
    return db.insert_image(conn, {
        "path": path, "file_hash": path, "file_size": 1, "mtime": 1.0, "added_at": "x", "updated_at": "x",
        "tags_status": "done", "exif_camera_model": camera, "exif_datetime_original": time, **extra,
    })


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "catalog.db")
    yield c
    c.close()


def burst_ids(conn):
    return {r["path"]: r["burst_id"] for r in conn.execute("SELECT path, burst_id FROM images")}


# ---- recognition ---------------------------------------------------------------------------------


def test_shots_far_apart_are_no_burst(conn):
    _add(conn, "/a/_DSC0001.JPG", "2026:01:01 10:00:00")
    _add(conn, "/a/_DSC0002.JPG", "2026:01:01 10:00:10")
    plan = bursts.plan_detection(conn)
    assert plan.bursts == [] and plan.shots == 2


def test_shots_a_second_apart_are_a_burst_and_share_its_number(conn):
    a = _add(conn, "/a/_DSC0001.JPG", "2026:01:01 10:00:00")
    b = _add(conn, "/a/_DSC0002.JPG", "2026:01:01 10:00:01")
    plan = bursts.plan_detection(conn)
    assert len(plan.bursts) == 1 and len(plan.bursts[0]) == 2
    assert plan.assignments == {a: min(a, b), b: min(a, b)}  # the smallest id names the burst


def test_a_raw_and_its_jpeg_are_one_shot_not_a_burst(conn):
    _add(conn, "/raw/_DSC0001.ARW", "2026:01:01 10:00:00")
    _add(conn, "/jpg/_DSC0001.JPG", "2026:01:01 10:00:00")  # another folder, same name and second
    plan = bursts.plan_detection(conn)
    assert plan.shots == 1 and plan.bursts == [] and plan.considered == 2


def test_the_pair_match_ignores_case_and_a_windows_path(conn):
    _add(conn, "C:\\photos\\IMG_0001.JPG", "2026:01:01 10:00:00")
    _add(conn, "D:\\raw\\img_0001.cr3", "2026:01:01 10:00:00")
    assert bursts.plan_detection(conn).shots == 1


def test_two_different_files_in_the_same_second_are_a_fast_burst(conn):
    for n in range(4):  # a camera writes whole seconds: ten frames a second share one
        _add(conn, f"/a/_DSC000{n}.ARW", "2026:01:01 10:00:00")
    (burst,) = bursts.plan_detection(conn).bursts
    assert len(burst) == 4


def test_a_chain_of_close_shots_is_one_burst_longer_than_the_gap(conn):
    for n, second in enumerate((0, 2, 4, 6, 8)):  # each 2 s after the one before: 8 s in all
        _add(conn, f"/a/_DSC000{n}.JPG", f"2026:01:01 10:00:0{second}")
    (burst,) = bursts.plan_detection(conn).bursts
    assert len(burst) == 5


@pytest.mark.parametrize("seconds,found", [(3, 1), (4, 0)])
def test_the_gap_is_inclusive(conn, seconds, found):
    _add(conn, "/a/_DSC0001.JPG", "2026:01:01 10:00:00")
    _add(conn, "/a/_DSC0002.JPG", f"2026:01:01 10:00:0{seconds}")
    assert len(bursts.plan_detection(conn, gap=3).bursts) == found


def test_the_gap_comes_from_the_settings_when_not_given(conn, monkeypatch):
    _add(conn, "/a/_DSC0001.JPG", "2026:01:01 10:00:00")
    _add(conn, "/a/_DSC0002.JPG", "2026:01:01 10:00:05")
    assert bursts.plan_detection(conn).bursts == []
    monkeypatch.setattr(config, "BURST_GAP_SECONDS", 5.0)
    assert len(bursts.plan_detection(conn).bursts) == 1


def test_two_cameras_shooting_together_are_not_one_burst(conn):
    _add(conn, "/a/_DSC0001.JPG", "2026:01:01 10:00:00", camera="ILCE-7M3")
    _add(conn, "/b/IMG_0001.JPG", "2026:01:01 10:00:00", camera="Canon EOS R6")
    assert bursts.plan_detection(conn).bursts == []


def test_photos_without_a_camera_or_a_usable_time_are_left_out_and_counted(conn):
    _add(conn, "/a/1.jpg", "2026:01:01 10:00:00")
    _add(conn, "/a/2.jpg", "2026:01:01 10:00:00", camera=None)
    _add(conn, "/a/3.jpg", None)
    _add(conn, "/a/4.jpg", "not a date")
    _add(conn, "/a/5.jpg", "2026:13:45 10:00:00")  # shaped like a date, not one
    plan = bursts.plan_detection(conn)
    assert (plan.considered, plan.skipped) == (1, 4)


def test_size_classes(conn):
    for group, size in enumerate((2, 3, 6, 12)):
        for n in range(size):
            _add(conn, f"/g{group}/_DSC{n:04d}.JPG", f"2026:0{group + 1}:01 10:00:00")
    assert bursts.plan_detection(conn).size_classes() == {"2": 1, "3-4": 1, "5-9": 1, "10+": 1}


# ---- storing -------------------------------------------------------------------------------------


def test_applying_a_plan_numbers_the_photos_and_changes_only_what_differs(conn):
    a = _add(conn, "/a/_DSC0001.JPG", "2026:01:01 10:00:00")
    b = _add(conn, "/a/_DSC0002.JPG", "2026:01:01 10:00:01")
    _add(conn, "/a/_DSC0003.JPG", "2026:01:01 12:00:00")
    plan = bursts.plan_detection(conn)
    assert bursts.apply_plan(conn, plan) == 2
    assert burst_ids(conn) == {"/a/_DSC0001.JPG": a, "/a/_DSC0002.JPG": a, "/a/_DSC0003.JPG": None}
    assert bursts.apply_plan(conn, plan) == 0  # again: nothing to write


def test_a_photo_that_left_its_burst_is_cleared(conn):
    _add(conn, "/a/_DSC0001.JPG", "2026:01:01 10:00:00")
    gone = _add(conn, "/a/_DSC0002.JPG", "2026:01:01 10:00:01")
    bursts.refresh(conn)
    conn.execute("DELETE FROM images WHERE id = ?", (gone,))
    conn.commit()
    bursts.refresh(conn)
    assert set(burst_ids(conn).values()) == {None}


def test_clear_forgets_every_number(conn):
    _add(conn, "/a/_DSC0001.JPG", "2026:01:01 10:00:00")
    _add(conn, "/a/_DSC0002.JPG", "2026:01:01 10:00:01")
    bursts.refresh(conn)
    assert bursts.clear(conn) == 2
    assert set(burst_ids(conn).values()) == {None}


def test_detection_reads_no_image_file(conn, tmp_path):
    """Nothing it needs is on disk: a catalog of paths that do not exist still groups."""
    _add(conn, "/Volumes/Offline/_DSC0001.JPG", "2026:01:01 10:00:00")
    _add(conn, "/Volumes/Offline/_DSC0002.JPG", "2026:01:01 10:00:01")
    assert len(bursts.refresh(conn).bursts) == 1


def test_a_changed_file_loses_its_number_until_detection_runs_again(tmp_path):
    from jpeg_helpers import exif_with, make_jpeg

    folder = tmp_path / "photos"
    folder.mkdir()
    make_jpeg(folder / "a.jpg", exif_with(b"2020:01:01 10:00:00"))
    conn = db.connect(tmp_path / "catalog.db")
    scanner.scan_stage_a(conn, folder, scanner.ScanSummary())
    conn.execute("UPDATE images SET burst_id = 5")
    conn.commit()
    path = folder / "a.jpg"
    path.write_bytes(path.read_bytes() + b"\x00\x00")  # the file changed: scanned again
    scanner.scan_stage_a(conn, folder, scanner.ScanSummary())
    assert conn.execute("SELECT burst_id FROM images").fetchone()[0] is None
    conn.close()


# ---- the catalog schema --------------------------------------------------------------------------


def test_a_new_catalog_has_the_column_and_its_index(tmp_path):
    conn = db.connect(tmp_path / "new.db")
    assert "burst_id" in {r["name"] for r in conn.execute("PRAGMA table_info(images)")}
    assert conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'idx_images_burst'").fetchone()


def test_an_older_catalog_gets_the_column_and_the_index_after_its_backup(tmp_path):
    from test_db import _old_catalog

    path = tmp_path / "old.db"
    _old_catalog(path, without=("burst_id",))
    conn = db.connect(path)
    assert "burst_id" in {r["name"] for r in conn.execute("PRAGMA table_info(images)")}
    assert conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'idx_images_burst'").fetchone()
    assert db.schema_version(conn) == db.SCHEMA_VERSION
    assert len(list(tmp_path.glob("old.db.bak-*-pre-schema-*"))) == 1
    conn.close()


# ---- what the EXIF says about a frame ------------------------------------------------------------


def exif(**values):
    return {"Exif": values}


def test_the_exposure_summary_reads_shutter_aperture_and_iso():
    s = bursts.exposure_summary(exif(ExposureTime=0.004, FNumber=2.8, ISOSpeedRatings=1250, FocalLength=50.0))
    assert (s["shutter"], s["aperture"], s["iso"], s["slow"]) == ("1/250", "f/2.8", "ISO 1250", False)


def test_a_shutter_slower_than_one_over_the_focal_length_is_flagged():
    assert bursts.exposure_summary(exif(ExposureTime=1 / 30, FocalLength=85.0))["slow"] is True
    assert bursts.exposure_summary(exif(ExposureTime=1 / 100, FocalLength=85.0))["slow"] is False


def test_the_35mm_equivalent_focal_length_wins_for_a_crop_sensor():
    s = bursts.exposure_summary(exif(ExposureTime=1 / 60, FocalLength=40.0, FocalLengthIn35mmFilm=60))
    assert s["slow"] is False  # 1/60 against 1/60: not slower
    assert bursts.exposure_summary(exif(ExposureTime=1 / 40, FocalLength=40.0, FocalLengthIn35mmFilm=60))["slow"] is True


def test_a_long_exposure_is_written_in_seconds():
    assert bursts.exposure_summary(exif(ExposureTime=2.0))["shutter"] == "2 s"


@pytest.mark.parametrize("value", [None, {}, {"Exif": None}, {"Exif": {"ExposureTime": "fast", "FNumber": True, "ISOSpeedRatings": -1}}])
def test_missing_or_odd_exif_gives_nothing_and_no_flag(value):
    s = bursts.exposure_summary(value)
    assert s == {"shutter": None, "aperture": None, "iso": None, "slow": False}


# ---- the command ---------------------------------------------------------------------------------


@pytest.fixture
def catalog(tmp_path):
    path = tmp_path / "catalog.db"
    with db.open_db(path) as c:
        for n in range(3):
            _add(c, f"/a/_DSC{n:04d}.JPG", f"2026:01:01 10:00:0{n}")
        _add(c, "/a/_DSC0100.JPG", "2026:01:01 15:00:00")
    return path


def backups(path):
    return list(path.parent.glob(f"{path.name}.bak-*"))


def numbers(path):
    with db.open_db(path) as c:
        return [r[0] for r in c.execute("SELECT burst_id FROM images ORDER BY id")]


def test_detect_is_a_dry_run_that_writes_and_backs_up_nothing(catalog, capsys):
    assert cli.main(["bursts", "detect", "--db", str(catalog)]) == 0
    out = capsys.readouterr().out
    assert "Bursts" in out and "1" in out and "Dry run" in out and "3 shots" in out
    assert numbers(catalog) == [None] * 4 and backups(catalog) == []


def test_detect_apply_backs_up_first_and_stores(catalog):
    assert cli.main(["bursts", "detect", "--db", str(catalog), "--apply"]) == 0
    assert len(backups(catalog)) == 1  # INV-3
    assert numbers(catalog) == [1, 1, 1, None]


def test_detect_takes_a_gap(catalog, capsys):
    cli.main(["bursts", "detect", "--db", str(catalog), "--gap", "0.5"])  # frames 1 s apart: no burst
    assert "Bursts (shots of one camera at most 0.5 s apart): 0" in capsys.readouterr().out
    assert cli.main(["bursts", "detect", "--db", str(catalog), "--gap", "0"]) == 1


def test_clear_backs_up_and_forgets(catalog):
    cli.main(["bursts", "detect", "--db", str(catalog), "--apply"])
    assert cli.main(["bursts", "clear", "--db", str(catalog)]) == 0
    assert numbers(catalog) == [None] * 4 and len(backups(catalog)) == 2


def test_a_missing_catalog_is_an_error_and_creates_nothing(tmp_path):
    assert cli.main(["bursts", "detect", "--db", str(tmp_path / "nope.db")]) == 1
    assert not (tmp_path / "nope.db").exists()


def test_a_scan_finds_the_bursts_without_a_backup(tmp_path, capsys):
    from jpeg_helpers import exif_with, make_jpeg

    folder = tmp_path / "photos"
    folder.mkdir()
    for n in range(3):
        make_jpeg(folder / f"_DSC000{n}.jpg", {**exif_with(f"2020:01:01 10:00:0{n}".encode()),
                                              "0th": {271: b"Sony", 272: CAM.encode()}})
    db_path = tmp_path / "catalog.db"
    assert cli.main(["scan", str(folder), "--db", str(db_path), "--no-tag"]) == 0
    assert "bursts: 1 (3 files)" in capsys.readouterr().out
    assert numbers(db_path) == [1, 1, 1] and backups(db_path) == []


def test_a_scan_leaves_the_bursts_alone_when_the_profile_says_so(tmp_path, monkeypatch, capsys):
    from jpeg_helpers import exif_with, make_jpeg

    monkeypatch.setattr(config, "BURST_AUTO", False)
    folder = tmp_path / "photos"
    folder.mkdir()
    for n in range(2):
        make_jpeg(folder / f"_DSC000{n}.jpg", {**exif_with(f"2020:01:01 10:00:0{n}".encode()), "0th": {272: CAM.encode()}})
    assert cli.main(["scan", str(folder), "--db", str(tmp_path / "c.db"), "--no-tag"]) == 0
    assert "bursts:" not in capsys.readouterr().out
    assert numbers(tmp_path / "c.db") == [None, None]


# ---- the profile ---------------------------------------------------------------------------------


def _profile(tmp_path, text):
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_the_profile_sets_the_gap_and_the_automatic_run(tmp_path):
    profile.apply(profile.load(_profile(tmp_path, "[bursts]\ngap_seconds = 1.5\nauto = false\n")))
    assert config.BURST_GAP_SECONDS == 1.5 and config.BURST_AUTO is False


@pytest.mark.parametrize("text,needle", [
    ("[bursts]\ngap_seconds = 0\n", "more than 0"),
    ("[bursts]\ngap_secs = 3\n", "unknown setting"),
    ('[bursts]\nauto = "yes"\n', "true or false"),
])
def test_a_wrong_bursts_setting_is_refused(tmp_path, text, needle):
    with pytest.raises(profile.ProfileError, match=needle):
        profile.load(_profile(tmp_path, text))


# ---- code review of PR #11 -----------------------------------------------------------------------


def test_an_export_or_a_copy_is_not_a_second_frame(conn):
    for name in ("IMG_0001.ARW", "IMG_0001-Edit.jpg", "IMG_0001 copy.jpg", "IMG_0001_1.jpg", "IMG_0001~2.jpg"):
        _add(conn, f"/a/{name}", "2026:01:01 10:00:00")
    plan = bursts.plan_detection(conn)
    assert plan.shots == 1 and plan.bursts == [] and plan.considered == 5


def test_real_frames_next_to_an_export_still_make_a_burst(conn):
    _add(conn, "/a/_DSC0001.ARW", "2026:01:01 10:00:00")
    _add(conn, "/a/_DSC0001-Edit.jpg", "2026:01:01 10:00:00")
    _add(conn, "/a/_DSC0002.ARW", "2026:01:01 10:00:01")
    (burst,) = bursts.plan_detection(conn).bursts
    assert len(burst) == 2 and sum(len(s.ids) for s in burst) == 3


def test_a_name_that_continues_with_a_letter_or_a_digit_is_another_shot(conn):
    for name in ("DSC0001.JPG", "DSC00010.JPG", "DSC0001b.JPG"):
        _add(conn, "/a/" + name, "2026:01:01 10:00:00")
    assert bursts.plan_detection(conn).shots == 3


def test_folding_goes_to_the_shortest_name_it_continues():
    root = bursts._fold_stems(["img_1", "img_1-edit", "img_1-edit-2", "other"])
    assert root == {"img_1": "img_1", "img_1-edit": "img_1", "img_1-edit-2": "img_1", "other": "other"}


def test_an_export_in_another_second_is_not_folded(conn):
    _add(conn, "/a/IMG_0001.JPG", "2026:01:01 10:00:00")
    _add(conn, "/a/IMG_0001-Edit.jpg", "2026:01:01 10:00:02")  # a different second: a different shot
    assert len(bursts.plan_detection(conn).bursts) == 1


def test_the_page_folds_them_too():
    rows = [{"id": i, "path": p, "exif_datetime_original": "2026:01:01 10:00:00"} for i, p in
            enumerate(("/a/IMG_1.ARW", "/a/IMG_1.JPG", "/a/IMG_1-Edit.jpg"))]
    assert len(bursts.collapse_shots(rows)) == 1


# a date edit moves a photo to another time: its burst must follow --------------------------------


def _two_jpegs(tmp_path, monkeypatch):
    from jpeg_helpers import exif_with, make_jpeg

    monkeypatch.setattr(config, "FILES_ALLOW_CHANGES", True)
    folder = tmp_path / "photos"
    folder.mkdir()
    for n in range(2):
        make_jpeg(folder / f"_DSC000{n}.jpg", {**exif_with(f"2020:01:01 10:00:0{n}".encode()), "0th": {272: CAM.encode()}})
    c = db.connect(tmp_path / "catalog.db")
    scanner.scan_stage_a(c, folder, scanner.ScanSummary())
    assert len(bursts.refresh(c).bursts) == 1
    return c, folder


def test_editing_the_date_of_a_frame_takes_it_out_of_its_burst(tmp_path, monkeypatch):
    from photocatalog import photoedit

    c, folder = _two_jpegs(tmp_path, monkeypatch)
    row = db.get_image_by_path(c, str((folder / "_DSC0001.jpg").resolve()))
    photoedit.apply_edit(c, row, photoedit.plan_edit(c, row, "2019-05-06", ""))
    assert set(burst_ids(c).values()) == {None}  # the other frame is alone now: no burst left
    c.close()


def test_with_the_automatic_run_off_an_edited_frame_still_loses_its_number(tmp_path, monkeypatch):
    from photocatalog import photoedit

    c, folder = _two_jpegs(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "BURST_AUTO", False)
    row = db.get_image_by_path(c, str((folder / "_DSC0001.jpg").resolve()))
    photoedit.apply_edit(c, row, photoedit.plan_edit(c, row, "2019-05-06", ""))
    numbers_ = burst_ids(c)
    assert numbers_[str((folder / "_DSC0001.jpg").resolve())] is None  # reset, not left in the old burst
    c.close()


# removing a shot must not leave a "burst" of one ------------------------------------------------


def _three_frames(conn):
    ids = [_add(conn, f"/a/_DSC000{n}.JPG", f"2026:01:01 10:00:0{n}") for n in range(3)]
    bursts.refresh(conn)
    return ids


def test_removing_from_the_catalog_refreshes_the_bursts(conn):
    from photocatalog import photoedit

    ids = _three_frames(conn)
    photoedit.remove_from_catalog(conn, db.get_image(conn, ids[0]))
    assert set(burst_ids(conn).values()) == {ids[1]}  # two frames left: still a burst, renumbered
    photoedit.remove_from_catalog(conn, db.get_image(conn, ids[1]))
    assert set(burst_ids(conn).values()) == {None}  # one frame left: none


def test_removing_a_selection_refreshes_the_bursts(conn):
    from photocatalog import photoedit

    ids = _three_frames(conn)
    photoedit.remove_many_from_catalog(conn, [db.get_image(conn, i) for i in ids[:2]])
    assert set(burst_ids(conn).values()) == {None}


def test_moving_a_file_to_the_trash_refreshes_the_bursts(conn, tmp_path, monkeypatch):
    from photocatalog import filemods, photoedit

    monkeypatch.setattr(config, "FILES_ALLOW_CHANGES", True)
    monkeypatch.setattr(filemods, "move_to_trash", lambda path: None)
    folder = tmp_path / "t"
    folder.mkdir()
    ids = []
    for n in range(2):
        (folder / f"_DSC000{n}.JPG").write_bytes(b"x")
        ids.append(_add(conn, str(folder / f"_DSC000{n}.JPG"), f"2026:01:01 10:00:0{n}"))
    bursts.refresh(conn)
    photoedit.delete_photo(conn, db.get_image(conn, ids[0]))
    assert set(burst_ids(conn).values()) == {None}


def test_with_the_automatic_run_off_a_removal_leaves_the_numbers_alone(conn, monkeypatch):
    from photocatalog import photoedit

    ids = _three_frames(conn)
    monkeypatch.setattr(config, "BURST_AUTO", False)
    photoedit.remove_from_catalog(conn, db.get_image(conn, ids[0]))
    assert set(burst_ids(conn).values()) == {ids[0]}  # the user turned it off: `bursts detect` is theirs


# a failing refresh must never take the job down with it ----------------------------------------


def _locked(*args, **kwargs):
    raise sqlite3.OperationalError("database is locked")


def test_a_failing_refresh_is_swallowed_and_logged(conn, monkeypatch, caplog):
    monkeypatch.setattr(bursts, "refresh", _locked)
    assert bursts.auto_refresh(conn) is None
    assert "could not refresh the bursts" in caplog.text


def test_a_scan_goes_on_when_the_burst_refresh_fails(tmp_path, monkeypatch, capsys):
    from jpeg_helpers import exif_with, make_jpeg

    monkeypatch.setattr(bursts, "refresh", _locked)
    folder = tmp_path / "photos"
    folder.mkdir()
    make_jpeg(folder / "a.jpg", exif_with(b"2020:01:01 10:00:00"))
    assert cli.main(["scan", str(folder), "--db", str(tmp_path / "c.db"), "--no-tag"]) == 0
    assert "bursts: not refreshed" in capsys.readouterr().out
    with db.open_db(tmp_path / "c.db") as c:
        assert c.execute("SELECT COUNT(*) FROM images").fetchone()[0] == 1


def test_a_removal_does_not_fail_because_the_burst_refresh_does(conn, monkeypatch):
    from photocatalog import photoedit

    ids = _three_frames(conn)
    monkeypatch.setattr(bursts, "refresh", _locked)
    photoedit.remove_from_catalog(conn, db.get_image(conn, ids[0]))
    assert conn.execute("SELECT COUNT(*) FROM images").fetchone()[0] == 2


def test_a_browser_scan_tags_even_when_the_burst_refresh_fails(tmp_path, monkeypatch):
    from unittest.mock import patch

    from jpeg_helpers import make_jpeg
    from test_jobs import _wait_until_idle_or_done
    from photocatalog.viewer import jobs

    monkeypatch.setattr(bursts, "refresh", _locked)
    folder = tmp_path / "photos"
    folder.mkdir()
    make_jpeg(folder / "a.jpg")
    with patch("photocatalog.vision.generate_tags", return_value=(["test"], "{}")):
        assert jobs.start_scan(tmp_path / "catalog.db", folder, "fake-model") is True
        status = _wait_until_idle_or_done()
    assert status["status"] == "done" and status["counts"]["tagged"] == 1  # stage B ran after the failed refresh


# an extra copy is placed by the next detection, not by its original -----------------------------


def test_an_extra_copy_does_not_inherit_the_burst_of_its_original(tmp_path):
    from jpeg_helpers import make_jpeg

    folder = tmp_path / "photos"
    folder.mkdir()
    make_jpeg(folder / "a.jpg")
    c = db.connect(tmp_path / "catalog.db")
    scanner.scan_stage_a(c, folder, scanner.ScanSummary())
    c.execute("UPDATE images SET burst_id = 5")
    c.commit()
    (folder / "copy.jpg").write_bytes((folder / "a.jpg").read_bytes())  # same content: an extra copy
    scanner.scan_stage_a(c, folder, scanner.ScanSummary())
    numbers_ = {Path(r["path"]).name: r["burst_id"] for r in c.execute("SELECT path, burst_id FROM images")}
    assert numbers_ == {"a.jpg": 5, "copy.jpg": None}
    c.close()


# nan and inf are not a gap --------------------------------------------------------------------


@pytest.mark.parametrize("value", ["nan", "inf", "-inf"])
def test_the_profile_refuses_a_gap_that_is_not_a_finite_number(tmp_path, value):
    with pytest.raises(profile.ProfileError, match="more than 0"):
        profile.load(_profile(tmp_path, f"[bursts]\ngap_seconds = {value}\n"))


@pytest.mark.parametrize("value", ["nan", "inf"])
def test_the_command_refuses_a_gap_that_is_not_a_finite_number(catalog, capsys, value):
    assert cli.main(["bursts", "detect", "--db", str(catalog), "--gap", value]) == 1
    assert "more than 0" in capsys.readouterr().err
    assert numbers(catalog) == [None] * 4


# what the EXIF says -------------------------------------------------------------------------


def test_iso_is_read_from_a_list_and_from_the_newer_tags():
    assert bursts.exposure_summary(exif(ISOSpeedRatings=[800, 0]))["iso"] == "ISO 800"
    assert bursts.exposure_summary(exif(PhotographicSensitivity=1600))["iso"] == "ISO 1600"
    assert bursts.exposure_summary(exif(ISOSpeed=3200))["iso"] == "ISO 3200"
    assert bursts.exposure_summary(exif(ISOSpeedRatings=100, ISOSpeed=3200))["iso"] == "ISO 100"  # the usual tag first
