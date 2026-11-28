"""What a tagging run will take and cost, announced before it starts (FR-22, D-2).

Nothing here is guessed from a table: the numbers come from photos that were just tagged on this
machine with this provider (``config.SAMPLE_PHOTOS`` of them), and the price is the one the user
entered. Without a price the cost is "unknown", never an estimate of the price.
"""
import statistics
from dataclasses import dataclass

from . import config


def format_duration(seconds: float) -> str:
    seconds = int(round(seconds))
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h{minutes:02d}m"
    if minutes:
        return f"{minutes}m{secs:02d}s"
    return f"{secs}s"


@dataclass
class Plan:
    provider: str
    remote: bool
    model: str
    remaining: int
    sampled: int
    seconds_per_photo: float  # one photo's time, as measured
    workers: int
    tokens_in: float | None  # per photo, as the server reported (None: it did not)
    tokens_out: float | None
    price_in: float | None  # per million tokens, as the user entered
    price_out: float | None
    currency: str
    requests_per_minute: int | None = None

    @property
    def total_seconds(self) -> float:
        """Photos in parallel shorten the time, but never below what the request limit allows."""
        seconds = self.remaining * self.seconds_per_photo / self.workers
        if self.requests_per_minute:
            seconds = max(seconds, self.remaining * 60.0 / self.requests_per_minute)
        return seconds

    @property
    def cost(self) -> float | None:
        """The money for the remaining photos, or None when it cannot be known."""
        if not self.remote:
            return 0.0
        if None in (self.tokens_in, self.tokens_out, self.price_in, self.price_out):
            return None
        return self.remaining * (self.tokens_in * self.price_in + self.tokens_out * self.price_out) / 1_000_000

    def cost_line(self) -> str:
        if not self.remote:
            return "no charge (runs on your own hardware)"
        label = f" {self.currency}" if self.currency else ""
        usage = (
            f"{self.tokens_in:,.0f} in + {self.tokens_out:,.0f} out tokens per request on average"
            if self.tokens_in is not None else "the server does not report its token use"
        )
        if self.cost is not None:
            return f"about {self.cost:,.2f}{label} ({usage})"
        if self.price_in is None or self.price_out is None:
            return (f"unknown: no price set; put price_input_per_million and price_output_per_million "
                    f"under [provider] to see it ({usage})")
        return f"unknown ({usage})"

    def lines(self) -> list[str]:
        where = f"{self.provider} (photos are sent there)" if self.remote else self.provider
        speed = f"{self.seconds_per_photo:.1f} s per photo, measured on {self.sampled} photo{'s' * (self.sampled != 1)} just tagged"
        if self.workers > 1:
            speed += f"; {self.workers} at a time"
        return [
            f"  provider:   {where}",
            f"  model:      {self.model}",
            f"  photos:     {self.remaining:,} still to tag",
            f"  speed:      {speed}",
            f"  total time: about {format_duration(self.total_seconds)}",
            f"  cost:       {self.cost_line()}",
        ]


def build_plan(provider, model: str, remaining: int, latencies: list[float], tokens_in: int, tokens_out: int,
               calls: int, workers: int | None = None) -> Plan:
    """The plan from the sample: ``latencies`` are the seconds each sampled photo took. The median is
    used, so one slow first photo (a model being loaded into memory) does not inflate the whole estimate.
    Tokens are averaged over the requests that reported them (``calls``), failed attempts included, since
    those were billed too."""
    n = len(latencies)
    reported = bool(calls and (tokens_in or tokens_out))
    return Plan(
        provider=provider.describe(),
        remote=bool(getattr(provider, "remote", False)),
        model=model,
        remaining=remaining,
        sampled=n,
        seconds_per_photo=statistics.median(latencies),
        workers=max(1, workers or config.PROVIDER_CONCURRENCY),
        tokens_in=tokens_in / calls if reported else None,
        tokens_out=tokens_out / calls if reported else None,
        price_in=config.PROVIDER_PRICE_IN,
        price_out=config.PROVIDER_PRICE_OUT,
        currency=config.PROVIDER_CURRENCY,
        requests_per_minute=config.PROVIDER_RPM,
    )
