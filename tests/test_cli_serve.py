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
