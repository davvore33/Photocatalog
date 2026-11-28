from pathlib import Path

import pytest
from PIL import Image

from photocatalog import cli, config, db, profile, scanner


def _photo(path: Path, shade=10) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (16, 16), (shade, shade, shade)).save(path, "JPEG")
    return path


@pytest.fixture
def library(tmp_path):
    root = tmp_path / "lib"
    for i, rel in enumerate(["a.jpg", "trip/b.jpg", "@eaDir/thumb.jpg", "Exports/web/c.jpg",
                             "Exports/print/d.jpg", "trip/draft.tmp.jpg", "TRIP2/e.jpg"]):
        _photo(root / rel, shade=i * 10)
    return root


def _names(root, exclude):
    return [p.relative_to(root).as_posix() for p in scanner.iter_image_files(root, exclude=exclude)]


@pytest.mark.parametrize("relative, patterns, expected", [
    ("@eaDir/x.jpg", ["@eaDir"], True),
    ("trip/@eaDir/x.jpg", ["@eaDir"], True),            # a name matches at any depth
    ("trip/x.jpg", ["@eaDir"], False),
    ("trip/x.TMP", ["*.tmp"], True),                     # ignoring case
    ("Exports/web/c.jpg", ["Exports/web"], True),        # a path covers everything below it
    ("Exports/print/d.jpg", ["Exports/web"], False),
    ("other/Exports/web/c.jpg", ["Exports/web"], False), # a path is from the scanned folder, not any depth
    ("Exports/web/c.jpg", ["exports/*"], True),
    ("a/b.jpg", ["a\\b.jpg"], True),                     # backslashes are accepted
    ("a/b.jpg", [], False),
    ("a/b.jpg", ["", "/"], False),                       # empty patterns match nothing
])
def test_is_excluded(relative, patterns, expected):
    assert scanner.is_excluded(relative, patterns) is expected


def test_excluded_folders_and_files_are_left_out_of_the_walk(library):
    # (compared sorted: Windows orders paths ignoring case)
    assert sorted(_names(library, [])) == sorted(["@eaDir/thumb.jpg", "Exports/print/d.jpg", "Exports/web/c.jpg",
                                                  "TRIP2/e.jpg", "a.jpg", "trip/b.jpg", "trip/draft.tmp.jpg"])
    assert sorted(_names(library, ["@eaDir", "Exports", "*.tmp.jpg"])) == ["TRIP2/e.jpg", "a.jpg", "trip/b.jpg"]


def test_an_excluded_folder_is_not_even_entered(library, monkeypatch):
    import os

    entered = []
    real_walk = os.walk
    monkeypatch.setattr(scanner.os, "walk", lambda top, *a, **k: _spy(real_walk(top, *a, **k), entered))
    list(scanner.iter_image_files(library, exclude=["@eaDir", "Exports"]))
    assert not any("@eaDir" in d or "Exports" in d for d in entered)


def _spy(walk, entered):
    for current, dirs, names in walk:
        entered.append(current)
        yield current, dirs, names


def test_the_profile_patterns_are_the_default_and_the_scan_uses_them(library, tmp_path):
    conn = db.connect(tmp_path / "c.db")
    config.SCAN_EXCLUDE = ["@eaDir", "Exports"]
    summary = scanner.ScanSummary()
    scanner.scan_stage_a(conn, library, summary)
    assert summary.scanned == 4 and summary.added == 4
    paths = [r["path"] for r in conn.execute("SELECT path FROM images")]
    assert not any("@eaDir" in p or "Exports" in p for p in paths)


def test_a_scan_that_excludes_nothing_still_finds_everything(library, tmp_path):
    conn = db.connect(tmp_path / "c.db")
    summary = scanner.ScanSummary()
    scanner.scan_stage_a(conn, library, summary)
    assert summary.added == 7


def test_prune_removes_what_the_patterns_now_leave_out(library, tmp_path):
    conn = db.connect(tmp_path / "c.db")
    scanner.scan_stage_a(conn, library, scanner.ScanSummary())
    assert scanner.prune(conn, folder=library, exclude=["Exports"], dry_run=True)
    assert conn.execute("SELECT COUNT(*) FROM images").fetchone()[0] == 7  # a dry run deletes nothing
    removed = scanner.prune(conn, folder=library, exclude=["Exports"])
    assert sorted(Path(p).name for p in removed) == ["c.jpg", "d.jpg"]
    assert conn.execute("SELECT COUNT(*) FROM images").fetchone()[0] == 5
    assert all(Path(p).exists() for p in (library / "Exports/web/c.jpg",))  # the files themselves are untouched


def test_prune_without_a_folder_never_applies_patterns(library, tmp_path):
    conn = db.connect(tmp_path / "c.db")
    scanner.scan_stage_a(conn, library, scanner.ScanSummary())
    config.SCAN_EXCLUDE = ["lib"]  # would match every path's own folder name
    assert scanner.prune(conn) == []


def test_cli_exclude_adds_to_the_profile_and_prune_backs_up_first(library, tmp_path, capsys):
    dbp = tmp_path / "c.db"
    assert cli.main(["scan", str(library), "--db", str(dbp), "--no-tag"]) == 0
    config.SCAN_EXCLUDE = ["@eaDir"]
    assert cli.main(["scan", str(library), "--db", str(dbp), "--no-tag", "--exclude", "Exports", "--prune"]) == 0
    out = capsys.readouterr().out
    assert "backed up" in out and "Pruned 3" in out
    assert list(tmp_path.glob("c.db.bak-*"))
    conn = db.connect(dbp)
    assert conn.execute("SELECT COUNT(*) FROM images").fetchone()[0] == 4


def test_scan_prune_with_nothing_to_remove_makes_no_backup(library, tmp_path, capsys):
    dbp = tmp_path / "c.db"
    assert cli.main(["scan", str(library), "--db", str(dbp), "--no-tag", "--prune"]) == 0
    assert not list(tmp_path.glob("c.db.bak-*"))


def test_the_profile_reads_and_validates_the_exclusions(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[scan]\nexclude = ["@eaDir", "Exports/web"]', encoding="utf-8")
    profile.apply(profile.load(path))
    assert config.SCAN_EXCLUDE == ["@eaDir", "Exports/web"]
    for text, message in [('[scan]\nexclude = [""]', "empty pattern"), ('[scan]\nexclude = [1]', "only text"),
                          ('[scan]\nexclud = []', "unknown setting")]:
        path.write_text(text, encoding="utf-8")
        with pytest.raises(profile.ProfileError, match=message):
            profile.load(path)
