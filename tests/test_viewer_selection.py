"""Selecting photos in the grid and removing them from the catalog in one go (FR-28)."""

import pytest
from jpeg_helpers import make_jpeg

from photocatalog import config, db, scanner, thumbnails
from photocatalog.viewer import jobs
from photocatalog.viewer.app import BULK_CONFIRM_ABOVE, create_app


@pytest.fixture
def cat(tmp_path):
    """A catalog of three photos (two tagged `beach`) whose files exist on disk."""
    folder = tmp_path / "photos"
    folder.mkdir()
    conn = db.connect(tmp_path / "catalog.db")
    ids = []
    for name, tags in (("a.jpg", ["beach"]), ("b.jpg", ["beach"]), ("c.jpg", ["city"])):
        (folder / name).write_bytes(b"x")
        image_id = db.insert_image(conn, {
            "path": str(folder / name), "file_hash": f"h-{name}", "file_size": 1, "mtime": 1.0,
            "added_at": "2026-01-01T00:00:00", "updated_at": "2026-01-01T00:00:00", "tags_status": "done",
        })
        db.set_tags(conn, image_id, tags)
        ids.append(image_id)
    conn.close()
    app = create_app(tmp_path / "catalog.db")
    app.config["TESTING"] = True
    return app, folder, ids, tmp_path / "catalog.db"


@pytest.fixture
def client(cat):
    with cat[0].test_client() as c:
        yield c


def text(resp) -> str:
    return resp.get_data(as_text=True)


def remaining(db_path) -> list[int]:
    conn = db.connect(db_path)
    try:
        return [r["id"] for r in conn.execute("SELECT id FROM images ORDER BY id")]
    finally:
        conn.close()


def removed_paths(db_path) -> set[str]:
    conn = db.connect(db_path)
    try:
        return {r["path"] for r in db.removed_paths(conn)}
    finally:
        conn.close()


def backups(db_path):
    return list(db_path.parent.glob(f"{db_path.name}.bak-*-pre-remove*"))


# ---- the grid: selection is there with no filter at all ------------------------------------------


def test_the_plain_grid_offers_selection_without_any_filter(client, cat):
    html = text(client.get("/"))
    assert 'id="select-toggle"' in html and 'id="selection-bar"' in html
    assert html.count('class="card-check"') == 3
    assert 'aria-label="Seleziona a.jpg"' in html
    assert 'id="selection-bar"' in html and "hidden" in html.split('id="selection-bar"')[1].split(">")[0]  # off until pressed


def test_the_select_all_results_button_is_offered_only_when_there_is_more_than_a_page(client, monkeypatch):
    assert "data-act=\"all\"" not in text(client.get("/"))
    monkeypatch.setattr(config, "DEFAULT_PAGE_SIZE", 2)
    html = text(client.get("/"))
    assert 'data-act="all"' in html and "Seleziona tutti i 3 risultati" in html


def test_the_filters_travel_with_the_selection_but_not_the_page(client, monkeypatch):
    monkeypatch.setattr(config, "DEFAULT_PAGE_SIZE", 1)
    html = text(client.get("/?tags=beach&page=2"))
    assert 'name="filter_qs" value="tags=beach"' in html


# ---- the review page -----------------------------------------------------------------------------


def test_the_review_page_counts_the_photos_and_says_the_files_stay(client, cat):
    html = text(client.get(f"/remove-selected?ids={cat[2][0]},{cat[2][1]}"))
    assert "Rimuovere 2 foto dal catalogo?" in html
    assert 'name="expected" value="2"' in html
    assert "non vengono toccati" in html and "copia di sicurezza" in html
    assert 'name="understood"' not in html  # a small selection needs no extra tick


def test_all_the_results_of_a_filter_are_worked_out_by_the_server(client, cat):
    html = text(client.get("/remove-selected?scope=all&filter_qs=tags%3Dbeach%26page%3D3"))
    assert "Rimuovere 2 foto" in html and "tutti i risultati dei filtri attuali" in html


def test_all_the_results_with_no_filter_is_called_the_whole_catalog(client, cat):
    html = text(client.get("/remove-selected?scope=all"))
    assert "Rimuovere 3 foto" in html and "tutto il catalogo" in html


def test_an_empty_selection_is_an_error_with_a_way_out(client, cat):
    resp = client.get("/remove-selected?ids=")
    assert resp.status_code == 400 and "Nessuna foto selezionata" in text(resp) and "riprova" in text(resp)
    assert client.get("/remove-selected?ids=999999").status_code == 400  # ids that are not in the catalog


# ---- doing it ------------------------------------------------------------------------------------


def test_the_selected_photos_leave_the_catalog_and_the_files_stay(client, cat):
    app, folder, ids, db_path = cat
    resp = client.post("/remove-selected", data={"ids": f"{ids[0]},{ids[1]}", "expected": "2"})
    assert resp.status_code == 200 and "2 foto rimosse dal catalogo" in text(resp)
    assert remaining(db_path) == [ids[2]]
    assert (folder / "a.jpg").exists() and (folder / "b.jpg").exists()  # INV-2: no file is touched
    assert removed_paths(db_path) == {str(folder / "a.jpg"), str(folder / "b.jpg")}


def test_a_safety_copy_of_the_catalog_is_made_first(client, cat):
    db_path = cat[3]
    resp = client.post("/remove-selected", data={"ids": f"{cat[2][0]},{cat[2][1]}", "expected": "2"})
    assert len(backups(db_path)) == 1 and backups(db_path)[0].name in text(resp)  # INV-3
    conn = db.connect(backups(db_path)[0])  # the copy still has what was removed
    try:
        assert conn.execute("SELECT COUNT(*) FROM images").fetchone()[0] == 3
    finally:
        conn.close()


def test_one_photo_needs_no_bulk_backup(client, cat):
    client.post("/remove-selected", data={"ids": str(cat[2][0]), "expected": "1"})
    assert backups(cat[3]) == []
    assert remaining(cat[3]) == cat[2][1:]


def test_all_the_results_of_a_filter_are_removed_and_only_those(client, cat):
    app, folder, ids, db_path = cat
    resp = client.post("/remove-selected", data={"scope": "all", "filter_qs": "tags=beach", "expected": "2"})
    assert resp.status_code == 200
    assert remaining(db_path) == [ids[2]]


def test_a_selection_that_changed_since_the_review_is_refused(client, cat):
    resp = client.post("/remove-selected", data={"scope": "all", "filter_qs": "tags=beach", "expected": "5"})
    assert resp.status_code == 409 and "non è più quella che hai confermato" in text(resp)
    assert remaining(cat[3]) == cat[2]
    assert backups(cat[3]) == []


def test_a_missing_expected_count_is_refused(client, cat):
    assert client.post("/remove-selected", data={"ids": str(cat[2][0])}).status_code == 409
    assert remaining(cat[3]) == cat[2]


def test_a_big_removal_needs_the_ticked_box(tmp_path):
    conn = db.connect(tmp_path / "catalog.db")
    n = BULK_CONFIRM_ABOVE + 1
    for i in range(n):
        db.insert_image(conn, {"path": f"/p/{i}.jpg", "file_hash": f"h{i}", "file_size": 1, "mtime": 1.0,
                               "added_at": "x", "updated_at": "x", "tags_status": "done"})
    conn.close()
    app = create_app(tmp_path / "catalog.db")
    app.config["TESTING"] = True
    with app.test_client() as c:
        review = text(c.get("/remove-selected?scope=all"))
        assert 'name="understood"' in review and f"Ho controllato: rimuovo {n} foto" in review
        data = {"scope": "all", "expected": str(n)}
        resp = c.post("/remove-selected", data=data)
        assert resp.status_code == 400 and "casella di conferma" in text(resp)
        assert len(remaining(tmp_path / "catalog.db")) == n
        assert c.post("/remove-selected", data={**data, "understood": "1"}).status_code == 200
        assert remaining(tmp_path / "catalog.db") == []


def test_nothing_is_removed_while_a_scan_runs(client, cat, monkeypatch):
    monkeypatch.setattr(jobs, "get_status", lambda: {"status": "running"})
    resp = client.post("/remove-selected", data={"ids": f"{cat[2][0]},{cat[2][1]}", "expected": "2"})
    assert resp.status_code == 409 and "scansione in corso" in text(resp)
    assert remaining(cat[3]) == cat[2]


def test_a_failed_backup_removes_nothing(client, cat, monkeypatch):
    def broken(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(db, "backup_catalog", broken)
    resp = client.post("/remove-selected", data={"ids": f"{cat[2][0]},{cat[2][1]}", "expected": "2"})
    assert resp.status_code == 500 and "copia di sicurezza" in text(resp) and "disk full" in text(resp)
    assert remaining(cat[3]) == cat[2]


# ---- who may ask ---------------------------------------------------------------------------------


def test_only_this_machine_may_remove_and_only_under_our_own_host_name(client, cat):
    other = {"REMOTE_ADDR": "10.0.0.5"}
    assert client.get(f"/remove-selected?ids={cat[2][0]}", environ_base=other).status_code == 403
    assert client.post("/remove-selected", data={"ids": str(cat[2][0]), "expected": "1"}, environ_base=other).status_code == 403
    evil = client.post("/remove-selected", data={"ids": str(cat[2][0]), "expected": "1"}, base_url="http://evil.example:8765")
    assert evil.status_code == 403
    assert remaining(cat[3]) == cat[2]


# ---- what the removal leaves behind --------------------------------------------------------------


def test_a_shared_thumbnail_goes_only_with_its_last_copy(tmp_path):
    conn = db.connect(tmp_path / "catalog.db")
    thumb = thumbnails.thumbnail_path("same")
    thumb.parent.mkdir(parents=True, exist_ok=True)
    thumb.write_bytes(b"jpg")
    base = {"file_hash": "same", "file_size": 1, "mtime": 1.0, "added_at": "x", "updated_at": "x", "tags_status": "done"}
    first = db.insert_image(conn, {**base, "path": "/p/1.jpg"})
    second = db.insert_image(conn, {**base, "path": "/p/2.jpg"})
    third = db.insert_image(conn, {**base, "path": "/p/3.jpg", "file_hash": "other"})
    conn.close()
    app = create_app(tmp_path / "catalog.db")
    app.config["TESTING"] = True
    with app.test_client() as c:
        c.post("/remove-selected", data={"ids": f"{first},{third}", "expected": "2"})
        assert thumb.exists()  # a copy still uses it
        c.post("/remove-selected", data={"ids": str(second), "expected": "1"})
        assert not thumb.exists()


def test_a_later_scan_does_not_bring_the_removed_photos_back(tmp_path):
    folder = tmp_path / "photos"
    folder.mkdir()
    for name in ("a.jpg", "b.jpg"):
        make_jpeg(folder / name)
    db_path = tmp_path / "catalog.db"
    conn = db.connect(db_path)
    scanner.scan_stage_a(conn, folder, scanner.ScanSummary())
    ids = [r["id"] for r in conn.execute("SELECT id FROM images")]
    conn.close()
    app = create_app(db_path)
    app.config["TESTING"] = True
    with app.test_client() as c:
        assert c.post("/remove-selected", data={"ids": ",".join(map(str, ids)), "expected": "2"}).status_code == 200
    conn = db.connect(db_path)
    scanner.scan_stage_a(conn, folder, scanner.ScanSummary())
    assert conn.execute("SELECT COUNT(*) FROM images").fetchone()[0] == 0
    conn.close()


# ---- code review of PR #10 -----------------------------------------------------------------------


def test_an_id_too_big_for_sqlite_is_not_an_id_and_not_a_crash(client, cat):
    resp = client.get("/remove-selected?ids=99999999999999999999")
    assert resp.status_code == 400 and "Nessuna foto selezionata" in text(resp)
    ok = client.get(f"/remove-selected?ids=99999999999999999999,{cat[2][0]}")  # the real id still counts
    assert ok.status_code == 200 and "Rimuovere 1 foto" in text(ok)


def test_a_link_to_a_page_that_emptied_lands_on_the_last_page(client, cat, monkeypatch):
    monkeypatch.setattr(config, "DEFAULT_PAGE_SIZE", 2)
    html = text(client.get("/?page=9"))  # 3 photos, 2 per page: the last page is the 2nd
    assert html.count('class="card-check"') == 1
    assert "Pagina 2 di 2" in html


def _make_backups(db_path, label, n, start=1_000):
    """n copies with this label and strictly increasing mtimes; returns them oldest first."""
    import os

    made = []
    for i in range(n):
        path = db_path.with_name(f"{db_path.name}.bak-2026121{i % 10}-1200{i:02d}-{label}")
        path.write_bytes(b"x")
        os.utime(path, (start + i, start + i))
        made.append(path)
    return made


def test_only_the_newest_copies_of_one_label_are_kept(tmp_path):
    db_path = tmp_path / "catalog.db"
    pre_remove = _make_backups(db_path, "pre-remove", 6)
    other = _make_backups(db_path, "pre-tags", 4, start=5_000)  # another reason for a copy: never touched
    gone = db.prune_backups(db_path, "pre-remove", 3)
    assert set(gone) == set(pre_remove[:3])
    assert [p.exists() for p in pre_remove] == [False, False, False, True, True, True]
    assert all(p.exists() for p in other)


def test_the_copy_just_made_is_never_pruned_even_with_keep_zero(tmp_path):
    db_path = tmp_path / "catalog.db"
    copies = _make_backups(db_path, "pre-remove", 3)
    db.prune_backups(db_path, "pre-remove", 0, keep_also=copies[0])
    assert [p.exists() for p in copies] == [True, False, False]


def test_the_catalog_itself_and_unlike_names_are_not_prune_candidates(tmp_path):
    db_path = tmp_path / "catalog.db"
    db_path.write_bytes(b"catalog")
    stray = tmp_path / "catalog.db.bak-notes-pre-remove.txt"
    stray.write_bytes(b"mine")
    _make_backups(db_path, "pre-remove", 2)
    db.prune_backups(db_path, "pre-remove", 0)
    assert db_path.exists() and stray.exists()


def test_removing_again_and_again_keeps_only_the_last_few_safety_copies(client, cat, monkeypatch):
    monkeypatch.setattr(config, "REMOVE_BACKUPS_KEPT", 2)
    app, folder, ids, db_path = cat
    conn = db.connect(db_path)
    more = []
    for i in range(8):
        more.append(db.insert_image(conn, {"path": f"/p/{i}.jpg", "file_hash": f"x{i}", "file_size": 1, "mtime": 1.0,
                                           "added_at": "x", "updated_at": "x", "tags_status": "done"}))
    conn.close()
    for i in range(0, 8, 2):  # four removals of two photos
        client.post("/remove-selected", data={"ids": f"{more[i]},{more[i + 1]}", "expected": "2"})
    assert len(backups(db_path)) == 2
