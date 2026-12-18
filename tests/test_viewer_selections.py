"""Saved selections in the viewer: the pages, adding from the grid and from a photo, and copying."""

import re
from pathlib import Path
from urllib.parse import parse_qsl, urlparse

import pytest

from photocatalog import config, db, selections
from photocatalog.viewer import app as viewer
from photocatalog.viewer import i18n
from photocatalog.viewer.app import create_app

from html import unescape

from test_viewer_navigation import _detail, _link
from test_viewer_navigation import text as _page_text


def text(resp):
    """The page's text with the HTML entities decoded (the templates write an apostrophe as &#39;)."""
    return unescape(_page_text(resp))


def _row(path, time="2026:03:01 10:00:00", added="x", tags=()):
    return {"path": str(path), "file_hash": str(path), "file_size": 1, "mtime": 1.0, "added_at": added,
            "updated_at": "x", "tags_status": "done", "exif_camera_model": "ILCE-7M3",
            "exif_datetime_original": time}


@pytest.fixture
def cat(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DEFAULT_PAGE_SIZE", 4)
    conn = db.connect(tmp_path / "catalog.db")
    ids = []
    for i in range(6):
        path = tmp_path / "shots" / f"IMG_{i}.jpg"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"jpeg%d" % i)
        ids.append(db.insert_image(conn, _row(path, f"2026:03:0{i + 1} 10:00:00", added=f"2026-04-0{i + 1}")))
    db.set_tags(conn, ids[0], ["beach"])
    db.set_tags(conn, ids[1], ["beach", "sun"])
    conn.close()
    app = create_app(tmp_path / "catalog.db")
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c, ids, tmp_path


def _make(client, name="Edit", note=""):
    resp = client.post("/selections/new", data={"name": name, "note": note})
    assert resp.status_code == 303
    return int(resp.headers["Location"].rsplit("/", 1)[1])


def _members(tmp_path, sid):
    conn = db.connect(tmp_path / "catalog.db")
    try:
        return selections.member_ids(conn, sid)
    finally:
        conn.close()


# ---- the list and the page of one --------------------------------------------------------------------------


def test_the_list_is_empty_at_first_and_offers_a_form(cat):
    client, _, _ = cat
    html = text(client.get("/selections"))
    assert "Nessuna selezione ancora" in html and 'action="/selections/new"' in html
    assert 'href="/selections"' in html  # the link in the header


def test_creating_a_selection_opens_it_and_it_shows_in_the_list(cat):
    client, _, _ = cat
    sid = _make(client, "Mostra 2026", "per la galleria")
    page = text(client.get(f"/selections/{sid}"))
    assert "Mostra 2026" in page and "per la galleria" in page and "Questa selezione è vuota" in page
    assert "Mostra 2026" in text(client.get("/selections"))


@pytest.mark.parametrize("name,message", [("", "ha bisogno di un nome"), ("x" * 81, "troppo lungo")])
def test_a_bad_name_is_an_error_with_what_to_do(cat, name, message):
    client, _, _ = cat
    resp = client.post("/selections/new", data={"name": name})
    assert resp.status_code == 400 and message in text(resp)


def test_a_name_in_use_is_refused(cat):
    client, _, _ = cat
    _make(client, "Edit")
    resp = client.post("/selections/new", data={"name": "edit"})
    assert resp.status_code == 400 and "Esiste già una selezione" in text(resp)


def test_a_selection_that_does_not_exist_is_a_404(cat):
    client, _, _ = cat
    for url in ("/selections/99", "/selections/99/export.csv", "/selections/99/delete"):
        assert client.get(url).status_code == 404
    assert client.post("/selections/99/update", data={"name": "x"}).status_code == 404


def test_rename_and_note(cat):
    client, _, _ = cat
    sid = _make(client, "A")
    assert client.post(f"/selections/{sid}/update", data={"name": "B", "note": "n"}).status_code == 303
    assert "B" in text(client.get(f"/selections/{sid}")) and "n" in text(client.get("/selections"))


# ---- adding from the grid ------------------------------------------------------------------------------------


def test_ticked_photos_are_added_in_the_order_ticked_to_a_new_selection(cat):
    client, ids, tmp = cat
    resp = client.post("/selections/add", data={"ids": f"{ids[3]},{ids[0]},{ids[2]}", "selection": "new",
                                                "new_name": "Prima"})
    assert resp.status_code == 303
    sid = int(urlparse(resp.headers["Location"]).path.rsplit("/", 1)[1])
    assert _members(tmp, sid) == [ids[0], ids[2], ids[3]] or _members(tmp, sid) == [ids[3], ids[0], ids[2]]
    # the ticks come in the order of the page, which is the order they are added in
    assert _members(tmp, sid) == [ids[3], ids[0], ids[2]]


def test_photos_are_added_to_an_existing_selection_and_the_page_says_so(cat):
    client, ids, tmp = cat
    sid = _make(client, "Edit")
    resp = client.post("/selections/add", data={"ids": f"{ids[0]},{ids[1]}", "selection": str(sid),
                                                "return": "/?page=2"})
    location = resp.headers["Location"]
    assert location.startswith("/?") and "page=2" in location
    q = dict(parse_qsl(urlparse(location).query))
    assert q["sel_added"] == "2" and q["sel_already"] == "0" and q["sel_id"] == str(sid)
    html = text(client.get(location))
    assert "Aggiunte 2 foto a «Edit»" in html and f'href="/selections/{sid}"' in html
    again = text(client.get(client.post("/selections/add", data={"ids": f"{ids[1]},{ids[2]}", "selection": str(sid),
                                                                "return": "/"}).headers["Location"]))
    assert "Aggiunte 1 foto a «Edit»; 1 c'erano già" in again
    same = text(client.get(client.post("/selections/add", data={"ids": f"{ids[1]}", "selection": str(sid),
                                                               "return": "/"}).headers["Location"]))
    assert "Erano già tutte in «Edit»" in same


def test_all_the_results_are_added_in_the_grid_s_order_under_its_sort_and_filters(cat):
    client, ids, tmp = cat
    resp = client.post("/selections/add", data={"scope": "all", "filter_qs": "tags=beach&sort=date-asc&page=2",
                                                "selection": "new", "new_name": "Plage"})
    sid = int(urlparse(resp.headers["Location"]).path.rsplit("/", 1)[1])
    assert _members(tmp, sid) == [ids[0], ids[1]]  # the beach photos, oldest first
    resp = client.post("/selections/add", data={"scope": "all", "filter_qs": "sort=name-desc",
                                                "selection": "new", "new_name": "Tutte"})
    sid = int(urlparse(resp.headers["Location"]).path.rsplit("/", 1)[1])
    assert _members(tmp, sid) == list(reversed(ids))  # IMG_5 .. IMG_0


def test_adding_nothing_is_an_error(cat):
    client, _, _ = cat
    resp = client.post("/selections/add", data={"ids": "", "selection": "new", "new_name": "X"})
    assert resp.status_code == 400 and "nessuna foto da aggiungere" in text(resp)
    assert selections.list_all(db.connect(cat[2] / "catalog.db")) == []  # and no empty selection was made


@pytest.mark.parametrize("data,status,message", [
    ({"ids": "1", "selection": "new", "new_name": ""}, 400, "ha bisogno di un nome"),
    ({"ids": "1", "selection": "999"}, 404, "non esiste più"),
    ({"ids": "1", "selection": "abc"}, 400, "richiesta non è valida"),
])
def test_adding_with_a_bad_target_says_what_is_wrong(cat, data, status, message):
    client, _, _ = cat
    resp = client.post("/selections/add", data=data)
    assert resp.status_code == status and message in text(resp)


@pytest.mark.parametrize("target", [
    "https://evil.example/x", "//evil.example/x", "/ok\\\\evil", "javascript:alert(1)", "",
    "/\t/evil.example/x", "/\n/evil.example/x", "/\r\n/evil.example", "/\x00/evil.example", "/\x7f/evil.example",
])
def test_the_page_to_return_to_is_always_on_this_server(cat, target):
    client, ids, _ = cat
    resp = client.post("/selections/add", data={"ids": str(ids[0]), "selection": "new", "new_name": "N" + str(abs(hash(target))),
                                                "return": target})
    location = resp.headers["Location"]
    assert location.startswith("/selections/") and "evil" not in location
    assert not urlparse(location).netloc


def test_the_grid_offers_the_selections_in_its_bar(cat):
    client, _, _ = cat
    _make(client, "Edit finale")
    html = text(client.get("/"))
    bar = html.split('id="selection-bar"')[1].split("</form>")[0]
    assert "Edit finale" in bar and "Nuova selezione…" in bar and 'id="selection-add-button"' in bar
    assert 'id="selection-add"' in html and 'action="/selections/add"' in html


def test_the_selection_script_fills_the_add_form(cat):
    client, _, _ = cat
    js = text(client.get("/static/selection.js"))
    assert "add-ids" in js and "add-scope" in js and "selection-add-button" in js


# ---- the page of a selection: order, taking out ----------------------------------------------------------------


def _filled(client, ids, count=4, name="Edit"):
    sid = _make(client, name)
    client.post("/selections/add", data={"ids": ",".join(str(i) for i in ids[:count]), "selection": str(sid)})
    return sid


def test_the_page_shows_the_photos_in_order_and_can_reorder_and_take_out(cat):
    client, ids, tmp = cat
    sid = _filled(client, ids)
    page = text(client.get(f"/selections/{sid}"))
    assert [int(n) for n in re.findall(r'class="card" href="/image/(\d+)', page)] == ids[:4]
    client.post(f"/selections/{sid}/move", data={"image": ids[2], "dir": "up"})
    assert _members(tmp, sid) == [ids[0], ids[2], ids[1], ids[3]]
    client.post(f"/selections/{sid}/move", data={"image": ids[0], "dir": "up"})  # already first: nothing
    assert _members(tmp, sid) == [ids[0], ids[2], ids[1], ids[3]]
    client.post(f"/selections/{sid}/remove", data={"ids": str(ids[2])})
    assert _members(tmp, sid) == [ids[0], ids[1], ids[3]]
    assert db.connect(tmp / "catalog.db").execute("SELECT COUNT(*) FROM images").fetchone()[0] == 6


def test_deleting_asks_first_and_keeps_the_photos(cat):
    client, ids, tmp = cat
    sid = _filled(client, ids)
    review = text(client.get(f"/selections/{sid}/delete"))
    assert "Eliminare la selezione «Edit»" in review and "4 foto" in review
    assert selections.get(db.connect(tmp / "catalog.db"), sid) is not None  # a GET deletes nothing
    assert client.post(f"/selections/{sid}/delete").status_code == 303
    assert selections.get(db.connect(tmp / "catalog.db"), sid) is None
    assert db.connect(tmp / "catalog.db").execute("SELECT COUNT(*) FROM images").fetchone()[0] == 6


def test_the_csv_lists_the_photos_in_order_and_defuses_formulas(cat):
    client, ids, tmp = cat
    sid = _filled(client, [ids[2], ids[0]], count=2, name="Per il cliente / v2")
    resp = client.get(f"/selections/{sid}/export.csv")
    assert resp.mimetype == "text/csv"
    assert 'filename="Per_il_cliente_v2.csv"' in resp.headers["Content-Disposition"]
    lines = text(resp).splitlines()
    assert lines[0] == "position,filename,path,date,camera,tags"
    assert lines[1].startswith("1,IMG_2.jpg,") and lines[2].startswith("2,IMG_0.jpg,") and lines[2].endswith("beach")
    assert viewer._csv_safe("=1+1") != "=1+1"  # the same helper as the grid's export


# ---- copying the files -----------------------------------------------------------------------------------------


def test_copying_from_the_page_writes_numbered_copies_and_says_what_it_did(cat):
    client, ids, tmp = cat
    sid = _filled(client, [ids[4], ids[1]], count=2)
    dest = tmp / "consegna"
    resp = client.post(f"/selections/{sid}/copy", data={"dest": str(dest)})
    assert resp.status_code == 200 and "Copiati 2 file" in text(resp)
    assert sorted(p.name for p in dest.iterdir()) == ["01_IMG_4.jpg", "02_IMG_1.jpg"]
    assert (dest / "01_IMG_4.jpg").read_bytes() == b"jpeg4"
    again = text(client.post(f"/selections/{sid}/copy", data={"dest": str(dest)}))
    assert "Copiati 0 file" in again and "2 file c'erano già e non sono stati sovrascritti" in again


def test_copying_reports_what_cannot_be_seen(cat):
    client, ids, tmp = cat
    sid = _filled(client, ids, count=2)
    (tmp / "shots" / "IMG_1.jpg").unlink()
    html = text(client.post(f"/selections/{sid}/copy", data={"dest": str(tmp / "out")}))
    assert "Copiati 1 file" in html and "1 originali non si vedono" in html


@pytest.mark.parametrize("dest,message", [("relative/out", "percorso completo"), ("", "percorso completo")])
def test_copying_to_a_bad_destination_is_an_error_not_a_crash(cat, dest, message):
    client, ids, _ = cat
    sid = _filled(client, ids, count=1)
    resp = client.post(f"/selections/{sid}/copy", data={"dest": dest})
    assert resp.status_code == 400 and message in text(resp)


def test_only_this_machine_s_browser_may_copy_files(cat):
    client, ids, tmp = cat
    sid = _filled(client, ids, count=1)
    resp = client.post(f"/selections/{sid}/copy", data={"dest": str(tmp / "out")},
                       environ_overrides={"REMOTE_ADDR": "10.0.0.7"})
    assert resp.status_code == 403 and not (tmp / "out").exists()
    page = text(client.get(f"/selections/{sid}", environ_overrides={"REMOTE_ADDR": "10.0.0.7"}))
    assert "Copia i file in una cartella" not in page  # and the form is not offered to others


# ---- a photo's page ---------------------------------------------------------------------------------------------


def test_a_photo_shows_its_selections_and_can_be_added_to_one(cat):
    client, ids, tmp = cat
    sid = _filled(client, ids, count=2, name="Edit")
    html = _detail(client, ids[0])
    assert f'href="/selections/{sid}">Edit</a>' in html
    html = _detail(client, ids[5])
    assert "Questa foto non è in nessuna selezione" in html and "Aggiungi a una selezione" in html
    resp = client.post("/selections/add", data={"ids": str(ids[5]), "selection": str(sid),
                                                "return": f"/image/{ids[5]}"})
    assert f"sel_id={sid}" in resp.headers["Location"] and resp.headers["Location"].startswith(f"/image/{ids[5]}?")
    assert "Aggiunte 1 foto a «Edit»" in text(client.get(resp.headers["Location"]))
    assert _members(tmp, sid) == [ids[0], ids[1], ids[5]]


def test_previous_and_next_inside_a_selection_follow_its_order_and_back_returns_to_it(cat):
    client, ids, tmp = cat
    sid = _filled(client, [ids[4], ids[1], ids[5]], count=3)
    qs = f"selection={sid}"
    first = _detail(client, ids[4], back=qs)
    assert "1 di 3" in first and 'rel="prev"' not in first
    assert f'class="back" href="/selections/{sid}"' in first and "Torna alla selezione" in first
    nxt, nback = _link(first, "next")
    assert nxt == ids[1] and nback == qs
    second = _detail(client, nxt, back=nback)
    assert "2 di 3" in second and _link(second, "prev")[0] == ids[4] and _link(second, "next")[0] == ids[5]
    assert 'rel="next"' not in _detail(client, ids[5], back=qs)


def test_a_photo_that_is_not_in_the_selection_falls_back_to_the_grid(cat):
    client, ids, _ = cat
    sid = _filled(client, ids, count=2)
    html = _detail(client, ids[5], back=f"selection={sid}")
    assert "Torna al catalogo" in html and "Torna alla selezione" not in html
    assert _detail(client, ids[5], back="selection=99999")  # a selection that is gone: no crash


# ---- strings -------------------------------------------------------------------------------------------------------


def test_every_selection_error_has_a_message_and_an_action_in_both_languages():
    for code in viewer.SELECTION_ERROR_CODES:
        for lang, table in i18n.TRANSLATIONS.items():
            assert f"coll.err.{code}" in table and f"coll.err.{code}.action" in table, (code, lang)


def test_every_error_the_module_raises_is_a_known_code():
    raised = set(re.findall(r'SelectionError\("([a-z_]+)"', Path(selections.__file__).read_text(encoding="utf-8")))
    raised |= {"empty_selection", "bad_request"}  # raised by the viewer
    assert raised <= set(viewer.SELECTION_ERROR_CODES)


def test_the_pages_are_in_english_too(cat):
    client, ids, _ = cat
    sid = _filled(client, ids, count=2)
    client.set_cookie("lang", "en")
    assert "A selection (an \"edit\")" in text(client.get("/selections"))
    assert "Copy the files to a folder" in text(client.get(f"/selections/{sid}"))
    assert "Delete the selection" in text(client.get(f"/selections/{sid}/delete"))


def test_one_validator_serves_every_redirect():
    assert viewer._safe_next("/?page=2", "/x") == "/?page=2"
    for bad in ("/\t/evil.com", "//evil.com", "/\\evil.com", "http://evil.com", None, ""):
        assert viewer._safe_next(bad, "/x") == "/x"


def test_the_menus_do_not_load_the_covers_of_every_selection(cat, monkeypatch):
    client, ids, _ = cat
    _make(client, "Edit")

    def forbidden(*args, **kwargs):
        raise AssertionError("list_all runs a query per selection: the menus need only names")

    monkeypatch.setattr(selections, "list_all", forbidden)
    assert "Edit" in text(client.get("/"))
    assert "Edit" in _detail(client, ids[0])


def test_a_new_selection_that_cannot_be_made_leaves_no_empty_one(cat):
    client, ids, tmp = cat
    _make(client, "Edit")
    resp = client.post("/selections/add", data={"ids": str(ids[0]), "selection": "new", "new_name": "EDIT"})
    assert resp.status_code == 400 and "Esiste già una selezione" in text(resp)
    assert [s["name"] for s in selections.list_all(db.connect(tmp / "catalog.db"))] == ["Edit"]


# ---- taking a photo out keeps the place ------------------------------------------------------------------------


def test_taking_a_photo_out_answers_json_for_the_script_and_changes_nothing_else(cat):
    client, ids, tmp = cat
    sid = _filled(client, ids, count=4)
    resp = client.post(f"/selections/{sid}/remove", data={"ids": str(ids[1])}, headers={"Accept": "application/json"})
    assert resp.status_code == 200 and resp.get_json() == {"removed": 1, "remaining": 3}
    assert _members(tmp, sid) == [ids[0], ids[2], ids[3]]
    again = client.post(f"/selections/{sid}/remove", data={"ids": str(ids[1])}, headers={"Accept": "application/json"})
    assert again.get_json() == {"removed": 0, "remaining": 3}  # a second click on the same photo is harmless


@pytest.mark.parametrize("gone,anchor", [
    (1, 2),   # a photo in the middle: the page reopens on the one that took its place
    (0, 1),   # the first: the next one
    (3, 2),   # the last: the one before it
])
def test_without_the_script_the_page_reopens_where_the_photo_was(cat, gone, anchor):
    client, ids, _ = cat
    sid = _filled(client, ids, count=4)
    resp = client.post(f"/selections/{sid}/remove", data={"ids": str(ids[gone])})
    assert resp.status_code == 303
    assert resp.headers["Location"] == f"/selections/{sid}#photo-{ids[anchor]}"
    assert f'id="photo-{ids[anchor]}"' in text(client.get(f"/selections/{sid}"))  # and the anchor is on the page


def test_taking_out_the_only_photo_reopens_the_empty_page(cat):
    client, ids, _ = cat
    sid = _filled(client, ids, count=1)
    resp = client.post(f"/selections/{sid}/remove", data={"ids": str(ids[0])})
    assert resp.headers["Location"] == f"/selections/{sid}"  # nothing to land on


def test_taking_out_several_lands_after_the_first_of_them(cat):
    client, ids, _ = cat
    sid = _filled(client, ids, count=5)
    resp = client.post(f"/selections/{sid}/remove", data={"ids": f"{ids[1]},{ids[2]}"})
    assert resp.headers["Location"].endswith(f"#photo-{ids[3]}")


def test_the_page_carries_what_the_script_needs(cat):
    client, ids, _ = cat
    sid = _filled(client, ids, count=3)
    html = text(client.get(f"/selections/{sid}"))
    assert 'id="selection-grid"' in html and html.count("data-take-out") == 3
    assert 'data-count-one="1 foto"' in html and 'data-count-many="{n} foto"' in html
    assert 'data-copy-button="Copia {n} file"' in html and 'id="selection-count" aria-live="polite"' in html
    assert "selection_page.js" in html
    js = text(client.get("/static/selection_page.js"))
    assert "application/json" in js and "form.submit()" in js  # the fallback is the normal form
    assert "answer.remaining" in js  # the server's count is checked against what the page shows
    client.set_cookie("lang", "en")
    html = text(client.get(f"/selections/{sid}"))
    assert 'data-count-many="{n} photos"' in html and 'data-copy-button="Copy {n} files"' in html
    # an empty selection has no script to load
    empty = _make(client, "Vuota")
    assert "selection_page.js" not in text(client.get(f"/selections/{empty}"))


# ---- undo, redo and the history ------------------------------------------------------------------------------


def _json(client, url, data=None):
    return client.post(url, data=data or {}, headers={"Accept": "application/json"})


def test_undo_and_redo_through_the_script_answer_json_and_change_the_list(cat):
    client, ids, tmp = cat
    sid = _filled(client, ids, count=4)
    client.post(f"/selections/{sid}/remove", data={"ids": str(ids[1])})
    resp = _json(client, f"/selections/{sid}/undo")
    body = resp.get_json()
    assert resp.status_code == 200 and body["ok"] and body["which"] == "undo"
    assert body["label"] == "Tolta IMG_1.jpg" and body["focus"] == ids[1]
    assert _members(tmp, sid) == ids[:4]
    again = _json(client, f"/selections/{sid}/redo").get_json()
    assert again["label"] == "Tolta IMG_1.jpg" and again["focus"] is None  # a removal: nothing to show afterwards
    assert _members(tmp, sid) == [ids[0], ids[2], ids[3]]


def test_without_the_script_undo_reopens_the_page_on_the_photo_put_back(cat):
    client, ids, tmp = cat
    sid = _filled(client, ids, count=4)
    client.post(f"/selections/{sid}/remove", data={"ids": str(ids[2])})
    resp = client.post(f"/selections/{sid}/undo")
    assert resp.status_code == 303 and resp.headers["Location"] == f"/selections/{sid}#photo-{ids[2]}"
    assert _members(tmp, sid) == ids[:4]


def test_nothing_to_undo_or_redo_is_said_in_words_and_changes_nothing(cat):
    client, ids, tmp = cat
    sid = _make(client, "Vuota")
    for which, message in (("undo", "niente da annullare"), ("redo", "niente da ripristinare")):
        resp = client.post(f"/selections/{sid}/{which}")
        assert resp.status_code == 400 and message in text(resp)
        assert _json(client, f"/selections/{sid}/{which}").status_code == 409
    assert client.post("/selections/999/undo").status_code == 404


def test_an_undo_for_a_step_that_is_no_longer_the_latest_is_refused(cat):
    client, ids, tmp = cat
    sid = _filled(client, ids, count=3)
    seen = selections.next_undo(db.connect(tmp / "catalog.db"), sid)["id"]
    client.post(f"/selections/{sid}/remove", data={"ids": str(ids[0])})  # done in another tab
    resp = client.post(f"/selections/{sid}/undo", data={"expect": str(seen)})
    assert resp.status_code == 400 and "cambiata nel frattempo" in text(resp)
    refused = _json(client, f"/selections/{sid}/undo", {"expect": str(seen)})
    assert refused.status_code == 409 and refused.get_json()["error"] == "history_changed"
    assert "cambiata nel frattempo" in refused.get_json()["message"] and "Apri di nuovo" in refused.get_json()["message"]
    assert _members(tmp, sid) == [ids[1], ids[2]]  # nothing was undone


def test_the_page_has_the_buttons_with_what_they_would_do_and_the_history(cat):
    client, ids, _ = cat
    sid = _make(client, "Edit")
    empty = text(client.get(f"/selections/{sid}"))
    bar = empty.split('data-history="undo"')[1]
    assert "disabled" in bar.split("</form>")[0] and "Nessuna azione ancora" in empty and "Storico (0)" in empty
    client.post("/selections/add", data={"ids": f"{ids[0]},{ids[1]}", "selection": str(sid)})
    client.post(f"/selections/{sid}/move", data={"image": ids[0], "dir": "down"})
    client.post(f"/selections/{sid}/remove", data={"ids": str(ids[1])})
    client.post(f"/selections/{sid}/undo")
    page = text(client.get(f"/selections/{sid}"))
    assert "Storico (3)" in page
    undo = page.split('data-history="undo"')[1].split("</form>")[0]
    redo = page.split('data-history="redo"')[1].split("</form>")[0]
    assert "Spostata IMG_0.jpg" in undo and "disabled" not in undo  # the next undo takes back the move
    assert "Tolta IMG_1.jpg" in redo and "disabled" not in redo
    history = page.split('class="history-list"')[1].split("</ol>")[0]
    assert history.count("<li") == 3 and history.count("annullata") == 1
    assert '<li class="undone">Tolta IMG_1.jpg' in history  # the undone one, newest first
    assert history.index("Tolta") < history.index("Spostata") < history.index("Aggiunte 2 foto")


def test_the_add_notice_offers_undo_while_that_step_is_the_latest(cat):
    client, ids, tmp = cat
    sid = _make(client, "Edit")
    resp = client.post("/selections/add", data={"ids": f"{ids[0]},{ids[1]}", "selection": str(sid), "return": "/?tags=beach&page=1"})
    q = dict(parse_qsl(urlparse(resp.headers["Location"]).query))
    assert q["sel_action"] == str(selections.next_undo(db.connect(tmp / "catalog.db"), sid)["id"])
    html = text(client.get(resp.headers["Location"]))
    form = html.split(f'action="/selections/{sid}/undo"')[1].split("</form>")[0]
    assert f'name="expect" value="{q["sel_action"]}"' in form and 'name="return" value="/?tags=beach&page=1"' in form
    assert "sel_" not in form  # the page to come back to is the grid as it was, without the notice's parameters
    # something else is done: the notice no longer offers to undo what is not the latest step
    client.post(f"/selections/{sid}/remove", data={"ids": str(ids[0])})
    assert f'action="/selections/{sid}/undo"' not in text(client.get(resp.headers["Location"]))
    # adding nothing new offers nothing to undo
    again = client.post("/selections/add", data={"ids": str(ids[1]), "selection": str(sid), "return": "/"})
    assert "sel_action" not in again.headers["Location"]


def test_undo_from_the_notice_goes_back_to_the_grid_and_says_so(cat):
    client, ids, tmp = cat
    sid = _make(client, "Edit")
    resp = client.post("/selections/add", data={"ids": f"{ids[0]},{ids[1]}", "selection": str(sid), "return": "/?page=1"})
    action = dict(parse_qsl(urlparse(resp.headers["Location"]).query))["sel_action"]
    done = client.post(f"/selections/{sid}/undo", data={"expect": action, "return": "/?page=1"})
    assert done.status_code == 303 and done.headers["Location"] == f"/?page=1&sel_undone={sid}"
    assert _members(tmp, sid) == []
    assert "Annullata l'ultima aggiunta a «Edit»" in text(client.get(done.headers["Location"]))
    evil = client.post(f"/selections/{sid}/redo", data={"return": "//evil.example/x"})
    assert evil.headers["Location"].startswith("/selections/") and "evil" not in evil.headers["Location"]


def test_the_history_is_in_english_too(cat):
    client, ids, _ = cat
    sid = _filled(client, ids, count=2)
    client.post(f"/selections/{sid}/remove", data={"ids": str(ids[0])})
    client.set_cookie("lang", "en")
    page = text(client.get(f"/selections/{sid}"))
    assert "Took out IMG_0.jpg" in page and "History (2)" in page and "Added 2 photos" in page
    assert _json(client, f"/selections/{sid}/undo").get_json()["label"] == "Took out IMG_0.jpg"
    assert _json(client, f"/selections/{sid}/redo").get_json()["label"] == "Took out IMG_0.jpg"
    refused = client.post(f"/selections/{sid}/redo")  # nothing left to redo
    assert refused.status_code == 400 and "There is nothing to redo." in text(refused)


def test_the_script_has_what_it_needs_for_undo(cat):
    client, ids, _ = cat
    sid = _filled(client, ids, count=2)
    js = text(client.get("/static/selection_page.js"))
    assert "form[data-history]" in js and "metaKey" in js and "syncFromServer" in js and "just-changed" in js
    page = text(client.get(f"/selections/{sid}"))
    assert 'id="history-status"' in page and 'data-undid="Annullato: {what}"' in page and 'id="selection-history"' in page


# ---- code review of PR #17 -----------------------------------------------------------------------------------


def test_a_refusal_has_its_words_and_a_place_on_the_page(cat):
    client, ids, _ = cat
    sid = _make(client, "Edit")
    body = _json(client, f"/selections/{sid}/undo").get_json()
    assert body["error"] == "nothing_to_undo" and "niente da annullare" in body["message"]
    client.set_cookie("lang", "en")
    assert "There is nothing to undo." in _json(client, f"/selections/{sid}/undo").get_json()["message"]
    sid2 = _filled(client, ids, count=2, name="Piena")
    page = text(client.get(f"/selections/{sid2}"))
    assert 'id="history-message"' in page and "hidden" in page.split('id="history-message"')[1].split(">")[0]
    js = text(client.get("/static/selection_page.js"))
    assert "say(data.message" in js and "history-message" in js


def test_the_script_keeps_the_focus_and_the_open_history_when_it_replaces_them(cat):
    client, ids, _ = cat
    js = text(client.get("/static/selection_page.js"))
    assert "document.activeElement" in js and "details.open = wasOpen" in js


def test_the_history_shows_the_time_of_the_person_s_clock(cat, monkeypatch):
    import time

    if not hasattr(time, "tzset"):
        pytest.skip("no tzset on this platform")
    client, ids, tmp = cat
    sid = _filled(client, ids, count=2)
    conn = db.connect(tmp / "catalog.db")
    conn.execute("UPDATE selection_history SET created_at = '2026-07-01T17:05:09+00:00' WHERE selection_id = ?", (sid,))
    conn.commit()
    conn.close()
    monkeypatch.setenv("TZ", "Europe/Rome")
    time.tzset()
    try:
        assert "2026-07-01 19:05" in text(client.get(f"/selections/{sid}"))  # summer time in Italy: UTC+2
        monkeypatch.setenv("TZ", "UTC")
        time.tzset()
        assert "2026-07-01 17:05" in text(client.get(f"/selections/{sid}"))
    finally:
        monkeypatch.undo()
        time.tzset()


def test_one_photo_taken_out_without_a_readable_name_is_not_called_photos(cat):
    client, ids, tmp = cat
    sid = _filled(client, ids, count=3)
    client.post(f"/selections/{sid}/remove", data={"ids": str(ids[0])})
    conn = db.connect(tmp / "catalog.db")
    conn.execute("UPDATE selection_history SET detail = '' WHERE selection_id = ? AND kind = 'remove'", (sid,))
    conn.commit()
    conn.close()
    assert "Tolta 1 foto" in text(client.get(f"/selections/{sid}")) and "Tolte 1 foto" not in text(client.get(f"/selections/{sid}"))
    client.set_cookie("lang", "en")
    assert "Took out 1 photo" in text(client.get(f"/selections/{sid}")) and "1 photos" not in text(client.get(f"/selections/{sid}"))


# ---- "Sort by" and the export window ------------------------------------------------------------------------------


def test_the_page_offers_a_sort_menu_and_an_export_window(cat):
    client, ids, _ = cat
    sid = _filled(client, ids, count=3)
    html = client.get(f"/selections/{sid}").get_data(as_text=True)
    assert 'action="/selections/%d/sort"' % sid in html and 'name="by"' in html
    for option in selections.SORT_OPTIONS:
        assert f'value="{option}"' in html
    assert "Ordine di aggiunta alla selezione" in unescape(html)
    # the window, and the script that fills it, are there for this machine's browser; the plain
    # CSV link and the "Copy" section stay for a browser that has no script
    assert 'id="export-dialog"' in html and 'id="export-open"' in html and "selection_export.js" in html
    assert 'id="csv-link"' in html and 'id="copy-details"' in html and 'id="copy-form"' in html
    other = client.get(f"/selections/{sid}", environ_overrides={"REMOTE_ADDR": "10.0.0.7"}).get_data(as_text=True)
    assert 'id="export-dialog"' not in other and 'id="export-open"' not in other and 'id="csv-link"' in other


def test_sorting_reorders_says_so_and_can_be_undone(cat):
    client, ids, tmp = cat
    sid = _filled(client, [ids[2], ids[0], ids[1]], count=3)
    resp = client.post(f"/selections/{sid}/sort", data={"by": "date-asc"})
    assert resp.status_code == 303 and resp.headers["Location"].endswith(f"/selections/{sid}?sorted=date-asc")
    assert _members(tmp, sid) == [ids[0], ids[1], ids[2]]
    page = text(client.get(resp.headers["Location"]))
    assert "Selezione ordinata: Data di scatto, dalla più vecchia" in page
    assert "Ordinata: Data di scatto, dalla più vecchia" in page  # the history says it too
    client.post(f"/selections/{sid}/undo")
    assert _members(tmp, sid) == [ids[2], ids[0], ids[1]]  # the hand-made order is back


def test_sorting_what_is_already_sorted_says_nothing_changed(cat):
    client, ids, tmp = cat
    sid = _filled(client, ids, count=3)  # added in date order already
    resp = client.post(f"/selections/{sid}/sort", data={"by": "date-asc"})
    assert resp.headers["Location"].endswith("?sorted=same")
    assert "già in questo ordine" in text(client.get(resp.headers["Location"]))
    assert "Ordinata" not in text(client.get(f"/selections/{sid}"))  # no step was recorded


def test_sorting_by_a_made_up_order_is_refused(cat):
    client, ids, tmp = cat
    sid = _filled(client, ids, count=3)
    before = _members(tmp, sid)
    assert client.post(f"/selections/{sid}/sort", data={"by": "rating-asc"}).status_code == 400
    assert client.post(f"/selections/{sid}/sort", data={}).status_code == 400
    assert client.post("/selections/999/sort", data={"by": "date-asc"}).status_code == 404
    assert _members(tmp, sid) == before


def test_a_made_up_sorted_parameter_shows_no_notice(cat):
    client, ids, _ = cat
    sid = _filled(client, ids, count=2)
    page = text(client.get(f"/selections/{sid}?sorted=<script>"))
    assert "Selezione ordinata" not in page and "già in questo ordine" not in page
    assert "sorted=<" not in page  # the value is only ever used if it is one of the orders (the language links encode it)


def test_the_export_window_gets_json_it_can_show(cat):
    client, ids, tmp = cat
    sid = _filled(client, [ids[4], ids[1]], count=2)
    resp = client.post(f"/selections/{sid}/copy", data={"dest": str(tmp / "consegna")}, headers={"Accept": "application/json"})
    body = resp.get_json()
    assert resp.status_code == 200 and body["ok"] is True
    assert "Copiati 2 file" in body["notices"][0]["what"] and body["notices"][0]["kind"] == "info"
    assert sorted(p.name for p in (tmp / "consegna").iterdir()) == ["01_IMG_4.jpg", "02_IMG_1.jpg"]
    again = client.post(f"/selections/{sid}/copy", data={"dest": str(tmp / "consegna")}, headers={"Accept": "application/json"}).get_json()
    assert [n["kind"] for n in again["notices"]] == ["info", "warning"] and "c'erano già" in again["notices"][1]["what"]


def test_the_export_window_is_told_why_a_destination_does_not_work(cat):
    client, ids, tmp = cat
    sid = _filled(client, ids, count=1)
    resp = client.post(f"/selections/{sid}/copy", data={"dest": "relative/out"}, headers={"Accept": "application/json"})
    body = resp.get_json()
    assert resp.status_code == 400 and body["ok"] is False
    assert body["notices"][0]["kind"] == "error" and "percorso completo" in body["notices"][0]["what"] and body["notices"][0]["action"]


@pytest.mark.parametrize("lang,disk_text,source_text", [
    ("it", "«Consegna» non è collegato", "Gli originali sono su «NAS», che non è collegato"),
    ("en", "“Consegna” is not connected", "The originals are on “NAS”, which is not connected"),
])
def test_a_disk_that_is_not_connected_is_named_in_the_error(cat, monkeypatch, lang, disk_text, source_text):
    client, ids, tmp = cat
    client.set_cookie("lang", lang)
    real = selections._mount_root
    gone = {str(tmp / "Consegna"): tmp / "Consegna", str(tmp / "shots"): tmp / "NAS"}  # the photos' folder plays the NAS

    def fake(path):
        for prefix, root in gone.items():
            if str(path).startswith(prefix):
                return type(path)(root)
        return real(path)

    monkeypatch.setattr(selections, "_mount_root", fake)
    sid = _filled(client, ids, count=2)
    # the destination is on a disk that is not there (the originals are on another that is not either:
    # the destination is checked first)
    body = client.post(f"/selections/{sid}/copy", data={"dest": str(tmp / "Consegna" / "job")}, headers={"Accept": "application/json"}).get_json()
    assert body["ok"] is False and disk_text in body["notices"][0]["what"]
    assert not (tmp / "Consegna").exists()
    # and as a page, when the browser has no script
    page = client.post(f"/selections/{sid}/copy", data={"dest": str(tmp / "out")})
    assert page.status_code == 400 and source_text in text(page) and not (tmp / "out").exists()


# ---- the system's folder dialog ---------------------------------------------------------------------------------


@pytest.fixture
def picker(monkeypatch):
    """Replace the system dialog: `picker.answer` is what it returns (or raises), `picker.calls` what it was asked."""
    from photocatalog import folderpicker

    class Fake:
        answer = "/chosen/folder"
        calls = []

    def choose(prompt, start=""):
        Fake.calls.append((prompt, start))
        if isinstance(Fake.answer, Exception):
            raise Fake.answer
        return Fake.answer

    Fake.calls = []
    monkeypatch.setattr(folderpicker, "choose_folder", choose)
    return Fake


def test_choosing_a_folder_answers_with_the_path_chosen(cat, picker):
    client, ids, tmp = cat
    body = client.post("/choose-folder", data={"start": str(tmp)}, headers={"Accept": "application/json"}).get_json()
    assert body == {"ok": True, "path": "/chosen/folder"}
    prompt, start = picker.calls[0]
    assert prompt == "Scegli la cartella dove copiare i file" and start == str(tmp)  # opened where the box pointed


def test_the_dialog_opens_in_the_folder_that_holds_a_folder_that_is_not_there_yet(cat, picker):
    client, ids, tmp = cat
    client.post("/choose-folder", data={"start": str(tmp / "shots" / "not-yet")})
    client.post("/choose-folder", data={"start": str(tmp / "no" / "such" / "tree")})
    client.post("/choose-folder", data={"start": "relative/path"})
    client.post("/choose-folder", data={})
    assert [start for _, start in picker.calls] == [str(tmp / "shots"), "", "", ""]


def test_closing_the_dialog_is_an_answer_not_an_error(cat, picker):
    client, ids, _ = cat
    picker.answer = None
    resp = client.post("/choose-folder", data={})
    assert resp.status_code == 200 and resp.get_json() == {"ok": False, "cancelled": True}


def test_a_system_with_no_dialog_says_so_and_the_page_keeps_its_box(cat, picker):
    from photocatalog import folderpicker
    client, ids, _ = cat
    picker.answer = folderpicker.PickerUnavailable("none")
    assert client.post("/choose-folder", data={}).get_json() == {"ok": False, "unavailable": True}


@pytest.mark.parametrize("lang,text", [("it", "finestra di scelta della cartella aperta"), ("en", "folder window is already open")])
def test_a_second_dialog_while_one_is_open_is_told_so(cat, picker, lang, text):
    from photocatalog import folderpicker
    client, ids, _ = cat
    client.set_cookie("lang", lang)
    picker.answer = folderpicker.PickerBusy()
    resp = client.post("/choose-folder", data={})
    body = resp.get_json()
    assert resp.status_code == 409 and body["busy"] is True
    assert text in body["notices"][0]["what"] and body["notices"][0]["action"]


def test_only_this_machine_s_browser_may_open_a_dialog_on_its_screen(cat, picker):
    client, ids, _ = cat
    resp = client.post("/choose-folder", data={}, environ_overrides={"REMOTE_ADDR": "10.0.0.7"})
    assert resp.status_code == 403 and picker.calls == []
    assert client.get("/choose-folder").status_code == 405  # and it is not something a link can do


def test_a_foreign_origin_cannot_open_the_dialog_either(cat, picker):
    client, ids, _ = cat
    resp = client.post("/choose-folder", data={}, headers={"Origin": "http://evil.example"})
    assert resp.status_code == 403 and picker.calls == []


def test_the_window_has_what_the_script_needs_to_ask_for_a_folder(cat):
    client, ids, _ = cat
    sid = _filled(client, ids, count=2)
    html = client.get(f"/selections/{sid}").get_data(as_text=True)
    assert 'data-pick-url="/choose-folder"' in html and 'id="copy-browse"' in html and "data-picking=" in html
    other = client.get(f"/selections/{sid}", environ_overrides={"REMOTE_ADDR": "10.0.0.7"}).get_data(as_text=True)
    assert "copy-browse" not in other and "/choose-folder" not in other


def test_the_window_can_close_the_system_dialog_that_has_the_keyboard_s_attention_elsewhere(cat, monkeypatch):
    from photocatalog import folderpicker
    client, ids, _ = cat
    closed = []
    monkeypatch.setattr(folderpicker, "cancel", lambda: closed.append(1) or True)
    assert client.post("/choose-folder/cancel", data={}).get_json() == {"ok": True, "closed": True}
    monkeypatch.setattr(folderpicker, "cancel", lambda: False)
    assert client.post("/choose-folder/cancel", data={}).get_json() == {"ok": True, "closed": False}
    assert client.post("/choose-folder/cancel", data={}, environ_overrides={"REMOTE_ADDR": "10.0.0.7"}).status_code == 403
    assert client.post("/choose-folder/cancel", data={}, headers={"Origin": "http://evil.example"}).status_code == 403
    assert client.get("/choose-folder/cancel").status_code == 405 and closed == [1]


def test_the_window_has_the_way_to_close_the_system_dialog(cat):
    client, ids, _ = cat
    sid = _filled(client, ids, count=2)
    html = client.get(f"/selections/{sid}").get_data(as_text=True)
    assert 'data-cancel-pick-url="/choose-folder/cancel"' in html and 'id="export-close-picker"' in html


# ---- the minor fixes of the review of the export window ---------------------------------------------------

def _with_photos(client, ids):
    sid = _make(client)
    client.post("/selections/add", data={"ids": ",".join(str(i) for i in ids), "selection": str(sid)})
    return sid


def test_the_export_window_tells_a_refusal_from_no_answer(cat):
    """A reply that is not JSON with a 4xx status says nothing was copied; no answer keeps the old text."""
    client, ids, _ = cat
    sid = _with_photos(client, ids)
    page = text(client.get(f"/selections/{sid}"))
    assert 'data-refused="' in page and 'data-refused-action="' in page and 'data-no-answer="' in page
    js = text(client.get("/static/selection_export.js"))
    assert "error.status" in js and "dialog.dataset.refused" in js
    for lang in ("it", "en"):
        assert i18n.translate(lang, "coll.export_refused") != "coll.export_refused"
        assert i18n.translate(lang, "coll.export_refused_action") != "coll.export_refused_action"


def test_the_notice_after_sort_goes_away_with_the_next_change(cat):
    client, ids, _ = cat
    sid = _with_photos(client, ids)
    page = text(client.get(f"/selections/{sid}?sorted=name-desc"))
    assert 'id="sorted-note"' in page
    js = text(client.get("/static/selection_page.js"))
    assert "forgetSortNotice" in js and "history.replaceState" in js
