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
import time
from datetime import datetime
from urllib.parse import urlsplit
from typing import Protocol

import requests

from . import config, keystore, vision


class Provider(Protocol):
    name: str

    def chat(self, image_b64: str, prompt: str, model: str) -> str:
        """One attempt: the model's reply text for this image and prompt."""

    def unreachable(self, exc: Exception) -> str:
        """The message for 'could not connect even after retrying'."""


class OllamaProvider:
    """Ollama's /api/chat, on this machine or another one."""

    name = "ollama"

    def __init__(self, url: str | None = None):
        self.url = url or config.OLLAMA_URL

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
        return resp.json()["message"]["content"]

    def unreachable(self, exc: Exception) -> str:
        return f"cannot reach Ollama at {self.url} (is it running?): {exc}"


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


class OpenAIProvider:
    """Any server speaking the OpenAI chat API: OpenAI itself, and many others (LM Studio, vLLM,
    llama.cpp, OpenRouter...). The photo is sent to ``base_url``; the key, if any, as a bearer token."""

    name = "openai"

    def __init__(self, base_url: str, api_key: str | None = None, structured: str = "json_schema"):
        base = base_url.rstrip("/")
        self.base_url = base
        self.url = base if base.endswith("/chat/completions") else base + "/chat/completions"
        self.api_key = api_key
        self.structured = structured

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
        if resp.status_code == 429:  # a rate limit: wait as long as the server asks before the retry
            time.sleep(_retry_after(resp))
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
        content = resp.json()["choices"][0]["message"]["content"]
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
        return OpenAIProvider(url, keystore.get(url), config.PROVIDER_STRUCTURED)
    return OllamaProvider()
