"""The first run (FR-10): what the machine can do, what Ollama has, and what the person chose.

The viewer's setup page is built on this. Nothing here sends a photo anywhere. Downloading a model asks
the Ollama server the person named (this machine's by default) to fetch it from Ollama's library, which
is why only the models of `config.MODELS_BY_SPEED` can be asked for and only after a click.

The choice is kept in `setup.json` in the data folder, not in the settings file: that file is the
person's, with their comments, and a program does not rewrite it. The settings file still wins for every
value it holds (`apply_saved`).
"""
import json
import logging
import os
import subprocess
import sys
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urlsplit

import requests

from . import config, providers

logger = logging.getLogger(__name__)

MODES = ("local", "network", "remote", "none")

# What each known model needs (the nominal 8 and 16 GB less a margin: the system reports a little under the
# size on the box, an 8 GB PC reads 7.4-7.9), and how fast it was on the author's machine (a 32 GB Mac, 100 mixed
# photos: CLAUDE.md, "Models by speed"). Seconds per photo are a guide, not a promise: the scan measures
# them again on this machine before it asks to go on (FR-22).
MODEL_NEEDS = {
    "gemma3:4b": {"min_ram_gb": 7, "seconds": 3.3},
    "qwen3-vl:8b-instruct": {"min_ram_gb": 15, "seconds": 6.9},
    "qwen3-vl:8b": {"min_ram_gb": 15, "seconds": 28.0},  # reasons before it answers: never the one suggested
}


# ---- the machine -----------------------------------------------------------------------------------------


def ram_gb() -> float | None:
    """Memory of this machine in GB, or None when it cannot be read."""
    try:
        if sys.platform == "darwin":
            out = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=5)
            return int(out.stdout.strip()) / 1024**3
        if sys.platform.startswith("linux"):
            with open("/proc/meminfo", encoding="ascii") as fh:
                for line in fh:
                    if line.startswith("MemTotal:"):
                        return int(line.split()[1]) / 1024**2  # kB
        if os.name == "nt":
            import ctypes

            class _Memory(ctypes.Structure):
                _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong), ("total", ctypes.c_ulonglong),
                            ("avail", ctypes.c_ulonglong), ("page_total", ctypes.c_ulonglong),
                            ("page_avail", ctypes.c_ulonglong), ("virtual_total", ctypes.c_ulonglong),
                            ("virtual_avail", ctypes.c_ulonglong), ("ext", ctypes.c_ulonglong)]

            info = _Memory()
            info.length = ctypes.sizeof(_Memory)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(info)):
                return info.total / 1024**3
    except (OSError, ValueError, subprocess.SubprocessError, IndexError):
        logger.warning("could not read the memory of this machine", exc_info=True)
    return None


@dataclass
class Recommendation:
    model: str | None  # None: this machine is too small for a local model
    seconds: float | None  # per photo, as measured on the author's machine
    better: str | None  # a slower, richer model this machine can also run
    better_seconds: float | None
    enough: bool  # False when the memory is known and below every model's need


def recommend(ram: float | None) -> Recommendation:
    """The model to suggest for this much memory: the fastest known one when it fits, and the next one when
    there is room for it. Memory not readable: the fastest, which is the one that fits the most machines."""
    known = [m for m in config.MODELS_BY_SPEED if m in MODEL_NEEDS]
    if not known:
        return Recommendation(None, None, None, None, True)
    fits = [m for m in known if ram is None or ram >= MODEL_NEEDS[m]["min_ram_gb"]]
    if not fits:
        return Recommendation(None, None, None, None, False)
    first = fits[0]
    better = fits[1] if len(fits) > 1 else None
    return Recommendation(first, MODEL_NEEDS[first]["seconds"],
                          better, MODEL_NEEDS[better]["seconds"] if better else None, True)


# ---- the saved choice ------------------------------------------------------------------------------------


def _state_path():
    return config.DATA_DIR / "setup.json"


def state() -> dict:
    """What was saved: {"done", "mode", "ollama_url", "at"}. Missing or unreadable: not done."""
    try:
        data = json.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"done": False, "mode": None, "ollama_url": None, "at": None}
    if not isinstance(data, dict) or data.get("mode") not in MODES:
        return {"done": False, "mode": None, "ollama_url": None, "at": None}
    url = data.get("ollama_url")
    return {"done": True, "mode": data["mode"], "ollama_url": url if isinstance(url, str) and url else None,
            "at": data.get("at")}


def is_done() -> bool:
    return state()["done"]


def valid_ollama_url(url: str) -> bool:
    try:
        parts = urlsplit(url.strip())
        parts.port  # noqa: B018 - a bad port raises here, not at urlsplit
    except ValueError:  # `http://[::1`, `http://host:abc`
        return False
    return parts.scheme in ("http", "https") and bool(parts.hostname) and not parts.username


def chat_url(address: str) -> str:
    """The address `config.OLLAMA_URL` holds: the server's own (`http://host:11434`) gets `/api/chat`; one that
    already has a path is the person's and is kept as it is."""
    parts = urlsplit(address.strip())
    if parts.path in ("", "/"):
        return f"{parts.scheme}://{parts.netloc}/api/chat"
    return address.strip()


def save(mode: str, ollama_url: str | None = None) -> None:
    """Keep the choice. `ollama_url` is the other computer's address for the "network" mode."""
    if mode not in MODES:
        raise ValueError(f"unknown mode {mode!r}")
    if mode == "network" and not (ollama_url and valid_ollama_url(ollama_url)):
        raise ValueError("the address of the other computer must be http:// or https:// and a host")
    data = {"mode": mode, "ollama_url": ollama_url.strip() if mode == "network" and ollama_url else None,
            "at": datetime.now(timezone.utc).isoformat()}
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def refresh_url(from_profile: bool | None = None) -> None:
    """Set `config.OLLAMA_URL` from what applies now: the settings file's address if it names one (the file
    wins), else the other computer's chosen in the setup page, else the default. Called when the profile is
    loaded and on every save, so choosing "this computer" again does not keep using the old address."""
    if from_profile is None:
        from_profile = config.OLLAMA_URL_FROM_PROFILE
    if from_profile:
        return
    saved = state()
    if saved["mode"] == "network" and saved["ollama_url"]:
        config.OLLAMA_URL = chat_url(saved["ollama_url"])
    else:
        config.OLLAMA_URL = config.DEFAULT_OLLAMA_URL


def apply_saved(profile_data: dict) -> None:
    """Called by the profile loader after it applied the settings file."""
    refresh_url("ollama_url" in profile_data.get("tagging", {}))


def tagging_by_default() -> bool:
    """False when the person chose "no tagging": the scan page then leaves its tagging box unticked."""
    return state()["mode"] != "none"


# ---- what Ollama has -------------------------------------------------------------------------------------


def detect(url: str | None = None) -> dict:
    """{"reachable", "models": [names that read images or may], "url"} for the Ollama server at `url`."""
    url = _base(url or config.OLLAMA_URL)  # the server, not the chat endpoint: that is what the person reads
    models = providers.ollama_models(url, use_cache=False)
    if models is None:
        return {"reachable": False, "models": [], "url": url}
    return {"reachable": True, "url": url,
            "models": [m["name"] for m in providers.by_speed(models) if m["vision"] is not False]}


# ---- downloading a model ---------------------------------------------------------------------------------

_lock = threading.Lock()
_pull = {"model": None, "status": "idle", "completed": 0, "total": 0, "message": "", "error": None}


def pull_status() -> dict:
    with _lock:
        return dict(_pull)


def start_pull(model: str, url: str | None = None) -> bool:
    """Ask the Ollama server to download one of the known models, in the background. False if a download is
    already running. Only the models of `config.MODELS_BY_SPEED` are accepted: this is a button, not a way to
    ask a server for anything."""
    if model not in config.MODELS_BY_SPEED:
        raise ValueError(f"{model!r} is not one of the models this setup offers")
    base = _base(url or config.OLLAMA_URL)
    with _lock:
        if _pull["status"] == "running":
            return False
        _pull.update(model=model, status="running", completed=0, total=0, message="", error=None)
    threading.Thread(target=_run_pull, args=(model, base), daemon=True).start()
    return True


def _base(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def _run_pull(model: str, base: str) -> None:
    try:
        # No overall timeout: a model is gigabytes. A silent connection is what gives up.
        with requests.post(f"{base}/api/pull", json={"model": model, "stream": True}, stream=True,
                           timeout=(5, 120)) as resp:
            resp.raise_for_status()
            for raw in resp.iter_lines():
                if not raw:
                    continue
                try:
                    event = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("error"):
                    raise RuntimeError(str(event["error"]))
                with _lock:
                    _pull["message"] = str(event.get("status", ""))
                    if event.get("total"):
                        _pull["total"] = int(event["total"])
                        _pull["completed"] = int(event.get("completed") or 0)
        with _lock:
            _pull.update(status="done", message="success")
        logger.info("model %s downloaded", model)
    except Exception as exc:  # noqa: BLE001 - any failure (a malformed event too) must end the download, or "busy" lasts for ever
        logger.warning("could not download %s: %s", model, exc)
        with _lock:
            _pull.update(status="error", error=str(exc))
