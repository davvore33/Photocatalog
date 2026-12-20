import time
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from photocatalog import db
from photocatalog.viewer import jobs


def _wait_until_idle_or_done(timeout=5.0):
    deadline = time.time() + timeout
    status = jobs.get_status()
    while status["status"] == "running" and time.time() < deadline:
        time.sleep(0.05)
        status = jobs.get_status()
    return status


def test_start_scan_runs_in_background_and_completes(tmp_path: Path):
    folder = tmp_path / "photos"
    folder.mkdir()
    Image.new("RGB", (20, 20), (10, 20, 30)).save(folder / "a.jpg", "JPEG")
    db_path = tmp_path / "catalog.db"

    with patch("photocatalog.vision.generate_tags", return_value=(["test"], "{}")):
        assert jobs.start_scan(db_path, folder, "fake-model") is True
        status = _wait_until_idle_or_done()

    assert status["status"] == "done"
    assert status["counts"]["added"] == 1
    assert status["counts"]["tagged"] == 1

    with db.open_db(db_path) as conn:
        assert db.stats(conn)["total_images"] == 1


def test_start_scan_rejects_concurrent_run(tmp_path: Path):
    folder = tmp_path / "photos"
    folder.mkdir()
    Image.new("RGB", (20, 20), (10, 20, 30)).save(folder / "a.jpg", "JPEG")
    db_path = tmp_path / "catalog.db"

    def slow_tags(*_args, **_kwargs):
        time.sleep(0.5)
        return ["x"], "{}"

    with patch("photocatalog.vision.generate_tags", side_effect=slow_tags):
        assert jobs.start_scan(db_path, folder, "fake-model") is True
        assert jobs.start_scan(db_path, folder, "fake-model") is False
        _wait_until_idle_or_done()


def test_request_stop_cancels_running_scan(tmp_path: Path):
    folder = tmp_path / "photos"
    folder.mkdir()
    for i in range(3):
        Image.new("RGB", (10, 10), (i * 10, 20, 30)).save(folder / f"{i}.jpg", "JPEG")
    db_path = tmp_path / "catalog.db"

    def slow_tags(*_args, **_kwargs):
        time.sleep(0.3)
        return ["x"], "{}"

    with patch("photocatalog.vision.generate_tags", side_effect=slow_tags):
        assert jobs.start_scan(db_path, folder, "fake-model") is True
        # let it get past stage A into tagging before stopping
        for _ in range(50):
            if jobs.get_status()["phase"] == "tagging":
                break
            time.sleep(0.05)
        assert jobs.request_stop() is True
        status = _wait_until_idle_or_done()

    assert status["status"] == "cancelled"
    assert status["counts"]["tagged"] < 3


def test_request_stop_when_idle_returns_false():
    assert jobs.request_stop() is False


def test_status_includes_elapsed_seconds(tmp_path: Path):
    folder = tmp_path / "photos"
    folder.mkdir()
    Image.new("RGB", (20, 20), (10, 20, 30)).save(folder / "a.jpg", "JPEG")
    db_path = tmp_path / "catalog.db"

    def slow_tags(*_args, **_kwargs):
        time.sleep(0.2)
        return ["x"], "{}"

    with patch("photocatalog.vision.generate_tags", side_effect=slow_tags):
        assert jobs.start_scan(db_path, folder, "fake-model") is True
        time.sleep(0.05)
        live_status = jobs.get_status()
        assert live_status["elapsed_seconds"] is not None
        assert live_status["elapsed_seconds"] >= 0

        final_status = _wait_until_idle_or_done()

    assert final_status["elapsed_seconds"] >= 0.2
    # elapsed should freeze once done, not keep growing on a later read
    frozen = jobs.get_status()["elapsed_seconds"]
    time.sleep(0.1)
    assert jobs.get_status()["elapsed_seconds"] == frozen


def test_start_scan_reports_error(tmp_path: Path):
    folder = tmp_path / "photos"
    folder.mkdir()
    Image.new("RGB", (20, 20), (10, 20, 30)).save(folder / "a.jpg", "JPEG")
    db_path = tmp_path / "catalog.db"

    with patch("photocatalog.scanner.scan_stage_a", side_effect=RuntimeError("boom")):
        assert jobs.start_scan(db_path, folder, "fake-model") is True
        status = _wait_until_idle_or_done()

    assert status["status"] == "error"
    assert "boom" in status["error"]


def test_start_scan_only_tags_the_scanned_folder(tmp_path: Path):
    scanned, other = tmp_path / "scanned", tmp_path / "other"
    for folder, color in ((scanned, (10, 20, 30)), (other, (90, 80, 70))):
        folder.mkdir()
        Image.new("RGB", (20, 20), color).save(folder / "a.jpg", "JPEG")
    db_path = tmp_path / "catalog.db"

    # a pending row left over from an earlier scan of a different folder
    from photocatalog import scanner

    with db.open_db(db_path) as conn:
        scanner.scan_stage_a(conn, other, scanner.ScanSummary())

    with patch("photocatalog.vision.generate_tags", return_value=(["test"], "{}")):
        assert jobs.start_scan(db_path, scanned, "fake-model") is True
        status = _wait_until_idle_or_done()

    assert status["status"] == "done"
    assert status["counts"]["tagged"] == 1
    with db.open_db(db_path) as conn:
        by_path = dict(conn.execute("SELECT path, tags_status FROM images").fetchall())
    assert by_path[str((scanned / "a.jpg").resolve())] == "done"
    assert by_path[str((other / "a.jpg").resolve())] == "pending"


def test_start_scan_reports_unavailable_vision_backend(tmp_path: Path):
    from photocatalog import vision

    folder = tmp_path / "photos"
    folder.mkdir()
    Image.new("RGB", (20, 20), (10, 20, 30)).save(folder / "a.jpg", "JPEG")
    db_path = tmp_path / "catalog.db"

    with patch(
        "photocatalog.vision.generate_tags", side_effect=vision.VisionUnavailable("ollama down")
    ):
        assert jobs.start_scan(db_path, folder, "fake-model") is True
        status = _wait_until_idle_or_done()

    assert status["status"] == "error"
    assert "ollama down" in status["error"]
    with db.open_db(db_path) as conn:
        assert db.stats(conn)["by_status"] == {"pending": 1}


def test_a_scan_without_tagging_never_shows_a_tagging_phase(tmp_path: Path):
    folder = tmp_path / "photos"
    folder.mkdir()
    Image.new("RGB", (20, 20), (10, 20, 30)).save(folder / "a.jpg", "JPEG")
    phases = []
    real_now = jobs._now

    def watching_now():
        phases.append(jobs._state["phase"])  # called while the job finishes, before it says "done"
        return real_now()

    with patch.object(jobs, "_now", watching_now), \
            patch("photocatalog.vision.generate_tags", side_effect=AssertionError("must not tag")):
        assert jobs.start_scan(tmp_path / "catalog.db", folder, "fake-model", tag=False) is True
        status = _wait_until_idle_or_done()

    assert status["status"] == "done" and status["counts"]["tagged"] == 0
    assert "tagging" not in phases
