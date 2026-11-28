import threading
import time
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import requests
from PIL import Image

from photocatalog import cli, config, db, estimate, profile, providers, scanner, vision

URL = "https://api.example.com/v1"


class FakeProvider(providers._Metered):
    name = "fake"

    def __init__(self, remote=False, tokens=(0, 0), delay=0.0, fail=()):
        super().__init__()
        self.remote, self.tokens, self.delay, self.fail = remote, tokens, delay, set(fail)
        self.calls = 0
        self.in_flight = self.peak = 0
        self._lock = threading.Lock()

    def describe(self):
        return "Fake server at fake://x"

    def chat(self, image_b64, prompt, model):
        with self._lock:
            self.calls += 1
            n = self.calls
            self.in_flight += 1
            self.peak = max(self.peak, self.in_flight)
        try:
            time.sleep(self.delay)
            if n in self.fail:
                raise vision.VisionError("bad reply")
            self._add_usage(*self.tokens)
            return '{"tags": ["a", "b"]}'
        finally:
            with self._lock:
                self.in_flight -= 1

    def unreachable(self, exc):
        return "down"


@pytest.fixture(autouse=True)
def _no_retries():
    config.VISION_MAX_RETRIES = 0  # (restored by conftest) so no test waits for a back-off


def _catalog(tmp_path, n):
    conn = db.connect(tmp_path / "c.db")
    for i in range(n):
        photo = tmp_path / f"p{i}.jpg"
        Image.new("RGB", (8, 8), (i, i, i)).save(photo, "JPEG")
        db.insert_image(conn, {"path": str(photo.resolve()), "file_hash": str(i), "file_size": 1, "mtime": 1.0,
                               "added_at": "x", "updated_at": "x", "tags_status": "pending"})
    return conn


# --- the plan -------------------------------------------------------------------


def _plan(remote=True, tokens=(3000, 150), price=(0.5, 1.5), remaining=1000, latencies=(4.0, 9.0, 5.0), workers=1,
          currency="USD"):
    config.PROVIDER_PRICE_IN, config.PROVIDER_PRICE_OUT, config.PROVIDER_CURRENCY = (*price, currency)
    provider = FakeProvider(remote=remote)
    return estimate.build_plan(provider, "m", remaining, list(latencies), tokens[0] * 3, tokens[1] * 3, workers)


def test_the_estimate_uses_the_median_so_one_slow_first_photo_does_not_inflate_it():
    plan = _plan()
    assert plan.seconds_per_photo == 5.0  # not the 6.0 mean: the 9 s one was a model loading
    assert plan.total_seconds == 5000.0


def test_cost_is_tokens_times_the_price_the_user_entered():
    plan = _plan()
    assert plan.cost == pytest.approx(1000 * (3000 * 0.5 + 150 * 1.5) / 1_000_000)
    assert "1.73 USD" in plan.cost_line() and "3,000 in + 150 out" in plan.cost_line()


def test_without_a_price_the_cost_is_unknown_never_a_guess():
    plan = _plan(price=(None, None))
    assert plan.cost is None
    assert "unknown" in plan.cost_line() and "price_input_per_million" in plan.cost_line()


def test_without_reported_tokens_the_cost_is_unknown_even_with_a_price():
    plan = _plan(tokens=(0, 0))
    assert plan.cost is None and "does not report" in plan.cost_line()


def test_a_local_model_costs_nothing():
    plan = _plan(remote=False, price=(None, None))
    assert plan.cost == 0.0 and "no charge" in plan.cost_line()


def test_parallel_photos_shorten_the_total_time():
    assert _plan(workers=4).total_seconds == 5000.0 / 4


def test_the_summary_names_provider_model_count_time_and_cost():
    text = "\n".join(_plan().lines())
    for needle in ("Fake server at fake://x (photos are sent there)", "model:      m", "1,000 still to tag",
                   "5.0 s per photo, measured on 3 photos", "1h23m", "1.73 USD"):
        assert needle in text


@pytest.mark.parametrize("seconds, text", [(5, "5s"), (65, "1m05s"), (3700, "1h01m"), (200000, "2d 7h")])
def test_durations(seconds, text):
    assert estimate.format_duration(seconds) == text


# --- usage reported by the servers ------------------------------------------------


def test_ollama_and_openai_report_their_token_use(tmp_path):
    photo = tmp_path / "p.jpg"
    Image.new("RGB", (8, 8)).save(photo, "JPEG")
    ollama = providers.OllamaProvider("http://x/api/chat")
    reply = Mock(status_code=200)
    reply.json.return_value = {"message": {"content": '{"tags": ["a"]}'}, "prompt_eval_count": 1147, "eval_count": 52}
    with patch("photocatalog.providers.requests.post", return_value=reply):
        vision.generate_tags(photo, provider=ollama)
    assert (ollama.tokens_in, ollama.tokens_out) == (1147, 52)

    openai = providers.OpenAIProvider(URL)
    reply.json.return_value = {"choices": [{"message": {"content": '{"tags": ["a"]}'}}],
                               "usage": {"prompt_tokens": 900, "completion_tokens": 40}}
    with patch("photocatalog.providers.requests.post", return_value=reply):
        vision.generate_tags(photo, provider=openai)
        vision.generate_tags(photo, provider=openai)
    assert (openai.tokens_in, openai.tokens_out) == (1800, 80)
    assert openai.remote and not ollama.remote


def test_a_server_that_reports_no_usage_leaves_the_counters_alone(tmp_path):
    photo = tmp_path / "p.jpg"
    Image.new("RGB", (8, 8)).save(photo, "JPEG")
    reply = Mock(status_code=200)
    reply.json.return_value = {"choices": [{"message": {"content": '{"tags": ["a"]}'}}]}
    provider = providers.OpenAIProvider(URL)
    with patch("photocatalog.providers.requests.post", return_value=reply):
        vision.generate_tags(photo, provider=provider)
    assert (provider.tokens_in, provider.tokens_out) == (0, 0)


# --- parallel tagging and the rate limit ------------------------------------------


def test_several_photos_are_tagged_at_once_and_every_one_is_saved(tmp_path):
    conn = _catalog(tmp_path, 8)
    config.PROVIDER_CONCURRENCY = 4
    provider = FakeProvider(delay=0.05)
    summary = scanner.ScanSummary()
    assert scanner.scan_stage_b(conn, summary, model="m", provider=provider) is True
    assert provider.peak > 1 and provider.peak <= 4
    assert summary.tagged == 8 and summary.tag_errors == 0
    assert conn.execute("SELECT COUNT(*) FROM images WHERE tags_status = 'done'").fetchone()[0] == 8
    assert summary.tag_wall_seconds < summary.tag_seconds  # they overlapped


def test_by_default_photos_go_one_after_the_other(tmp_path):
    conn = _catalog(tmp_path, 4)
    provider = FakeProvider(delay=0.02)
    scanner.scan_stage_b(conn, scanner.ScanSummary(), model="m", provider=provider)
    assert provider.peak == 1


def test_one_failed_photo_is_an_error_row_and_the_others_still_finish(tmp_path):
    conn = _catalog(tmp_path, 6)
    config.PROVIDER_CONCURRENCY = 3
    summary = scanner.ScanSummary()
    scanner.scan_stage_b(conn, summary, model="m", provider=FakeProvider(fail={2}))
    assert (summary.tagged, summary.tag_errors) == (5, 1)
    assert conn.execute("SELECT COUNT(*) FROM images WHERE tags_status = 'error'").fetchone()[0] == 1


def test_an_unavailable_provider_stops_parallel_runs_and_saves_what_finished(tmp_path):
    conn = _catalog(tmp_path, 10)
    config.PROVIDER_CONCURRENCY = 2

    class Dies(FakeProvider):
        def chat(self, *a):
            if self.calls >= 3:
                raise vision.VisionUnavailable("out of credit")
            return super().chat(*a)

    with pytest.raises(vision.VisionUnavailable):
        scanner.scan_stage_b(conn, scanner.ScanSummary(), model="m", provider=Dies(delay=0.01))
    done = conn.execute("SELECT COUNT(*) FROM images WHERE tags_status = 'done'").fetchone()[0]
    pending = conn.execute("SELECT COUNT(*) FROM images WHERE tags_status = 'pending'").fetchone()[0]
    assert done >= 1 and pending >= 5 and done + pending == 10  # nothing was marked error


def test_cancelling_a_parallel_run_finishes_the_photos_in_flight(tmp_path):
    conn = _catalog(tmp_path, 12)
    config.PROVIDER_CONCURRENCY = 3
    cancel = threading.Event()
    provider = FakeProvider(delay=0.05)
    threading.Timer(0.08, cancel.set).start()
    assert scanner.scan_stage_b(conn, scanner.ScanSummary(), model="m", provider=provider, cancel_event=cancel) is False
    done = conn.execute("SELECT COUNT(*) FROM images WHERE tags_status = 'done'").fetchone()[0]
    assert 0 < done < 12 and provider.in_flight == 0


def test_the_rate_limit_spaces_requests_out():
    limiter = providers.RateLimiter(600)  # one every 0.1 s
    started = time.monotonic()
    for _ in range(4):
        limiter.wait()
    assert time.monotonic() - started >= 0.25  # three gaps of 0.1 s, with slack for coarse clocks


def test_the_provider_gets_the_limit_from_the_profile(monkeypatch):
    assert providers.default_provider().limiter is None
    config.PROVIDER_RPM = 30
    assert providers.default_provider().limiter.interval == 2.0


# --- the settings -----------------------------------------------------------------


def _profile(tmp_path, text):
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_the_profile_sets_concurrency_limit_and_prices(tmp_path):
    path = _profile(tmp_path, '[provider]\nkind = "openai"\nbase_url = "https://x.example/v1"\nconcurrency = 4\n'
                              'requests_per_minute = 60\nprice_input_per_million = 0.15\n'
                              'price_output_per_million = 1\ncurrency = "EUR"')
    profile.apply(profile.load(path))
    assert (config.PROVIDER_CONCURRENCY, config.PROVIDER_RPM) == (4, 60)
    assert (config.PROVIDER_PRICE_IN, config.PROVIDER_PRICE_OUT, config.PROVIDER_CURRENCY) == (0.15, 1.0, "EUR")


@pytest.mark.parametrize("text, message", [
    ("[provider]\nconcurrency = 0", "concurrency must be between"),
    ("[provider]\nconcurrency = 99", "concurrency must be between"),
    ("[provider]\nrequests_per_minute = 0", "at least 1"),
    ('[provider]\nkind = "openai"\nbase_url = "https://x/v1"\nprice_input_per_million = -1', "negative"),
    ('[provider]\nkind = "openai"\nbase_url = "https://x/v1"\nprice_input_per_million = "free"', "must be a float"),
    ("[provider]\nprice_input_per_million = 1", "have no price|no price"),
])
def test_bad_provider_numbers_are_refused(tmp_path, text, message):
    with pytest.raises(profile.ProfileError, match=message):
        profile.load(_profile(tmp_path, text))


def test_concurrency_is_allowed_for_ollama_too(tmp_path):
    profile.apply(profile.load(_profile(tmp_path, "[provider]\nconcurrency = 2")))
    assert config.PROVIDER_CONCURRENCY == 2


# --- the run: measure, announce, confirm --------------------------------------------


def _scan(tmp_path, provider, *extra):
    return cli.main(["scan", str(tmp_path), "--db", str(tmp_path / "c.db"), "--no-scan", "--model", "m", *extra])


@pytest.fixture
def run_with(monkeypatch):
    def go(tmp_path, provider, *extra):
        monkeypatch.setattr(providers, "default_provider", lambda: provider)
        return _scan(tmp_path, provider, *extra)
    return go


def test_a_run_measures_announces_and_then_tags_the_rest(tmp_path, capsys, monkeypatch, run_with):
    _catalog(tmp_path, 8).close()
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt="": "y")
    config.PROVIDER_PRICE_IN, config.PROVIDER_PRICE_OUT = 1.0, 2.0
    provider = FakeProvider(remote=True, tokens=(1000, 50))
    assert run_with(tmp_path, provider) == 0
    out = capsys.readouterr().out
    assert "measuring on 3 photos (sent to Fake server at fake://x)" in out
    assert "5 still to tag" in out and "cost:       about 0.01" in out
    assert "estimated about" in out and "8 tagged" in out
    assert provider.calls == 8


def test_declining_leaves_the_rest_pending(tmp_path, capsys, monkeypatch, run_with):
    _catalog(tmp_path, 8).close()
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt="": "n")
    provider = FakeProvider(remote=True)
    assert run_with(tmp_path, provider) == 1
    assert provider.calls == 3 and "5 photos stay pending" in capsys.readouterr().err
    conn = db.connect(tmp_path / "c.db")
    assert conn.execute("SELECT COUNT(*) FROM images WHERE tags_status = 'pending'").fetchone()[0] == 5


def test_a_script_cannot_spend_money_on_a_remote_provider_without_yes(tmp_path, capsys, monkeypatch, run_with):
    _catalog(tmp_path, 8).close()
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    provider = FakeProvider(remote=True)
    assert run_with(tmp_path, provider) == 1
    assert "--yes" in capsys.readouterr().err and provider.calls == 3
    assert run_with(tmp_path, provider, "--yes") == 0
    assert provider.calls == 3 + 5


def test_a_script_may_run_a_local_model_without_asking(tmp_path, capsys, monkeypatch, run_with):
    _catalog(tmp_path, 8).close()
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    provider = FakeProvider(remote=False)
    assert run_with(tmp_path, provider) == 0
    out = capsys.readouterr().out
    assert "no charge" in out and provider.calls == 8  # the summary is still printed


def test_a_tiny_run_needs_no_estimate(tmp_path, capsys, monkeypatch, run_with):
    _catalog(tmp_path, 3).close()
    provider = FakeProvider(remote=True)
    assert run_with(tmp_path, provider) == 0
    assert "Before the rest" not in capsys.readouterr().out and provider.calls == 3


def test_if_the_sample_fails_there_is_no_estimate_and_nothing_more_is_sent(tmp_path, capsys, monkeypatch, run_with):
    _catalog(tmp_path, 8).close()
    provider = FakeProvider(remote=True, fail={1, 2, 3})
    assert run_with(tmp_path, provider, "--yes") == 1
    assert provider.calls == 3 and "no estimate" in capsys.readouterr().err


def test_nothing_pending_says_so(tmp_path, capsys, monkeypatch, run_with):
    db.connect(tmp_path / "c.db").close()
    assert run_with(tmp_path, FakeProvider()) == 0
    assert "nothing to tag" in capsys.readouterr().out


# --- the browser ------------------------------------------------------------------------


def test_the_browser_does_not_start_tagging_through_a_remote_provider(tmp_path):
    from photocatalog.viewer import app as viewer_app

    config.PROVIDER_KIND = "openai"
    client = viewer_app.create_app(tmp_path / "c.db").test_client()
    resp = client.post("/scan/start", data={"folder": str(tmp_path)})
    assert resp.status_code == 302 and "error=remote" in resp.headers["Location"]
    page = client.get(resp.headers["Location"])
    assert b"photocatalog scan" in page.data


# --- the guide ---------------------------------------------------------------------------


def test_the_guide_works_with_any_provider_and_names_none(capsys):
    assert cli.main(["provider", "guide"]) == 0
    text = capsys.readouterr().out
    for needle in ("API key", "spending limit", "provider setup", "scan <folder>", "never the file name",
                   "keyring", "price_input_per_million", str(config.profile_path())):
        assert needle in text.replace("Never the file name", "never the file name")  # sentence-initial capital
    for brand in ("openai.com", "anthropic", "google", "openrouter"):  # no vendor pages that could rot
        assert brand not in text.lower()
