import csv
import io
from pathlib import Path

import pytest

from photocatalog import db
from photocatalog.viewer.app import create_app


@pytest.fixture
def client(tmp_path: Path):
    db_path = tmp_path / "catalog.db"
    conn = db.connect(db_path)

    def make_image(name, taken, camera="Sony A7", orientation="landscape"):
        return db.insert_image(
            conn,
            {
                "path": f"/photos/{name}.jpg",
                "file_hash": name,
                "file_size": 100,
                "mtime": 1.0,
                "added_at": "2026-01-01T00:00:00",
                "updated_at": "2026-01-01T00:00:00",
                "tags_status": "done",
                "exif_datetime_original": taken,
                "exif_camera_model": camera,
                "orientation": orientation,
            },
        )

    ids = {
        "mar5_a": make_image("mar5_a", "2024:03:05 10:00:00"),
        "mar5_b": make_image("mar5_b", "2024:03:05 18:00:00", orientation="portrait"),
        "mar20": make_image("mar20", "2024:03:20 09:00:00", camera="Canon R6"),
        "nov2": make_image("nov2", "2024:11:02 12:00:00"),
        "jul23": make_image("jul23", "2023:07:14 08:00:00", camera="Canon R6"),
        "bad_month": make_image("bad_month", "2021:13:01 00:00:00"),
        "no_exif_date": make_image("no_exif_date", None),
        "garbage_date": make_image("garbage_date", "abcd:ef:gh 00:00:00"),
    }
    conn.close()

    app = create_app(db_path)
    app.config["TESTING"] = True
    with app.test_client() as c:
        c.image_ids = ids
        yield c


def _html(client, url, **kwargs):
    resp = client.get(url, **kwargs)
    assert resp.status_code == 200
    return resp.get_data(as_text=True)


def _before(html, first, second):
    return 0 <= html.index(first) < html.index(second)


def test_top_level_lists_years_newest_first_with_counts(client):
    html = _html(client, "/folders")
    assert _before(html, "/folders?at=2024", "/folders?at=2023")
    assert "4 foto" in html  # 2024
    assert "1 foto" in html  # 2023


def test_top_level_counts_every_photo_exactly_once(client):
    # 4 in 2024 + 1 in 2023 + 1 in 2021 + 2 undated
    assert "8 immagini" in _html(client, "/folders")


def test_year_lists_months_newest_first(client):
    html = _html(client, "/folders?at=2024")
    assert "Novembre" in html and "Marzo" in html
    assert _before(html, "Novembre", "Marzo")
    assert "at=2024-03" in html
    assert "3 foto" in html  # March


def test_month_lists_days_that_open_the_grid_for_that_day(client):
    html = _html(client, "/folders?at=2024-03")
    assert "5 marzo 2024" in html and "20 marzo 2024" in html
    assert _before(html, "20 marzo 2024", "5 marzo 2024")
    # A day is a leaf: it links to the grid filtered on that day, not to another folder level
    assert "from=2024-03-05" in html and "to=2024-03-05" in html
    assert "at=2024-03-05" not in html


def test_breadcrumb_links_back_up_the_tree(client):
    html = _html(client, "/folders?at=2024-03")
    crumbs = html.split('<nav class="crumbs"')[1].split("</nav>")[0]
    assert ">Cartelle</a>" in crumbs
    assert ">2024</a>" in crumbs
    assert '<span class="current" aria-current="page">Marzo 2024</span>' in crumbs


def test_camera_filter_limits_folders_and_counts_and_is_carried_in_links(client):
    html = _html(client, "/folders?at=2024-03&camera=Canon+R6")
    assert "20 marzo 2024" in html
    assert "5 marzo 2024" not in html
    assert "camera=Canon+R6" in html

    years = _html(client, "/folders?camera=Canon+R6")
    assert "1 foto" in years
    assert "4 foto" not in years


def test_orientation_filter_applies_to_folders(client):
    html = _html(client, "/folders?at=2024-03&orientation=portrait")
    assert "5 marzo 2024" in html
    assert "20 marzo 2024" not in html


def _folder_cards(html: str) -> str:
    """Only the folder grid: the date panel on the left lists "Senza data" on every page."""
    return html.split('class="folder-grid"')[1]


def test_undated_photos_form_a_folder_only_at_the_top_level(client):
    top = _folder_cards(_html(client, "/folders"))
    assert "Senza data" in top
    assert "2 foto" in top
    assert "nodate=1" in top

    assert "Senza data" not in _folder_cards(_html(client, "/folders?at=2024"))


def test_undated_folder_opens_the_grid_with_only_those_photos(client):
    html = _html(client, "/?nodate=1")
    ids = client.image_ids
    assert f"/image/{ids['no_exif_date']}" in html
    assert f"/image/{ids['garbage_date']}" in html
    for name in ("mar5_a", "mar20", "nov2", "jul23", "bad_month"):
        assert f"/image/{ids[name]}" not in html
    assert "Senza data" in html  # the removable pill


def test_nodate_filter_also_applies_to_the_csv_export(client):
    resp = client.get("/export.csv?nodate=1")
    rows = list(csv.DictReader(io.StringIO(resp.get_data(as_text=True))))
    assert sorted(r["path"] for r in rows) == ["/photos/garbage_date.jpg", "/photos/no_exif_date.jpg"]


def test_folders_ignore_the_grid_nodate_filter(client):
    # Coming from the "no date" grid, the folders page must still show the dated folders
    html = _html(client, "/folders?nodate=1")
    assert "/folders?at=2024" in html


@pytest.mark.parametrize("bad", ["garbage", "2024-3", "2024-03-05", "24", "2024-03-05 10", ""])
def test_invalid_folder_falls_back_to_the_top_level(client, bad):
    html = _html(client, "/folders", query_string={"at": bad})
    assert "/folders?at=2024" in html  # the year folders


def test_malformed_month_in_exif_does_not_break_the_page(client):
    html = _html(client, "/folders?at=2021")
    assert "13" in html


def test_empty_result_says_so(client):
    html = _html(client, "/folders?q=no-such-tag-anywhere")
    assert "Nessuna foto corrisponde ai filtri." in html


def test_english_interface(client):
    client.set_cookie("lang", "en")
    assert "March" in _html(client, "/folders?at=2024")
    assert "March 5, 2024" in _html(client, "/folders?at=2024-03")
    assert "No date" in _html(client, "/folders")


def test_filter_bar_keeps_the_open_folder_when_filters_change(client):
    html = _html(client, "/folders?at=2024-03")
    assert 'name="at" value="2024-03"' in html


def test_grid_links_to_folders_with_the_current_filters(client):
    html = _html(client, "/?camera=Canon+R6")
    assert 'href="/folders?' in html
    assert "camera=Canon+R6" in html


def test_header_has_a_folders_link(client):
    assert 'href="/folders"' in _html(client, "/")
