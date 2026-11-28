from pathlib import Path

import pytest

from photocatalog import cli, config, db, tags


@pytest.fixture
def conn(tmp_path: Path):
    return db.connect(tmp_path / "catalog.db")


def _catalog(conn, usage: dict[str, int]) -> None:
    """Tags with the given number of images each (every image gets its own tags row set)."""
    next_id = 0
    for name, count in usage.items():
        conn.execute("INSERT INTO tags (name) VALUES (?)", (name,))
        tag_id = conn.execute("SELECT id FROM tags WHERE name = ?", (name,)).fetchone()[0]
        for _ in range(count):
            next_id += 1
            conn.execute(
                "INSERT INTO images (id, path, file_hash, file_size, mtime, added_at, updated_at) "
                "VALUES (?, ?, ?, 1, 1.0, 'x', 'x')", (next_id, f"/{next_id}.jpg", str(next_id)),
            )
            conn.execute("INSERT INTO image_tags (image_id, tag_id) VALUES (?, ?)", (next_id, tag_id))
    conn.commit()


def _vocab(conn) -> dict[str, int]:
    return dict(conn.execute(
        "SELECT t.name, COUNT(it.image_id) FROM tags t LEFT JOIN image_tags it ON it.tag_id = t.id GROUP BY t.id"
    ).fetchall())


@pytest.mark.parametrize("raw, expected", [
    ("  Street_Lamp ", "street lamp"),
    ("banner.", "banner"),
    ("'quoted'", "quoted"),
    ("a   b", "a b"),
    ("café", "café"),
    ("mcdonald's", "mcdonald's"),
    ("t-shirt", "t-shirt"),
    (", so the array. so [", ""),
    ("2024", ""),
    ("x", ""),
    ("{\"tags\": []}", ""),
    ("a" * 41, ""),
])
def test_normalize_name(raw, expected):
    assert tags.normalize_name(raw) == expected


def test_singular_candidates():
    assert tags.singular_candidates("flags") == ["flag"]
    assert tags.singular_candidates("historic buildings") == ["historic building"]
    assert tags.singular_candidates("stories")[0] == "story"
    assert "beanie" in tags.singular_candidates("beanies")  # -ies words whose singular ends in -ie
    assert "cache" in tags.singular_candidates("caches")
    assert "box" in tags.singular_candidates("boxes")
    assert tags.singular_candidates("glasses") == []  # not the plural of glass
    assert tags.singular_candidates("jeans") == []
    for singular in ("bus", "glass", "grass", "crisis", "man", "sky"):
        assert tags.singular_candidates(singular) == []


# The synonym table this project's author used to have hardcoded; now a user setting (see examples/).
AUTHOR_ALIASES = {
    "demonstration": "protest",
    "public demonstration": "protest",
    "street protest": "protest",
    "demonstrators": "protesters",
    "public gathering": "gathering",
    "people gathering": "gathering",
    "city street": "street",
    "urban street": "street",
    "public square": "square",
    "city square": "square",
    "plaza": "square",
    "marching": "march",
    "historical building": "historic building",
    "historical buildings": "historic building",
}


def test_plan_merges_plural_only_when_the_singular_exists(conn):
    _catalog(conn, {"flag": 3, "flags": 5, "protesters": 4, "glass": 2, "glasses": 6, "bus": 1})

    plan = tags.plan_consolidation(conn)

    assert plan.aliases == {"flags": "flag"}  # protesters has no singular; glasses is not glass
    assert plan.reasons == {"flags": "plural"}
    assert plan.delete == []


def test_plan_handles_every_rule_and_chains(conn):
    _catalog(conn, {
        "protest": 10, "demonstration": 8, "demonstrations": 2,       # synonym, then plural of a synonym
        "street_lamp": 1, "street lamp": 4,                           # formatting
        "raised arm": 2, "arm raised": 5,                             # word order: keep the commoner
        "demonstrators": 3, "protesters": 4, "protester": 1,          # synonym -> plural -> singular
        "2024": 1, "bad,tag": 1,                                      # junk
    })

    plan = tags.plan_consolidation(conn, AUTHOR_ALIASES)

    assert plan.delete == ["2024", "bad,tag"]
    assert plan.aliases["demonstration"] == "protest"
    assert plan.aliases["street_lamp"] == "street lamp"
    assert plan.aliases["raised arm"] == "arm raised"
    assert plan.aliases["demonstrators"] == "protester"
    assert plan.aliases["protesters"] == "protester"
    assert plan.reasons["raised arm"] == "word order"
    assert all(target not in plan.aliases for target in plan.aliases.values())  # no chains left
    assert plan.aliases["demonstrations"] == "protest"  # plural of a word that was itself merged
    assert plan.distinct_before == 12
    assert plan.distinct_after == 4  # protest, street lamp, arm raised, protester


def test_apply_merges_images_without_duplicates_and_records_aliases(conn):
    _catalog(conn, {"flag": 2, "flags": 3, "junk,": 1})
    both = conn.execute("SELECT image_id FROM image_tags WHERE tag_id = (SELECT id FROM tags WHERE name='flags') LIMIT 1").fetchone()[0]
    conn.execute("INSERT INTO image_tags (image_id, tag_id) VALUES (?, (SELECT id FROM tags WHERE name='flag'))", (both,))
    conn.commit()

    tags.apply_aliases(conn, {"flags": "flag"}, delete=["junk,"])

    assert _vocab(conn) == {"flag": 5}  # 2 + 3 images, the one holding both counted once
    assert dict(conn.execute("SELECT alias, canonical FROM tag_aliases").fetchall()) == {"flags": "flag"}


def test_apply_renames_when_the_canonical_tag_does_not_exist_yet(conn):
    _catalog(conn, {"street_lamp": 2, "street_lamps": 1})

    tags.apply_aliases(conn, {"street_lamp": "street lamp", "street_lamps": "street lamp"})

    assert _vocab(conn) == {"street lamp": 3}


def test_set_tags_uses_the_existing_vocabulary(conn):
    _catalog(conn, {"banner": 1})
    tags.apply_aliases(conn, {"demonstration": "protest"})
    image_id = conn.execute("SELECT id FROM images").fetchone()[0]

    db.set_tags(conn, image_id, ["Banners", "demonstration", "Street_Lamp", "2024", " ", "glasses"])

    assert db.get_tags_for_image(conn, image_id) == ["banner", "glasses", "protest", "street lamp"]


def test_cli_consolidate_dry_run_changes_nothing_and_apply_backs_up(tmp_path: Path, capsys):
    db_path = tmp_path / "catalog.db"
    conn = db.connect(db_path)
    _catalog(conn, {"flag": 3, "flags": 5})
    conn.close()

    assert cli.main(["tags", "consolidate", "--db", str(db_path)]) == 0
    assert "Dry run" in capsys.readouterr().out
    assert _vocab(db.connect(db_path)) == {"flag": 3, "flags": 5}
    assert not list(tmp_path.glob("*.bak-*"))

    assert cli.main(["tags", "consolidate", "--db", str(db_path), "--apply"]) == 0
    assert _vocab(db.connect(db_path)) == {"flag": 8}
    (backup,) = tmp_path.glob("catalog.db.bak-*")
    assert _vocab(db.connect(backup)) == {"flag": 3, "flags": 5}  # the backup is the untouched original


def test_cli_merge(tmp_path: Path):
    db_path = tmp_path / "catalog.db"
    conn = db.connect(db_path)
    _catalog(conn, {"crowd": 4, "mob": 1, "throng": 2})
    conn.close()

    assert cli.main(["tags", "merge", "mob", "Throng", "--into", "crowd", "--db", str(db_path)]) == 0

    assert _vocab(db.connect(db_path)) == {"crowd": 7}
    assert cli.main(["tags", "merge", "crowd", "--into", "crowd", "--db", str(db_path)]) == 1


def test_no_synonyms_are_merged_unless_the_user_listed_them(conn):
    _catalog(conn, {"protest": 10, "demonstration": 8})
    assert tags.plan_consolidation(conn).aliases == {}
    assert tags.plan_consolidation(conn, {"demonstration": "protest"}).aliases == {"demonstration": "protest"}


def test_the_profile_s_aliases_are_the_default_table(conn, monkeypatch):
    monkeypatch.setattr(config, "TAG_ALIASES", {"demonstration": "protest"})
    _catalog(conn, {"protest": 10, "demonstration": 8})
    assert tags.plan_consolidation(conn).aliases == {"demonstration": "protest"}


def test_english_plural_rules_are_not_applied_to_tags_in_another_language(conn, monkeypatch):
    _catalog(conn, {"flag": 3, "flags": 5})
    assert tags.plan_consolidation(conn).aliases == {"flags": "flag"}
    monkeypatch.setattr(config, "TAG_LANGUAGE", "Italian")
    assert tags.plan_consolidation(conn).aliases == {}
    assert tags.canonical_name(conn, "flags") == "flags"
