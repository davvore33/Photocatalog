import socket
from pathlib import Path
from unittest.mock import patch

import pytest

from photocatalog import cli, config


@pytest.fixture
def listener():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    yield sock.getsockname()[1]
    sock.close()


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_default_port_avoids_macos_airplay():
    assert config.DEFAULT_PORT != 5000
    args = cli.build_parser().parse_args(["serve"])
    assert args.port == config.DEFAULT_PORT


def test_port_in_use_detects_a_listener_and_ignores_a_free_port(listener):
    assert cli._port_in_use("127.0.0.1", listener) == "127.0.0.1"
    assert cli._port_in_use("127.0.0.1", _free_port()) is None


def test_serve_refuses_to_start_on_a_busy_port_with_an_explanation(tmp_path: Path, listener, capsys):
    with patch("photocatalog.viewer.app.Flask.run") as run:
        code = cli.main(["serve", "--db", str(tmp_path / "c.db"), "--port", str(listener)])

    assert code == 1
    assert f"port {listener} is already in use" in capsys.readouterr().err
    run.assert_not_called()


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.2", "::1", "localhost", "LOCALHOST"])
def test_loopback_hosts_are_accepted(host):
    assert cli._is_loopback(host)


@pytest.mark.parametrize(
    "host", ["0.0.0.0", "::", "192.168.1.10", "10.0.0.5", "example.com", "my-mac.local", ""]
)
def test_non_loopback_hosts_are_refused(host):
    assert not cli._is_loopback(host)


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.10", "my-mac.local"])
def test_serve_refuses_to_listen_outside_loopback(tmp_path: Path, host, capsys):
    with patch("photocatalog.viewer.app.Flask.run") as run:
        code = cli.main(["serve", "--db", str(tmp_path / "c.db"), "--host", host, "--port", str(_free_port())])

    assert code == 2
    assert "no authentication" in capsys.readouterr().err
    run.assert_not_called()
    assert not (tmp_path / "c.db").exists()  # it refused before touching the catalog


def test_serve_logs_what_it_is_doing_then_starts(tmp_path: Path, caplog):
    with caplog.at_level("INFO", logger="photocatalog.cli"), patch("werkzeug.serving.make_server") as make:
        code = cli.main(["serve", "--db", str(tmp_path / "c.db"), "--port", str(_free_port())])

    assert code == 0
    make.return_value.serve_forever.assert_called_once()
    make.return_value.server_close.assert_called_once()
    messages = [r.getMessage() for r in caplog.records]
    assert any("catalog ready" in m and "0 images" in m for m in messages)
    assert any("starting web server on http://127.0.0.1:" in m for m in messages)


def test_serve_wires_the_stop_button_to_the_servers_own_shutdown(tmp_path: Path):
    """Not SIGINT: a process started with `cmd &` ignores it and the button would do nothing."""
    seen = {}

    def fake_make_server(host, port, app, threaded):
        seen["app"] = app
        return type("S", (), {"shutdown": lambda self: None, "serve_forever": lambda self: None, "server_close": lambda self: None})()

    with patch("werkzeug.serving.make_server", fake_make_server):
        assert cli.main(["serve", "--db", str(tmp_path / "c.db"), "--port", str(_free_port())]) == 0

    from photocatalog.viewer import app as viewer_app

    stop = seen["app"].config["STOP_SERVER"]
    assert stop is not viewer_app._stop_server
    assert stop.__self__.__class__.__name__ == "S"  # the bound `shutdown` of that server


# --- the one command (NFR-4a) -----------------------------------------------------------------

def _fake_server():
    return type("S", (), {"shutdown": lambda self: None, "serve_forever": lambda self: None, "server_close": lambda self: None})()


def test_serve_open_is_off_unless_asked():
    assert cli.build_parser().parse_args(["serve"]).open is False
    assert cli.build_parser().parse_args(["serve", "--open"]).open is True


def test_the_bare_command_serves_and_opens_the_browser(tmp_path: Path, monkeypatch):
    """`photocatalog` with nothing after it is `serve --open` on the profile's catalog."""
    port = _free_port()
    monkeypatch.setattr(config, "DEFAULT_PORT", port)
    monkeypatch.setattr(config, "DEFAULT_DB_PATH", tmp_path / "c.db")
    opened = []
    # the readiness probe waits for a listener, which the faked server never opens: skip the wait
    monkeypatch.setattr(cli, "_open_in_browser", opened.append)
    monkeypatch.setattr(cli, "_announce_when_listening",
                        lambda url, started, open_browser=False: open_browser and cli._open_in_browser(url))
    with patch("werkzeug.serving.make_server", lambda *a, **k: _fake_server()):
        assert cli.main([]) == 0
    import time
    for _ in range(50):  # the opening runs in a thread
        if opened:
            break
        time.sleep(0.02)
    assert opened == [f"http://127.0.0.1:{port}/"]


def test_plain_serve_does_not_open_a_browser(tmp_path: Path, monkeypatch):
    opened = []
    monkeypatch.setattr(cli, "_open_in_browser", opened.append)
    monkeypatch.setattr(cli, "_announce_when_listening",
                        lambda url, started, open_browser=False: open_browser and cli._open_in_browser(url))
    with patch("werkzeug.serving.make_server", lambda *a, **k: _fake_server()):
        assert cli.main(["serve", "--db", str(tmp_path / "c.db"), "--port", str(_free_port())]) == 0
    import time
    time.sleep(0.2)
    assert opened == []


def test_opening_the_browser_never_fails_and_says_the_address_when_it_cannot(capsys):
    with patch("webbrowser.open", return_value=False):
        cli._open_in_browser("http://127.0.0.1:8765/")
    assert "http://127.0.0.1:8765/" in capsys.readouterr().err
    with patch("webbrowser.open", side_effect=RuntimeError("no display")):
        cli._open_in_browser("http://127.0.0.1:8765/")  # must not raise
    assert "http://127.0.0.1:8765/" in capsys.readouterr().err


def test_when_the_viewer_already_runs_the_command_only_opens_it(tmp_path: Path, listener, monkeypatch, capsys):
    opened = []
    monkeypatch.setattr(cli, "_open_in_browser", opened.append)
    monkeypatch.setattr(cli, "_is_our_viewer", lambda host, port: True)
    with patch("werkzeug.serving.make_server") as make:
        code = cli.main(["serve", "--open", "--db", str(tmp_path / "c.db"), "--port", str(listener)])
    assert code == 0
    make.assert_not_called()  # nothing is started a second time
    assert opened == [f"http://127.0.0.1:{listener}/"]
    assert "already running" in capsys.readouterr().out


def test_another_program_on_the_port_is_not_taken_for_the_viewer(tmp_path: Path, listener, monkeypatch, capsys):
    opened = []
    monkeypatch.setattr(cli, "_open_in_browser", opened.append)
    monkeypatch.setattr(cli, "_is_our_viewer", lambda host, port: False)
    code = cli.main(["serve", "--open", "--db", str(tmp_path / "c.db"), "--port", str(listener)])
    assert code == 1
    assert opened == []
    assert "already in use" in capsys.readouterr().err


def test_is_our_viewer_reads_the_ping(monkeypatch, tmp_path: Path):
    import requests
    from photocatalog.viewer.app import create_app

    client = create_app(tmp_path / "c.db").test_client()
    assert client.get("/ping").get_json() == {"app": "photocatalog"}

    class Reply:
        def __init__(self, body): self._body = body
        def json(self): return self._body

    monkeypatch.setattr(requests, "get", lambda *a, **k: Reply({"app": "photocatalog"}))
    assert cli._is_our_viewer("127.0.0.1", 8765) is True
    monkeypatch.setattr(requests, "get", lambda *a, **k: Reply({"app": "other"}))
    assert cli._is_our_viewer("127.0.0.1", 8765) is False
    monkeypatch.setattr(requests, "get", lambda *a, **k: Reply("<html>"))
    assert cli._is_our_viewer("127.0.0.1", 8765) is False

    def refuse(*a, **k):
        raise requests.ConnectionError()
    monkeypatch.setattr(requests, "get", refuse)
    assert cli._is_our_viewer("127.0.0.1", 8765) is False
