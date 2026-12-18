"""The system's folder dialog: how it is asked for on each system, and what its answers mean."""

import subprocess
import sys
import threading
import time

import pytest

from photocatalog import folderpicker


class _Program:
    """Stands in for the program that shows the dialog."""

    def __init__(self, returncode=0, stdout="", stderr="", hang=False):
        self.returncode, self._out, self._err, self.hang = returncode, stdout, stderr, hang
        self.terminated = False

    def communicate(self, timeout=None):
        if self.hang and not self.terminated:  # until it is killed, like the real thing
            raise subprocess.TimeoutExpired("x", timeout)
        return self._out, self._err

    def poll(self):
        return None if self.hang and not self.terminated else self.returncode

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.terminated = True


def _ran(monkeypatch, returncode=0, stdout="", stderr="", platform="darwin", **extra):
    """Pretend the program ran and ended like this; returns what it was started with."""
    monkeypatch.setattr(folderpicker.sys, "platform", platform)
    seen = {}

    def start(argv, **kwargs):
        seen["argv"], seen["kwargs"] = argv, kwargs
        return _Program(returncode, stdout, stderr, **extra)

    monkeypatch.setattr(folderpicker.subprocess, "Popen", start)
    return seen


def test_the_prompt_and_the_start_folder_are_arguments_not_part_of_a_script():
    prompt, start = 'Scegli "la" cartella; do shell script "x"', "/Users/me/It's here"
    argv, extra = folderpicker._command("darwin", prompt, start)
    assert argv[0] == "osascript" and argv[-2:] == [prompt, start]
    assert all(prompt not in part and start not in part for part in argv[1:-2])  # the script text is fixed
    argv, extra = folderpicker._command("win32", prompt, start)
    assert argv[0] == "powershell" and extra == {"PHOTOCATALOG_PROMPT": prompt, "PHOTOCATALOG_START": start}
    assert prompt not in " ".join(argv) and start not in " ".join(argv)


def test_linux_uses_zenity_then_kdialog_and_otherwise_there_is_no_dialog():
    has = lambda *names: (lambda name: f"/usr/bin/{name}" if name in names else None)
    assert folderpicker._command("linux", "P", "/home/x", which=has("zenity", "kdialog"))[0][0] == "zenity"
    assert folderpicker._command("linux", "P", "", which=has("kdialog"))[0][0] == "kdialog"
    assert folderpicker._command("linux", "P", "", which=has()) is None


def test_the_folder_chosen_is_returned_without_the_trailing_slash(monkeypatch):
    seen = _ran(monkeypatch, stdout="/Volumes/NAS/Consegna/\n")
    assert folderpicker.choose_folder("P", "/Volumes/NAS") == "/Volumes/NAS/Consegna"
    assert seen["kwargs"]["stdin"] == subprocess.DEVNULL  # a dialog never waits for the terminal
    _ran(monkeypatch, stdout="/\n")
    assert folderpicker.choose_folder("P") == "/"  # the root is not emptied


@pytest.mark.parametrize("platform,code,err", [
    ("darwin", 1, "execution error: User canceled. (-128)"),
    ("win32", 3, ""),
    ("linux", 1, ""),
])
def test_closing_the_dialog_is_not_a_failure(monkeypatch, platform, code, err):
    monkeypatch.setattr(folderpicker, "_command", lambda *a, **k: (["x"], {}))
    _ran(monkeypatch, returncode=code, stderr=err, platform=platform)
    assert folderpicker.choose_folder("P") is None


@pytest.mark.parametrize("platform,code,err", [
    ("darwin", 1, "execution error: Not authorized. (-1743)"),
    ("win32", 1, "Cannot load assembly"),
    ("linux", 1, "Gtk-WARNING: cannot open display"),
    ("linux", 5, ""),
])
def test_a_dialog_that_could_not_be_shown_means_there_is_none(monkeypatch, platform, code, err):
    monkeypatch.setattr(folderpicker, "_command", lambda *a, **k: (["x"], {}))
    _ran(monkeypatch, returncode=code, stderr=err, platform=platform)
    with pytest.raises(folderpicker.PickerUnavailable):
        folderpicker.choose_folder("P")


def test_no_program_to_run_and_no_command_both_mean_there_is_none(monkeypatch):
    monkeypatch.setattr(folderpicker.sys, "platform", "darwin")

    def missing(*a, **k):
        raise FileNotFoundError("osascript")

    monkeypatch.setattr(folderpicker.subprocess, "Popen", missing)
    with pytest.raises(folderpicker.PickerUnavailable):
        folderpicker.choose_folder("P")
    monkeypatch.setattr(folderpicker, "_command", lambda *a, **k: None)
    with pytest.raises(folderpicker.PickerUnavailable):
        folderpicker.choose_folder("P")


def test_a_dialog_left_open_for_ever_is_given_up(monkeypatch):
    _ran(monkeypatch, hang=True)
    assert folderpicker.choose_folder("P") is None
    assert folderpicker._open.acquire(blocking=False)  # and it is not left locked
    folderpicker._open.release()


def _real_dialog(monkeypatch, seconds=30):
    """A real program that stays open like a dialog would: a Python that sleeps."""
    monkeypatch.setattr(folderpicker, "_command", lambda *a, **k: ([sys.executable, "-c", f"import time; time.sleep({seconds})"], {}))


def _wait_for_the_dialog():
    for _ in range(200):
        if folderpicker._running is not None:
            return
        time.sleep(0.02)
    raise AssertionError("the dialog never opened")


def test_only_one_dialog_is_open_at_a_time(monkeypatch):
    _real_dialog(monkeypatch)
    answers = []
    first = threading.Thread(target=lambda: answers.append(folderpicker.choose_folder("P")))
    first.start()
    _wait_for_the_dialog()
    with pytest.raises(folderpicker.PickerBusy):
        folderpicker.choose_folder("P")
    assert folderpicker.cancel() is True
    first.join(10)
    assert answers == [None]  # closed from outside is the person closing it, not a failure
    assert folderpicker._open.acquire(blocking=False)  # free again
    folderpicker._open.release()


def test_cancel_closes_the_dialog_that_is_open_and_says_when_none_is(monkeypatch):
    assert folderpicker.cancel() is False  # nothing is open
    _real_dialog(monkeypatch)
    answers = []
    thread = threading.Thread(target=lambda: answers.append(folderpicker.choose_folder("P")))
    thread.start()
    _wait_for_the_dialog()
    started = time.monotonic()
    assert folderpicker.cancel() is True
    thread.join(10)
    assert not thread.is_alive() and answers == [None] and time.monotonic() - started < 8
    assert folderpicker.cancel() is False  # and it is not left to be closed twice
    # the next dialog is not born closed
    _ran(monkeypatch, stdout="/ok\n")
    assert folderpicker.choose_folder("P") == "/ok"
