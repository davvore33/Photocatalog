from pathlib import Path

import piexif
import pytest
from PIL import Image

from photocatalog import dates, db


@pytest.mark.parametrize(
    "name, expected",
    [
        ("2020-06-18_20-05-09.jpg", "2020:06:18"),
        ("IMG_20201105_205700_653.jpg", "2020:11:05"),
        ("P_20160322_224548.jpg", "2016:03:22"),
        ("20160105_001.jpg", "2016:01:05"),
        ("2020_06_18 holiday.jpg", "2020:06:18"),
        ("08042023-DART0297.jpg", None),  # DDMMYYYY is ambiguous with MMDDYYYY: not guessed
        ("IMG_0296.JPG", None),
        ("20201345_001.jpg", None),  # not a calendar date
        ("20210230.jpg", None),
        ("18990101.jpg", None),  # before any digital camera
        ("photo_1604607300000.jpg", None),  # a timestamp, not a date
    ],
)
def test_date_from_filename(name, expected):
    assert dates.date_from_filename(name) == expected


def test_normalize_day_accepts_exif_and_dashed_forms_only_when_well_formed():
    assert dates.normalize_day("2024:03:05 10:00:00") == "2024:03:05"
    assert dates.normalize_day("2024-03-05") == "2024:03:05"
    assert dates.normalize_day("2024:03:05") == "2024:03:05"
    for bad in (None, "", "2024:03", "abcd:ef:gh 00:00:00", "2024:03:5x"):
        assert dates.normalize_day(bad) is None


def test_aspect_ignores_rotation():
    assert dates.aspect(6000, 4000) == dates.aspect(4000, 6000) == 1.5
    assert dates.aspect(None, 4000) is None
    assert dates.aspect(0, 0) is None


def test_camera_by_folder_uses_the_nearest_folder_with_enough_agreeing_photos():
    dated = [(f"/n/Cameras/A7/{i}.arw", "ILCE-7M2") for i in range(6)]
    dated += [(f"/n/Cameras/Canon/{i}.cr2", "M50") for i in range(6)]
    dated += [("/n/Cameras/Mixed/1.jpg", "X"), ("/n/Cameras/Mixed/2.jpg", "Y")]
    cameras = dates.CameraByFolder(dated)
    assert cameras.model_for("/n/Cameras/A7/processed/x.jpg") == "ILCE-7M2"  # climbs to the A7 folder
    assert cameras.model_for("/n/Cameras/Canon/x.jpg") == "M50"
    assert cameras.model_for("/n/Cameras/Mixed/x.jpg") is None  # too few, and they disagree
    assert cameras.model_for("/elsewhere/x.jpg") is None


# ---- planning on a catalog -------------------------------------------------------------------

ROOT = "/n/Cameras"


class Catalog:
    """A catalog plus a short way to add photos to it (sqlite3 connections take no attributes)."""

    def __init__(self, path: Path):
        self.db = db.connect(path)
        self._counter = iter(range(10_000))

    def add(self, path, day=None, model=None, size=(6000, 4000), inferred=None):
        db.insert_image(
            self.db,
            {
                "path": path,
                "file_hash": str(next(self._counter)),
                "file_size": 1,
                "mtime": 1.0,
                "added_at": "x",
                "updated_at": "x",
                "width": size[0],
                "height": size[1],
                "exif_datetime_original": f"{day} 12:00:00" if day else None,
                "exif_camera_model": model,
                "date_inferred": inferred,
                "date_source": "twin" if inferred else None,
            },
        )


@pytest.fixture
def conn(tmp_path: Path):
    catalog = Catalog(tmp_path / "catalog.db")
    add = catalog.add
    # A7: six dated photos, so the folder is known to be an ILCE-7M2 folder
    for i in range(6):
        add(f"{ROOT}/A7/_DSC{i:04d}.ARW", "2022:05:01", "ILCE-7M2")
    # Canon folder, different camera
    for i in range(6):
        add(f"{ROOT}/Canon/IMG_{i:04d}.CR2", "2023:07:07", "M50")
    yield catalog
    catalog.db.close()


def _day_of(plan, path):
    return {g.path: (g.day, g.source) for g in plan.guesses}.get(path)


def test_a_stripped_export_takes_the_day_of_its_twin_from_the_same_camera(conn):
    conn.add(f"{ROOT}/A7/processed/_DSC0003.JPG", None, None, size=(4000, 6000))  # rotated export
    plan = dates.plan_inference(conn.db)
    assert _day_of(plan, f"{ROOT}/A7/processed/_DSC0003.JPG") == ("2022:05:01", "twin")


def test_same_name_from_another_camera_is_not_a_twin(conn):
    # IMG_0001 exists in the Canon folder (2023), but this JPEG lives in the A7 folder
    conn.add(f"{ROOT}/A7/processed/IMG_0001.JPG", None, None)
    assert _day_of(dates.plan_inference(conn.db), f"{ROOT}/A7/processed/IMG_0001.JPG") is None


def test_a_name_that_matches_several_days_is_skipped_as_ambiguous(conn):
    conn.add(f"{ROOT}/A7/old/_DSC0003.ARW", "2019:01:01", "ILCE-7M2")  # counter wrapped: same name, other day
    conn.add(f"{ROOT}/A7/processed/_DSC0003.JPG", None, None)
    plan = dates.plan_inference(conn.db)
    assert _day_of(plan, f"{ROOT}/A7/processed/_DSC0003.JPG") is None
    assert plan.ambiguous["twin"] == 1


def test_different_shape_is_not_a_twin(conn):
    conn.add(f"{ROOT}/A7/processed/_DSC0003.JPG", None, None, size=(1000, 1000))  # square crop
    plan = dates.plan_inference(conn.db, sources=(dates.SOURCE_TWIN,))  # shape is the twin rule's business
    assert _day_of(plan, f"{ROOT}/A7/processed/_DSC0003.JPG") is None


def test_a_folder_with_no_known_camera_gets_no_twin_guess(conn):
    conn.add("/n/Unknown/_DSC0003.ARW", "2020:01:01", "ILCE-7M2")
    conn.add("/n/Unknown/processed/_DSC0003.JPG", None, None)
    assert _day_of(dates.plan_inference(conn.db), "/n/Unknown/processed/_DSC0003.JPG") is None


def test_filename_date_beats_twin_and_the_disagreement_is_counted(conn):
    conn.add(f"{ROOT}/A7/processed/_DSC0003_20200618.JPG", None, None)
    conn.add(f"{ROOT}/A7/_DSC0003_20200618.ARW", "2024:02:02", "ILCE-7M2")  # a twin naming another day
    conn.add(f"{ROOT}/A7/2020-06-18_noexif.jpg", None, None)
    plan = dates.plan_inference(conn.db, include_unchecked=True)  # the twin has no neighbours to vouch for it
    assert _day_of(plan, f"{ROOT}/A7/processed/_DSC0003_20200618.JPG") == ("2020:06:18", "filename")
    assert _day_of(plan, f"{ROOT}/A7/2020-06-18_noexif.jpg") == ("2020:06:18", "filename")
    assert plan.conflicts == 1


def test_photos_that_already_have_a_date_or_a_guess_are_left_alone(conn):
    conn.add(f"{ROOT}/A7/processed/_DSC0003.JPG", None, None, inferred="2001:01:01")
    plan = dates.plan_inference(conn.db)
    assert plan.undated == 0
    assert plan.guesses == []


def test_sources_can_be_limited(conn):
    conn.add(f"{ROOT}/A7/processed/_DSC0003.JPG", None, None)
    conn.add(f"{ROOT}/A7/20200618_x.jpg", None, None)
    only_names = dates.plan_inference(conn.db, sources=("filename",))
    assert {g.source for g in only_names.guesses} == {"filename"}


def test_apply_writes_guesses_and_clear_removes_them(conn):
    conn.add(f"{ROOT}/A7/processed/_DSC0003.JPG", None, None)
    conn.add(f"{ROOT}/A7/20200618_x.jpg", None, None)
    plan = dates.plan_inference(conn.db)
    assert dates.apply_plan(conn.db, plan) == 2
    rows = {r["path"]: (r["date_inferred"], r["date_source"]) for r in conn.db.execute("SELECT * FROM images WHERE date_inferred IS NOT NULL")}
    assert rows[f"{ROOT}/A7/processed/_DSC0003.JPG"] == ("2022:05:01", "twin")
    assert rows[f"{ROOT}/A7/20200618_x.jpg"] == ("2020:06:18", "filename")
    # EXIF columns are never touched
    assert conn.db.execute("SELECT COUNT(*) FROM images WHERE exif_datetime_original IS NULL").fetchone()[0] == 2

    assert dates.clear_inferred(conn.db, "twin") == 1
    assert dates.clear_inferred(conn.db) == 1
    assert conn.db.execute("SELECT COUNT(*) FROM images WHERE date_inferred IS NOT NULL").fetchone()[0] == 0


def test_twin_rule_check_reports_how_often_it_is_right(conn):
    # a twin pair that agrees, and one pair whose same-named photos are from different days
    conn.add(f"{ROOT}/A7/a/_DSC9001.ARW", "2022:05:01", "ILCE-7M2")
    conn.add(f"{ROOT}/A7/b/_DSC9001.JPG", "2022:05:01", "ILCE-7M2")
    conn.add(f"{ROOT}/A7/a/_DSC9002.ARW", "2022:05:01", "ILCE-7M2")
    conn.add(f"{ROOT}/A7/b/_DSC9002.JPG", "2024:12:12", "ILCE-7M2")
    plan = dates.plan_inference(conn.db)
    checked, right, confirmed, confirmed_right = plan.twin_check
    assert checked == 4 and right == 2
    assert confirmed_right <= confirmed <= checked


# ---- originals from folders that are not in the catalog ----------------------------------------


def _write_original(path: Path, day: str, model: str, size=(60, 40)):
    path.parent.mkdir(parents=True, exist_ok=True)
    exif = {
        "0th": {piexif.ImageIFD.Model: model.encode()},
        "Exif": {piexif.ExifIFD.DateTimeOriginal: f"{day} 09:30:00".encode()},
    }
    Image.new("RGB", size).save(path, exif=piexif.dump(exif))


def test_originals_in_other_folders_date_a_stripped_export(conn, tmp_path):
    originals = tmp_path / "holidays"
    _write_original(originals / "cogne" / "_DSC0777.jpg", "2021:08:15", "ILCE-7M2", size=(6000, 4000))
    for n in (775, 776, 778, 779):  # shots numbered around it, taken that day: they vouch for the guess
        conn.add(f"{ROOT}/A7/_DSC{n:04d}.ARW", "2021:08:15", "ILCE-7M2")
    conn.add(f"{ROOT}/A7/processed/_DSC0777.JPG", None, None)
    plan = dates.plan_inference(conn.db, sources=("original",), originals=[originals])
    assert _day_of(plan, f"{ROOT}/A7/processed/_DSC0777.JPG") == ("2021:08:15", "original")
    assert plan.originals_read == 1


def test_an_original_from_another_camera_is_ignored(conn, tmp_path):
    originals = tmp_path / "holidays"
    _write_original(originals / "_DSC0777.jpg", "2021:08:15", "ILCE-6400", size=(6000, 4000))
    conn.add(f"{ROOT}/A7/processed/_DSC0777.JPG", None, None)
    plan = dates.plan_inference(conn.db, sources=("original",), originals=[originals])
    assert plan.guesses == []


def test_originals_without_a_date_or_unreadable_do_not_break_planning(conn, tmp_path):
    originals = tmp_path / "holidays"
    originals.mkdir()
    (originals / "_DSC0777.jpg").write_bytes(b"not a jpeg")
    conn.add(f"{ROOT}/A7/processed/_DSC0777.JPG", None, None)
    plan = dates.plan_inference(conn.db, sources=("original",), originals=[originals])
    assert plan.guesses == []


# ---- the neighbouring shots decide whether a same-named photo is believed -----------------------


def _add_neighbours(conn, day, numbers=(1001, 1002, 1004, 1005)):
    for n in numbers:
        conn.add(f"{ROOT}/A7/_DSC{n:04d}.ARW", day, "ILCE-7M2")


def test_a_twin_the_neighbouring_shots_agree_with_is_kept(conn):
    _add_neighbours(conn, "2021:03:10")
    conn.add(f"{ROOT}/A7/_DSC1003.ARW", "2021:03:10", "ILCE-7M2")
    conn.add(f"{ROOT}/A7/processed/_DSC1003.JPG", None, None)
    plan = dates.plan_inference(conn.db)
    assert _day_of(plan, f"{ROOT}/A7/processed/_DSC1003.JPG") == ("2021:03:10", "twin")


def test_a_twin_the_neighbouring_shots_contradict_is_dropped(conn):
    # the counter wrapped: shots 1001-1005 are from 2021, the only 1003 on record is from 2019
    _add_neighbours(conn, "2021:03:10")
    conn.add(f"{ROOT}/A7/old/_DSC1003.ARW", "2019:06:01", "ILCE-7M2")
    conn.add(f"{ROOT}/A7/processed/_DSC1003.JPG", None, None)
    plan = dates.plan_inference(conn.db, include_unchecked=True)  # even allowing unchecked ones
    assert _day_of(plan, f"{ROOT}/A7/processed/_DSC1003.JPG") is None
    assert plan.contradicted["twin"] == 1


def test_a_twin_with_no_neighbours_is_left_out_unless_asked_for(conn):
    conn.add(f"{ROOT}/A7/old/_DSC7003.ARW", "2019:06:01", "ILCE-7M2")  # nothing numbered near 7003
    conn.add(f"{ROOT}/A7/processed/_DSC7003.JPG", None, None)
    path = f"{ROOT}/A7/processed/_DSC7003.JPG"
    default = dates.plan_inference(conn.db)
    assert _day_of(default, path) is None and default.unchecked["twin"] == 1
    assert _day_of(dates.plan_inference(conn.db, include_unchecked=True), path) == ("2019:06:01", "twin")


def test_neighbours_within_two_weeks_still_agree():
    shots = dates.ShotNeighbours(
        [(f"/n/_DSC{n:04d}.ARW", "2021:03:10", "M") for n in (1001, 1002)]
        + [("/n/_DSC1004.ARW", "2021:03:20", "M")]
    )
    assert shots.check("/n/_DSC1003.JPG", "M", "2021:03:14") is True  # within 14 days of all
    assert shots.check("/n/_DSC1003.JPG", "M", "2021:06:01") is False
    assert shots.check("/n/_DSC9003.JPG", "M", "2021:03:14") is None  # nothing numbered near
    assert shots.check("/n/cover.jpg", "M", "2021:03:14") is None  # no shot number in the name
    assert shots.check("/n/_DSC1003.JPG", "OTHER", "2021:03:14") is None  # another camera's counter


# ---- sequence: a shot number between two dated shots -----------------------------------------


def _sequence_plan(conn, **kwargs):
    return dates.plan_inference(conn.db, sources=(dates.SOURCE_SEQUENCE,), **kwargs)


def test_sequence_dates_a_photo_between_two_shots_of_the_same_day(conn):
    conn.add(f"{ROOT}/A7/_DSC1001.ARW", "2021:03:10", "ILCE-7M2")
    conn.add(f"{ROOT}/A7/_DSC1009.ARW", "2021:03:10", "ILCE-7M2")
    conn.add(f"{ROOT}/A7/processed/_DSC1005.JPG", None, None)
    plan = _sequence_plan(conn, cameras={"A7/processed": "ILCE-7M2"})
    assert _day_of(plan, f"{ROOT}/A7/processed/_DSC1005.JPG") == ("2021:03:10", "sequence")


def test_sequence_needs_the_neighbours_to_share_a_day_unless_a_gap_is_allowed(conn):
    conn.add(f"{ROOT}/A7/_DSC1001.ARW", "2021:03:10", "ILCE-7M2")
    conn.add(f"{ROOT}/A7/_DSC1009.ARW", "2021:03:12", "ILCE-7M2")
    conn.add(f"{ROOT}/A7/processed/_DSC1002.JPG", None, None)
    conn.add(f"{ROOT}/A7/processed/_DSC1008.JPG", None, None)
    cameras = {"A7/processed": "ILCE-7M2"}
    assert _sequence_plan(conn, cameras=cameras).guesses == []
    plan = _sequence_plan(conn, cameras=cameras, max_gap=3)
    assert _day_of(plan, f"{ROOT}/A7/processed/_DSC1002.JPG") == ("2021:03:10", "sequence")  # the nearer shot
    assert _day_of(plan, f"{ROOT}/A7/processed/_DSC1008.JPG") == ("2021:03:12", "sequence")


def test_sequence_needs_a_dated_shot_on_each_side_and_the_same_camera(conn):
    conn.add(f"{ROOT}/A7/_DSC1001.ARW", "2021:03:10", "ILCE-7M2")
    conn.add(f"{ROOT}/A7/_DSC1009.ARW", "2021:03:10", "ILCE-7M3")  # another body with the same prefix
    conn.add(f"{ROOT}/A7/processed/_DSC1005.JPG", None, None)
    conn.add(f"{ROOT}/A7/processed/_DSC1100.JPG", None, None)
    assert _sequence_plan(conn, cameras={"A7/processed": "ILCE-7M2"}).guesses == []


def test_sequence_gives_up_when_the_number_is_on_record_elsewhere(conn):
    # the counter wrapped: 1005 was shot in 2019 and again in 2021
    conn.add(f"{ROOT}/A7/_DSC1001.ARW", "2021:03:10", "ILCE-7M2")
    conn.add(f"{ROOT}/A7/_DSC1009.ARW", "2021:03:10", "ILCE-7M2")
    conn.add(f"{ROOT}/A7/old/_DSC1005.ARW", "2019:06:01", "ILCE-7M2")
    conn.add(f"{ROOT}/A7/processed/_DSC1005.JPG", None, None)
    assert _sequence_plan(conn, cameras={"A7/processed": "ILCE-7M2"}).guesses == []


def test_sequence_uses_originals_outside_the_catalog_as_reference_shots(conn, tmp_path):
    for n in (1001, 1009):
        raw = tmp_path / "raw" / f"_DSC{n:04d}.jpg"
        raw.parent.mkdir(exist_ok=True)
        exif = piexif.dump(
            {"0th": {piexif.ImageIFD.Model: b"ILCE-7M2"}, "Exif": {piexif.ExifIFD.DateTimeOriginal: b"2022:05:06 10:00:00"}}
        )
        Image.new("RGB", (60, 40)).save(raw, exif=exif)
    conn.add(f"{ROOT}/A7/processed/_DSC1005.JPG", None, None)
    plan = _sequence_plan(conn, originals=[tmp_path / "raw"], cameras={"A7/processed": "ILCE-7M2"})
    assert _day_of(plan, f"{ROOT}/A7/processed/_DSC1005.JPG") == ("2022:05:06", "sequence")
    assert plan.originals_read == 2


def test_a_camera_override_wins_over_the_folder_s_dated_photos():
    cams = dates.CameraByFolder([(f"/n/Cameras/Canon/{i}.cr2", "M50") for i in range(6)], {"Canon/export": "EOS M50"})
    assert cams.model_for("/n/Cameras/Canon/export/x.jpg") == "EOS M50"
    assert cams.model_for("/n/Cameras/Canon/x.jpg") == "M50"


def test_a_camera_override_matches_a_windows_path():
    cams = dates.CameraByFolder([], {"Canon M50": "EOS M50"})
    assert cams.model_for("C:\\Photos\\Canon M50\\IMG_0001.jpg") == "EOS M50"
    assert cams.model_for("C:\\Photos\\Other\\IMG_0001.jpg") is None


def test_sequence_takes_the_day_of_the_same_numbered_shot_when_the_neighbours_agree(conn):
    conn.add(f"{ROOT}/A7/_DSC1001.ARW", "2021:03:10", "ILCE-7M2")
    conn.add(f"{ROOT}/A7/_DSC1005.ARW", "2021:03:10", "ILCE-7M2")  # the export's own RAW
    conn.add(f"{ROOT}/A7/_DSC1009.ARW", "2021:03:10", "ILCE-7M2")
    conn.add(f"{ROOT}/A7/processed/_DSC1005.JPG", None, None)
    plan = _sequence_plan(conn, cameras={"A7/processed": "ILCE-7M2"})
    assert _day_of(plan, f"{ROOT}/A7/processed/_DSC1005.JPG") == ("2021:03:10", "sequence")
