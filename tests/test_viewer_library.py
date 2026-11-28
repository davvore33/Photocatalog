"""The Library layout: the date tree on the left, the tag search on the right."""
import re
from pathlib import Path

import pytest

from photocatalog import db
from photocatalog.viewer.app import create_app


@pytest.fixture
def client(tmp_path: Path):
    conn = db.connect(tmp_path / "catalog.db")

    def make(name, taken, tags=(), camera="Sony A7"):
        image_id = db.insert_image(conn, {
            "path": f"/photos/{name}.jpg", "file_hash": name, "file_size": 100, "mtime": 1.0,
            "added_at": "2026-01-01T00:00:00", "updated_at": "2026-01-01T00:00:00",
            "tags_status": "done", "exif_datetime_original": taken, "exif_camera_model": camera,
        })
        db.set_tags(conn, image_id, list(tags))

    make("a", "2024:03:05 10:00:00", ["beach", "sunset"])
    make("b", "2024:03:05 18:00:00", ["beach"])
    make("c", "2024:03:20 09:00:00", ["beach", "boat"], camera="Canon R6")
    make("d", "2024:11:02 12:00:00", ["mountain"])
    make("e", "2023:07:14 08:00:00", ["bear"])
    make("f", None, ["beach"])
    conn.close()
    app = create_app(tmp_path / "catalog.db")
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c


def _tree(client, url="/"):
    """The date panel as [(label, count, href, current)] in order."""
    html = client.get(url).get_data(as_text=True)
    panel = html.split('class="tree"')[1].split("</nav>")[0]
    return [
        (label.strip(), int(count), href, 'aria-current="page"' in attrs)
        for attrs, href, label, count in [
            (m.group(0), m.group(1), m.group(2), m.group(3))
            for m in re.finditer(
                r'<a class="tree-link[^"]*" href="([^"]*)"[^>]*>\s*<span class="tree-label">(.*?)</span>\s*'
                r'<span class="tree-count">(\d+)</span>', panel, re.S)
        ]
    ]


def test_the_tree_lists_every_year_newest_first_with_counts_and_the_undated(client):
    rows = _tree(client)
    assert [(label, count) for label, count, _h, _c in rows] == [
        ("Tutte le foto", 6), ("2024", 4), ("2023", 1), ("Senza data", 1),
    ]
    assert rows[0][3] is True  # nothing filtered: "all photos" is where we are


def test_a_year_links_to_the_grid_for_that_year(client):
    href = _tree(client)[1][2]
    assert "from=2024-01-01" in href and "to=2024-12-31" in href


def test_the_year_being_viewed_opens_into_months_and_the_month_into_days(client):
    rows = _tree(client, "/?from=2024-03-01&to=2024-03-31")
    labels = [(label, count) for label, count, _h, _c in rows]
    assert ("Marzo", 3) in labels and ("Novembre", 1) in labels
    assert ("5 marzo", 2) in labels and ("20 marzo", 1) in labels  # the days of March
    current = [label for label, _c, _h, cur in rows if cur]
    assert current == ["Marzo"]


def test_a_single_day_is_the_current_node(client):
    rows = _tree(client, "/?from=2024-03-05&to=2024-03-05")
    assert [label for label, _c, _h, cur in rows if cur] == ["5 marzo"]


def test_a_closed_year_does_not_list_its_months(client):
    labels = [label for label, *_ in _tree(client)]
    assert "Marzo" not in labels and "Luglio" not in labels


def test_the_tree_counts_follow_the_other_filters_but_not_the_dates(client):
    rows = _tree(client, "/?camera=Sony+A7&from=2024-03-05&to=2024-03-05")
    assert [(label, count) for label, count, _h, _c in rows if label in ("2024", "2023", "Tutte le foto")] == [
        ("Tutte le foto", 5), ("2024", 3), ("2023", 1),  # the camera narrows it, the day does not
    ]


def test_a_tree_link_keeps_the_other_filters(client):
    href = _tree(client, "/?tags=beach")[1][2]
    assert "tags=beach" in href


def test_the_no_date_node_filters_the_grid(client):
    rows = _tree(client)
    assert "nodate=1" in rows[-1][2]


def test_the_folders_page_has_the_tree_too(client):
    assert _tree(client, "/folders")[0][0] == "Tutte le foto"


def test_tag_search_ranks_by_use_and_matches_inside_the_name(client):
    names = [t["name"] for t in client.get("/api/tags").get_json()]
    assert names[0] == "beach"  # four photos
    assert set(names) == {"beach", "sunset", "boat", "mountain", "bear"}

    found = client.get("/api/tags?q=bea").get_json()
    assert [t["name"] for t in found] == ["beach", "bear"]
    assert found[0]["n"] == 4


def test_tag_search_treats_wildcards_as_text(client):
    assert client.get("/api/tags?q=%25").get_json() == []
    assert client.get("/api/tags?q=_").get_json() == []


def test_selected_tags_travel_with_the_filter_form_and_the_page_no_longer_lists_every_tag(client):
    html = client.get("/?tags=beach&tags=boat").get_data(as_text=True)
    assert '<input type="hidden" name="tags" value="beach">' in html
    assert '<input type="hidden" name="tags" value="boat">' in html
    assert 'name="tags" multiple' not in html
    assert ">mountain<" not in html  # a tag nobody picked is fetched by the search, not printed


def test_the_grid_page_has_the_size_slider_and_the_status_bar(client):
    html = client.get("/").get_data(as_text=True)
    assert 'id="cell-size"' in html and 'class="statusbar"' in html
