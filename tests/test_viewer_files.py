"""The viewer's remove and edit pages (INV-2 as amended): what they refuse, confirm and do."""
import re
from pathlib import Path
from unittest.mock import patch

import piexif
import pytest
from jpeg_helpers import exif_with, make_jpeg

from photocatalog import config, db, filemods, scanner
from photocatalog.viewer import i18n, jobs
from photocatalog.viewer.app import FILE_ERROR_CODES, create_app


@pytest.fixture
def setup(tmp_path):
    folder = tmp_path / "photos"
    folder.mkdir()
    make_jpeg(folder / "a.jpg", exif_with(b"2020:01:01 10:00:00"))
    (folder / "r.arw").write_bytes(b"raw")
    conn = db.connect(tmp_path / "catalog.db")
    scanner.scan_stage_a(conn, folder, scanner.ScanSummary())
    photo = db.get_image_by_path(conn, str((folder / "a.jpg").resolve()))
    db.set_tags(conn, photo["id"], ["beach", "sea"])
    # a RAW row without the machinery of a real RAW: the path is what the page looks at
    raw_id = db.insert_image(conn, {"path": str(folder / "r.arw"), "file_hash": "rawhash", "file_size": 3, "mtime": 1.0,
                                    "added_at": "x", "updated_at": "x", "tags_status": "done"})
    conn.close()
    app = create_app(tmp_path / "catalog.db")
    app.config["TESTING"] = True
    return app, folder, photo["id"], raw_id, tmp_path / "catalog.db"


@pytest.fixture
def client(setup):
    with setup[0].test_client() as c:
        yield c


@pytest.fixture
def allowed(monkeypatch):
    monkeypatch.setattr(config, "FILES_ALLOW_CHANGES", True)


def text(resp) -> str:
    return resp.get_data(as_text=True)


def rows(db_path):
    conn = db.connect(db_path)
    try:
        return conn.execute("SELECT * FROM images ORDER BY id").fetchall()
    finally:
        conn.close()


# ---- who may ask -------------------------------------------------------------------------------


def test_a_post_from_another_host_name_is_refused(client, setup):
    # DNS rebinding: the browser thinks evil.example is the site, the request arrives on 127.0.0.1
    resp = client.post(f"/image/{setup[2]}/remove", data={"mode": "catalog"}, base_url="http://evil.example:8765")
    assert resp.status_code == 403
    assert len(rows(setup[4])) == 2


@pytest.mark.parametrize("host", ["localhost:8765", "127.0.0.1:8765", "[::1]:8765"])
def test_our_own_host_names_are_accepted(client, setup, host):
    assert client.post(f"/image/{setup[2]}/remove", data={"mode": "bogus"}, base_url=f"http://{host}").status_code == 400


def test_a_request_from_another_machine_is_refused(client, setup, allowed):
    other = {"REMOTE_ADDR": "10.0.0.5"}
    assert client.get(f"/image/{setup[2]}/remove", environ_base=other).status_code == 403
    assert client.get(f"/image/{setup[2]}/edit", environ_base=other).status_code == 403
    assert client.post(f"/image/{setup[2]}/remove", data={"mode": "file"}, environ_base=other).status_code == 403


def test_a_cross_site_post_is_refused(client, setup, allowed):
    resp = client.post(f"/image/{setup[2]}/remove", data={"mode": "file"}, headers={"Origin": "https://evil.example"})
    assert resp.status_code == 403
    assert (setup[1] / "a.jpg").exists()


# ---- the detail page ---------------------------------------------------------------------------


def test_the_detail_page_offers_removal_and_explains_how_to_enable_the_rest(client, setup):
    page = text(client.get(f"/image/{setup[2]}"))
    assert f"/image/{setup[2]}/remove" in page
    assert f"/image/{setup[2]}/edit" not in page
    assert "allow_changes" in page


def test_with_the_switch_on_a_jpeg_can_be_edited_and_a_raw_cannot(client, setup, allowed):
    assert f"/image/{setup[2]}/edit" in text(client.get(f"/image/{setup[2]}"))
    raw_page = text(client.get(f"/image/{setup[3]}"))
    assert f"/image/{setup[3]}/edit" not in raw_page and "solo per i JPEG" in raw_page


# ---- remove ------------------------------------------------------------------------------------


def test_the_remove_page_offers_the_file_button_only_with_the_switch(client, setup, allowed, monkeypatch):
    page = text(client.get(f"/image/{setup[2]}/remove"))
    assert 'value="file"' in page and 'value="catalog"' in page
    monkeypatch.setattr(config, "FILES_ALLOW_CHANGES", False)
    page = text(client.get(f"/image/{setup[2]}/remove"))
    assert 'value="file"' not in page and 'value="catalog"' in page


def test_removing_from_the_catalog_keeps_the_file_and_scans_skip_it(client, setup):
    app, folder, photo, _raw, db_path = setup
    resp = client.post(f"/image/{photo}/remove", data={"mode": "catalog"})
    assert resp.status_code == 200 and "Il file è rimasto sul disco" in text(resp)
    assert (folder / "a.jpg").exists()
    assert photo not in [r["id"] for r in rows(db_path)]
    conn = db.connect(db_path)
    summary = scanner.ScanSummary()
    scanner.scan_stage_a(conn, folder, summary)
    conn.close()
    assert summary.added == 0


def test_the_file_goes_to_the_trash_only_when_enabled(client, setup, allowed, monkeypatch):
    app, folder, photo, _raw, db_path = setup
    monkeypatch.setattr(config, "FILES_ALLOW_CHANGES", False)
    resp = client.post(f"/image/{photo}/remove", data={"mode": "file"})
    assert resp.status_code == 403 and (folder / "a.jpg").exists() and len(rows(db_path)) == 2

    monkeypatch.setattr(config, "FILES_ALLOW_CHANGES", True)
    with patch("send2trash.send2trash", side_effect=lambda p: Path(p).unlink()) as trash:
        resp = client.post(f"/image/{photo}/remove", data={"mode": "file"})
    assert resp.status_code == 200 and "cestino" in text(resp)
    trash.assert_called_once()
    assert not (folder / "a.jpg").exists() and photo not in [r["id"] for r in rows(db_path)]


def test_a_trash_that_refuses_leaves_everything_and_says_why(client, setup, allowed):
    app, folder, photo, _raw, db_path = setup
    with patch("send2trash.send2trash", side_effect=OSError("no trash")):
        resp = client.post(f"/image/{photo}/remove", data={"mode": "file"})
    assert resp.status_code == 500
    assert "cestino" in text(resp) and "no trash" in text(resp)
    assert (folder / "a.jpg").exists() and len(rows(db_path)) == 2


def test_a_running_scan_blocks_the_actions_on_files(client, setup, allowed):
    with patch.object(jobs, "get_status", return_value={"status": "running"}):
        assert client.post(f"/image/{setup[2]}/remove", data={"mode": "file"}).status_code == 409
        assert client.post(f"/image/{setup[2]}/edit", data={"date": "2020-02-02", "tags": "x"}).status_code == 409
    assert (setup[1] / "a.jpg").exists()


def test_an_unknown_mode_is_a_bad_request(client, setup):
    assert client.post(f"/image/{setup[2]}/remove", data={"mode": "everything"}).status_code == 400


# ---- edit --------------------------------------------------------------------------------------


def test_the_edit_page_is_refused_without_the_switch(client, setup):
    assert client.get(f"/image/{setup[2]}/edit").status_code == 403
    assert client.post(f"/image/{setup[2]}/edit", data={"date": "2020-02-02", "tags": "x", "confirm": "1"}).status_code == 403
    assert piexif.load(str(setup[1] / "a.jpg"))["Exif"][piexif.ExifIFD.DateTimeOriginal] == b"2020:01:01 10:00:00"


def test_the_edit_form_starts_from_what_the_photo_has(client, setup, allowed):
    page = text(client.get(f"/image/{setup[2]}/edit"))
    assert 'value="2020-01-01 10:00:00"' in page
    assert "beach, sea" in page


def test_a_raw_cannot_be_edited(client, setup, allowed):
    resp = client.get(f"/image/{setup[3]}/edit")
    assert resp.status_code == 400 and "JPEG" in text(resp)


def test_review_shows_before_and_after_and_writes_nothing(client, setup, allowed):
    app, folder, photo, _raw, db_path = setup
    before = (folder / "a.jpg").read_bytes()
    resp = client.post(f"/image/{photo}/edit", data={"date": "2019-05-06", "tags": "beach, sunset"})
    page = text(resp)
    assert resp.status_code == 200
    assert "2020-01-01 10:00:00" in page and "2019-05-06 10:00:00" in page
    assert "Aggiunti: sunset" in page and "Tolti: sea" in page
    assert 'name="confirm"' in page
    assert (folder / "a.jpg").read_bytes() == before


def test_confirming_writes_the_file_and_the_catalog(client, setup, allowed):
    app, folder, photo, _raw, db_path = setup
    resp = client.post(f"/image/{photo}/edit", data={"date": "2019-05-06", "tags": "beach, sunset", "confirm": "1"})
    assert resp.status_code == 303 and f"/image/{photo}" in resp.headers["Location"]
    assert "edited=1" in resp.headers["Location"]

    assert piexif.load(str(folder / "a.jpg"))["Exif"][piexif.ExifIFD.DateTimeOriginal] == b"2019:05:06 10:00:00"
    assert filemods.read_keywords(folder / "a.jpg") == ["beach", "sunset"]
    conn = db.connect(db_path)
    assert db.get_tags_for_image(conn, photo) == ["beach", "sunset"]
    assert db.get_image(conn, photo)["exif_datetime_original"] == "2019:05:06 10:00:00"
    conn.close()
    assert "Fatto: il file e il catalogo sono stati aggiornati" in text(client.get(resp.headers["Location"]))


def test_a_mistake_brings_the_form_back_with_what_was_typed(client, setup, allowed):
    resp = client.post(f"/image/{setup[2]}/edit", data={"date": "yesterday", "tags": "beach, 12345"})
    page = text(resp)
    assert resp.status_code == 400
    assert 'value="yesterday"' in page and "12345" in page
    assert "Questa non è una data valida" in page


def test_back_returns_to_the_form_without_checking_anything(client, setup, allowed):
    resp = client.post(f"/image/{setup[2]}/edit", data={"back": "", "date": "typed", "tags": "x", "action": "back"})
    assert resp.status_code == 200 and 'value="typed"' in text(resp)


def test_an_unchanged_form_is_not_an_edit(client, setup, allowed):
    resp = client.post(f"/image/{setup[2]}/edit", data={"date": "2020-01-01 10:00:00", "tags": "beach, sea"})
    assert resp.status_code == 400 and "Non hai cambiato niente" in text(resp)


def test_a_failed_write_says_so_and_the_file_is_as_it_was(client, setup, allowed):
    app, folder, photo, _raw, db_path = setup
    before = (folder / "a.jpg").read_bytes()
    with patch("os.replace", side_effect=PermissionError("in use")):
        resp = client.post(f"/image/{photo}/edit", data={"date": "2019-05-06", "tags": "beach, sea", "confirm": "1"})
    assert resp.status_code == 500 and "Non sono riuscito a scrivere" in text(resp)
    assert (folder / "a.jpg").read_bytes() == before


# ---- every message exists ----------------------------------------------------------------------


def test_every_error_code_the_code_can_raise_has_a_message_in_both_languages():
    source = "".join(
        (Path(filemods.__file__).parent / name).read_text(encoding="utf-8") for name in ("filemods.py", "photoedit.py")
    )
    raised = set(re.findall(r'FileChangeError\(\s*"([a-z_]+)"', source))
    assert raised <= set(FILE_ERROR_CODES), sorted(raised - set(FILE_ERROR_CODES))
    for lang, table in i18n.TRANSLATIONS.items():
        for code in FILE_ERROR_CODES:
            assert f"files.err.{code}" in table and f"files.err.{code}.action" in table, (lang, code)


# ---- code review of PR #7 ----------------------------------------------------------------------


def test_the_review_page_appears_when_the_photo_was_opened_from_a_filtered_grid(client, setup, allowed):
    """`back` is the grid's query string; it must not be mistaken for the Back button."""
    data = {"back": "tags=beach&page=2", "date": "2019-05-06", "tags": "beach, sea"}
    resp = client.post(f"/image/{setup[2]}/edit", data=data)
    assert resp.status_code == 200 and 'name="confirm"' in text(resp)
    resp = client.post(f"/image/{setup[2]}/edit", data={**data, "confirm": "1"})
    assert resp.status_code == 303 and "back=tags%3Dbeach%26page%3D2" in resp.headers["Location"]


def test_the_back_button_works_with_or_without_a_grid_query(client, setup, allowed):
    for back in ("", "tags=beach"):
        resp = client.post(f"/image/{setup[2]}/edit",
                           data={"back": back, "date": "typed", "tags": "x", "action": "back"})
        assert resp.status_code == 200 and 'value="typed"' in text(resp)


def test_the_confirm_page_names_its_button_apart_from_the_grid_query(client, setup, allowed):
    page = text(client.post(f"/image/{setup[2]}/edit", data={"date": "2019-05-06", "tags": "beach"}))
    assert 'name="action" value="back"' in page


def test_removing_from_the_catalog_is_refused_while_a_scan_runs(client, setup):
    app, folder, photo, _raw, db_path = setup
    with patch.object(jobs, "get_status", return_value={"status": "running"}):
        resp = client.post(f"/image/{photo}/remove", data={"mode": "catalog"})
    assert resp.status_code == 409 and photo in [r["id"] for r in rows(db_path)]


def test_removing_a_photo_whose_file_is_not_there_is_remembered(client, setup):
    app, folder, photo, _raw, db_path = setup
    (folder / "a.jpg").rename(folder / "away.jpg")
    assert client.post(f"/image/{photo}/remove", data={"mode": "catalog"}).status_code == 200
    (folder / "away.jpg").rename(folder / "a.jpg")
    conn = db.connect(db_path)
    summary = scanner.ScanSummary()
    scanner.scan_stage_a(conn, folder, summary)
    conn.close()
    assert summary.added == 0
