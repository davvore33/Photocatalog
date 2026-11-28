from pathlib import Path

DATA_DIR = Path.home() / ".photocatalog"
DEFAULT_DB_PATH = DATA_DIR / "catalog.db"
THUMBNAILS_DIR = DATA_DIR / "thumbnails"
LOG_DIR = DATA_DIR / "logs"
LOG_FILE = LOG_DIR / "photocatalog.log"
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 3

OLLAMA_URL = "http://localhost:11434/api/chat"
DEFAULT_VISION_MODEL = "qwen3-vl:8b"
VISION_TIMEOUT_SECONDS = 600
VISION_MAX_RETRIES = 2

# Context window asked of Ollama. qwen3-vl defaults to 262144 tokens, for which Ollama reserves a
# ~46 GB KV cache (the 8B model itself is 6 GB): half of it ran on the CPU and a 32 GB Mac swapped.
# A photo needs ~1.2k tokens for image + prompt, and the thinking model up to ~3k more to reason.
VISION_NUM_CTX = 8192

# Longest side of the JPEG sent to the vision model, and its quality.
VISION_IMAGE_MAX_DIMENSION = 896
VISION_IMAGE_QUALITY = 85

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
