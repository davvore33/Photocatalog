import threading
from unittest.mock import patch

import pytest
import requests

from photocatalog import cli, config
from photocatalog.viewer import jobs
from photocatalog.viewer.app import create_app


@pytest.fixture
def stopped():
    return threading.Event()


@pytest.fixture
def client(tmp_path, stopped):
    app = create_app(tmp_path / "catalog.db")
    app.config["TESTING"] = True
    app.config["STOP_SERVER"] = stopped.set  # the real one interrupts the process
    with app.test_client() as c:
        yield c


def test_quit_stops_the_server_after_answering(client, stopped):
    resp = client.post("/quit")
    assert resp.status_code == 200
    assert "Il viewer è fermo." in resp.get_data(as_text=True)
    assert stopped.wait(timeout=5)


def test_quit_answers_json_to_the_stop_command(client, stopped):
    resp = client.post("/quit", headers={"Accept": "application/json"})
    assert resp.get_json() == {"stopped": True, "app": "photocatalog", "scan_stopped": False}
    assert stopped.wait(timeout=5)


def test_quit_stops_a_running_scan_and_says_so(client, stopped):
    with patch.object(jobs, "request_stop", return_value=True) as stop:
        resp = client.post("/quit", headers={"Accept": "application/json"})
    stop.assert_called_once()
    assert resp.get_json()["scan_stopped"] is True
    assert stopped.wait(timeout=5)


def test_quit_refuses_a_page_on_another_site(client, stopped):
    resp = client.post("/quit", headers={"Origin": "https://evil.example"})
    assert resp.status_code == 403
    assert not stopped.wait(timeout=0.7)


def test_quit_refuses_a_client_that_is_not_this_computer(client, stopped):
    resp = client.post("/quit", environ_overrides={"REMOTE_ADDR": "192.168.1.20"})
    assert resp.status_code == 403
    assert not stopped.wait(timeout=0.7)


def test_quit_is_not_reachable_with_a_plain_link(client, stopped):
    assert client.get("/quit").status_code == 405
    assert not stopped.wait(timeout=0.7)


def test_every_page_has_the_stop_button(client):
    html = client.get("/").get_data(as_text=True)
    assert 'action="/quit"' in html and "Ferma il viewer" in html


class _Reply:
    def __init__(self, body, ok=True):
        self._body, self.ok = body, ok

    def json(self):
        return self._body


def test_stop_command_reports_success(capsys):
    with patch("requests.Session.post", return_value=_Reply({"stopped": True, "app": "photocatalog", "scan_stopped": True})) as post:
        assert cli.main(["stop", "--port", "9001"]) == 0
    assert post.call_args.args[0] == "http://127.0.0.1:9001/quit"
    out = capsys.readouterr().out
    assert "stopped" in out and "scan was stopped" in out


def test_stop_command_says_when_nothing_is_running(capsys):
    with patch("requests.Session.post", side_effect=requests.ConnectionError):
        assert cli.main(["stop", "--port", "9001"]) == 1
    assert "No viewer is running on port 9001" in capsys.readouterr().err


def test_stop_command_does_not_trust_a_server_that_does_not_confirm(capsys):
    with patch("requests.Session.post", return_value=_Reply({}, ok=False)):
        assert cli.main(["stop"]) == 1
    assert "did not confirm" in capsys.readouterr().err


def test_stop_command_only_talks_to_this_computer(capsys):
    with patch("requests.Session.post") as post:
        assert cli.main(["stop", "--host", "192.168.1.5"]) == 2
    post.assert_not_called()


def test_stop_defaults_to_the_viewer_port():
    assert cli.build_parser().parse_args(["stop"]).port == config.DEFAULT_PORT
