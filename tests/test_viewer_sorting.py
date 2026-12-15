"""Sorting the grid: the sort options, the previous/next photo that follows them, and the indexes."""

import csv
import io
import json
import os
import re
import sys

import pytest

from photocatalog import config, db
from photocatalog.viewer import app as viewer
from photocatalog.viewer.app import create_app

from test_viewer_navigation import _detail, _grid_order, _link, ids_in, text

# path, date taken, added to the catalog, size: made to be awkward (ties on every key, undated
# photos, a Windows path, the same file name in two folders, names that differ only in case)
PHOTOS = [
    ("/pics/b/IMG_0003.jpg", "2026:05:01 10:00:00", "2026-06-01", 300),
    ("/pics/a/img_0001.JPG", "2026:05:01 10:00:00", "2026-06-01", 300),  # ties with the first on date, added and size
    ("/pics/a/IMG_0002.jpg", "2026:04:01 10:00:00", "2026-06-02", 100),
    ("C:\\pics\\win\\Zed.jpg", "2026:06:30 18:00:00", "2026-05-01", 900),
    ("/pics/z/aaa.png", None, "2026-06-05", 50),
    ("/pics/z/BBB.png", None, "2026-06-05", 50),  # ties with the one before: undated, added, size
    ("/pics/c/ccc.arw", "2025:12:31 23:59:59", "2026-06-03", 2000),
    ("/pics/c/ddd.arw", "2025:12:31 23:59:59", "2026-06-04", 2000),
    ("/pics/d/same.jpg", "2026:01:01 00:00:00", "2026-06-06", 10),
    ("/pics/e/same.jpg", "2026:01:02 00:00:00", "2026-06-06", 10),  # the same name in another folder
    ("/pics/f/mmm.jpg", None, "2026-06-07", 700),
    ("/pics/f/nnn.jpg", "2026:03:03 03:03:03", "2026-06-08", 900),
]


def _row(path, time, added, size):
    return {
        "path": path, "file_hash": path, "file_size": size, "mtime": 1.0, "added_at": added, "updated_at": "x",
        "tags_status": "done", "exif_camera_model": "ILCE-7M3", "exif_datetime_original": time,
        "exif_json": json.dumps({}),
    }


def _name(path):
    return re.split(r"[\\/]", path)[-1].lower()


def _expected(sort, rows):
    """The ids of `rows` in the order a sort option promises (ids are 1-based, in insertion order)."""
    items = [(i + 1, *r) for i, r in enumerate(rows)]  # (id, path, time, added, size)
    if sort == "date-desc":  # undated last; then added newest first; then id
        # sorted() is stable, also with reverse=True: within a tie of (date, added) the ids stay ascending
        out = sorted((x for x in items if x[2]), key=lambda x: x[0])
        out = sorted(out, key=lambda x: (x[2], x[3]), reverse=True)
        undated = sorted((x for x in items if not x[2]), key=lambda x: x[0])
        undated = sorted(undated, key=lambda x: x[3], reverse=True)
        return [x[0] for x in out + undated]
    if sort == "date-asc":  # undated last; id ascending in a tie
        out = sorted((x for x in items if x[2]), key=lambda x: (x[2], x[3], x[0]))
        undated = sorted((x for x in items if not x[2]), key=lambda x: (x[3], x[0]))
        return [x[0] for x in out + undated]
    criterion, direction = sort.split("-")
    key = {
        "name": lambda x: (_name(x[1]), x[1], x[0]),
        "size": lambda x: (x[4], x[0]),
        "added": lambda x: (x[3], x[0]),
    }[criterion]
    return [x[0] for x in sorted(items, key=key, reverse=direction == "desc")]


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DEFAULT_PAGE_SIZE", 5)
    conn = db.connect(tmp_path / "catalog.db")
    ids = [db.insert_image(conn, _row(*p)) for p in PHOTOS]
    db.set_tags(conn, ids[0], ["beach"])
    db.set_tags(conn, ids[1], ["beach"])
    conn.close()
    assert ids == list(range(1, len(PHOTOS) + 1))
    app = create_app(tmp_path / "catalog.db")
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c, tmp_path / "catalog.db"


# ---- the order of the grid -----------------------------------------------------------------------------


@pytest.mark.parametrize("sort", viewer.SORT_OPTIONS)
def test_each_sort_orders_the_grid_as_it_promises(catalog, sort):
    client, _ = catalog
    assert _grid_order(client, sort=sort) == _expected(sort, PHOTOS)


def test_no_sort_is_the_order_the_grid_always_had(catalog):
    client, _ = catalog
    assert _grid_order(client) == _grid_order(client, sort="date-desc") == _expected("date-desc", PHOTOS)


@pytest.mark.parametrize("odd", ["", "name", "name-sideways", "DATE-ASC", "date-asc;--", "x" * 50])
def test_a_sort_that_is_not_an_option_is_the_default(catalog, odd):
    client, _ = catalog
    assert _grid_order(client, sort=odd) == _expected("date-desc", PHOTOS)


def test_the_name_sort_ignores_the_folder_the_case_and_the_separator(catalog):
    client, _ = catalog
    names = [_name(PHOTOS[i - 1][0]) for i in _grid_order(client, sort="name-asc")]
    assert names == sorted(names)
    assert names[0] == "aaa.png" and names[-1] == "zed.jpg"  # the Windows path is sorted by "Zed.jpg"
    assert names.count("same.jpg") == 2  # two folders, one name: neither is lost


def test_undated_photos_are_last_whichever_way_the_date_goes(catalog):
    client, _ = catalog
    undated = {i + 1 for i, p in enumerate(PHOTOS) if p[1] is None}
    for sort in ("date-desc", "date-asc"):
        assert set(_grid_order(client, sort=sort)[-len(undated):]) == undated


# ---- the control --------------------------------------------------------------------------------------


def test_the_filters_panel_offers_every_sort_and_marks_the_chosen_one(catalog):
    client, _ = catalog
    html = text(client.get("/", query_string={"sort": "size-asc"}))
    panel = html.split('name="sort"')[1].split("</select>")[0]
    # the default (date, newest first) is sent as nothing: it is not written into addresses
    assert re.findall(r'<option value="([a-z-]*)"', panel) == ["", *viewer.SORT_OPTIONS[1:]]
    assert '<option value="size-asc" selected>Dimensione, dalla più piccola</option>' in panel
    assert panel.count(" selected") == 1
    assert '<option value="" selected>Data di scatto, dalla più recente</option>' in text(client.get("/")).split('name="sort"')[1]


def test_the_sort_control_is_in_english_too(catalog):
    client, _ = catalog
    client.set_cookie("lang", "en")
    html = text(client.get("/", query_string={"sort": "name-desc"}))
    assert "File name, Z–A" in html and "Sort by" in html


def test_the_sort_travels_through_the_pages_and_the_filter_pills(catalog):
    client, _ = catalog
    html = text(client.get("/", query_string={"sort": "name-asc"}))
    next_page = re.search(r'<a href="([^"]*page=2[^"]*)"', html).group(1)
    assert "sort=name-asc" in next_page
    pill = text(client.get("/", query_string={"sort": "name-asc", "tags": "beach"}))
    remove = re.search(r'class="active-tag">\s*beach\s*<a href="([^"]*)"', pill).group(1)
    assert "sort=name-asc" in remove and "tags=" not in remove  # takes the tag off, keeps the sort


def test_the_default_sort_is_not_written_into_addresses(catalog):
    client, _ = catalog
    html = text(client.get("/", query_string={"sort": "date-desc"}))
    next_page = re.search(r'<a href="([^"]*page=2[^"]*)"', html).group(1)
    assert "date-desc" not in next_page and "sort=&" in next_page + "&"  # empty, like the other unset filters


def test_a_sort_is_not_a_filter(catalog):
    client, _ = catalog
    # the removal page warns that "all results" is the whole catalog only when no filter is set:
    # a sort does not narrow anything
    html = text(client.get("/remove-selected", query_string={"scope": "all", "filter_qs": "sort=name-asc"}))
    assert "tutto il catalogo" in html.lower()
    html = text(client.get("/remove-selected", query_string={"scope": "all", "filter_qs": "sort=name-asc&format=png"}))
    assert "tutto il catalogo" not in html.lower()


def test_the_csv_export_follows_the_sort(catalog):
    client, _ = catalog
    for sort in ("name-desc", "size-asc", "date-asc"):
        rows = list(csv.reader(io.StringIO(text(client.get("/export.csv", query_string={"sort": sort})))))[1:]
        want = [PHOTOS[i - 1][0] for i in _expected(sort, PHOTOS)]
        assert [r[1] for r in rows] == want, sort  # column 2 is the path


# ---- previous and next follow the sort ---------------------------------------------------------------------


@pytest.mark.parametrize("sort", viewer.SORT_OPTIONS)
def test_next_and_previous_walk_the_grid_in_every_sort(catalog, sort):
    client, _ = catalog
    order = _grid_order(client, sort=sort)
    back = f"sort={sort}"
    forward, current, qs = [order[0]], order[0], back
    while True:
        nxt, qs_next = _link(_detail(client, current, qs), "next")
        if nxt is None:
            break
        forward.append(nxt)
        current, qs = nxt, qs_next
    assert forward == order
    backward, current, qs = [order[-1]], order[-1], back
    while True:
        prv, qs_prev = _link(_detail(client, current, qs), "prev")
        if prv is None:
            break
        backward.append(prv)
        current, qs = prv, qs_prev
    assert backward == order[::-1]


@pytest.mark.parametrize("sort", viewer.SORT_OPTIONS)
def test_the_place_and_the_back_page_follow_the_sort(catalog, sort):
    client, _ = catalog
    order = _grid_order(client, sort=sort)
    for index, image_id in enumerate(order):
        html = _detail(client, image_id, back=f"sort={sort}")
        assert f"{index + 1} di {len(order)}" in html
        href = re.search(r'class="back" href="/\?([^"]*)"', html).group(1).replace("&amp;", "&")
        page = int(dict(p.split("=") for p in href.split("&")).get("page", "1"))
        assert page == index // config.DEFAULT_PAGE_SIZE + 1
        assert image_id in ids_in(text(client.get("/?" + href)))
        assert f"sort={sort}" in href or sort == "date-desc"  # "back to the catalog" keeps the sort


def test_a_sort_and_a_filter_together(catalog):
    client, _ = catalog
    order = _grid_order(client, sort="size-desc", format="jpg")
    jpgs = [i for i in _expected("size-desc", PHOTOS) if PHOTOS[i - 1][0].lower().endswith((".jpg", ".jpeg"))]
    assert order == jpgs
    walked, current, qs = [order[0]], order[0], "sort=size-desc&format=jpg"
    while True:
        nxt, qs_next = _link(_detail(client, current, qs), "next")
        if nxt is None:
            break
        walked.append(nxt)
        current, qs = nxt, qs_next
    assert walked == order


# ---- no sort in the database ------------------------------------------------------------------------------


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("sort", viewer.SORT_OPTIONS)
def test_every_sort_is_served_by_an_index(catalog, sort, reverse):
    """The grid must not sort 50,000 rows to show 60: each order, and its exact reverse (the
    previous photo), is an index scan."""
    _, path = catalog
    order = viewer._order_by(sort)[1 if reverse else 0]
    conn = db.connect(path)
    plan = " ".join(r[3] for r in conn.execute(f"EXPLAIN QUERY PLAN SELECT id, path FROM images ORDER BY {order} LIMIT 60"))
    conn.close()
    assert "TEMP B-TREE" not in plan.upper(), (sort, reverse, plan)


def test_the_indexes_are_added_to_a_catalog_made_before_them(tmp_path):
    conn = db.connect(tmp_path / "catalog.db")
    for name in ("idx_images_sort_asc", "idx_images_name", "idx_images_size", "idx_images_added"):
        conn.execute(f"DROP INDEX {name}")
    conn.commit()
    conn.close()
    conn = db.connect(tmp_path / "catalog.db")
    have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    conn.close()
    assert {"idx_images_sort_asc", "idx_images_name", "idx_images_size", "idx_images_added"} <= have


def test_the_name_expression_in_the_index_is_the_one_the_sort_uses():
    assert db.NAME_SORT_EXPR in viewer._order_by("name-asc")[0]
    assert db.NAME_SORT_EXPR in db.LATE_INDEXES


def test_the_default_option_sends_no_sort_so_apply_does_not_write_one(catalog):
    client, _ = catalog
    html = text(client.get("/", query_string={"sort": "name-asc"}))
    options = html.split('name="sort"')[1].split("</select>")[0]
    assert re.search(r'<option value="" [^>]*>Data di scatto, dalla più recente', options)
    assert f'value="{viewer.DEFAULT_SORT}"' not in options  # no option carries the default's name


def test_the_folders_page_has_no_sort_control_but_keeps_a_chosen_sort(catalog):
    client, _ = catalog
    html = text(client.get("/folders"))
    assert 'name="sort"' not in html and "Ordina per" not in html
    html = text(client.get("/folders", query_string={"sort": "size-desc"}))
    assert '<input type="hidden" name="sort" value="size-desc">' in html and "Ordina per" not in html


def test_a_catalog_that_cannot_get_its_indexes_still_opens(tmp_path, monkeypatch, caplog):
    path = tmp_path / "catalog.db"
    db.connect(path).close()
    monkeypatch.setattr(db, "LATE_INDEXES", "CREATE INDEX idx_x ON no_such_table(a);")
    with caplog.at_level("WARNING", logger="photocatalog.db"):
        conn = db.connect(path)  # must not raise
    assert conn.execute("SELECT COUNT(*) FROM images").fetchone()[0] == 0
    conn.close()
    assert "could not create the catalog's indexes" in caplog.text


@pytest.mark.skipif(sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0), reason="needs a read-only file the user cannot write")
def test_a_read_only_catalog_made_before_the_indexes_still_opens(tmp_path):
    path = tmp_path / "catalog.db"
    conn = db.connect(path)
    for name in ("idx_images_sort_asc", "idx_images_name", "idx_images_size", "idx_images_added"):
        conn.execute(f"DROP INDEX {name}")
    conn.commit()
    conn.close()
    path.chmod(0o444)
    try:
        conn = db.connect(path)
        assert conn.execute("SELECT COUNT(*) FROM images").fetchone()[0] == 0
        conn.close()
    finally:
        path.chmod(0o644)
