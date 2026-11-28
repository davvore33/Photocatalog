"""Where a photo goes to be described: the inference providers behind one interface (FR-20).

A provider makes ONE attempt to get the model's reply for an image and a prompt. Everything shared
(preparing the image, retrying, reading the tags out of the reply, the error classes) lives in
``vision``; a provider only knows its own wire format. Raise ``vision.VisionUnavailable`` for a
failure that every other image would hit too (server down, model missing); let transport errors
(``requests.RequestException``) and bad replies (``VisionError``, ``KeyError``, ``ValueError``)
escape as they are, they are retried and then reported against the one image.
"""
from typing import Protocol

import requests

from . import config, vision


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


def default_provider() -> Provider:
    """The provider the profile selects. Only Ollama exists so far."""
    return OllamaProvider()
