"""Where a photo goes to be described: the inference providers behind one interface (FR-20).

A provider makes ONE attempt to get the model's reply for an image and a prompt. Everything shared
(preparing the image, retrying, reading the tags out of the reply, the error classes) lives in
``vision``; a provider only knows its own wire format. Raise ``vision.VisionUnavailable`` for a
failure that every other image would hit too (server down, model missing); let transport errors
(``requests.RequestException``) and bad replies (``VisionError``, ``KeyError``, ``ValueError``)
escape as they are, they are retried and then reported against the one image.
"""
import ipaddress
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from urllib.parse import urlsplit
from typing import Protocol

import requests

from . import config, keystore, vision


class Provider(Protocol):
    name: str
    remote: bool  # photos leave this machine and its network
    tokens_in: int  # what the server reported using, summed (0 if it does not say)
    tokens_out: int
    usage_calls: int  # how many requests reported it

    def describe(self) -> str:
        """One line for the user: which service photos go to."""

    def chat(self, image_b64: str, prompt: str, model: str) -> str:
        """One attempt: the model's reply text for this image and prompt."""

    def unreachable(self, exc: Exception) -> str:
        """The message for 'could not connect even after retrying'."""


class RateLimiter:
    """Spaces request starts out across threads: at most ``per_minute`` a minute (None: no limit), and
    everyone holds back after ``pause`` (a service that answered 429 means it for all of them)."""

    def __init__(self, per_minute: int | None = None):
        self.interval = 60.0 / per_minute if per_minute else 0.0
        self._lock = threading.Lock()
        self._next = 0.0

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next)
            self._next = start + self.interval
        if start > now:
            time.sleep(start - now)

    def pause(self, seconds: float) -> None:
        with self._lock:
            self._next = max(self._next, time.monotonic() + seconds)


class _Metered:
    """What a provider reports back about its use, for the pre-run estimate (FR-22)."""

    remote = False

    def __init__(self):
        self.tokens_in = 0
        self.tokens_out = 0
        self.usage_calls = 0  # requests that reported their token use
        self.limiter = RateLimiter(None)
        self._usage_lock = threading.Lock()

    def _add_usage(self, tokens_in, tokens_out) -> None:
        if isinstance(tokens_in, int) and isinstance(tokens_out, int):  # a server may not report them
            with self._usage_lock:
                self.tokens_in += tokens_in
                self.tokens_out += tokens_out
                self.usage_calls += 1


class OllamaProvider(_Metered):
    """Ollama's /api/chat, on this machine or another one."""

    name = "ollama"

    def __init__(self, url: str | None = None):
        super().__init__()
        self.url = url or config.OLLAMA_URL

    def describe(self) -> str:
        return f"Ollama at {self.url}"

    def chat(self, image_b64: str, prompt: str, model: str) -> str:
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": prompt, "images": [image_b64]}],
            "format": vision.TAGS_SCHEMA,
            "options": {"num_ctx": config.VISION_NUM_CTX},
            "stream": False,
        }
        resp = requests.post(self.url, json=payload, timeout=config.VISION_TIMEOUT_SECONDS)
        if resp.status_code == 404:
            raise vision.VisionUnavailable(
                f"Ollama answered 404: is the model {model!r} pulled? (try: ollama pull {model})"
            )
        resp.raise_for_status()
        body = resp.json()
        self._add_usage(body.get("prompt_eval_count"), body.get("eval_count"))
        return body["message"]["content"]

    def unreachable(self, exc: Exception) -> str:
        return f"cannot reach Ollama at {self.url} (is it running?): {exc}"


_models_cache: dict = {"at": 0.0, "url": None, "models": None}
MODELS_CACHE_SECONDS = 30.0


def ollama_models(url: str | None = None, timeout: float = 3.0, use_cache: bool = True) -> list[dict] | None:
    """The models the Ollama server has pulled, for the browser's model picker.

    Each is {"name", "vision"}: vision is True/False when the server says whether the model reads
    images (recent Ollama reports `capabilities`), None when it does not say. Returns None when
    the server cannot be reached, so the caller can say that rather than show an empty list.
    A list is kept for MODELS_CACHE_SECONDS (the scan page asks on every load); a failure is not."""
    url = url or config.OLLAMA_URL
    now = time.monotonic()
    if use_cache and _models_cache["url"] == url and now - _models_cache["at"] < MODELS_CACHE_SECONDS:
        return _models_cache["models"]

    parts = urlsplit(url)
    base = f"{parts.scheme}://{parts.netloc}"
    models: list[dict] | None
    try:
        resp = requests.get(f"{base}/api/tags", timeout=timeout)
        resp.raise_for_status()
        names = sorted(m["name"] for m in resp.json().get("models", []) if m.get("name"))

        def vision_of(name: str) -> bool | None:
            try:
                shown = requests.post(f"{base}/api/show", json={"model": name}, timeout=timeout)
                capabilities = shown.json().get("capabilities") if shown.ok else None
                if isinstance(capabilities, list):
                    return "vision" in capabilities
            except (requests.RequestException, ValueError):
                pass
            return None

        # One request per model, side by side: a slow one must not hold up the page for the rest.
        with ThreadPoolExecutor(max_workers=8) as pool:
            visions = list(pool.map(vision_of, names))
        models = [{"name": n, "vision": v} for n, v in zip(names, visions)]
    except (requests.RequestException, ValueError, KeyError, AttributeError):
        # Not cached: the page tells the user to start Ollama, and the next load must see it running.
        return None

    _models_cache.update(at=now, url=url, models=models)
    return models


def by_speed(models: list[dict]) -> list[dict]:
    """The picker's order: the models of config.MODELS_BY_SPEED first, fastest first, then the
    rest as given (alphabetical, from ollama_models)."""
    rank = {name: i for i, name in enumerate(config.MODELS_BY_SPEED)}
    return sorted(models, key=lambda m: rank.get(m["name"], len(rank)))


def default_model(models: list[dict] | None = None) -> str:
    """The model to use when none was asked for. A model the profile chose is kept as it is. The
    built-in default is used when Ollama has it; when it does not but has another model of
    config.MODELS_BY_SPEED (an install that predates the default), the fastest of those, so a scan
    does not stop on a 404. Ollama not answering, or none of them pulled: the default, and the
    error then says how to pull it. `models` is ollama_models()' answer if the caller has it."""
    default = config.DEFAULT_VISION_MODEL
    if config.MODEL_FROM_PROFILE or config.PROVIDER_KIND != "ollama":
        return default
    if models is None:
        models = ollama_models()
    pulled = {m["name"] for m in models or [] if m["vision"] is not False}
    if default in pulled:
        return default
    return next((name for name in config.MODELS_BY_SPEED if name in pulled), default)


STRUCTURED_MODES = ("json_schema", "json_object", "none")

_OUT_OF_CREDIT_RE = re.compile(r"insufficient[_ ]quota|billing|credit|exceeded your current quota", re.I)


def _retry_after(resp) -> float:
    """Seconds the server asked us to wait (at most a minute); a few seconds if it did not say."""
    try:
        return min(max(float(resp.headers.get("Retry-After", "")), 0.0), 60.0)
    except (TypeError, ValueError, AttributeError):
        return 5.0


def is_private_host(host: str) -> bool:
    """A host that is plausibly on your own machine or network, where plain http is acceptable."""
    host = host.strip("[]").lower()
    if host == "localhost" or "." not in host and ":" not in host:
        return True
    if host.endswith((".local", ".lan", ".home.arpa", ".internal")):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback or ip.is_link_local


def is_cleartext_remote(base_url: str) -> bool:
    parts = urlsplit(base_url)
    return parts.scheme == "http" and not is_private_host(parts.hostname or "")


class OpenAIProvider(_Metered):
    """Any server speaking the OpenAI chat API: OpenAI itself, and many others (LM Studio, vLLM,
    llama.cpp, OpenRouter...). The photo is sent to ``base_url``; the key, if any, as a bearer token."""

    name = "openai"
    remote = True

    def __init__(self, base_url: str, api_key: str | None = None, structured: str = "json_schema"):
        super().__init__()
        base = base_url.rstrip("/")
        self.base_url = base
        self.url = base if base.endswith("/chat/completions") else base + "/chat/completions"
        self.api_key = api_key
        self.structured = structured

    def describe(self) -> str:
        return f"OpenAI-compatible server at {self.base_url}"

    def _response_format(self) -> dict | None:
        if self.structured == "json_schema":
            schema = {**vision.TAGS_SCHEMA, "additionalProperties": False}
            return {"type": "json_schema", "json_schema": {"name": "tags", "strict": True, "schema": schema}}
        if self.structured == "json_object":
            return {"type": "json_object"}
        return None

    def chat(self, image_b64: str, prompt: str, model: str) -> str:
        payload = {
            "model": model,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"}},
                ],
            }],
        }
        response_format = self._response_format()
        if response_format:
            payload["response_format"] = response_format
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        # never follow a redirect: consent covers this address, and the photo must not go to another one
        resp = requests.post(self.url, json=payload, headers=headers, timeout=config.VISION_TIMEOUT_SECONDS,
                             allow_redirects=False)
        if 300 <= resp.status_code < 400:
            raise vision.VisionUnavailable(
                f"{self.url} redirected to another address (HTTP {resp.status_code}); the photo was not sent "
                "there. Set base_url to the final address and run `photocatalog provider setup` again"
            )
        if resp.status_code in (401, 403):
            raise vision.VisionUnavailable(
                f"{self.base_url} refused the API key (HTTP {resp.status_code}); "
                "check it with `photocatalog provider status`, then `photocatalog provider setup`"
            )
        if resp.status_code == 402 or (resp.status_code == 429 and _OUT_OF_CREDIT_RE.search(resp.text or "")):
            # the whole account is out of credit or quota: every remaining photo would fail (and be billed or refused)
            raise vision.VisionUnavailable(
                f"{self.base_url} says the account is out of credit or quota (HTTP {resp.status_code}); "
                "remaining photos stay pending and resume on the next scan"
            )
        if resp.status_code == 429:  # a rate limit: every request holds back as long as the server asks
            self.limiter.pause(_retry_after(resp))
        if resp.status_code == 404:
            raise vision.VisionUnavailable(
                f"{self.url} answered 404: check the base_url and that the model {model!r} exists there"
            )
        if resp.status_code == 400 and "response_format" in resp.text:
            raise vision.VisionUnavailable(
                f"{self.base_url} does not accept structured output; set structured_output = "
                '"json_object" or "none" under [provider] in the settings file'
            )
        resp.raise_for_status()
        body = resp.json()
        usage = body.get("usage") or {}
        self._add_usage(usage.get("prompt_tokens"), usage.get("completion_tokens"))
        content = body["choices"][0]["message"]["content"]
        if not isinstance(content, str):
            raise vision.VisionError(f"the reply has no text: {content!r}")
        return content

    def unreachable(self, exc: Exception) -> str:
        return f"cannot reach {self.base_url}: {exc}"


# --- consent (FR-21): adding a remote provider is the consent, recorded per endpoint ---------------


def disclosure(base_url: str) -> str:
    """What the user is agreeing to, in plain words. Provider-agnostic on purpose (FR-25)."""
    return (
        f"Tagging will send each photo to {base_url}.\n"
        "  Sent:      the photo shrunk to at most "
        f"{config.VISION_IMAGE_MAX_DIMENSION} px and re-encoded as a JPEG, plus the tagging instructions.\n"
        "  Not sent:  the file's name or folder, its EXIF data or GPS position, or anything else in the catalog.\n"
        + ("  WARNING:   this address is plain http, so the photo and the key travel unencrypted.\n"
           if is_cleartext_remote(base_url) else "")
        + "  Note:      the service you choose sets its own rules for what it keeps and what it charges.\n"
        "             Read them before you agree, and use a key made only for this program."
    )


def guide() -> str:
    """The short guide (FR-25). It names no service and no web page of any, so it cannot go stale
    when their sites change: where to get a key is the service's own documentation."""
    return f"""Tagging through a remote service: a short guide

1. Pick a service that speaks the OpenAI chat API and accepts images. Its own documentation says
   which models read photos, what the address (base URL) is, and what it charges.
2. In that service's account page, create an API key made only for Photocatalog. If it lets you
   set a spending limit on the key or the account, set one. Whoever holds the key can spend your money.
3. In the settings file ({config.profile_path()}) add:

       [provider]
       kind = "openai"
       base_url = "<the address from the service's documentation>"
       price_input_per_million = 0.15     # optional: what the service charges, so the cost is shown
       price_output_per_million = 0.60    # in the currency you pay in (currency = "EUR" is only a label)

       [tagging]
       model = "<a model name that service offers and that reads images>"

4. Run `photocatalog provider setup`. It shows what is sent, asks you to agree, and takes the key
   (typed hidden, kept in your system's keyring, never written to a file or a log).
5. Run `photocatalog scan <folder>`. It tags {config.SAMPLE_PHOTOS} photos first, tells you how long the rest will
   take and what it will cost, and asks before going on. `provider status` shows what is set up and
   `provider forget` removes the key and your agreement.

What is sent: each photo shrunk to at most {config.VISION_IMAGE_MAX_DIMENSION} px and re-encoded as a JPEG, plus the
tagging instructions. Never the file name or folder, the EXIF data, the GPS position or anything else
in your catalog.
What Photocatalog cannot tell you: what the service keeps, for how long, or how it uses it. That is in
its terms; read them before you agree. For work under a confidentiality agreement, use a model on
your own machine instead."""


def _consent_file():
    return config.DATA_DIR / "provider-consent.json"


def _consents() -> dict:
    try:
        data = json.loads(_consent_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {url: entry for url, entry in data.items() if isinstance(entry, dict)}


def recorded_endpoints() -> list[str]:
    return sorted(_consents())


def _write_consents(data: dict) -> None:
    path = _consent_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)  # a crash never leaves half a file


def has_consent(kind: str, base_url: str) -> bool:
    return _consents().get(base_url, {}).get("kind") == kind


def record_consent(kind: str, base_url: str) -> None:
    data = _consents()
    data[base_url] = {"kind": kind, "at": datetime.now().isoformat(timespec="seconds")}
    _write_consents(data)


def forget_consent(base_url: str) -> None:
    data = _consents()
    if data.pop(base_url, None) is not None:
        _write_consents(data)


def default_provider() -> Provider:
    """The provider the profile selects. A remote one is refused until the user has consented to
    sending photos to that very endpoint (`photocatalog provider setup`)."""
    if config.PROVIDER_KIND == "openai":
        url = config.PROVIDER_URL
        if not has_consent("openai", url):
            raise vision.VisionUnavailable(
                f"photos would be sent to {url}, and you have not agreed to that yet: "
                "run `photocatalog provider setup`"
            )
        provider = OpenAIProvider(url, keystore.get(url), config.PROVIDER_STRUCTURED)
    else:
        provider = OllamaProvider()
    provider.limiter = RateLimiter(config.PROVIDER_RPM)
    return provider
