"""INV-3: commands that rewrite or delete catalog data in bulk take a backup first."""
import json
from pathlib import Path

import pytest

from photocatalog import cli, db


def _row(path: str, **extra) -> dict:
    return {"path": path, "file_hash": path, "file_size": 1, "mtime": 1.0,
            "added_at": "x", "updated_at": "x", **extra}


def _backups(db_path: Path) -> list[Path]:
    return sorted(db_path.parent.glob(f"{db_path.name}.bak-*"))


@pytest.fixture
def catalog(tmp_path: Path) -> Path:
    path = tmp_path / "catalog.db"
    with db.open_db(path) as conn:
        db.insert_image(conn, _row(str(tmp_path / "present.jpg")))
        db.insert_image(conn, _row(str(tmp_path / "gone.jpg")))
    (tmp_path / "present.jpg").write_bytes(b"x")
    return path


def test_prune_backs_up_before_deleting(catalog, capsys):
    assert cli.main(["prune", "--db", str(catalog), "--yes"]) == 0

    (backup,) = _backups(catalog)
    assert str(backup) in capsys.readouterr().out
    with db.open_db(catalog) as conn:
        assert conn.execute("SELECT COUNT(*) FROM images").fetchone()[0] == 1
    with db.open_db(backup) as conn:  # the copy still has what was removed
        assert conn.execute("SELECT COUNT(*) FROM images").fetchone()[0] == 2


def test_prune_without_confirmation_changes_nothing_and_makes_no_backup(catalog, monkeypatch):
    monkeypatch.setattr("builtins.input", lambda _prompt: "n")

    assert cli.main(["prune", "--db", str(catalog)]) == 0

    assert not _backups(catalog)
    with db.open_db(catalog) as conn:
        assert conn.execute("SELECT COUNT(*) FROM images").fetchone()[0] == 2


def test_prune_with_nothing_missing_makes_no_backup(tmp_path):
    path = tmp_path / "catalog.db"
    with db.open_db(path) as conn:
        db.insert_image(conn, _row(str(tmp_path / "a.jpg")))
    (tmp_path / "a.jpg").write_bytes(b"x")

    assert cli.main(["prune", "--db", str(path), "--yes"]) == 0
    assert not _backups(path)


def test_compact_backs_up_the_original_exif(tmp_path):
    path = tmp_path / "catalog.db"
    with db.open_db(path) as conn:
        db.insert_image(conn, _row("/p.jpg", exif_json=json.dumps({"Exif": {"MakerNote": "A" * 1000}})))

    assert cli.main(["compact", "--db", str(path)]) == 0

    (backup,) = _backups(path)
    with db.open_db(path) as conn:
        assert "MakerNote" not in conn.execute("SELECT exif_json FROM images").fetchone()[0]
    with db.open_db(backup) as conn:  # slimming is irreversible, so the copy keeps the full EXIF
        assert "MakerNote" in conn.execute("SELECT exif_json FROM images").fetchone()[0]


def test_compact_on_a_missing_catalog_creates_nothing(tmp_path, capsys):
    path = tmp_path / "nope.db"
    assert cli.main(["compact", "--db", str(path)]) == 1
    assert not path.exists() and not _backups(path)
