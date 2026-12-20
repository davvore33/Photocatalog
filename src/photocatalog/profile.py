"""The user's profile: a TOML file that overrides the defaults in config.py.

Everything has a default, so the file is optional. A typo in it is an error with a message, never
silently ignored: a misspelled key that did nothing would look like a bug in the program.
"""
import math
import re
from pathlib import Path

from . import config
from .tags import MAX_TAG_LENGTH, normalize_name

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib


class ProfileError(ValueError):
    pass


# key -> accepted types. A table maps to a nested dict of the same shape.
_SCHEMA = {
    "data_dir": str,
    "language": str,
    "page_size": int,
    "tagging": {
        "model": str,
        "ollama_url": str,
        "timeout_seconds": int,
        "language": str,
        "prompt": str,
    },
    "provider": {
        "kind": str, "base_url": str, "structured_output": str,
        "concurrency": int, "requests_per_minute": int,
        "price_input_per_million": float, "price_output_per_million": float, "currency": str,
    },
    "scan": {"exclude": list},
    "files": {"allow_changes": bool},
    "tags": {"aliases": dict},
    "dates": {"sources": list, "filename_patterns": list, "cameras": dict},
    "bursts": {"gap_seconds": float, "auto": bool},
}


def _check(table: dict, schema: dict, where: str) -> None:
    for key, value in table.items():
        label = f"{where}{key}"
        if key not in schema:
            known = ", ".join(sorted(schema))
            raise ProfileError(f"unknown setting {label!r} (known here: {known})")
        expected = schema[key]
        if isinstance(expected, dict):
            if not isinstance(value, dict):
                raise ProfileError(f"{label!r} must be a table ([{label}]), not a single value")
            _check(value, expected, label + ".")
        elif expected is float and isinstance(value, (int, float)) and not isinstance(value, bool):
            continue  # TOML writes 3 for 3.0
        elif expected is bool:
            if not isinstance(value, bool):
                raise ProfileError(f"{label!r} must be true or false, got {type(value).__name__}")
        elif isinstance(value, bool) or not isinstance(value, expected):
            raise ProfileError(f"{label!r} must be a {expected.__name__}, got {type(value).__name__}")


def _check_strings(values: dict | list, label: str, *, pairs: bool) -> None:
    items = values.items() if pairs else enumerate(values)
    for key, value in items:
        if not isinstance(value, str) or (pairs and not isinstance(key, str)):
            raise ProfileError(f"{label!r} must contain only text")


def _check_provider(table: dict) -> None:
    from .providers import STRUCTURED_MODES

    if not 1 <= table.get("concurrency", 1) <= config.MAX_CONCURRENCY:
        raise ProfileError(f"provider.concurrency must be between 1 and {config.MAX_CONCURRENCY}")
    if table.get("requests_per_minute", 1) < 1:
        raise ProfileError("provider.requests_per_minute must be at least 1")
    for key in ("price_input_per_million", "price_output_per_million"):
        if not math.isfinite(table.get(key, 0)) or table.get(key, 0) < 0:
            raise ProfileError(f"provider.{key} must be a number, zero or more")
    kind = table.get("kind", "ollama")
    if kind not in ("ollama", "openai"):
        raise ProfileError(f"provider.kind is {kind!r}; it can be 'ollama' or 'openai'")
    only_openai = ("base_url", "structured_output", "currency", "price_input_per_million", "price_output_per_million")
    if kind == "ollama" and any(key in table for key in only_openai):
        raise ProfileError("provider.base_url, structured_output and the prices are for kind = 'openai'; "
                           "Ollama's address is tagging.ollama_url and it has no price")
    if kind == "openai":
        url = table.get("base_url", "")
        if not url.startswith(("http://", "https://")):
            raise ProfileError("provider.base_url is needed for kind = 'openai', e.g. https://api.openai.com/v1")
        from .providers import is_cleartext_remote

        if is_cleartext_remote(url):
            raise ProfileError(f"provider.base_url {url!r} is plain http to a host outside your own network: "
                               "the photos and the key would travel unencrypted; use https://")
        if table.get("structured_output", "json_schema") not in STRUCTURED_MODES:
            raise ProfileError(f"provider.structured_output must be one of {', '.join(STRUCTURED_MODES)}")


def load(path: Path | None = None) -> dict:
    """Parse and validate the profile. A missing file is an empty profile."""
    path = Path(path) if path else config.profile_path()
    if not path.is_file():
        return {}
    try:
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
    except tomllib.TOMLDecodeError as exc:
        raise ProfileError(f"{path}: not valid TOML ({exc})") from exc
    try:
        _check(data, _SCHEMA, "")
        if data.get("page_size", 1) < 1:
            raise ProfileError("'page_size' must be at least 1")
        if data.get("tagging", {}).get("timeout_seconds", 1) < 1:
            raise ProfileError("'tagging.timeout_seconds' must be at least 1")
        if "language" in data:
            from .viewer.i18n import TRANSLATIONS

            if data["language"] not in TRANSLATIONS:
                raise ProfileError(f"'language' is {data['language']!r}; the interface is available in {', '.join(TRANSLATIONS)}")
        _check_provider(data.get("provider", {}))
        _check_strings(data.get("scan", {}).get("exclude", []), "scan.exclude", pairs=False)
        if any(not p.strip().strip("/\\") for p in data.get("scan", {}).get("exclude", [])):
            raise ProfileError("scan.exclude has an empty pattern, which would leave out everything")
        gap = data.get("bursts", {}).get("gap_seconds", 1)
        if not (math.isfinite(gap) and gap > 0):  # TOML allows nan and inf
            raise ProfileError("'bursts.gap_seconds' must be a number of seconds more than 0")
        if "sources" in data.get("dates", {}) and not data["dates"]["sources"]:
            raise ProfileError("'dates.sources' is empty; list at least one source, or leave the setting out")
        _check_strings(data.get("tags", {}).get("aliases", {}), "tags.aliases", pairs=True)
        for alias, canonical in data.get("tags", {}).get("aliases", {}).items():
            if not normalize_name(alias) or not normalize_name(canonical):
                raise ProfileError(f"tags.aliases {alias!r} = {canonical!r}: a tag name is 2-{MAX_TAG_LENGTH} letters, without punctuation like , ; : /")
        _check_strings(data.get("dates", {}).get("cameras", {}), "dates.cameras", pairs=True)
        _check_strings(data.get("dates", {}).get("filename_patterns", []), "dates.filename_patterns", pairs=False)
        _check_strings(data.get("dates", {}).get("sources", []), "dates.sources", pairs=False)
        from .dates import ALL_SOURCES

        for source in data.get("dates", {}).get("sources", []):
            if source not in ALL_SOURCES:
                raise ProfileError(f"dates.sources has {source!r}; the sources are {', '.join(ALL_SOURCES)}")
        for pattern in data.get("dates", {}).get("filename_patterns", []):
            try:
                if re.compile(pattern).groups != 3:
                    raise ProfileError(f"dates.filename_patterns {pattern!r} needs exactly three groups: year, month, day")
            except re.error as exc:
                raise ProfileError(f"dates.filename_patterns {pattern!r} is not a valid pattern ({exc})") from exc
    except ProfileError as exc:
        raise ProfileError(f"{path}: {exc}") from exc
    return data


def apply(profile: dict) -> None:
    """Copy what the profile sets into config; what it leaves out keeps its default."""
    if "data_dir" in profile and not _env_data_dir():
        config.set_data_dir(Path(profile["data_dir"]).expanduser())
    if "language" in profile:
        config.UI_LANGUAGE = profile["language"]
    if "page_size" in profile:
        config.DEFAULT_PAGE_SIZE = profile["page_size"]
    tagging = profile.get("tagging", {})
    if "model" in tagging:
        config.DEFAULT_VISION_MODEL = tagging["model"]
        config.MODEL_FROM_PROFILE = True
    if "ollama_url" in tagging:
        config.OLLAMA_URL = tagging["ollama_url"]
        config.OLLAMA_URL_FROM_PROFILE = True
    if "timeout_seconds" in tagging:
        config.VISION_TIMEOUT_SECONDS = tagging["timeout_seconds"]
    if "language" in tagging:
        config.TAG_LANGUAGE = tagging["language"]
    if "prompt" in tagging:
        config.PROMPT_OVERRIDE = tagging["prompt"]
    provider = profile.get("provider", {})
    if "kind" in provider:
        config.PROVIDER_KIND = provider["kind"]
    if "base_url" in provider:
        config.PROVIDER_URL = provider["base_url"].strip().rstrip("/")
    if "structured_output" in provider:
        config.PROVIDER_STRUCTURED = provider["structured_output"]
    if "concurrency" in provider:
        config.PROVIDER_CONCURRENCY = provider["concurrency"]
    if "requests_per_minute" in provider:
        config.PROVIDER_RPM = provider["requests_per_minute"]
    if "price_input_per_million" in provider:
        config.PROVIDER_PRICE_IN = float(provider["price_input_per_million"])
    if "price_output_per_million" in provider:
        config.PROVIDER_PRICE_OUT = float(provider["price_output_per_million"])
    if "currency" in provider:
        config.PROVIDER_CURRENCY = provider["currency"].strip()
    if "allow_changes" in profile.get("files", {}):
        config.FILES_ALLOW_CHANGES = profile["files"]["allow_changes"]
    if "exclude" in profile.get("scan", {}):
        config.SCAN_EXCLUDE = list(profile["scan"]["exclude"])
    if "aliases" in profile.get("tags", {}):
        # tags are stored normalized (lowercase, single spaces), so the synonym table must match them
        config.TAG_ALIASES = {normalize_name(a): normalize_name(c) for a, c in profile["tags"]["aliases"].items()}
    bursts = profile.get("bursts", {})
    if "gap_seconds" in bursts:
        config.BURST_GAP_SECONDS = float(bursts["gap_seconds"])
    if "auto" in bursts:
        config.BURST_AUTO = bursts["auto"]
    dates = profile.get("dates", {})
    if "sources" in dates:
        config.DATE_SOURCES = tuple(dates["sources"])
    if "filename_patterns" in dates:
        config.DATE_FILENAME_PATTERNS = list(dates["filename_patterns"])
    if "cameras" in dates:
        config.DATE_CAMERAS = dict(dates["cameras"])
    from . import firstrun  # after data_dir: the saved choice of the setup page lives in the data folder

    firstrun.apply_saved(profile)


def _env_data_dir() -> bool:
    import os

    return bool(os.environ.get(config.DATA_DIR_ENV))


def load_and_apply(path: Path | None = None) -> dict:
    profile = load(path)
    apply(profile)
    return profile
