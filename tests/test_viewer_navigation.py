"""The format filter and the previous/next photo on the detail page."""

import json
import re
from urllib.parse import parse_qsl, unquote

import pytest

from photocatalog import config, db
from photocatalog.viewer import app as viewer
from photocatalog.viewer.app import create_app


def _row(path, time="2026:03:01 10:00:00", added="x", camera="ILCE-7M3", burst=None):
    return {
        "path": path, "file_hash": path, "file_size": 1, "mtime": 1.0, "added_at": added, "updated_at": "x",
        "tags_status": "done", "exif_camera_model": camera, "exif_datetime_original": time,
        "burst_id": burst, "exif_json": json.dumps({}),
    }


def _app(tmp_path, rows):
    conn = db.connect(tmp_path / "catalog.db")
    ids = [db.insert_image(conn, r) for r in rows]
    conn.close()
    app = create_app(tmp_path / "catalog.db")
    app.config["TESTING"] = True
    return app, ids


def text(resp):
    return resp.get_data(as_text=True)


def ids_in(html):
    """The photos a grid page shows, in order."""
    return [int(n) for n in re.findall(r'class="card" href="/image/(\d+)', html)]


# ---- the format filter -----------------------------------------------------------------------------


@pytest.fixture
def formats(tmp_path):
    app, ids = _app(tmp_path, [
        _row("/p/a.jpg", "2026:03:01 10:00:00"),
        _row("/p/b.JPG", "2026:03:01 10:00:01"),
        _row("/p/c.jpeg", "2026:03:01 10:00:02"),
        _row("/p/d.ARW", "2026:03:01 10:00:03", camera="ILCE-6000"),
        _row("/p/e.arw", "2026:03:01 10:00:04"),
        _row("/p/f.png", "2026:03:01 10:00:05"),
        _row("/p/archive.jpg/noext", "2026:03:01 10:00:06"),  # no extension: the dot is in a folder name
        _row("/p/readme", "2026:03:01 10:00:07"),
    ])
    with app.test_client() as c:
        yield c, dict(zip("abcdefgh", ids))


def _paths(client, **query):
    html = text(client.get("/", query_string=query))
    return sorted(re.findall(r'aria-label="([^"]+)"[^>]*>\s*<img', html) or re.findall(r'class="card"[^>]*aria-label="([^"]+)"', html))


def _count(client, **query):
    return len(ids_in(text(client.get("/", query_string=query))))


def test_the_format_filter_matches_the_extension_whatever_its_case(formats):
    client, _ = formats
    assert _count(client, format="arw") == 2  # d.ARW and e.arw
    assert _count(client, format="ARW") == 2
    assert _count(client, format=".arw") == 2
    assert _count(client, format="png") == 1


def test_jpg_jpeg_are_one_format(formats):
    client, ids = formats
    for spelling in ("jpg", "jpeg", "JPG"):
        assert set(ids_in(text(client.get("/", query_string={"format": spelling})))) == {ids["a"], ids["b"], ids["c"]}


def test_a_dot_in_a_folder_name_is_not_an_extension(formats):
    client, ids = formats
    assert ids["g"] not in ids_in(text(client.get("/", query_string={"format": "jpg"})))
    assert ids["g"] not in ids_in(text(client.get("/", query_string={"format": "noext"})))


def test_a_format_that_is_not_letters_and_digits_is_ignored(formats):
    client, _ = formats
    total = _count(client)
    for odd in ("a%", "%", "../x", "jpg;--", "a b", "x" * 40):
        assert _count(client, format=odd) == total  # no filter, and nothing an attacker typed reaches SQL as a pattern


def test_the_format_options_are_the_catalog_s_formats_most_used_first(formats):
    client, _ = formats
    html = text(client.get("/"))
    options = re.findall(r'<option value="([a-z0-9]+)" [^>]*>[A-Z0-9]+</option>', html.split('name="format"')[1].split("</select>")[0])
    assert options == ["jpg", "arw", "png"]  # jpg x3, arw x2, png x1; "noext" and "readme" are not formats


def test_the_chosen_format_is_selected_and_has_a_pill_to_take_it_off(formats):
    client, _ = formats
    html = text(client.get("/", query_string={"format": "arw"}))
    assert '<option value="arw" selected>ARW</option>' in html
    assert "Formato ARW" in html  # the tests run in Italian
    pill_link = re.search(r'class="active-tag">\s*Formato ARW\s*<a href="([^"]*)"', html).group(1)
    assert "format=arw" not in pill_link  # following it takes the filter off


def test_the_format_adds_to_the_other_filters(formats):
    client, ids = formats
    assert set(ids_in(text(client.get("/", query_string={"format": "arw", "camera": "ILCE-6000"})))) == {ids["d"]}


def test_the_csv_export_and_the_selection_follow_the_format(formats):
    client, ids = formats
    csv_text = text(client.get("/export.csv", query_string={"format": "png"}))
    assert csv_text.count("\n") == 2 and "f.png" in csv_text  # the header and one photo
    html = text(client.get("/remove-selected", query_string={"scope": "all", "filter_qs": "format=png"}))
    assert "Rimuovere 1 foto" in html and f"/thumb/{ids['f']}.jpg" in html  # only the png


def test_the_format_filter_works_on_the_folders_page_too(formats):
    client, _ = formats
    assert client.get("/folders", query_string={"format": "arw"}).status_code == 200


def _format_options(client):
    html = text(client.get("/"))
    return re.findall(r'<option value="([a-z0-9]+)"', html.split('name="format"')[1].split("</select>")[0])


def test_the_formats_follow_the_catalog_at_once_with_no_waiting(tmp_path):
    """The list is cached, but a write (a scan, a removal, a renamed file) shows on the next page."""
    app, ids = _app(tmp_path, [_row("/p/a.jpg"), _row("/p/b.png", "2026:03:01 10:00:01")])
    with app.test_client() as c:
        assert _format_options(c) == ["jpg", "png"]
        conn = db.connect(tmp_path / "catalog.db")
        db.insert_image(conn, _row("/p/c.HEIF", "2026:03:01 10:00:02"))  # a scan added one (heif is heic)
        conn.close()
        assert sorted(_format_options(c)) == ["heic", "jpg", "png"]
        conn = db.connect(tmp_path / "catalog.db")
        conn.execute("DELETE FROM images WHERE id = ?", (ids[1],))  # the only png is removed
        conn.commit()
        conn.close()
        assert sorted(_format_options(c)) == ["heic", "jpg"]
        conn = db.connect(tmp_path / "catalog.db")
        conn.execute("UPDATE images SET path = '/p/a.tiff' WHERE id = ?", (ids[0],))  # a move that changes the extension
        conn.commit()
        conn.close()
        assert sorted(_format_options(c)) == ["heic", "tif"]


def test_a_catalog_that_cannot_be_read_is_not_cached():
    assert viewer._catalog_stamp("/no/such/catalog.db") is None


# ---- previous and next -----------------------------------------------------------------------------


@pytest.fixture
def photos(tmp_path, monkeypatch):
    """Twelve photos made to be awkward: the same second twice over, the same added_at, photos with no
    date, added in no particular order."""
    monkeypatch.setattr(config, "DEFAULT_PAGE_SIZE", 5)
    rows = [
        _row("/p/01.jpg", "2026:03:05 09:00:00", added="2026-04-01"),
        _row("/p/02.jpg", "2026:03:05 09:00:00", added="2026-04-01"),  # ties with 01 on both keys: id decides
        _row("/p/03.jpg", "2026:03:05 09:00:00", added="2026-04-02"),
        _row("/p/04.jpg", "2026:01:01 12:00:00", added="x"),
        _row("/p/05.jpg", None, added="2026-04-03"),
        _row("/p/06.jpg", "2026:12:24 08:00:00", added="x"),
        _row("/p/07.jpg", None, added="2026-04-03"),  # undated, ties with 05 on added_at
        _row("/p/08.jpg", "2026:03:05 09:00:01", added="2026-04-01"),
        _row("/p/09.jpg", None, added="2026-04-09"),
        _row("/p/10.jpg", "2026:03:05 09:00:00", added="2026-04-01"),
        _row("/p/11.jpg", "2025:07:07 07:07:07", added="2026-04-01", camera="ILCE-6000"),
        _row("/p/12.jpg", "2026:03:05 09:00:00", added="2026-03-30", camera="ILCE-6000"),
    ]
    app, ids = _app(tmp_path, rows)
    with app.test_client() as c:
        yield c, ids


def _grid_order(client, **query):
    """Every photo of the grid in the order it shows them, over all its pages."""
    out, page, last = [], 1, None
    while True:
        got = ids_in(text(client.get("/", query_string={**query, "page": page})))
        if not got or got == last:  # past the end the grid shows the last page again
            return out
        out += got
        last, page = got, page + 1


def _detail(client, image_id, back=""):
    return text(client.get(f"/image/{image_id}", query_string={"back": back} if back else {}))


def _link(html, rel):
    m = re.search(rf'rel="{rel}"[^>]*href="/image/(\d+)\?back=([^"]*)"', html)
    return (int(m.group(1)), unquote(m.group(2).replace("&amp;", "&"))) if m else (None, None)


def test_next_walks_the_grid_from_the_first_photo_to_the_last(photos):
    client, ids = photos
    order = _grid_order(client)
    assert sorted(order) == sorted(ids)  # the grid shows every photo once
    walked, current, back = [order[0]], order[0], ""
    while True:
        nxt, nback = _link(_detail(client, current, back), "next")
        if nxt is None:
            break
        walked.append(nxt)
        current, back = nxt, nback
    assert walked == order


def test_previous_walks_it_backwards(photos):
    client, _ = photos
    order = _grid_order(client)
    walked, current, back = [order[-1]], order[-1], ""
    while True:
        prv, pback = _link(_detail(client, current, back), "prev")
        if prv is None:
            break
        walked.append(prv)
        current, back = prv, pback
    assert walked == order[::-1]


def test_the_ends_have_no_link_and_say_so(photos):
    client, _ = photos
    order = _grid_order(client)
    first, last = _detail(client, order[0]), _detail(client, order[-1])
    assert 'rel="prev"' not in first and 'rel="next"' in first
    assert 'rel="next"' not in last and 'rel="prev"' in last
    assert 'aria-disabled="true"' in first and 'aria-disabled="true"' in last


def test_the_place_is_shown_and_matches_the_grid(photos):
    client, _ = photos
    order = _grid_order(client)
    for index in (0, 4, 5, 11):
        assert f"{index + 1} di 12" in _detail(client, order[index])


def test_back_to_the_grid_lands_on_the_page_that_holds_the_photo(photos):
    client, _ = photos
    order = _grid_order(client)
    for index in range(len(order)):
        html = _detail(client, order[index])
        href = re.search(r'class="back" href="/\??([^"]*)"', html).group(1).replace("&amp;", "&")
        page = dict(parse_qsl(href)).get("page", "1")
        assert int(page) == index // config.DEFAULT_PAGE_SIZE + 1, (index, href)
        # and that page really contains the photo
        assert order[index] in ids_in(text(client.get("/?" + href)))


def test_the_neighbours_keep_the_filters_the_grid_had(photos):
    client, ids = photos
    order = _grid_order(client, camera="ILCE-6000")
    assert len(order) == 2
    html = _detail(client, order[0], back="camera=ILCE-6000")
    nxt, nback = _link(html, "next")
    assert nxt == order[1] and "camera=ILCE-6000" in nback
    assert _link(_detail(client, order[1], back=nback), "next") == (None, None)
    assert "1 di 2" in html


def test_a_photo_the_filters_leave_out_still_gets_neighbours_but_no_place(photos):
    client, ids = photos
    full = _grid_order(client)
    inside = set(_grid_order(client, camera="ILCE-6000"))
    outsider = full[5]  # a photo in the middle of the grid; the filter leaves it out
    assert outsider not in inside
    html = _detail(client, outsider, back="camera=ILCE-6000")
    assert " di " not in html.split('class="photo-nav"')[1].split("</nav>")[0]  # no place: it is not in the results
    # its neighbours are the ones of the filtered photos that surround it in the grid's order
    before = [i for i in full[:5] if i in inside]
    after = [i for i in full[6:] if i in inside]
    assert _link(html, "prev")[0] == (before[-1] if before else None)
    assert _link(html, "next")[0] == (after[0] if after else None)


def test_an_unknown_photo_is_still_a_404(photos):
    client, _ = photos
    assert client.get("/image/99999").status_code == 404


def test_the_grid_order_needs_no_sort_even_with_the_last_key(photos, tmp_path):
    conn = db.connect(tmp_path / "catalog.db")
    plan = " ".join(r[3] for r in conn.execute(f"EXPLAIN QUERY PLAN SELECT id, path FROM images ORDER BY {viewer.GRID_ORDER} LIMIT 60"))
    plan += " ".join(r[3] for r in conn.execute(
        "EXPLAIN QUERY PLAN SELECT id FROM images ORDER BY exif_datetime_original ASC, added_at ASC, id DESC LIMIT 1"))
    conn.close()
    assert "TEMP B-TREE" not in plan.upper()


def test_the_arrow_key_script_is_served_and_loaded_by_the_detail_page(photos):
    client, _ = photos
    html = _detail(client, _grid_order(client)[0])
    assert "photo_nav.js" in html and 'aria-keyshortcuts="ArrowRight"' in html
    js = text(client.get("/static/photo_nav.js"))
    assert "ArrowLeft" in js and "ArrowRight" in js
    assert "input, textarea, select" in js  # keys in a field are left alone


# ---- from the bursts page ----------------------------------------------------------------------------


def test_the_shots_of_a_burst_step_through_the_burst_only(tmp_path):
    app, ids = _app(tmp_path, [
        _row("/p/a1.jpg", "2026:03:01 10:00:00", burst=7),
        _row("/p/a2.jpg", "2026:03:01 10:00:01", burst=7),
        _row("/p/a3.jpg", "2026:03:01 10:00:02", burst=7),
        _row("/p/z.jpg", "2026:03:01 10:30:00"),
    ])
    with app.test_client() as c:
        page = text(c.get("/bursts"))
        links = re.findall(r'href="/image/(\d+)\?back=burst%3D7"', page)
        assert len(links) == 3
        # the newest shot first (the grid's order), then back in time, and no photo outside the burst
        start = ids_in(text(c.get("/", query_string={"burst": "7"})))
        assert start == [ids[2], ids[1], ids[0]]
        html, seen = _detail(c, start[0], back="burst=7"), [start[0]]
        while _link(html, "next")[0]:
            nxt, nback = _link(html, "next")
            seen.append(nxt)
            html = _detail(c, nxt, back=nback)
        assert seen == start
        assert ids[3] not in seen
