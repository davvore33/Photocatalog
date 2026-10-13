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


def test_serve_logs_what_it_is_doing_then_starts(tmp_path: Path, caplog):
    with caplog.at_level("INFO", logger="photocatalog.cli"), patch(
        "photocatalog.viewer.app.Flask.run"
    ) as run:
        code = cli.main(["serve", "--db", str(tmp_path / "c.db"), "--port", str(_free_port())])

    assert code == 0
    run.assert_called_once()
    messages = [r.getMessage() for r in caplog.records]
    assert any("catalog ready" in m and "0 images" in m for m in messages)
    assert any("starting web server on http://127.0.0.1:" in m for m in messages)
