from pathlib import Path

import pytest

from photocatalog import cli, db


@pytest.fixture
def catalog_path(tmp_path: Path) -> Path:
    path = tmp_path / "catalog.db"
    conn = db.connect(path)
    for i, (name, taken) in enumerate(
        [("a.jpg", "2024:03:05 10:00:00"), ("20200618_trip.jpg", None), ("IMG_0001.jpg", None)]
    ):
        db.insert_image(
            conn,
            {
                "path": f"/photos/{name}", "file_hash": str(i), "file_size": 1, "mtime": 1.0,
                "added_at": "x", "updated_at": "x", "exif_datetime_original": taken,
            },
        )
    conn.close()
    return path


def _inferred(path: Path):
    conn = db.connect(path)
    try:
        return {r["path"]: (r["date_inferred"], r["date_source"]) for r in conn.execute("SELECT * FROM images")}
    finally:
        conn.close()


def test_infer_is_a_dry_run_by_default(catalog_path, capsys):
    assert cli.main(["dates", "infer", "--db", str(catalog_path)]) == 0
    out = capsys.readouterr().out
    assert "Guessed: 1" in out and "still without a date: 1" in out
    assert "Dry run" in out
    assert all(v == (None, None) for v in _inferred(catalog_path).values())
    assert not list(catalog_path.parent.glob("*.bak-*"))


def test_infer_apply_stores_the_guess_after_a_backup(catalog_path, capsys):
    assert cli.main(["dates", "infer", "--db", str(catalog_path), "--apply"]) == 0
    assert _inferred(catalog_path)["/photos/20200618_trip.jpg"] == ("2020:06:18", "filename")
    assert _inferred(catalog_path)["/photos/a.jpg"] == (None, None)  # real EXIF: nothing to guess
    assert len(list(catalog_path.parent.glob("*.bak-*"))) == 1


def test_clear_forgets_guesses_only(catalog_path, capsys):
    cli.main(["dates", "infer", "--db", str(catalog_path), "--apply"])
    assert cli.main(["dates", "clear", "--db", str(catalog_path)]) == 0
    assert all(v == (None, None) for v in _inferred(catalog_path).values())
    conn = db.connect(catalog_path)
    assert conn.execute("SELECT exif_datetime_original FROM images WHERE path = '/photos/a.jpg'").fetchone()[0]
    conn.close()


def test_originals_folder_must_exist(catalog_path, tmp_path, capsys):
    code = cli.main(["dates", "infer", "--db", str(catalog_path), "--originals", str(tmp_path / "nope")])
    assert code == 1
    assert "not a folder" in capsys.readouterr().err


def test_missing_catalog_is_an_error(tmp_path, capsys):
    assert cli.main(["dates", "infer", "--db", str(tmp_path / "none.db")]) == 1
