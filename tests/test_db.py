from pathlib import Path

from photocatalog import db


def test_insert_and_get_image(tmp_path: Path):
    conn = db.connect(tmp_path / "catalog.db")
    image_id = db.insert_image(
        conn,
        {
            "path": "/photos/a.jpg",
            "file_hash": "abc123",
            "file_size": 1000,
            "mtime": 123.0,
            "added_at": "2026-01-01T00:00:00",
            "updated_at": "2026-01-01T00:00:00",
        },
    )

    row = db.get_image(conn, image_id)
    assert row["path"] == "/photos/a.jpg"

    by_path = db.get_image_by_path(conn, "/photos/a.jpg")
    assert by_path["id"] == image_id

    by_hash = db.get_image_by_hash(conn, "abc123")
    assert by_hash["id"] == image_id


def test_tags_roundtrip(tmp_path: Path):
    conn = db.connect(tmp_path / "catalog.db")
    image_id = db.insert_image(
        conn,
        {
            "path": "/photos/b.jpg",
            "file_hash": "def456",
            "file_size": 1000,
            "mtime": 123.0,
            "added_at": "2026-01-01T00:00:00",
            "updated_at": "2026-01-01T00:00:00",
        },
    )

    db.set_tags(conn, image_id, ["beach", "sunset", "beach"])
    tags = db.get_tags_for_image(conn, image_id)
    assert tags == ["beach", "sunset"]

    db.set_tags(conn, image_id, ["mountain"])
    tags = db.get_tags_for_image(conn, image_id)
    assert tags == ["mountain"]


def test_stats(tmp_path: Path):
    conn = db.connect(tmp_path / "catalog.db")
    image_id = db.insert_image(
        conn,
        {
            "path": "/photos/c.jpg",
            "file_hash": "ghi789",
            "file_size": 1000,
            "mtime": 123.0,
            "added_at": "2026-01-01T00:00:00",
            "updated_at": "2026-01-01T00:00:00",
            "tags_status": "done",
        },
    )
    db.set_tags(conn, image_id, ["beach"])

    data = db.stats(conn)
    assert data["total_images"] == 1
    assert data["by_status"] == {"done": 1}
    assert data["top_tags"] == [("beach", 1)]


def test_record_tagging_event_and_model_speed_stats(tmp_path: Path):
    conn = db.connect(tmp_path / "catalog.db")

    db.record_tagging_event(conn, "qwen3-vl:8b", 4.0, True, "2026-01-01T00:00:00")
    db.record_tagging_event(conn, "qwen3-vl:8b", 6.0, True, "2026-01-01T00:00:01")
    db.record_tagging_event(conn, "qwen3-vl:8b", 1.0, False, "2026-01-01T00:00:02")
    db.record_tagging_event(conn, "llava:7b", 2.0, True, "2026-01-01T00:00:03")

    stats = db.model_speed_stats(conn)
    by_model = {row["model"]: row for row in stats}

    assert by_model["qwen3-vl:8b"]["n"] == 3
    assert by_model["qwen3-vl:8b"]["successes"] == 2
    # average is over successful events only: (4.0 + 6.0) / 2 = 5.0
    assert by_model["qwen3-vl:8b"]["avg_seconds"] == 5.0

    assert by_model["llava:7b"]["n"] == 1
    assert by_model["llava:7b"]["successes"] == 1
    assert by_model["llava:7b"]["avg_seconds"] == 2.0


def test_model_speed_stats_with_only_failures_has_no_average(tmp_path: Path):
    conn = db.connect(tmp_path / "catalog.db")
    db.record_tagging_event(conn, "broken-model", 0.5, False, "2026-01-01T00:00:00")

    stats = db.model_speed_stats(conn)
    assert stats[0]["model"] == "broken-model"
    assert stats[0]["avg_seconds"] is None


def test_stats_includes_empty_model_stats_when_no_events(tmp_path: Path):
    conn = db.connect(tmp_path / "catalog.db")
    data = db.stats(conn)
    assert data["model_stats"] == []


def test_delete_image(tmp_path: Path):
    conn = db.connect(tmp_path / "catalog.db")
    image_id = db.insert_image(
        conn,
        {
            "path": "/photos/d.jpg",
            "file_hash": "jkl000",
            "file_size": 1000,
            "mtime": 123.0,
            "added_at": "2026-01-01T00:00:00",
            "updated_at": "2026-01-01T00:00:00",
        },
    )
    db.delete_image(conn, image_id)
    assert db.get_image(conn, image_id) is None


def test_connect_adds_and_backfills_orientation_on_an_old_catalog(tmp_path):
    import json
    import sqlite3

    path = tmp_path / "old.db"
    old = sqlite3.connect(path)  # a catalog written before the orientation column existed
    old_schema = db.SCHEMA.replace("    orientation             TEXT,\n", "")
    assert "orientation" not in old_schema
    old.executescript(old_schema)
    rows = [
        ("/vertical.arw", 6000, 4000, json.dumps({"0th": {"Orientation": 8}})),
        ("/wide.arw", 6000, 4000, json.dumps({"0th": {"Orientation": 1}})),
        ("/noexif.png", 800, 1200, None),
        ("/nosize.png", None, None, None),
    ]
    for i, (p, w, h, exif) in enumerate(rows):
        old.execute(
            "INSERT INTO images (path, file_hash, file_size, mtime, width, height, added_at, updated_at, exif_json) "
            "VALUES (?, ?, 1, 1.0, ?, ?, 'x', 'x', ?)", (p, str(i), w, h, exif),
        )
    old.commit()
    old.close()

    conn = db.connect(path)
    got = dict(conn.execute("SELECT path, orientation FROM images").fetchall())
    assert got == {
        "/vertical.arw": "portrait", "/wide.arw": "landscape", "/noexif.png": "portrait", "/nosize.png": None,
    }

    conn.execute("UPDATE images SET orientation = 'square' WHERE path = '/wide.arw'")
    conn.commit()
    conn.close()
    again = db.connect(path)  # must not recompute or fail on a second open
    assert again.execute("SELECT orientation FROM images WHERE path = '/wide.arw'").fetchone()[0] == "square"


def test_connect_adds_the_inferred_date_columns_to_an_old_catalog(tmp_path):
    import sqlite3

    path = tmp_path / "old.db"
    old = sqlite3.connect(path)  # a catalog written before date_inferred / date_source existed
    old_schema = (
        db.SCHEMA.replace("    date_inferred           TEXT,\n", "").replace("    date_source             TEXT,\n", "")
    )
    old.executescript(old_schema)
    old_columns = {row[1] for row in old.execute("PRAGMA table_info(images)")}
    assert not {"date_inferred", "date_source"} & old_columns
    old.execute(
        "INSERT INTO images (path, file_hash, file_size, mtime, added_at, updated_at) "
        "VALUES ('/a.jpg', 'h', 1, 1.0, 'x', 'x')"
    )
    old.commit()
    old.close()

    conn = db.connect(path)
    row = conn.execute("SELECT date_inferred, date_source FROM images").fetchone()
    assert (row["date_inferred"], row["date_source"]) == (None, None)  # present, empty: nothing guessed yet
    conn.close()
    db.connect(path).close()  # a second open must not try to add them again
