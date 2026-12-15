"""The bursts in the viewer: the page of groups and the grid filter."""

import json
import re
from html import unescape
from urllib.parse import parse_qs, urlparse

import pytest

from photocatalog import db
from photocatalog.viewer import app as viewer
from photocatalog.viewer.app import create_app


def _row(path, time, burst=None, exif=None, camera="ILCE-7M3"):
    return {
        "path": path, "file_hash": path, "file_size": 1, "mtime": 1.0, "added_at": "x", "updated_at": "x",
        "tags_status": "done", "exif_camera_model": camera, "exif_datetime_original": time,
        "burst_id": burst, "exif_json": json.dumps({"Exif": exif}) if exif else None,
    }


@pytest.fixture
def cat(tmp_path):
    conn = db.connect(tmp_path / "catalog.db")
    ids = {}
    for name, row in {
        # burst 7: two shots (the first is a RAW+JPEG pair, with a slow shutter), 3 files
        "raw": _row("/p/_DSC0001.ARW", "2026:03:01 10:00:00", 7, {"ExposureTime": 0.05, "FNumber": 2.8, "ISOSpeedRatings": 400, "FocalLength": 85.0}),
        "jpg": _row("/p/_DSC0001.JPG", "2026:03:01 10:00:00", 7, {"ExposureTime": 0.05, "FNumber": 2.8, "ISOSpeedRatings": 400, "FocalLength": 85.0}),
        "next": _row("/p/_DSC0002.JPG", "2026:03:01 10:00:02", 7, {"ExposureTime": 0.002, "FNumber": 4.0, "ISOSpeedRatings": 100, "FocalLength": 85.0}),
        # burst 20: two shots on another day, no EXIF settings
        "b1": _row("/p/_DSC0500.JPG", "2026:03:02 12:00:00", 20),
        "b2": _row("/p/_DSC0501.JPG", "2026:03:02 12:00:01", 20),
        # not in a burst
        "alone": _row("/p/_DSC0900.JPG", "2026:03:03 12:00:00"),
        # a burst number left on one file only (the other was removed): not a burst any more
        "stale": _row("/p/_DSC0777.JPG", "2026:03:04 12:00:00", 99),
    }.items():
        ids[name] = db.insert_image(conn, row)
        db.set_tags(conn, ids[name], ["beach"])
    conn.close()
    app = create_app(tmp_path / "catalog.db")
    app.config["TESTING"] = True
    return app, ids, tmp_path / "catalog.db"


@pytest.fixture
def client(cat):
    with cat[0].test_client() as c:
        yield c


def text(resp):
    return resp.get_data(as_text=True)


def cards(html):
    return html.count('class="card"')


# ---- the grid filter -----------------------------------------------------------------------------


def test_the_filter_keeps_only_photos_in_a_burst(client):
    assert cards(text(client.get("/"))) == 7
    html = text(client.get("/?burst=1"))
    assert cards(html) == 6  # 3 + 2 in bursts, and the stale one still carries a number
    assert "Foto in burst" in html


def test_a_burst_number_opens_that_burst_only(client, cat):
    html = text(client.get("/?burst=7"))
    assert cards(html) == 3
    assert "Burst 7" in html


def test_anything_but_1_or_a_number_is_no_filter(client):
    for value in ("abc", "7; DROP TABLE images", "-1", "1.5", "²", ""):
        assert cards(text(client.get("/", query_string={"burst": value}))) == 7, value


def test_the_burst_pill_can_be_taken_off(client):
    html = text(client.get("/?burst=7"))
    pill = html.split('aria-label="Togli il filtro Burst 7"')[0].rsplit("<a ", 1)[1]
    assert "burst=7" not in pill and "burst=1" not in pill  # the link back, with the burst filter emptied
    assert cards(text(client.get("/?burst="))) == 7  # and an empty burst filter is no filter


def test_the_panel_offers_the_filter_and_keeps_a_burst_number(client):
    plain = text(client.get("/"))
    menu = plain.split('<select name="burst">')[1].split("</select>")[0]
    assert "Tutte le foto" in menu and "Solo foto in burst" in menu and "Solo foto non in burst" in menu
    assert "selected" not in menu  # no filter: the first option stands
    assert 'value="1" selected' in text(client.get("/?burst=1")).split('<select name="burst">')[1]
    assert 'value="none" selected' in text(client.get("/?burst=none")).split('<select name="burst">')[1]
    group = text(client.get("/?burst=7"))
    assert '<input type="hidden" name="burst" value="7">' in group and '<select name="burst">' not in group


# ---- the negative filter: photos that are in no burst ------------------------------------------------


def test_not_in_a_burst_keeps_the_photos_that_are_in_none(client):
    html = text(client.get("/?burst=none"))
    assert cards(html) == 1 and "_DSC0900.JPG" in html
    assert "Foto non in burst" in html
    # the pill's own link empties the filter: read its address, whatever the order of the parameters
    pill = html.split("Foto non in burst")[1].split("</span>")[0]
    href = unescape(re.search(r'href="([^"]*)"', pill).group(1))
    assert "burst" not in parse_qs(urlparse(href).query) and urlparse(href).path == "/"


def test_in_a_burst_and_not_in_a_burst_split_the_catalog_in_two(client):
    total = cards(text(client.get("/")))
    assert cards(text(client.get("/?burst=1"))) + cards(text(client.get("/?burst=none"))) == total


def test_the_negative_filter_combines_with_the_positive_ones(client):
    assert cards(text(client.get("/?burst=none&format=jpg"))) == 1
    assert cards(text(client.get("/?burst=none&format=arw"))) == 0  # the only ARW is in a burst
    assert cards(text(client.get("/?burst=none&from=2026-03-03&to=2026-03-03"))) == 1
    assert cards(text(client.get("/?burst=none&from=2026-03-01&to=2026-03-02"))) == 0
    assert cards(text(client.get("/?burst=1&format=arw"))) == 1
    assert cards(text(client.get("/?burst=none&tags=beach"))) == 1


def test_the_negative_filter_is_not_lost_by_the_other_pages(client):
    assert "burst=none" in text(client.get("/?burst=none"))  # carried into the grid's own links
    assert client.get("/folders?burst=none").status_code == 200
    assert client.get("/api/day-counts?burst=none").status_code == 200
    rows = text(client.get("/export.csv?burst=none")).strip().splitlines()
    assert len(rows) == 1 + 1
    pill = text(client.get("/?burst=none")).split("Foto non in burst")[1].split("</span>")[0]
    assert "burst=none" not in pill  # the link on the pill empties the filter


def _flash(resp):
    """The result the page is told about after an add (sel_added, sel_already), read from the address."""
    q = parse_qs(urlparse(resp.headers["Location"]).query)
    return {k: q[k][0] for k in ("sel_added", "sel_already")}


def test_the_rest_can_be_added_to_the_selection_that_holds_the_bursts(cat):
    """The point of the filter: bursts first, then everything that is not a burst, into the same edit."""
    from photocatalog import selections

    app, ids, db_path = cat
    conn = db.connect(db_path)
    sid = selections.create(conn, "Edit")
    selections.add(conn, sid, [ids["raw"], ids["next"], ids["b1"]])  # a few bursts, some already taken out
    conn.close()
    with app.test_client() as c:
        resp = c.post("/selections/add", data={"scope": "all", "filter_qs": "burst=none&sort=date-asc",
                                               "selection": str(sid), "return": "/"})
        assert resp.status_code == 303
        assert _flash(resp) == {"sel_added": "1", "sel_already": "0"}  # exactly the one photo that is in no burst
        again = c.post("/selections/add", data={"scope": "all", "filter_qs": "burst=none",
                                                "selection": str(sid), "return": "/"})
        assert _flash(again) == {"sel_added": "0", "sel_already": "1"}
    conn = db.connect(db_path)
    try:
        assert selections.member_ids(conn, sid) == [ids["raw"], ids["next"], ids["b1"], ids["alone"]]
    finally:
        conn.close()


def test_the_csv_export_follows_the_burst_filter(client):
    rows = text(client.get("/export.csv?burst=20")).strip().splitlines()
    assert len(rows) == 1 + 2


def test_the_filter_works_with_the_selection_and_the_folders(client):
    assert "burst=7" in text(client.get("/?burst=7"))  # carried into the grid's own links
    assert client.get("/folders?burst=1").status_code == 200


# ---- the page ------------------------------------------------------------------------------------


def test_the_page_lists_each_burst_with_its_shots_and_collapses_raw_plus_jpeg(client):
    html = text(client.get("/bursts"))
    assert client.get("/bursts").status_code == 200
    assert "2 burst trovati" in html  # 7 and 20; the stale 99 is one file, so no burst
    assert html.count('class="burst"') == 2
    seven = html.split('aria-labelledby="burst-7"')[1].split("</section>")[0]
    assert seven.count("<li>") == 2  # three files, two shots
    assert "ARW+JPG" in seven and "2 scatti" in seven and "3 file" in seven
    assert "1/20" in seven and "f/2.8" in seven and "ISO 400" in seven
    assert "tempo lento per la focale" in seven  # 1/20 s at 85 mm
    assert seven.count("tempo lento per la focale") == 1  # the 1/500 s shot is not flagged


def test_a_group_links_to_the_grid_where_its_shots_can_be_selected(client):
    html = text(client.get("/bursts"))
    assert 'href="/?burst=7&amp;sort=date-asc"' in html and 'href="/?burst=20&amp;sort=date-asc"' in html  # oldest first, like the page


def test_the_newest_bursts_come_first_and_the_largest_on_request(client):
    by_date = text(client.get("/bursts"))
    assert by_date.index('id="burst-20"') < by_date.index('id="burst-7"')
    by_size = text(client.get("/bursts?sort=size"))
    assert by_size.index('id="burst-7"') < by_size.index('id="burst-20"')  # 3 files against 2
    assert text(client.get("/bursts?sort=nonsense")).index('id="burst-20"') < 10 ** 9  # falls back, no error


def test_the_page_says_so_when_there_are_none(tmp_path):
    db.connect(tmp_path / "empty.db").close()
    app = create_app(tmp_path / "empty.db")
    html = app.test_client().get("/bursts").get_data(as_text=True)
    assert "Nessun burst" in html and "photocatalog bursts detect --apply" in html


def test_pages_are_clamped_and_split(client, monkeypatch):
    monkeypatch.setattr(viewer, "BURSTS_PER_PAGE", 1)
    first = text(client.get("/bursts"))
    assert first.count('class="burst"') == 1 and "Pagina 1 di 2" in first and "page=2" in first
    assert 'id="burst-7"' in text(client.get("/bursts?page=99"))  # the last page, not an empty one


def test_a_broken_exif_blob_does_not_break_the_page(client, cat):
    conn = db.connect(cat[2])
    conn.execute("UPDATE images SET exif_json = '{not json' WHERE id = ?", (cat[1]["b1"],))
    conn.commit()
    conn.close()
    assert client.get("/bursts").status_code == 200


def test_the_menu_links_to_the_page(client):
    assert 'href="/bursts"' in text(client.get("/"))
    assert 'aria-current="page"' in text(client.get("/bursts")).split('href="/bursts"')[1].split(">")[0]
