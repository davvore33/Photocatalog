import base64
import io
import json
import re
import time
from pathlib import Path

import requests
from PIL import Image, ImageOps

from . import config, raw_extract

PROMPT = (
    "Look at this photo and return ONLY JSON in the form "
    '{"tags": [...]}, with 5-15 short lowercase tags describing the '
    "subjects, objects, setting, and activity in the image. "
    "Do NOT include colors, mood, or emotional descriptions - "
    "those are handled separately. "
    # Thinking-capable models (e.g. qwen3-vl) otherwise spend 400-2000 tokens
    # reasoning before the JSON, which is where nearly all the time goes.
    "Use singular nouns. Answer immediately with the JSON only; do not reason step by step."
)



def build_prompt() -> str:
    """The profile's own prompt if it has one; else PROMPT, told to write the tags in the
    configured language. English adds nothing, so the default prompt is exactly PROMPT."""
    if config.PROMPT_OVERRIDE:
        return config.PROMPT_OVERRIDE
    language = config.TAG_LANGUAGE.strip()
    if language.lower() in ("english", "en", ""):
        return PROMPT
    return f"{PROMPT} Write the tags in {language}."


_JSON_OBJECT_RE = re.compile(r"\{.*\}", re.DOTALL)

# Passed as Ollama's `format` so the reply is constrained to {"tags": [...]}. Plain `"json"` only
# guarantees valid JSON: qwen3-vl:8b-instruct then answered {"tags": "a", "tags": "b", ...} (a repeated
# key instead of a list) and could keep repeating it until the request timed out.
TAGS_SCHEMA = {
    "type": "object",
    "properties": {"tags": {"type": "array", "items": {"type": "string"}}},
    "required": ["tags"],
}


class VisionError(Exception):
    pass


class VisionUnavailable(VisionError):
    """Ollama is unreachable or can't serve the model: every other image would fail the same way."""


def _load_source_image(path: Path) -> Image.Image:
    if path.suffix.lower() in raw_extract.RAW_EXTENSIONS:
        img, _, _ = raw_extract.extract_preview(path)
        return img
    return Image.open(path)


def _prepare_image_b64(path: Path) -> str:
    with _load_source_image(path) as img:
        img = ImageOps.exif_transpose(img)
        img = img.convert("RGB")
        img.thumbnail(
            (config.VISION_IMAGE_MAX_DIMENSION, config.VISION_IMAGE_MAX_DIMENSION),
            Image.LANCZOS,
        )
        buffer = io.BytesIO()
        img.save(buffer, "JPEG", quality=config.VISION_IMAGE_QUALITY)
        return base64.b64encode(buffer.getvalue()).decode("ascii")


def _parse_tags(content: str) -> list[str]:
    try:
        data = json.loads(content)
    except json.JSONDecodeError:
        match = _JSON_OBJECT_RE.search(content)
        if not match:
            raise VisionError(f"could not parse JSON from response: {content!r}")
        data = json.loads(match.group(0))

    if not isinstance(data, dict):
        raise VisionError(f"expected a JSON object with a 'tags' list, got: {content!r}")

    tags = data.get("tags", [])
    if not isinstance(tags, list):
        raise VisionError(f"'tags' field is not a list: {tags!r}")

    normalized = []
    seen = set()
    for tag in tags:
        name = str(tag).strip().lower()
        if name and name not in seen:
            seen.add(name)
            normalized.append(name)
    return normalized


def generate_tags(
    path: Path,
    model: str | None = None,
    ollama_url: str | None = None,
) -> tuple[list[str], str]:
    """Call Ollama's vision model on the image. Returns (tags, raw_response_text). Model and URL
    default to the profile's (read now, not at import, so a profile loaded later still applies)."""
    model = model or config.DEFAULT_VISION_MODEL
    ollama_url = ollama_url or config.OLLAMA_URL
    try:
        image_b64 = _prepare_image_b64(path)
    except OSError as exc:
        raise VisionError(str(exc)) from exc

    payload = {
        "model": model,
        "messages": [{"role": "user", "content": build_prompt(), "images": [image_b64]}],
        "format": TAGS_SCHEMA,
        "options": {"num_ctx": config.VISION_NUM_CTX},
        "stream": False,
    }

    last_error = None
    for attempt in range(config.VISION_MAX_RETRIES + 1):
        try:
            resp = requests.post(
                ollama_url, json=payload, timeout=config.VISION_TIMEOUT_SECONDS
            )
            if resp.status_code == 404:
                raise VisionUnavailable(
                    f"Ollama answered 404: is the model {model!r} pulled? "
                    f"(try: ollama pull {model})"
                )
            resp.raise_for_status()
            content = resp.json()["message"]["content"]
            tags = _parse_tags(content)
            return tags, content
        except VisionUnavailable:
            raise
        except (requests.RequestException, VisionError, KeyError, ValueError) as exc:
            last_error = exc
            if attempt < config.VISION_MAX_RETRIES:
                time.sleep(2**attempt)

    if isinstance(last_error, requests.ConnectionError):
        raise VisionUnavailable(
            f"cannot reach Ollama at {ollama_url} (is it running?): {last_error}"
        ) from last_error
    raise VisionError(str(last_error)) from last_error
