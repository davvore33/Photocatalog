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

    def make_image(name, taken=None, inferred=None, source=None):
        return db.insert_image(
            conn,
            {
                "path": f"/photos/{name}.jpg", "file_hash": name, "file_size": 100, "mtime": 1.0,
                "added_at": "2026-01-01T00:00:00", "updated_at": "2026-01-01T00:00:00",
                "tags_status": "done", "exif_datetime_original": taken,
                "date_inferred": inferred, "date_source": source,
            },
        )

    ids = {
        "real": make_image("real", "2024:03:05 10:00:00"),
        "guessed": make_image("guessed", None, "2020:06:18", "filename"),
        "twin": make_image("twin", None, "2020:06:18", "twin"),
        # a leftover guess on a photo that has a real date: the real date wins, the guess is ignored
        "stale": make_image("stale", "2024:03:06 10:00:00", "1999:01:01", "twin"),
        "nothing": make_image("nothing", None),
    }
    conn.close()
    app = create_app(db_path)
    app.config["TESTING"] = True
    with app.test_client() as c:
        c.image_ids = ids
        yield c


def _html(client, url):
    resp = client.get(url)
    assert resp.status_code == 200
    return resp.get_data(as_text=True)


def _shown(client, url):
    html = _html(client, url)
    return {name for name, i in client.image_ids.items() if f"/image/{i}" in html}


def test_guessed_dates_file_photos_into_folders(client):
    html = _html(client, "/folders")
    assert "at=2020" in html and "at=2024" in html
    assert "at=1999" not in html  # a stale guess behind a real date is never used
    assert "2 foto" in html  # 2020: the two guessed photos
    assert "5 immagini" in html  # every photo once


def test_only_photos_with_neither_date_nor_guess_are_in_the_no_date_folder(client):
    html = _html(client, "/folders")
    assert "Senza data" in html and "nodate=1" in html
    assert _shown(client, "/?nodate=1") == {"nothing"}


def test_a_guessed_day_opens_the_grid_on_that_day(client):
    html = _html(client, "/folders?at=2020-06")
    assert "18 giugno 2020" in html and "from=2020-06-18" in html
    assert _shown(client, "/?from=2020-06-18&to=2020-06-18") == {"guessed", "twin"}


def test_date_filters_and_calendar_counts_include_guesses(client):
    assert _shown(client, "/?from=2020&to=2020") == {"guessed", "twin"}
    counts = client.get("/api/day-counts").get_json()
    assert counts["2020-06-18"] == 2
    assert "1999-01-01" not in counts


def test_guessed_filter_lists_only_guesses(client):
    assert _shown(client, "/?inferred=1") == {"guessed", "twin"}
    assert "Data dedotta" in _html(client, "/?inferred=1")  # the removable pill


def test_folders_offer_the_guessed_list_with_its_count(client):
    html = _html(client, "/folders")
    assert "con data dedotta (2)" in html and "inferred=1" in html
    scoped = _html(client, "/folders?at=2020-06")
    assert "con data dedotta (2)" in scoped and "from=2020-06" in scoped
    # not offered when the view is already limited to them
    assert "con data dedotta" not in _html(client, "/folders?inferred=1")


def test_detail_page_says_when_the_date_is_a_guess(client):
    html = _html(client, f"/image/{client.image_ids['guessed']}")
    assert "Data dedotta: 2020-06-18" in html and "dal nome del file" in html
    assert "Data dedotta" not in _html(client, f"/image/{client.image_ids['real']}")
    client.set_cookie("lang", "en")
    assert "Guessed date: 2020-06-18" in _html(client, f"/image/{client.image_ids['twin']}")


def _csv_rows(client, url):
    text = client.get(url).get_data().decode("utf-8-sig")  # the export starts with a BOM for Excel
    return list(csv.DictReader(io.StringIO(text)))


def test_csv_export_carries_the_guess_and_its_source(client):
    rows = _csv_rows(client, "/export.csv")
    by_name = {r["filename"]: r for r in rows}
    assert (by_name["guessed.jpg"]["date_inferred"], by_name["guessed.jpg"]["date_source"]) == ("2020:06:18", "filename")
    assert by_name["real.jpg"]["date_inferred"] == ""
    only = _csv_rows(client, "/export.csv?inferred=1")
    assert {r["filename"] for r in only} == {"guessed.jpg", "twin.jpg"}
