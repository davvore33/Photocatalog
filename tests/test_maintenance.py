"""Looking after the catalog from the viewer (FR-17): statistics, compacting, the safety copies."""

import json
import os
import shutil
from pathlib import Path

import pytest

from photocatalog import db, maintenance
from photocatalog.viewer.app import create_app

STAMPS = ["20261001-100000", "20261002-100000-pre-remove", "20261003-100000-pre-schema-7", "20261004-100000"]


@pytest.fixture
def catalog(tmp_path):
    path = tmp_path / "catalog.db"
    conn = db.connect(path)
    row = {"file_size": 100, "mtime": 1.0, "added_at": "2026-01-01T00:00:00", "updated_at": "2026-01-01T00:00:00"}
    fat = json.dumps({"Exif": {"ExposureTime": 0.05, "MakerNote": "x" * 5000, "ISOSpeedRatings": 400}})
    for i in range(6):
        db.insert_image(conn, {**row, "path": f"/photos/{i}.jpg", "file_hash": str(i), "tags_status": "done",
                               "exif_json": fat})
    conn.commit()
    yield conn, path
    conn.close()


def _make_backups(folder: Path, size: int = 1000):
    for stamp in STAMPS:
        (folder / f"catalog.db.bak-{stamp}").write_bytes(b"x" * size)


# ---- the safety copies ---------------------------------------------------------------------------

def test_the_copies_are_listed_newest_first_with_what_they_were_made_before(tmp_path):
    _make_backups(tmp_path)
    found = maintenance.list_backups(tmp_path / "catalog.db")
    assert [b.name for b in found] == [f"catalog.db.bak-{s}" for s in reversed(STAMPS)]
    assert [b.reason for b in found] == ["", "pre-schema-7", "pre-remove", ""]
    assert found[0].size == 1000 and found[0].made_at.year == 2026


def test_a_name_that_only_looks_like_a_copy_is_not_listed(tmp_path):
    for name in ("catalog.db.bak-notes", "catalog.db.bak-20261001-100000.txt", "catalog.db.bak-2026-10-01",
                 "other.db.bak-20261001-100000", "catalog.db.bak-20261001-100000/", "catalog.db-journal"):
        if name.endswith("/"):
            (tmp_path / name).mkdir()
        else:
            (tmp_path / name).write_bytes(b"x")
    (tmp_path / "elsewhere").write_bytes(b"x")
    os.symlink(tmp_path / "elsewhere", tmp_path / "catalog.db.bak-20261005-100000")  # a link is not a copy
    assert maintenance.list_backups(tmp_path / "catalog.db") == []


def test_all_but_the_newest(tmp_path):
    _make_backups(tmp_path)
    listed = maintenance.list_backups(tmp_path / "catalog.db")
    assert maintenance.all_but_newest(listed, 3) == ["catalog.db.bak-20261001-100000"]
    assert maintenance.all_but_newest(listed, 0) == [b.name for b in listed]
    assert maintenance.all_but_newest(listed, 10) == []


def test_deleting_copies_removes_exactly_those(tmp_path):
    _make_backups(tmp_path)
    path = tmp_path / "catalog.db"
    path.write_bytes(b"the catalog")
    gone = maintenance.delete_backups(path, ["catalog.db.bak-20261001-100000", "catalog.db.bak-20261002-100000-pre-remove"])
    assert sorted(b.name for b in gone) == ["catalog.db.bak-20261001-100000", "catalog.db.bak-20261002-100000-pre-remove"]
    assert [b.name for b in maintenance.list_backups(path)] == [
        "catalog.db.bak-20261004-100000", "catalog.db.bak-20261003-100000-pre-schema-7"]
    assert path.read_bytes() == b"the catalog"


@pytest.mark.parametrize("bad", [
    "catalog.db", "../elsewhere", "/etc/passwd", "catalog.db.bak-20261001-100000/../../x", "sub/catalog.db.bak-20261001-100000",
    "catalog.db.bak-99999999-999999-x", "nothing", "",
])
def test_only_a_listed_copy_can_be_deleted_and_nothing_goes_if_one_is_not(tmp_path, bad):
    _make_backups(tmp_path)
    (tmp_path / "elsewhere").write_bytes(b"keep")
    path = tmp_path / "catalog.db"
    path.write_bytes(b"the catalog")
    with pytest.raises(maintenance.MaintenanceError) as caught:
        maintenance.delete_backups(path, ["catalog.db.bak-20261001-100000", bad])
    assert caught.value.code == "not_a_backup"
    assert len(maintenance.list_backups(path)) == len(STAMPS)  # not even the valid one was deleted
    assert (tmp_path / "elsewhere").read_bytes() == b"keep" and path.read_bytes() == b"the catalog"


def test_deleting_nothing_is_an_error(tmp_path):
    with pytest.raises(maintenance.MaintenanceError) as caught:
        maintenance.delete_backups(tmp_path / "catalog.db", [])
    assert caught.value.code == "nothing_selected"


# ---- compacting ----------------------------------------------------------------------------------

def test_the_plan_counts_what_compacting_would_do_and_writes_nothing(catalog):
    conn, path = catalog
    before = path.read_bytes()
    plan = maintenance.plan_compact(conn, path)
    assert plan.rows == 6 and plan.saved > 6 * 4000 and plan.worthwhile and plan.fits
    assert path.read_bytes() == before and maintenance.list_backups(path) == []


def test_a_compact_catalog_has_nothing_to_do(tmp_path):
    path = tmp_path / "catalog.db"
    conn = db.connect(path)
    plan = maintenance.plan_compact(conn, path)
    assert plan.rows == 0 and not plan.worthwhile
    conn.close()


def test_compacting_makes_a_copy_first_then_shrinks_the_file(catalog):
    conn, path = catalog
    before = path.stat().st_size
    result = maintenance.compact(conn, path)
    assert result.slimmed == 6 and result.before == before and result.after < before
    assert result.backup.endswith("-pre-compact")
    copy = path.parent / result.backup
    assert copy.exists() and copy.stat().st_size >= before - 4096  # the copy is of the catalog as it was
    assert maintenance.list_backups(path)[0].reason == "pre-compact"
    stored = conn.execute("SELECT exif_json FROM images LIMIT 1").fetchone()[0]
    assert "MakerNote" not in stored
    assert conn.execute("SELECT COUNT(*) FROM images").fetchone()[0] == 6
    assert maintenance.plan_compact(conn, path).rows == 0  # and now there is nothing left to do


def test_with_no_room_nothing_is_touched_and_no_copy_is_made(catalog, monkeypatch):
    conn, path = catalog
    before = path.read_bytes()
    monkeypatch.setattr(shutil, "disk_usage", lambda p: shutil._ntuple_diskusage(10**9, 10**9 - 1000, 1000))
    with pytest.raises(maintenance.MaintenanceError) as caught:
        maintenance.compact(conn, path)
    assert caught.value.code == "disk_full"
    assert path.read_bytes() == before and maintenance.list_backups(path) == []
    assert not maintenance.plan_compact(conn, path).fits


def test_a_failure_while_compacting_keeps_the_copy_and_says_so(catalog, monkeypatch):
    import sqlite3

    conn, path = catalog

    def locked(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db, "slim_stored_exif", locked)
    with pytest.raises(maintenance.MaintenanceError) as caught:
        maintenance.compact(conn, path)
    assert caught.value.code == "compact_failed" and "locked" in caught.value.detail
    assert len(maintenance.list_backups(path)) == 1


def test_a_copy_that_cannot_be_made_stops_before_the_catalog_is_touched(catalog, monkeypatch):
    conn, path = catalog
    before = path.read_bytes()

    def broken(*a, **k):
        raise OSError("no space")

    monkeypatch.setattr(db, "backup_catalog", broken)
    with pytest.raises(maintenance.MaintenanceError) as caught:
        maintenance.compact(conn, path)
    assert caught.value.code == "backup_failed"
    assert path.read_bytes() == before


def test_catalog_info(catalog):
    conn, path = catalog
    info = maintenance.catalog_info(conn, path)
    assert info.size == path.stat().st_size and info.schema >= 7 and info.disk_free > 0 and info.reclaimable >= 0


# ---- the pages -----------------------------------------------------------------------------------

@pytest.fixture
def viewer(catalog):
    conn, path = catalog
    conn.close()
    _make_backups(path.parent)
    app = create_app(path)
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c, path


@pytest.fixture
def proxied(catalog):
    conn, path = catalog
    conn.close()
    _make_backups(path.parent)
    app = create_app(path, allowed_hosts=("mac.tail1234.ts.net",))
    app.config["TESTING"] = True
    app.config["STOP_SERVER"] = lambda: None
    with app.test_client() as c:
        yield c, path


def test_the_page_shows_the_catalog_the_statistics_and_the_copies(viewer):
    client, path = viewer
    html = client.get("/maintenance").get_data(as_text=True)
    assert "6 foto nel catalogo" in html and "Statistiche" in html
    for stamp in STAMPS:
        assert stamp[:4] + "-" + stamp[4:6] + "-" + stamp[6:8] in html
    assert "pre-schema-7" in html and "la più recente" in html and "4 copie" in html
    assert 'href="/maintenance"' in html  # the header link


def test_the_page_is_there_in_english_too(viewer):
    client, _ = viewer
    client.set_cookie("lang", "en")
    html = client.get("/maintenance").get_data(as_text=True)
    assert "photos in the catalog" in html and "Safety copies" in html


def test_checking_compaction_shows_the_plan_and_the_button(viewer):
    client, _ = viewer
    html = client.get("/maintenance?check=compact").get_data(as_text=True)
    assert "6 foto hanno dati EXIF inutili" in html and 'action="/maintenance/compact"' in html
    assert 'action="/maintenance/compact"' not in client.get("/maintenance").get_data(as_text=True)


def test_compacting_from_the_page(viewer):
    client, path = viewer
    resp = client.post("/maintenance/compact")
    assert resp.status_code == 302 and "compacted=1" in resp.headers["Location"]
    html = client.get(resp.headers["Location"]).get_data(as_text=True)
    assert "Catalogo compattato" in html and "pre-compact" in html
    assert any(b.reason == "pre-compact" for b in maintenance.list_backups(path))


def test_a_forged_result_link_cannot_show_a_name_that_is_not_a_copy(viewer):
    client, _ = viewer
    html = client.get("/maintenance?compacted=1&before=1&after=1&slimmed=0&backup=%3Cscript%3Ealert(1)%3C/script%3E").get_data(as_text=True)
    assert "<script>alert" not in html


def test_compacting_is_refused_while_a_scan_runs(viewer, monkeypatch):
    from photocatalog.viewer import jobs

    client, path = viewer
    before = path.read_bytes()
    monkeypatch.setattr(jobs, "get_status", lambda: {"status": "running"})
    resp = client.post("/maintenance/compact")
    assert resp.status_code == 409 and "scansione in corso" in resp.get_data(as_text=True)
    assert path.read_bytes() == before


def test_a_failed_compaction_says_what_to_do(viewer, monkeypatch):
    client, _ = viewer
    monkeypatch.setattr(maintenance.shutil, "disk_usage", lambda p: shutil._ntuple_diskusage(10**9, 10**9 - 1000, 1000))
    resp = client.post("/maintenance/compact")
    assert resp.status_code == 507
    html = resp.get_data(as_text=True)
    assert "abbastanza spazio" in html and "Libera spazio" in html


def test_deleting_copies_goes_through_a_review_page(viewer):
    client, path = viewer
    names = ["catalog.db.bak-20261001-100000", "catalog.db.bak-20261002-100000-pre-remove"]
    review = client.get("/maintenance/backups/delete", query_string={"names": names})
    html = review.get_data(as_text=True)
    assert review.status_code == 200 and "2 copie" in html and "per sempre" in html
    assert len(maintenance.list_backups(path)) == 4  # looking deletes nothing
    done = client.post("/maintenance/backups/delete", data={"names": names, "expected": "2"})
    assert done.status_code == 302 and "deleted=2" in done.headers["Location"]
    assert len(maintenance.list_backups(path)) == 2
    assert "Eliminate 2 copie" in client.get(done.headers["Location"]).get_data(as_text=True)


def test_keep_the_newest_three_picks_the_older_ones(viewer):
    client, _ = viewer
    html = client.get("/maintenance/backups/delete?keep=3").get_data(as_text=True)
    assert "1 copie" in html and "2026-10-01" in html and "2026-10-04" not in html
    assert "copia più recente" not in html


def test_the_review_warns_when_the_newest_or_all_of_them_go(viewer):
    client, _ = viewer
    everything = client.get("/maintenance/backups/delete?keep=0").get_data(as_text=True)
    assert "tutte le copie di sicurezza che hai" in everything
    newest = client.get("/maintenance/backups/delete", query_string={"names": "catalog.db.bak-20261004-100000"})
    assert "la copia più recente" in newest.get_data(as_text=True)
    assert "tutte le copie di sicurezza che hai" not in newest.get_data(as_text=True)
    older = client.get("/maintenance/backups/delete?keep=3").get_data(as_text=True)
    assert "più recente" not in older and "tutte le copie" not in older


def test_deleting_when_the_list_changed_in_the_meantime_deletes_nothing(viewer):
    client, path = viewer
    names = ["catalog.db.bak-20261001-100000", "catalog.db.bak-20261002-100000-pre-remove"]
    resp = client.post("/maintenance/backups/delete", data={"names": names, "expected": "3"})
    assert resp.status_code == 409
    assert len(maintenance.list_backups(path)) == 4


def test_nothing_chosen_is_an_error_not_an_empty_deletion(viewer):
    client, path = viewer
    assert client.get("/maintenance/backups/delete").status_code == 400
    assert client.post("/maintenance/backups/delete", data={"expected": "0"}).status_code == 400
    assert len(maintenance.list_backups(path)) == 4


@pytest.mark.parametrize("name", ["catalog.db", "../catalog.db", "catalog.db-journal"])
def test_the_catalog_itself_cannot_be_chosen_as_a_copy(viewer, name):
    client, path = viewer
    resp = client.post("/maintenance/backups/delete", data={"names": name, "expected": "0"})
    assert resp.status_code == 400
    assert path.exists() and len(maintenance.list_backups(path)) == 4


def test_behind_a_proxy_the_page_reads_and_nothing_acts(proxied):
    client, path = proxied
    host = "https://mac.tail1234.ts.net"
    page = client.get("/maintenance?check=compact", base_url=host).get_data(as_text=True)
    assert "solo da leggere" in page
    assert 'name="names"' not in page and 'action="/maintenance/compact"' not in page
    origin = {"Origin": host}
    assert client.post("/maintenance/compact", base_url=host, headers=origin).status_code == 403
    names = ["catalog.db.bak-20261001-100000"]
    assert client.post("/maintenance/backups/delete", data={"names": names, "expected": "1"},
                       base_url=host, headers=origin).status_code == 403
    assert client.get("/maintenance/backups/delete?keep=0", base_url=host).status_code == 403
    assert len(maintenance.list_backups(path)) == 4


def test_the_size_filter_reads_like_a_disk(viewer):
    client, _ = viewer
    from flask import render_template_string

    with client.application.test_request_context():
        out = render_template_string("{{ a|size }}|{{ b|size }}|{{ c|size }}|{{ d|size }}|{{ e|size }}",
                                     a=0, b=999, c=215_400_000, d=1_400_000_000, e=65_600)
    assert out == "0 B|999 B|215 MB|1.4 GB|66 KB"
