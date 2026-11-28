from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import requests
from PIL import Image

from photocatalog import vision


@pytest.fixture
def photo(tmp_path: Path) -> Path:
    path = tmp_path / "p.jpg"
    Image.new("RGB", (20, 20), (10, 20, 30)).save(path, "JPEG")
    return path


@pytest.fixture(autouse=True)
def _no_retry_sleep():
    with patch("photocatalog.vision.time.sleep"):
        yield


def _response(status=200, content='{"tags": ["a"]}'):
    resp = Mock(status_code=status)
    resp.json.return_value = {"message": {"content": content}}
    if status >= 400:
        resp.raise_for_status.side_effect = requests.HTTPError(f"{status} error")
    return resp


def test_parse_tags_normalizes_and_dedupes():
    assert vision._parse_tags('{"tags": [" Beach ", "beach", "Sunset", ""]}') == ["beach", "sunset"]


@pytest.mark.parametrize("content", ['["a", "b"]', '"just text"', "42", 'noise ["a"] noise'])
def test_parse_tags_rejects_non_object_json_with_vision_error(content):
    with pytest.raises(vision.VisionError):
        vision._parse_tags(content)


def test_generate_tags_success(photo):
    with patch("photocatalog.vision.requests.post", return_value=_response()):
        tags, raw = vision.generate_tags(photo)
    assert tags == ["a"]
    assert raw == '{"tags": ["a"]}'


def test_generate_tags_asks_for_a_tag_list_in_a_small_context_window(photo):
    with patch("photocatalog.vision.requests.post", return_value=_response()) as post:
        vision.generate_tags(photo)
    payload = post.call_args.kwargs["json"]
    assert payload["format"] == vision.TAGS_SCHEMA
    assert payload["format"]["properties"]["tags"]["type"] == "array"
    assert payload["options"] == {"num_ctx": vision.config.VISION_NUM_CTX}


def test_generate_tags_unreachable_ollama_raises_unavailable_after_retries(photo):
    with patch(
        "photocatalog.vision.requests.post", side_effect=requests.ConnectionError("refused")
    ) as post:
        with pytest.raises(vision.VisionUnavailable):
            vision.generate_tags(photo)
    assert post.call_count == vision.config.VISION_MAX_RETRIES + 1


def test_generate_tags_missing_model_fails_fast_as_unavailable(photo):
    with patch("photocatalog.vision.requests.post", return_value=_response(404)) as post:
        with pytest.raises(vision.VisionUnavailable, match="ollama pull"):
            vision.generate_tags(photo, model="nope:1b")
    assert post.call_count == 1


def test_generate_tags_server_error_is_a_per_image_error_not_unavailable(photo):
    with patch("photocatalog.vision.requests.post", return_value=_response(500)):
        with pytest.raises(vision.VisionError) as exc_info:
            vision.generate_tags(photo)
    assert not isinstance(exc_info.value, vision.VisionUnavailable)


def test_generate_tags_non_object_reply_is_a_vision_error(photo):
    with patch("photocatalog.vision.requests.post", return_value=_response(content='["a", "b"]')):
        with pytest.raises(vision.VisionError):
            vision.generate_tags(photo)


class _FakeProvider:
    name = "fake"

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def chat(self, image_b64, prompt, model):
        self.calls.append((image_b64, prompt, model))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def unreachable(self, exc):
        return f"fake provider is down: {exc}"


def test_generate_tags_works_with_any_provider(photo):
    fake = _FakeProvider(['{"tags": ["Sky", "sea"]}'])
    tags, raw = vision.generate_tags(photo, model="m", provider=fake)
    assert tags == ["sky", "sea"]
    (image_b64, prompt, model), = fake.calls
    assert (prompt, model) == (vision.build_prompt(), "m") and image_b64


def test_a_provider_decides_what_unreachable_means(photo):
    fake = _FakeProvider([requests.ConnectionError("down")] * (vision.config.VISION_MAX_RETRIES + 1))
    with pytest.raises(vision.VisionUnavailable, match="fake provider is down"):
        vision.generate_tags(photo, provider=fake)


def test_a_bad_reply_is_retried_then_reported_against_the_image(photo):
    fake = _FakeProvider(["not json"] * (vision.config.VISION_MAX_RETRIES + 1))
    with pytest.raises(vision.VisionError) as err:
        vision.generate_tags(photo, provider=fake)
    assert not isinstance(err.value, vision.VisionUnavailable)
    assert len(fake.calls) == vision.config.VISION_MAX_RETRIES + 1


def test_the_default_provider_is_ollama_at_the_configured_url(monkeypatch):
    from photocatalog import providers

    monkeypatch.setattr(vision.config, "OLLAMA_URL", "http://nas.local:11434/api/chat")
    provider = providers.default_provider()
    assert isinstance(provider, providers.OllamaProvider)
    assert provider.url == "http://nas.local:11434/api/chat"
