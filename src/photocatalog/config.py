import os
import sys
from pathlib import Path

APP_NAME = "photocatalog"
DATA_DIR_ENV = "PHOTOCATALOG_DATA_DIR"
PROFILE_ENV = "PHOTOCATALOG_CONFIG"


def legacy_data_dir() -> Path:
    """Where versions before the profile kept everything. An existing one is kept, never moved."""
    return Path.home() / ".photocatalog"


def standard_data_dir() -> Path:
    """The OS's own place for application data (catalog, thumbnails, logs)."""
    home = Path.home()
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "Photocatalog"
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local") / "Photocatalog"
    return Path(os.environ.get("XDG_DATA_HOME") or home / ".local" / "share") / APP_NAME


def standard_config_dir() -> Path:
    """The OS's own place for the user's settings file."""
    home = Path.home()
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "Photocatalog"
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA") or home / "AppData" / "Roaming") / "Photocatalog"
    return Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config") / APP_NAME


def profile_path() -> Path:
    """The settings file (it may not exist: everything has a default)."""
    override = os.environ.get(PROFILE_ENV)
    return Path(override).expanduser() if override else standard_config_dir() / "config.toml"


def default_data_dir() -> Path:
    """Environment variable, else an existing legacy ``~/.photocatalog`` (so nobody's catalog is
    stranded), else the OS standard location. The profile's ``data_dir`` is applied on top."""
    override = os.environ.get(DATA_DIR_ENV)
    if override:
        return Path(override).expanduser()
    legacy = legacy_data_dir()
    return legacy if legacy.is_dir() else standard_data_dir()


def set_data_dir(path: Path) -> None:
    """Point the catalog, thumbnails and logs at ``path`` (they all live under it)."""
    global DATA_DIR, DEFAULT_DB_PATH, THUMBNAILS_DIR, LOG_DIR, LOG_FILE
    DATA_DIR = Path(path)
    DEFAULT_DB_PATH = DATA_DIR / "catalog.db"
    THUMBNAILS_DIR = DATA_DIR / "thumbnails"
    LOG_DIR = DATA_DIR / "logs"
    LOG_FILE = LOG_DIR / "photocatalog.log"


set_data_dir(default_data_dir())
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 3

DEFAULT_OLLAMA_URL = "http://localhost:11434/api/chat"
OLLAMA_URL = DEFAULT_OLLAMA_URL
OLLAMA_URL_FROM_PROFILE = False  # True when the settings file names the address: then nothing swaps it
# Where tagging is done. "ollama" (this machine or another one, OLLAMA_URL) or "openai": any server
# speaking the OpenAI chat API, which sends the photo OUT of this program (see providers.py).
PROVIDER_KIND = "ollama"
PROVIDER_URL = None  # for "openai": the API base, e.g. https://api.openai.com/v1
PROVIDER_STRUCTURED = "json_schema"  # how the reply is constrained: json_schema | json_object | none
PROVIDER_CONCURRENCY = 1  # photos in flight at once: 1 for a single local model (measured: parallel gains nothing)
PROVIDER_RPM = None  # at most this many requests per minute, or None
PROVIDER_PRICE_IN = None  # price per million input tokens, as the user enters it; None: unknown
PROVIDER_PRICE_OUT = None  # price per million output tokens
PROVIDER_CURRENCY = ""  # only a label for the two prices above
MAX_CONCURRENCY = 16
SAMPLE_PHOTOS = 3  # photos tagged first to measure speed and tokens before the user is asked to go on
# Vision models known to work with the tagging prompt, fastest first. The first is the default and the
# browser's model picker lists these first, in this order. Median seconds per photo on one 32 GB Mac,
# 100 mixed RAW/JPEG photos: gemma3:4b 3.3, qwen3-vl:8b-instruct 6.9, qwen3-vl:8b ~28 (it reasons).
# Speed is not quality: gemma3:4b agrees with the instruct model on about half of the tags and misses
# more microphones and banners, so a profile's `[tagging] model` overrides the default.
MODELS_BY_SPEED = ("gemma3:4b", "qwen3-vl:8b-instruct", "qwen3-vl:8b")
DEFAULT_VISION_MODEL = MODELS_BY_SPEED[0]
# Bursts (bursts.py): shots of one camera no more than this many seconds apart belong together.
# The profile's `[bursts]` can change both; BURST_AUTO runs the detection at the end of a scan.
BURST_GAP_SECONDS = 3.0
BURST_AUTO = True
SELECTION_HISTORY_KEPT = 50  # actions kept per selection for undo/redo; older ones are dropped
REMOVE_BACKUPS_KEPT = 3  # safety copies kept from removing selections in the grid; older ones are deleted
MODEL_FROM_PROFILE = False  # True when the profile's `[tagging] model` chose it: then it is never swapped
VISION_TIMEOUT_SECONDS = 600
VISION_MAX_RETRIES = 2

# Context window asked of Ollama. qwen3-vl defaults to 262144 tokens, for which Ollama reserves a
# ~46 GB KV cache (the 8B model itself is 6 GB): half of it ran on the CPU and a 32 GB Mac swapped.
# A photo needs ~1.2k tokens for image + prompt, and the thinking model up to ~3k more to reason.
VISION_NUM_CTX = 8192

# Longest side of the JPEG sent to the vision model, and its quality.
VISION_IMAGE_MAX_DIMENSION = 896
VISION_IMAGE_QUALITY = 85

# Settings a profile (profile.py) can change; the defaults are neutral, nothing here is anyone's habit.
UI_LANGUAGE = None  # None: follow the browser, falling back to Italian
TAG_LANGUAGE = "English"  # the language the model writes tags in


def tag_language_is_english() -> bool:
    """One test for 'tags are English' (default prompt, plural/singular merging). Empty counts as English."""
    return TAG_LANGUAGE.strip().lower() in ("english", "en", "")
PROMPT_OVERRIDE = None  # a complete replacement for vision.PROMPT
TAG_ALIASES: dict[str, str] = {}  # synonym -> canonical tag, merged by `tags consolidate`
DATE_SOURCES = None  # None: every source (`dates infer` is only ever run on request)
DATE_FILENAME_PATTERNS: list[str] = []  # extra regexes with three groups: year, month, day
SCAN_EXCLUDE: list[str] = []  # folder/file patterns the scan leaves out (FR-32)
DATE_CAMERAS: dict[str, str] = {}  # folder name -> camera model, for folders with no dated photo
# INV-2: the viewer may move a photo to the Trash or rewrite a JPEG's date and keywords only when the
# user has switched it on in the profile ([files] allow_changes). Off by default.
FILES_ALLOW_CHANGES = False

THUMBNAIL_SIZE = (320, 320)

SUPPORTED_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff",
    # RAW formats: handled via their embedded JPEG preview, not full demosaicing.
    ".arw", ".cr2", ".cr3", ".nef", ".raf",
}

# Not 5000: macOS's AirPlay Receiver listens there and answers 403 on IPv6 (so
# http://localhost:5000 fails even while our server is up on 127.0.0.1).
DEFAULT_PORT = 8765

DEFAULT_PAGE_SIZE = 60

# How often a long-running scan stage logs its progress (also shown on the CLI's stderr).
PROGRESS_LOG_INTERVAL_SECONDS = 5
