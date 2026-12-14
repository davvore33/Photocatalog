import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from photocatalog import cli, config, profile, providers, vision


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_changing_files_is_off_unless_the_profile_turns_it_on(tmp_path):
    assert config.FILES_ALLOW_CHANGES is False
    profile.apply(profile.load(_write(tmp_path, "[files]\nallow_changes = true")))
    assert config.FILES_ALLOW_CHANGES is True


def test_a_missing_profile_is_an_empty_one(tmp_path):
    assert profile.load(tmp_path / "nothing.toml") == {}


def test_the_profile_overrides_defaults_and_leaves_the_rest(tmp_path):
    path = _write(tmp_path, """
language = "en"
page_size = 24

[tagging]
model = "llava:13b"
ollama_url = "http://nas.local:11434/api/chat"
timeout_seconds = 90
language = "Italian"

[tags.aliases]
"street lamp" = "lamp"

[dates]
sources = ["filename"]
filename_patterns = ['(\\d{4})(\\d{2})(\\d{2})_IMG']

[dates.cameras]
"Canon M50" = "EOS M50"
""")
    timeout_before = config.VISION_MAX_RETRIES

    profile.load_and_apply(path)

    assert config.UI_LANGUAGE == "en" and config.DEFAULT_PAGE_SIZE == 24
    assert config.DEFAULT_VISION_MODEL == "llava:13b"
    assert config.OLLAMA_URL == "http://nas.local:11434/api/chat"
    assert config.VISION_TIMEOUT_SECONDS == 90 and config.TAG_LANGUAGE == "Italian"
    assert config.TAG_ALIASES == {"street lamp": "lamp"}
    assert config.DATE_SOURCES == ("filename",)
    assert config.DATE_FILENAME_PATTERNS == ["(\\d{4})(\\d{2})(\\d{2})_IMG"]
    assert config.DATE_CAMERAS == {"Canon M50": "EOS M50"}
    assert config.VISION_MAX_RETRIES == timeout_before  # not mentioned, not touched


@pytest.mark.parametrize(
    "text, message",
    [
        ('modell = "x"', "unknown setting 'modell'"),
        ('[tagging]\nmodle = "x"', "unknown setting 'tagging.modle'"),
        ("page_size = 'many'", "'page_size' must be a int"),
        ("page_size = true", "'page_size' must be a int"),
        ('tagging = "llava"', "'tagging' must be a table"),
        ("[tags.aliases]\na = 3", "must contain only text"),
        ('[dates]\nfilename_patterns = ["(a)(b)"]', "exactly three groups"),
        ('[dates]\nfilename_patterns = ["(a"]', "not a valid pattern"),
        ("language = ", "not valid TOML"),
        ("page_size = 0", "'page_size' must be at least 1"),
        ("[tagging]\ntimeout_seconds = 0", "must be at least 1"),
        ('language = "fr"', "'language' is 'fr'"),
        ("[dates]\nsources = []", "'dates.sources' is empty"),
        ('[tags.aliases]\n"a,b" = "c"', "a tag name is"),
        ('[files]\nallow_changes = "yes"', "'files.allow_changes' must be true or false"),
        ("[files]\nallow_changes = 1", "must be true or false"),
        ("[files]\nallow = true", "unknown setting 'files.allow'"),
    ],
)
def test_a_bad_profile_is_refused_with_a_message_naming_the_problem(tmp_path, text, message):
    path = _write(tmp_path, text)
    with pytest.raises(profile.ProfileError, match=message) as err:
        profile.load(path)
    assert str(path) in str(err.value)


def test_a_data_dir_in_the_profile_moves_every_derived_path(tmp_path):
    path = _write(tmp_path, f'data_dir = "{(tmp_path / "mine").as_posix()}"')
    profile.load_and_apply(path)
    assert config.DEFAULT_DB_PATH == tmp_path / "mine" / "catalog.db"
    assert config.THUMBNAILS_DIR == tmp_path / "mine" / "thumbnails"
    assert config.LOG_FILE == tmp_path / "mine" / "logs" / "photocatalog.log"


def test_the_environment_wins_over_the_profile_for_the_data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv(config.DATA_DIR_ENV, str(tmp_path / "env"))
    before = config.DATA_DIR
    profile.load_and_apply(_write(tmp_path, f'data_dir = "{(tmp_path / "mine").as_posix()}"'))
    assert config.DATA_DIR == before


def test_an_existing_legacy_folder_is_kept_and_a_new_user_gets_the_standard_one(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    assert config.default_data_dir() == config.standard_data_dir()
    (tmp_path / ".photocatalog").mkdir()
    assert config.default_data_dir() == tmp_path / ".photocatalog"


@pytest.mark.parametrize(
    "platform, expected_data, expected_config",
    [
        ("darwin", "Library/Application Support/Photocatalog", "Library/Application Support/Photocatalog"),
        ("linux", ".local/share/photocatalog", ".config/photocatalog"),
        ("win32", "AppData/Local/Photocatalog", "AppData/Roaming/Photocatalog"),
    ],
)
def test_standard_folders_follow_each_operating_system(tmp_path, monkeypatch, platform, expected_data, expected_config):
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    for var in ("XDG_DATA_HOME", "XDG_CONFIG_HOME", "LOCALAPPDATA", "APPDATA"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(sys, "platform", platform)
    assert config.standard_data_dir() == tmp_path / expected_data
    assert config.standard_config_dir() == tmp_path / expected_config


def test_xdg_and_windows_variables_are_honoured(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    assert config.standard_data_dir() == tmp_path / "data" / "photocatalog"
    assert config.standard_config_dir() == tmp_path / "cfg" / "photocatalog"
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    assert config.standard_data_dir() == tmp_path / "local" / "Photocatalog"


def test_the_profile_path_can_be_overridden_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv(config.PROFILE_ENV, str(tmp_path / "elsewhere.toml"))
    assert config.profile_path() == tmp_path / "elsewhere.toml"


def test_the_cli_refuses_a_broken_profile_before_doing_anything(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(config.PROFILE_ENV, str(_write(tmp_path, 'modell = "x"')))
    assert cli.main(["stats"]) == 2
    assert "unknown setting 'modell'" in capsys.readouterr().err


def test_the_profile_model_is_the_cli_default_and_the_one_sent_to_ollama(tmp_path, monkeypatch):
    monkeypatch.setenv(config.PROFILE_ENV, str(_write(tmp_path, '[tagging]\nmodel = "llava:13b"')))
    profile.load_and_apply()
    # --model has no default of its own: the scan resolves it, and a profile's model is never swapped
    assert cli.build_parser().parse_args(["scan", str(tmp_path)]).model is None
    assert providers.default_model([{"name": "gemma3:4b", "vision": True}]) == "llava:13b"

    sent = {}

    def fake_post(url, json, timeout):
        sent.update(json=json)

        class Reply:
            status_code = 200

            def raise_for_status(self):
                pass

            def json(self):
                return {"message": {"content": '{"tags": ["a"]}'}}

        return Reply()

    photo = tmp_path / "p.jpg"
    from PIL import Image

    Image.new("RGB", (40, 40)).save(photo)
    with patch("photocatalog.vision.requests.post", side_effect=fake_post):
        vision.generate_tags(photo)  # no model given: the profile's is used
    assert sent["json"]["model"] == "llava:13b"


def test_paths_command_prints_where_things_live(tmp_path, capsys):
    assert cli.main(["paths"]) == 0
    out = capsys.readouterr().out
    assert str(config.DEFAULT_DB_PATH) in out and "settings file:" in out and "not created" in out


def test_the_example_profile_is_valid_and_carries_the_authors_setup():
    example = Path(__file__).parent.parent / "examples" / "profile-author.toml"
    loaded = profile.load(example)
    assert loaded["tagging"]["model"] == "qwen3-vl:8b-instruct"
    assert loaded["tags"]["aliases"]["demonstration"] == "protest"
    assert len(loaded["tags"]["aliases"]) == 14  # what CURATED_ALIASES held


def test_the_default_prompt_is_unchanged_and_other_languages_are_asked_for(monkeypatch):
    assert vision.build_prompt() == vision.PROMPT  # behaviour-preserving for English
    monkeypatch.setattr(config, "TAG_LANGUAGE", "Italian")
    assert vision.build_prompt() == vision.PROMPT + " Write the tags in Italian."


def test_a_profile_prompt_replaces_the_built_in_one(monkeypatch):
    monkeypatch.setattr(config, "PROMPT_OVERRIDE", 'Return {"tags": [...]} for this photo.')
    monkeypatch.setattr(config, "TAG_LANGUAGE", "Italian")
    assert vision.build_prompt() == 'Return {"tags": [...]} for this photo.'


def test_a_profile_filename_pattern_dates_photos_named_the_users_way(monkeypatch):
    from photocatalog import dates

    assert dates.date_from_filename("shoot-2021-03-15-final.jpg") == "2021:03:15"  # built in
    assert dates.date_from_filename("IMG_15032021.jpg") is None  # day-first digits: not built in
    # the groups of a profile pattern are year, month, day, in that order
    monkeypatch.setattr(config, "DATE_FILENAME_PATTERNS", [r"IMG_(\d{4})(\d\d)(\d\d)x"])
    assert dates.date_from_filename("IMG_20210315x.jpg") == "2021:03:15"
    assert dates.date_from_filename("shoot-2021-03-15-final.jpg") == "2021:03:15"  # built in still works


def test_unknown_date_sources_in_a_profile_are_refused(tmp_path):
    path = _write(tmp_path, '[dates]\nsources = ["filename", "psychic"]')
    with pytest.raises(profile.ProfileError, match="'psychic'"):
        profile.load(path)


def test_profile_cameras_and_sources_feed_dates_infer(tmp_path, monkeypatch):
    monkeypatch.setenv(config.PROFILE_ENV, str(_write(tmp_path, '[dates]\nsources = ["filename"]\n[dates.cameras]\n"Canon M50" = "EOS M50"')))
    profile.load_and_apply()
    parser = cli.build_parser()
    args = parser.parse_args(["dates", "infer"])
    assert args.sources == ["filename"]
    seen = {}

    def fake_plan(conn, **kwargs):
        seen.update(kwargs)
        raise SystemExit

    from photocatalog import db

    db.connect(tmp_path / "c.db").close()
    with patch("photocatalog.dates.plan_inference", side_effect=fake_plan), pytest.raises(SystemExit):
        cli.main(["dates", "infer", "--db", str(tmp_path / "c.db"), "--camera", "Sony A6400=ILCE-6400"])
    assert seen["cameras"] == {"Canon M50": "EOS M50", "Sony A6400": "ILCE-6400"}


def test_a_filename_pattern_with_an_optional_group_skips_partial_matches(monkeypatch):
    from photocatalog import dates

    monkeypatch.setattr(config, "DATE_FILENAME_PATTERNS", [r"IMG_(\d{4})(\d\d)?(\d\d)?"])
    assert dates.date_from_filename("IMG_2020.jpg") is None  # no month/day: no crash, no guess
    assert dates.date_from_filename("IMG_20210315.jpg") == "2021:03:15"


def test_profile_aliases_are_stored_the_way_tags_are(tmp_path):
    path = _write(tmp_path, '[tags.aliases]\n"Street  Lamp" = "Lamp"')
    profile.apply(profile.load(path))
    assert config.TAG_ALIASES == {"street lamp": "lamp"}


def test_an_empty_tag_language_counts_as_english_everywhere(monkeypatch):
    from photocatalog import tags

    monkeypatch.setattr(config, "TAG_LANGUAGE", "")
    assert vision.build_prompt() == vision.PROMPT
    assert tags._english_tags()


def test_a_catalog_from_a_newer_version_is_a_clean_error_not_a_traceback(tmp_path, capsys):
    import sqlite3

    from photocatalog import db

    path = tmp_path / "future.db"
    db.connect(path).close()
    raw = sqlite3.connect(path)
    raw.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION + 1}")
    raw.commit()
    raw.close()
    assert cli.main(["stats", "--db", str(path)]) == 2
    assert "Update Photocatalog" in capsys.readouterr().err
