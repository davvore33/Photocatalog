import logging

import pytest

from photocatalog import config, logging_setup, providers


@pytest.fixture(autouse=True)
def _isolate_data_dir(tmp_path_factory, monkeypatch):
    """Keep thumbnails and logs out of the real ~/.photocatalog."""
    data_dir = tmp_path_factory.mktemp("photocatalog-data")
    monkeypatch.setattr(config, "DATA_DIR", data_dir)
    monkeypatch.setattr(config, "THUMBNAILS_DIR", data_dir / "thumbnails")
    monkeypatch.setattr(config, "LOG_DIR", data_dir / "logs")
    monkeypatch.setattr(config, "LOG_FILE", data_dir / "logs" / "photocatalog.log")


@pytest.fixture(autouse=True)
def _isolate_profile(_isolate_data_dir, tmp_path_factory, monkeypatch):
    """Never read the real settings file, and undo whatever a test's profile put into config."""
    monkeypatch.setenv(config.PROFILE_ENV, str(tmp_path_factory.mktemp("no-profile") / "config.toml"))
    monkeypatch.delenv(config.DATA_DIR_ENV, raising=False)
    monkeypatch.setattr(config, "UI_LANGUAGE", "it")  # most viewer tests assert Italian text
    snapshot = {name: value for name, value in vars(config).items() if name.isupper()}
    yield
    for name, value in snapshot.items():
        setattr(config, name, value)


@pytest.fixture(autouse=True)
def _restore_logging():
    """cli.main() and create_app() install root log handlers (one bound to pytest's stderr
    capture, closed after the test); undo that so tests can't break each other."""
    root = logging.getLogger()
    before, was_configured = list(root.handlers), logging_setup._configured
    yield
    for handler in list(root.handlers):
        if handler not in before:
            root.removeHandler(handler)
            handler.close()
    logging_setup._configured = was_configured


@pytest.fixture(autouse=True)
def _no_real_ollama(monkeypatch):
    """The scan page lists the models of the Ollama on this machine: a test must not ask it."""
    monkeypatch.setattr(providers, "ollama_models", lambda *a, **k: None)
