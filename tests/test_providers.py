from pathlib import Path
from unittest.mock import Mock, patch

import keyring
import pytest
import requests
from keyring.backend import KeyringBackend
from keyring.backends import fail
from PIL import Image

from photocatalog import cli, config, keystore, profile, providers, vision

URL = "https://api.example.com/v1"


class MemoryKeyring(KeyringBackend):
    priority = 1

    def __init__(self):
        self.items = {}

    def get_password(self, service, username):
        return self.items.get((service, username))

    def set_password(self, service, username, password):
        self.items[(service, username)] = password

    def delete_password(self, service, username):
        del self.items[(service, username)]


@pytest.fixture(autouse=True)
def _keyring(monkeypatch):
    monkeypatch.delenv(keystore.KEY_ENV, raising=False)
    previous = keyring.get_keyring()
    backend = MemoryKeyring()
    keyring.set_keyring(backend)
    yield backend
    keyring.set_keyring(previous)


@pytest.fixture(autouse=True)
def _no_retry_sleep():
    with patch("photocatalog.vision.time.sleep"):
        yield


@pytest.fixture
def photo(tmp_path: Path) -> Path:
    path = tmp_path / "p.jpg"
    Image.new("RGB", (20, 20), (10, 20, 30)).save(path, "JPEG")
    return path


def _reply(status=200, content='{"tags": ["a"]}', text=""):
    resp = Mock(status_code=status, text=text)
    resp.json.return_value = {"choices": [{"message": {"content": content}}]}
    if status >= 400:
        resp.raise_for_status.side_effect = requests.HTTPError(f"{status} error")
    return resp


def _use_openai(monkeypatch, structured="json_schema"):
    monkeypatch.setattr(config, "PROVIDER_KIND", "openai")
    monkeypatch.setattr(config, "PROVIDER_URL", URL)
    monkeypatch.setattr(config, "PROVIDER_STRUCTURED", structured)


# --- the wire format -----------------------------------------------------------


def test_openai_request_carries_the_photo_the_prompt_and_the_key(photo):
    provider = providers.OpenAIProvider(URL, "sk-secret")
    with patch("photocatalog.providers.requests.post", return_value=_reply()) as post:
        tags, _ = vision.generate_tags(photo, model="gpt-x", provider=provider)
    assert tags == ["a"]
    assert post.call_args.args[0] == URL + "/chat/completions"
    assert post.call_args.kwargs["headers"] == {"Authorization": "Bearer sk-secret"}
    payload = post.call_args.kwargs["json"]
    assert payload["model"] == "gpt-x"
    text, image = payload["messages"][0]["content"]
    assert text == {"type": "text", "text": vision.build_prompt()}
    assert image["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert payload["response_format"]["json_schema"]["strict"] is True
    assert payload["response_format"]["json_schema"]["schema"]["additionalProperties"] is False


def test_nothing_but_the_picture_and_the_prompt_is_sent(photo):
    provider = providers.OpenAIProvider(URL, None)
    with patch("photocatalog.providers.requests.post", return_value=_reply()) as post:
        vision.generate_tags(photo, provider=provider)
    sent = repr(post.call_args.kwargs)
    assert str(photo) not in sent and photo.name not in sent
    assert post.call_args.kwargs["headers"] == {}  # no key, no header


@pytest.mark.parametrize("mode, expected", [("json_object", {"type": "json_object"}), ("none", None)])
def test_structured_output_can_be_relaxed_for_servers_that_lack_it(photo, mode, expected):
    provider = providers.OpenAIProvider(URL, None, structured=mode)
    with patch("photocatalog.providers.requests.post", return_value=_reply()) as post:
        vision.generate_tags(photo, provider=provider)
    assert post.call_args.kwargs["json"].get("response_format") == expected


def test_a_full_endpoint_url_is_taken_as_it_is():
    assert providers.OpenAIProvider(URL + "/chat/completions/").url == URL + "/chat/completions"


@pytest.mark.parametrize("status", [401, 403])
def test_a_refused_key_stops_the_run_without_retrying_or_echoing_it(photo, status):
    provider = providers.OpenAIProvider(URL, "sk-secret")
    with patch("photocatalog.providers.requests.post", return_value=_reply(status)) as post:
        with pytest.raises(vision.VisionUnavailable) as err:
            vision.generate_tags(photo, provider=provider)
    assert post.call_count == 1 and "sk-secret" not in str(err.value)


def test_an_unknown_endpoint_or_model_stops_the_run(photo):
    with patch("photocatalog.providers.requests.post", return_value=_reply(404)):
        with pytest.raises(vision.VisionUnavailable, match="404"):
            vision.generate_tags(photo, model="nope", provider=providers.OpenAIProvider(URL))


def test_a_server_without_structured_output_says_how_to_fix_it(photo):
    reply = _reply(400, text="unsupported parameter: response_format")
    with patch("photocatalog.providers.requests.post", return_value=reply):
        with pytest.raises(vision.VisionUnavailable, match="structured_output"):
            vision.generate_tags(photo, provider=providers.OpenAIProvider(URL))


def test_rate_limits_and_server_errors_are_retried_then_belong_to_the_image(photo):
    with patch("photocatalog.providers.requests.post", return_value=_reply(429)) as post:
        with pytest.raises(vision.VisionError) as err:
            vision.generate_tags(photo, provider=providers.OpenAIProvider(URL))
    assert not isinstance(err.value, vision.VisionUnavailable)
    assert post.call_count == config.VISION_MAX_RETRIES + 1


def test_an_unreachable_server_is_unavailable(photo):
    with patch("photocatalog.providers.requests.post", side_effect=requests.ConnectionError("down")):
        with pytest.raises(vision.VisionUnavailable, match=URL):
            vision.generate_tags(photo, provider=providers.OpenAIProvider(URL))


def test_an_empty_reply_is_a_per_image_error(photo):
    with patch("photocatalog.providers.requests.post", return_value=_reply(content=None)):
        with pytest.raises(vision.VisionError):
            vision.generate_tags(photo, provider=providers.OpenAIProvider(URL))


# --- consent and selection -----------------------------------------------------


def test_ollama_needs_no_consent_and_is_the_default():
    assert isinstance(providers.default_provider(), providers.OllamaProvider)


def test_a_remote_provider_is_refused_until_the_user_has_agreed(monkeypatch):
    _use_openai(monkeypatch)
    with pytest.raises(vision.VisionUnavailable, match="provider setup"):
        providers.default_provider()
    providers.record_consent("openai", URL)
    assert isinstance(providers.default_provider(), providers.OpenAIProvider)


def test_consent_is_for_one_endpoint_only(monkeypatch):
    _use_openai(monkeypatch)
    providers.record_consent("openai", URL)
    monkeypatch.setattr(config, "PROVIDER_URL", "https://other.example.com/v1")
    with pytest.raises(vision.VisionUnavailable):
        providers.default_provider()


def test_the_provider_gets_the_key_stored_for_its_endpoint(monkeypatch, _keyring):
    _use_openai(monkeypatch)
    providers.record_consent("openai", URL)
    keystore.set_key(URL, "sk-stored")
    assert providers.default_provider().api_key == "sk-stored"
    monkeypatch.setenv(keystore.KEY_ENV, "sk-env")
    assert providers.default_provider().api_key == "sk-stored"  # what was stored for this address wins
    _keyring.items.clear()
    assert providers.default_provider().api_key == "sk-env"


def test_the_disclosure_says_what_is_and_is_not_sent():
    text = providers.disclosure(URL)
    assert URL in text and "EXIF" in text and "GPS" in text and "file's name" in text


# --- the key store -------------------------------------------------------------


def test_without_a_keyring_storing_a_key_is_refused_not_written_somewhere_else(tmp_path):
    keyring.set_keyring(fail.Keyring())
    with pytest.raises(keystore.KeyStoreUnavailable, match=keystore.KEY_ENV):
        keystore.set_key(URL, "sk-secret")
    assert keystore.get(URL) is None  # a keyless server still works
    assert not list(config.DATA_DIR.rglob("*sk-secret*"))


def test_status_never_shows_the_key(_keyring):
    keystore.set_key(URL, "sk-secret")
    assert "sk-secret" not in keystore.where(URL) and "keyring" in keystore.where(URL)


# --- the profile ---------------------------------------------------------------


def _profile(tmp_path, text):
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_a_profile_can_select_an_openai_compatible_provider(tmp_path):
    path = _profile(tmp_path, '[provider]\nkind = "openai"\nbase_url = "https://api.example.com/v1/"\n'
                              'structured_output = "json_object"')
    profile.apply(profile.load(path))
    assert (config.PROVIDER_KIND, config.PROVIDER_URL, config.PROVIDER_STRUCTURED) == (
        "openai", URL, "json_object")


@pytest.mark.parametrize("text, message", [
    ('[provider]\nkind = "gemini"', "'ollama' or 'openai'"),
    ('[provider]\nkind = "openai"', "base_url is needed"),
    ('[provider]\nkind = "openai"\nbase_url = "api.example.com"', "base_url is needed"),
    ('[provider]\nkind = "openai"\nbase_url = "https://x/v1"\nstructured_output = "yaml"', "structured_output"),
    ('[provider]\nbase_url = "https://x/v1"', "Ollama's address"),
])
def test_a_bad_provider_section_is_refused(tmp_path, text, message):
    with pytest.raises(profile.ProfileError, match=message):
        profile.load(_profile(tmp_path, text))


# --- the commands --------------------------------------------------------------


def _configure(monkeypatch):
    _use_openai(monkeypatch)


def test_setup_asks_first_and_stores_nothing_if_declined(monkeypatch, capsys, _keyring):
    _configure(monkeypatch)
    monkeypatch.setattr("builtins.input", lambda prompt="": "no")
    assert cli.main(["provider", "setup"]) == 1
    assert not providers.has_consent("openai", URL) and not _keyring.items


def test_setup_records_consent_and_keeps_the_key_in_the_keyring_only(monkeypatch, capsys, _keyring):
    _configure(monkeypatch)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt="": "yes")
    monkeypatch.setattr("getpass.getpass", lambda prompt="": "sk-secret")
    assert cli.main(["provider", "setup"]) == 0
    out = capsys.readouterr()
    assert providers.has_consent("openai", URL)
    assert _keyring.items == {(keystore.SERVICE, URL): "sk-secret"}
    assert "sk-secret" not in out.out + out.err
    assert not any("sk-secret" in p.read_text(errors="ignore") for p in config.DATA_DIR.rglob("*") if p.is_file())
    assert cli.main(["provider", "status"]) == 0
    status = capsys.readouterr().out
    assert "yes" in status and "keyring" in status and "sk-secret" not in status


def test_setup_without_a_keyring_stores_no_key_and_no_consent(monkeypatch, capsys):
    _configure(monkeypatch)
    keyring.set_keyring(fail.Keyring())
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt="": "yes")
    monkeypatch.setattr("getpass.getpass", lambda prompt="": "sk-secret")
    assert cli.main(["provider", "setup"]) == 1
    assert keystore.KEY_ENV in capsys.readouterr().err
    assert not providers.has_consent("openai", URL)


def test_setup_with_yes_never_prompts_and_says_where_the_key_will_come_from(monkeypatch, capsys):
    _configure(monkeypatch)
    monkeypatch.setenv(keystore.KEY_ENV, "sk-env")
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("getpass.getpass", lambda prompt="": pytest.fail("must not ask"))
    assert cli.main(["provider", "setup", "--yes"]) == 0
    assert providers.has_consent("openai", URL)
    assert "environment variable" in capsys.readouterr().out


def test_setup_interrupted_agrees_to_nothing(monkeypatch, capsys):
    _configure(monkeypatch)
    monkeypatch.setattr("builtins.input", lambda prompt="": (_ for _ in ()).throw(EOFError()))
    assert cli.main(["provider", "setup"]) == 1
    assert not providers.has_consent("openai", URL)


def test_forget_removes_both(monkeypatch, capsys, _keyring):
    _configure(monkeypatch)
    providers.record_consent("openai", URL)
    keystore.set_key(URL, "sk-secret")
    assert cli.main(["provider", "forget"]) == 0
    assert not providers.has_consent("openai", URL) and not _keyring.items


def test_provider_commands_with_ollama_say_there_is_nothing_to_set_up(capsys):
    assert cli.main(["provider", "status"]) == 0
    assert "Ollama" in capsys.readouterr().out
    assert cli.main(["provider", "setup"]) == 1


# --- review follow-ups ---------------------------------------------------------


@pytest.mark.parametrize("status, text", [(402, ""), (429, '{"error": {"code": "insufficient_quota"}}')])
def test_an_account_out_of_credit_stops_the_run_instead_of_failing_every_photo(photo, status, text):
    with patch("photocatalog.providers.requests.post", return_value=_reply(status, text=text)) as post:
        with pytest.raises(vision.VisionUnavailable, match="credit or quota"):
            vision.generate_tags(photo, provider=providers.OpenAIProvider(URL))
    assert post.call_count == 1


def test_a_plain_rate_limit_waits_as_long_as_the_server_asks(photo):
    reply = _reply(429, text="slow down")
    reply.headers = {"Retry-After": "7"}
    provider = providers.OpenAIProvider(URL)
    with patch("photocatalog.providers.requests.post", return_value=reply), \
            patch("photocatalog.providers.time.sleep") as sleep:
        with pytest.raises(vision.VisionError):
            vision.generate_tags(photo, provider=provider)
    waits = [call.args[0] for call in sleep.call_args_list]
    assert any(6.0 < w <= 7.0 for w in waits)  # a retry waited out the Retry-After (besides the usual back-off)


@pytest.mark.parametrize("status", [301, 307, 308])
def test_a_redirect_is_not_followed_so_the_photo_goes_only_where_consent_was_given(photo, status):
    with patch("photocatalog.providers.requests.post", return_value=_reply(status)) as post:
        with pytest.raises(vision.VisionUnavailable, match="redirected"):
            vision.generate_tags(photo, provider=providers.OpenAIProvider(URL))
    assert post.call_args.kwargs["allow_redirects"] is False and post.call_count == 1


@pytest.mark.parametrize("url, cleartext", [
    ("https://api.example.com/v1", False),
    ("http://localhost:1234/v1", False),
    ("http://127.0.0.1:8000/v1", False),
    ("http://192.168.1.20:8000/v1", False),
    ("http://studio.local:1234/v1", False),
    ("http://gateway/v1", False),
    ("http://api.example.com/v1", True),
    ("http://8.8.8.8/v1", True),
])
def test_plain_http_is_only_for_your_own_machine_or_network(url, cleartext):
    assert providers.is_cleartext_remote(url) is cleartext


def test_the_profile_refuses_plain_http_to_the_internet(tmp_path):
    text = '[provider]\nkind = "openai"\nbase_url = "http://api.example.com/v1"'
    with pytest.raises(profile.ProfileError, match="https"):
        profile.load(_profile(tmp_path, text))


def test_a_damaged_consent_file_means_no_consent_not_a_crash(monkeypatch):
    _use_openai(monkeypatch)
    for text in ("[]", '{"https://api.example.com/v1": "yes"}', "{ truncated"):
        providers._consent_file().write_text(text, encoding="utf-8")
        assert not providers.has_consent("openai", URL)
        with pytest.raises(vision.VisionUnavailable):
            providers.default_provider()


def test_stage_b_builds_the_provider_once_per_run(tmp_path, monkeypatch):
    from photocatalog import db, scanner

    conn = db.connect(tmp_path / "c.db")
    for i in range(3):
        photo = tmp_path / f"{i}.jpg"
        Image.new("RGB", (8, 8)).save(photo, "JPEG")
        db.insert_image(conn, {"path": str(photo), "file_hash": str(i), "file_size": 1, "mtime": 1.0,
                               "added_at": "x", "updated_at": "x", "tags_status": "pending"})
    built = []
    monkeypatch.setattr(providers, "default_provider", lambda: built.append(1) or providers.OllamaProvider())
    with patch("photocatalog.vision.generate_tags", return_value=(["t"], "{}")):
        scanner.scan_stage_b(conn, scanner.ScanSummary())
    assert len(built) == 1


def test_forget_works_for_an_address_no_longer_in_the_profile(monkeypatch, capsys, _keyring):
    providers.record_consent("openai", URL)
    keystore.set_key(URL, "sk-secret")
    assert config.PROVIDER_KIND == "ollama"  # the profile moved on
    assert cli.main(["provider", "forget"]) == 1  # which address? it names them
    assert URL in capsys.readouterr().err
    assert cli.main(["provider", "forget", "--url", URL + "/"]) == 0
    assert not providers.has_consent("openai", URL) and not _keyring.items


def test_forget_reports_a_keyring_that_refuses_instead_of_claiming_success(monkeypatch, capsys, _keyring):
    providers.record_consent("openai", URL)

    def broken(service, username):
        raise RuntimeError("keychain is locked")

    monkeypatch.setattr(_keyring, "delete_password", broken)
    assert cli.main(["provider", "forget", "--url", URL]) == 1
    assert "keychain is locked" in capsys.readouterr().err
    assert not providers.has_consent("openai", URL)
