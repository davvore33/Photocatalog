"""The model picker and the Activity panel: what the browser needs to choose a model and to come
back to a scan from any page."""
from pathlib import Path
from unittest.mock import patch

import pytest
import requests

from photocatalog import config, providers
from photocatalog.providers import ollama_models as real_ollama_models  # the autouse fixture patches the module's
from photocatalog.viewer import jobs
from photocatalog.viewer.app import create_app


class Reply:
    def __init__(self, body, ok=True):
        self._body, self.ok = body, ok

    def raise_for_status(self):
        if not self.ok:
            raise requests.HTTPError("bad")

    def json(self):
        return self._body


def fake_ollama(models):
    """requests.get/post stand-ins for /api/tags and /api/show. models: {name: capabilities|None}"""
    def get(url, timeout):
        assert url.endswith("/api/tags")
        return Reply({"models": [{"name": n} for n in models]})

    def post(url, json, timeout):
        caps = models[json["model"]]
        return Reply({"capabilities": caps} if caps is not None else {})

    return get, post


@pytest.fixture(autouse=True)
def _fresh_cache():
    providers._models_cache.update(at=0.0, url=None, models=None)


def test_models_are_listed_with_whether_they_read_images():
    get, post = fake_ollama({"qwen3-vl:8b": ["completion", "vision"], "llama3": ["completion"], "old": None})
    with patch("requests.get", get), patch("requests.post", post):
        models = real_ollama_models("http://localhost:11434/api/chat")
    assert models == [
        {"name": "llama3", "vision": False},
        {"name": "old", "vision": None},  # an Ollama that does not say
        {"name": "qwen3-vl:8b", "vision": True},
    ]


def test_the_tags_url_is_derived_from_the_configured_chat_url():
    urls = []

    def get(url, timeout):
        urls.append(url)
        return Reply({"models": []})

    with patch("requests.get", get):
        real_ollama_models("http://nas.local:11434/api/chat")
    assert urls == ["http://nas.local:11434/api/tags"]


def test_an_unreachable_ollama_is_none_not_an_empty_list():
    with patch("requests.get", side_effect=requests.ConnectionError):
        assert real_ollama_models("http://localhost:11434/api/chat") is None


def test_a_model_that_cannot_be_inspected_is_still_listed():
    def get(url, timeout):
        return Reply({"models": [{"name": "m"}]})

    with patch("requests.get", get), patch("requests.post", side_effect=requests.Timeout):
        assert real_ollama_models("http://x/api/chat") == [{"name": "m", "vision": None}]


def test_the_answer_is_kept_for_a_while():
    calls = []

    def get(url, timeout):
        calls.append(url)
        return Reply({"models": []})

    with patch("requests.get", get):
        real_ollama_models("http://x/api/chat")
        real_ollama_models("http://x/api/chat")
        real_ollama_models("http://x/api/chat", use_cache=False)
    assert len(calls) == 2


def test_a_failure_is_not_kept_so_starting_ollama_shows_at_once():
    with patch("requests.get", side_effect=requests.ConnectionError):
        assert real_ollama_models("http://x/api/chat") is None
    with patch("requests.get", lambda url, timeout: Reply({"models": [{"name": "m"}]})), \
            patch("requests.post", side_effect=requests.Timeout):
        assert real_ollama_models("http://x/api/chat") == [{"name": "m", "vision": None}]


# ---- the pages ----

@pytest.fixture
def client(tmp_path: Path):
    app = create_app(tmp_path / "catalog.db")
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c


@pytest.fixture(autouse=True)
def _idle_jobs():
    saved = dict(jobs._state)
    jobs._state.update(status="idle", phase=None, folder=None, model=None, summary=None, error=None,
                       started_at=None, finished_at=None, started_monotonic=None, finished_monotonic=None)
    yield
    jobs._state.update(saved)


def _models(monkeypatch, models):
    monkeypatch.setattr(providers, "ollama_models", lambda *a, **k: models)


def test_the_scan_page_offers_the_pulled_models_in_a_list(client, monkeypatch):
    _models(monkeypatch, [{"name": "qwen3-vl:8b", "vision": True}, {"name": "llama3", "vision": False}])
    config.DEFAULT_VISION_MODEL = "qwen3-vl:8b"
    html = client.get("/scan").get_data(as_text=True)
    assert '<select name="model">' in html
    assert '<option value="qwen3-vl:8b" selected>' in html
    assert "<optgroup" in html and "llama3" in html.split("<optgroup")[1]  # text-only models apart
    assert 'type="text" name="model"' not in html


def test_a_default_model_that_is_not_pulled_says_so_and_how_to_get_it(client, monkeypatch):
    _models(monkeypatch, [{"name": "other", "vision": True}])
    config.DEFAULT_VISION_MODEL = "qwen3-vl:8b"
    html = client.get("/scan").get_data(as_text=True)
    assert "non è stato scaricato" in html and "ollama pull qwen3-vl:8b" in html
    assert "non scaricato" in html  # also marked in the list


def test_ollama_not_answering_is_explained_and_the_name_can_still_be_typed(client):
    html = client.get("/scan").get_data(as_text=True)  # the autouse patch: unreachable
    assert "Non riesco a raggiungere Ollama" in html
    assert 'type="text" name="model"' in html


def test_the_scan_page_comes_back_to_the_folder_and_model_of_the_last_scan(client, monkeypatch, tmp_path):
    folder = tmp_path / "Raccolti"
    folder.mkdir()
    _models(monkeypatch, [{"name": "a", "vision": True}, {"name": "b", "vision": True}])
    jobs._state.update(status="cancelled", folder=str(folder), model="b")
    html = client.get("/scan").get_data(as_text=True)
    assert 'name="folder" value="' + str(folder) + '"' in html
    assert '<option value="b" selected>' in html


def test_a_link_can_ask_for_a_folder_and_a_model(client, monkeypatch, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    _models(monkeypatch, [{"name": "a", "vision": True}, {"name": "b", "vision": True}])
    html = client.get(f"/scan?path={other}&model=a").get_data(as_text=True)
    assert str(other) in html and '<option value="a" selected>' in html


def test_start_and_stop_answer_json_to_the_activity_panel(client, tmp_path):
    json = {"Accept": "application/json"}
    missing = client.post("/scan/start", data={"folder": str(tmp_path / "nope")}, headers=json)
    assert missing.status_code == 400 and missing.get_json() == {"started": False, "error": "notfound"}

    with patch.object(jobs, "start_scan", return_value=True) as start:
        ok = client.post("/scan/start", data={"folder": str(tmp_path), "model": "m"}, headers=json)
    assert ok.get_json() == {"started": True, "error": None}
    assert start.call_args.args[1:] == (tmp_path, "m")

    with patch.object(jobs, "start_scan", return_value=False):
        busy = client.post("/scan/start", data={"folder": str(tmp_path)}, headers=json)
    assert busy.status_code == 409 and busy.get_json()["error"] == "busy"

    with patch.object(jobs, "request_stop", return_value=True):
        assert client.post("/scan/stop", headers=json).get_json() == {"stopped": True}


def test_start_without_json_still_redirects_to_the_scan_page(client, tmp_path):
    resp = client.post("/scan/start", data={"folder": str(tmp_path / "nope")})
    assert resp.status_code == 302 and "error=notfound" in resp.headers["Location"]


@pytest.mark.parametrize("url", ["/", "/folders", "/scan"])
def test_every_page_has_the_activity_button_and_its_panel(client, url):
    html = client.get(url).get_data(as_text=True)
    assert 'id="activity-button"' in html and 'aria-controls="activity-panel"' in html
    assert 'id="activity-panel"' in html
    assert "activity.js" in html


def test_the_picker_lists_the_known_models_fastest_first_then_the_rest():
    models = [{"name": n, "vision": True} for n in ("aaa", "gemma3:4b:latest", "qwen3-vl:8b", "qwen3-vl:8b-instruct", "zzz")]
    names = [m["name"] for m in providers.by_speed(models)]
    assert names == ["gemma3:4b:latest", "qwen3-vl:8b-instruct", "qwen3-vl:8b", "aaa", "zzz"]


def test_the_default_model_is_the_fastest_known_one():
    assert config.DEFAULT_VISION_MODEL == config.MODELS_BY_SPEED[0] == "gemma3:4b"


def test_the_scan_page_shows_the_fastest_model_first_and_selected(client, monkeypatch):
    _models(monkeypatch, [{"name": n, "vision": True} for n in ("qwen3-vl:8b", "gemma3:4b", "qwen3-vl:8b-instruct")])
    html = client.get("/scan").get_data(as_text=True)
    order = [html.index(f'<option value="{n}"') for n in ("gemma3:4b", "qwen3-vl:8b-instruct", "qwen3-vl:8b")]
    assert order == sorted(order)
    assert '<option value="gemma3:4b" selected>' in html
