"""The first run (FR-10): the machine, the suggestion, the saved choice, the download and the setup page."""
import json

import pytest

from photocatalog import config, db, firstrun, profile, providers
from photocatalog.viewer import jobs
from photocatalog.viewer.app import create_app


def text(resp):
    return resp.get_data(as_text=True)


# ---- the suggestion ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("ram, model, better", [
    (8, "gemma3:4b", None),
    (12, "gemma3:4b", None),
    (16, "gemma3:4b", "qwen3-vl:8b-instruct"),
    (32, "gemma3:4b", "qwen3-vl:8b-instruct"),
    (None, "gemma3:4b", "qwen3-vl:8b-instruct"),  # unreadable: the one that fits the most machines, the other offered
])
def test_the_suggestion_follows_the_memory(ram, model, better):
    rec = firstrun.recommend(ram)
    assert rec.model == model and rec.enough
    if ram is not None:
        assert rec.better == better


def test_a_machine_too_small_for_every_model_gets_no_model():
    rec = firstrun.recommend(4)
    assert rec.model is None and rec.better is None and not rec.enough


def test_every_model_of_the_speed_list_has_its_needs():
    """A model added to the list without its memory need would never be suggested: say so here."""
    assert set(config.MODELS_BY_SPEED) <= set(firstrun.MODEL_NEEDS)


def test_the_memory_is_read_or_unknown_never_an_error():
    ram = firstrun.ram_gb()
    assert ram is None or ram > 0


# ---- the saved choice --------------------------------------------------------------------------------------


def test_nothing_saved_is_not_done():
    assert firstrun.state()["done"] is False and firstrun.tagging_by_default() is True


@pytest.mark.parametrize("mode", ["local", "remote", "none"])
def test_a_mode_is_saved_and_read_back(mode):
    firstrun.save(mode)
    assert firstrun.state()["mode"] == mode and firstrun.is_done()
    assert firstrun.tagging_by_default() is (mode != "none")


def test_the_other_computer_needs_an_address():
    with pytest.raises(ValueError):
        firstrun.save("network", "")
    with pytest.raises(ValueError):
        firstrun.save("network", "not a url")
    with pytest.raises(ValueError):
        firstrun.save("network", "http://user:pw@host:11434")  # no credentials in a saved address
    firstrun.save("network", "http://192.168.1.20:11434")
    assert firstrun.state()["ollama_url"] == "http://192.168.1.20:11434"


def test_an_unknown_mode_is_refused_and_a_broken_file_is_not_done(tmp_path):
    with pytest.raises(ValueError):
        firstrun.save("everything")
    (config.DATA_DIR / "setup.json").write_text("{not json", encoding="utf-8")
    assert firstrun.state()["done"] is False
    (config.DATA_DIR / "setup.json").write_text(json.dumps({"mode": "bogus"}), encoding="utf-8")
    assert firstrun.state()["done"] is False


def test_the_saved_address_is_used_unless_the_settings_file_names_one():
    firstrun.save("network", "http://nas.local:11434")
    profile.apply({})
    assert config.OLLAMA_URL == "http://nas.local:11434/api/chat"  # the chat endpoint, not the bare server
    profile.apply({"tagging": {"ollama_url": "http://mine:11434"}})
    assert config.OLLAMA_URL == "http://mine:11434"  # the person's file wins


def test_another_mode_leaves_the_address_alone():
    before = config.OLLAMA_URL
    firstrun.save("local")
    profile.apply({})
    assert config.OLLAMA_URL == before


# ---- what Ollama has ---------------------------------------------------------------------------------------


def test_detect_says_unreachable_or_lists_the_models_that_read_images(monkeypatch):
    assert firstrun.detect()["reachable"] is False  # conftest: no Ollama
    monkeypatch.setattr(providers, "ollama_models", lambda *a, **k: [
        {"name": "llama3:8b", "vision": False}, {"name": "gemma3:4b", "vision": True}, {"name": "x", "vision": None}])
    found = firstrun.detect("http://h:11434")
    assert found["reachable"] and found["models"] == ["gemma3:4b", "x"]


# ---- the download ------------------------------------------------------------------------------------------


class _Stream:
    def __init__(self, lines, status=200):
        self.lines, self.status_code = lines, status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(f"{self.status_code}")

    def iter_lines(self):
        yield from self.lines


@pytest.fixture
def fresh_pull(monkeypatch):
    monkeypatch.setitem(firstrun._pull, "status", "idle")
    ran = []
    monkeypatch.setattr(firstrun.threading, "Thread",
                        lambda target, args, daemon: type("T", (), {"start": lambda self: ran.append(target(*args))})())
    return ran


def test_only_a_known_model_can_be_downloaded(fresh_pull):
    with pytest.raises(ValueError):
        firstrun.start_pull("some/other:model")
    assert fresh_pull == []


def test_a_download_reports_its_progress_and_ends_done(fresh_pull, monkeypatch):
    lines = [b'{"status": "pulling manifest"}',
             b'{"status": "pulling abc", "total": 1000, "completed": 250}',
             b'{"status": "pulling abc", "total": 1000, "completed": 1000}',
             b'{"status": "success"}']
    seen = {}
    monkeypatch.setattr(firstrun.requests, "post", lambda url, **kw: seen.update(url=url, **kw) or _Stream(lines))
    assert firstrun.start_pull("gemma3:4b", "http://h:11434/some/path") is True
    status = firstrun.pull_status()
    assert status["status"] == "done" and status["completed"] == 1000 and status["total"] == 1000
    assert seen["url"] == "http://h:11434/api/pull" and seen["json"] == {"model": "gemma3:4b", "stream": True}


def test_a_failed_download_says_why(fresh_pull, monkeypatch):
    monkeypatch.setattr(firstrun.requests, "post", lambda url, **kw: _Stream([b'{"error": "disk full"}']))
    firstrun.start_pull("gemma3:4b")
    status = firstrun.pull_status()
    assert status["status"] == "error" and "disk full" in status["error"]


def test_a_second_download_waits_for_the_first(monkeypatch):
    monkeypatch.setitem(firstrun._pull, "status", "running")
    assert firstrun.start_pull("gemma3:4b") is False


# ---- the page and its routes -------------------------------------------------------------------------------


@pytest.fixture
def client(tmp_path):
    db.connect(tmp_path / "catalog.db").close()
    app = create_app(tmp_path / "catalog.db")
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c


def test_the_page_offers_the_four_choices_and_the_suggestion(client):
    page = text(client.get("/setup"))
    for mode in firstrun.MODES:
        assert f'name="mode" value="{mode}"' in page
    assert "gemma3:4b" in page and "Ollama non risponde" in page  # conftest: Ollama is down


def test_the_page_is_in_both_languages(client):
    client.get("/lang/en")
    page = text(client.get("/setup"))
    assert "<h1>Setup</h1>" in page and "Configurazione" not in page


def test_an_empty_catalog_points_to_the_setup_until_it_is_done(client):
    assert "Apri la configurazione" in text(client.get("/"))  # the link of the empty state, not the menu's
    firstrun.save("local")
    assert "Apri la configurazione" not in text(client.get("/"))


def test_the_scan_page_points_to_the_setup_and_the_box_follows_the_choice(client):
    page = text(client.get("/scan"))
    assert "Apri la configurazione" in page and 'name="tag" value="1" checked' in page
    firstrun.save("none")
    page = text(client.get("/scan"))
    assert 'name="tag" value="1" checked' not in page and 'name="tag" value="1"' in page


def test_finishing_saves_the_choice_and_goes_to_the_scan(client):
    resp = client.post("/setup/finish", data={"mode": "none"})
    assert resp.status_code == 302 and resp.headers["Location"].endswith("/scan")
    assert firstrun.state()["mode"] == "none"


def test_finishing_with_the_other_computer_uses_its_address_now(client):
    client.post("/setup/finish", data={"mode": "network", "url": "http://nas.local:11434"})
    assert config.OLLAMA_URL == "http://nas.local:11434/api/chat"
    assert firstrun.state()["ollama_url"] == "http://nas.local:11434"


@pytest.mark.parametrize("data, error", [
    ({"mode": "network", "url": "nope"}, "url"),
    ({"mode": "network"}, "url"),
    ({"mode": "bogus"}, "mode"),
    ({"mode": "remote"}, "remote"),
])
def test_a_bad_choice_is_not_saved_and_says_what_to_do(client, data, error):
    resp = client.post("/setup/finish", data=data)
    assert resp.status_code == 302 and f"error={error}" in resp.headers["Location"]
    assert firstrun.is_done() is False
    assert "setup.err" not in text(client.get(resp.headers["Location"]))  # the strings exist


def test_checking_an_address_answers_json_and_refuses_a_bad_one(client):
    assert client.post("/setup/check", data={"url": "nope"}).status_code == 400
    body = client.post("/setup/check", data={"url": "http://h:11434"}).get_json()
    assert body["ok"] is True and body["reachable"] is False


def test_the_download_route_takes_only_a_known_model_and_only_from_this_machine(client, monkeypatch):
    started = []
    monkeypatch.setattr(firstrun, "start_pull", lambda model, url=None: started.append((model, url)) or True)
    assert client.post("/setup/pull", data={"model": "gemma3:4b"}).get_json() == {"started": True}
    assert started == [("gemma3:4b", None)]
    monkeypatch.undo()
    assert client.post("/setup/pull", data={"model": "evil:1"}).status_code == 400
    assert client.post("/setup/pull", data={"model": "gemma3:4b", "url": "nope"}).status_code == 400
    assert client.post("/setup/pull", data={"model": "gemma3:4b"},
                       environ_overrides={"REMOTE_ADDR": "10.0.0.5"}).status_code == 403
    assert client.post("/setup/pull", data={"model": "gemma3:4b"}, headers={"Origin": "http://evil.example"}).status_code == 403


def test_a_scan_without_tagging_reads_the_files_and_leaves_them_pending(tmp_path, monkeypatch):
    from jpeg_helpers import make_jpeg

    folder = tmp_path / "shots"
    folder.mkdir()
    make_jpeg(folder / "a.jpg")
    tagged = []
    monkeypatch.setattr(jobs.scanner, "scan_stage_b", lambda *a, **k: tagged.append(1) or True)
    started = []
    real = jobs.threading.Thread
    monkeypatch.setattr(jobs.threading, "Thread", lambda target, daemon: type("T", (), {"start": lambda self: started.append(target())})())
    monkeypatch.setitem(jobs._state, "status", "idle")
    assert jobs.start_scan(tmp_path / "catalog.db", folder, "gemma3:4b", tag=False) is True
    assert tagged == [] and jobs.get_status()["status"] == "done"
    conn = db.connect(tmp_path / "catalog.db")
    assert conn.execute("SELECT tags_status FROM images").fetchone()[0] == "pending"
    conn.close()
    del real


def test_the_scan_form_sends_the_last_value_of_the_tag_box(client, monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(jobs, "start_scan", lambda db_path, folder, model, tag=True: seen.append(tag) or True)
    client.post("/scan/start", data={"folder": str(tmp_path), "model": "m", "tag": ["0", "1"]})
    client.post("/scan/start", data={"folder": str(tmp_path), "model": "m", "tag": ["0"]})
    client.post("/scan/start", data={"folder": str(tmp_path), "model": "m"})  # the Activity panel: nothing sent
    assert seen == [True, False, True]


def test_the_chat_address_is_made_from_the_server_s_and_a_path_is_kept():
    assert firstrun.chat_url("http://h:11434") == "http://h:11434/api/chat"
    assert firstrun.chat_url("http://h:11434/") == "http://h:11434/api/chat"
    assert firstrun.chat_url("https://h/ollama/api/chat") == "https://h/ollama/api/chat"


def test_detect_shows_the_server_not_the_chat_endpoint():
    assert firstrun.detect()["url"] == "http://localhost:11434"


# ---- reached through a proxy on this computer (`serve --allow-host`) ------------------------------------------


@pytest.fixture
def proxied(tmp_path):
    db.connect(tmp_path / "catalog.db").close()
    app = create_app(tmp_path / "catalog.db", allowed_hosts=("Mac.tail1234.ts.net",))
    app.config["TESTING"] = True
    app.config["STOP_SERVER"] = lambda: None  # a failure here must not interrupt pytest
    with app.test_client() as c:
        yield c


def test_a_proxy_name_is_accepted_for_a_post_and_a_foreign_one_is_not(proxied):
    ok = proxied.post("/setup/finish", data={"mode": "none"}, base_url="https://mac.tail1234.ts.net",
                      headers={"Origin": "https://mac.tail1234.ts.net"})
    assert ok.status_code == 302
    assert proxied.post("/setup/finish", data={"mode": "none"}, base_url="https://evil.example").status_code == 403


def test_behind_a_proxy_nothing_acts_on_this_computer(proxied):
    """The proxy connects from 127.0.0.1: only the flag keeps its clients from the loopback-only routes."""
    host = "https://mac.tail1234.ts.net"
    for path in ("/quit", "/choose-folder", "/choose-folder/cancel", "/open/1", "/setup/pull"):
        assert proxied.post(path, data={"model": "gemma3:4b"}, base_url=host).status_code == 403, path


def test_without_the_flag_this_computer_still_acts_on_itself(tmp_path):
    db.connect(tmp_path / "catalog.db").close()
    app = create_app(tmp_path / "catalog.db")
    app.config["TESTING"] = True
    app.config["STOP_SERVER"] = lambda: None
    with app.test_client() as c:
        assert c.post("/setup/pull", data={"model": "evil:1"}).status_code == 400  # reached the route: not 403
        assert c.post("/setup/finish", data={"mode": "none"}, base_url="https://mac.tail1234.ts.net").status_code == 403


def test_the_setup_is_in_the_menu_of_every_page_and_can_be_changed_later(client):
    """A choice is not final: the page is one click away on every page, with the saved choice selected."""
    firstrun.save("none")
    for path in ("/", "/scan", "/selections", "/setup"):
        assert 'href="/setup"' in text(client.get(path)), path
    page = text(client.get("/setup"))
    assert 'name="mode" value="none" checked' in page and 'name="mode" value="local" checked' not in page
    assert client.post("/setup/finish", data={"mode": "local"}).status_code == 302
    assert firstrun.state()["mode"] == "local"


def test_the_grid_offers_a_way_down_to_the_filters_for_the_narrow_screens(client):
    """On a phone the panels sit under the photos: the status bar links to them (the link is hidden by CSS above 640px)."""
    page = text(client.get("/"))
    assert 'href="#library-filters"' in page and 'id="library-filters"' in page
    css = text(client.get("/static/style.css"))
    assert ".filters-link { display: none; }" in css and ".panel-right { order: 2; }" in css
