"""Ask the person for a folder with the system's own dialog.

The viewer runs on the person's computer and its pages are only ever opened there, so the server can
put the operating system's folder chooser in front of them: a path no longer has to be typed, and the
disks that are connected are the ones the chooser lists. Nothing here reads or writes a file.

macOS uses `osascript` (`choose folder`), Windows PowerShell's `FolderBrowserDialog`, Linux `zenity` or
`kdialog`. Where none is there (no desktop, no such program) `PickerUnavailable` is raised and the page
falls back to the box the path is typed in. The text of the prompt and the folder to start from are
handed over as arguments or environment variables, never pasted into a script.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 600  # a dialog left open this long is given up: the viewer must not wait for ever

_MAC_SCRIPT = [
    "on run argv",
    "tell current application to activate",  # in front of the browser, with no extra permission asked
    'if (item 2 of argv) is "" then',
    "set f to choose folder with prompt (item 1 of argv)",
    "else",
    "set f to choose folder with prompt (item 1 of argv) default location ((POSIX file (item 2 of argv)) as alias)",
    "end if",
    "return POSIX path of f",
    "end run",
]

_WINDOWS_SCRIPT = (
    "Add-Type -AssemblyName System.Windows.Forms; "
    "$d = New-Object System.Windows.Forms.FolderBrowserDialog; "
    "$d.Description = $env:PHOTOCATALOG_PROMPT; $d.ShowNewFolderButton = $true; "
    "if ($env:PHOTOCATALOG_START) { $d.SelectedPath = $env:PHOTOCATALOG_START }; "
    "if ($d.ShowDialog() -eq 'OK') { [Console]::Out.Write($d.SelectedPath); exit 0 } else { exit 3 }"
)


class PickerUnavailable(Exception):
    """There is no system dialog to use here (or it could not be started)."""


class PickerBusy(Exception):
    """A folder dialog is already open."""


_open = threading.Lock()  # held while a dialog is open
_running: subprocess.Popen | None = None  # the program showing it
_closed_by_us = False  # `cancel` ended it: that is the person closing it, not a failure


def _command(platform: str, prompt: str, start: str, which=shutil.which) -> tuple[list[str], dict[str, str]] | None:
    """(arguments, extra environment) that open the dialog, or None if this system has no way to."""
    if platform == "darwin":
        argv = ["osascript"]
        for line in _MAC_SCRIPT:
            argv += ["-e", line]
        return argv + [prompt, start], {}
    if platform.startswith("win"):
        env = {"PHOTOCATALOG_PROMPT": prompt, "PHOTOCATALOG_START": start}
        return ["powershell", "-NoProfile", "-STA", "-Command", _WINDOWS_SCRIPT], env
    if which("zenity"):
        argv = ["zenity", "--file-selection", "--directory", f"--title={prompt}"]
        return (argv + [f"--filename={start.rstrip('/')}/"] if start else argv), {}
    if which("kdialog"):
        return ["kdialog", "--title", prompt, "--getexistingdirectory", start or str(Path.home())], {}
    return None


def _cancelled(platform: str, returncode: int, stderr: str) -> bool:
    """Did the person close the dialog (as opposed to it failing to open)?"""
    if platform == "darwin":
        return "(-128)" in stderr  # AppleScript's "User canceled."
    if platform.startswith("win"):
        return returncode == 3
    return returncode == 1 and not stderr.strip()  # zenity and kdialog: 1 is "Cancel"


def choose_folder(prompt: str, start: str = "") -> str | None:
    """The folder the person chose, or None if they closed the dialog (or `cancel` did). `start` is a
    folder to open in. Blocks until the person answers. Raises `PickerBusy` if another is open,
    `PickerUnavailable` if there is no dialog to show."""
    global _running, _closed_by_us
    command = _command(sys.platform, prompt, start)
    if command is None:
        raise PickerUnavailable("no folder dialog on this system")
    argv, extra = command
    if not _open.acquire(blocking=False):
        raise PickerBusy()
    try:
        _closed_by_us = False
        try:
            program = subprocess.Popen(
                argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                text=True, encoding="utf-8", errors="replace", env={**os.environ, **extra},
            )
        except OSError as exc:  # no such program (FileNotFoundError is one), or it cannot be started
            raise PickerUnavailable(str(exc)) from exc
        _running = program
        try:
            stdout, stderr = program.communicate(timeout=TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            program.kill()
            program.communicate()
            return None
        finally:
            _running = None
        if _closed_by_us:
            return None
    finally:
        _open.release()
    if program.returncode == 0:
        chosen = (stdout or "").strip()
        if not chosen:
            return None
        return chosen if len(chosen) <= 1 else chosen.rstrip("/\\") or chosen  # macOS ends a folder with "/"
    if _cancelled(sys.platform, program.returncode, stderr or ""):
        return None
    logger.warning("the folder dialog could not be shown (exit %s): %s", program.returncode, (stderr or "").strip()[:300])
    raise PickerUnavailable(f"exit {program.returncode}")


def cancel() -> bool:
    """Close the dialog that is open, as if the person had pressed Cancel in it: the page asks for this
    when its own window is told to close, because the dialog may not have the keyboard (it can sit
    behind the browser, which keeps the focus). False if none is open."""
    global _closed_by_us
    program = _running
    if program is None or program.poll() is not None:
        return False
    _closed_by_us = True
    program.terminate()
    return True
