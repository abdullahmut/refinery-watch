"""Model IDs, prices and spend caps. The only place in src/ that holds any of them."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_CEILING, Decimal
from typing import Final

MILLION: Final = Decimal(1_000_000)
COST_SCALE: Final = Decimal("0.000001")


@dataclass(frozen=True, slots=True)
class RateCard:
    input_usd_per_mtok: Decimal
    output_usd_per_mtok: Decimal


@dataclass(frozen=True, slots=True)
class ModelPrice:
    standard: RateCard
    long_prompt: RateCard | None
    long_prompt_threshold: int
    cache_read_multiplier: Decimal
    cache_write_5m_multiplier: Decimal


@dataclass(frozen=True, slots=True)
class Usage:
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    @property
    def prompt_tokens(self) -> int:
        return self.input_tokens + self.cache_read_tokens + self.cache_write_tokens


class UnknownModel(KeyError):  # noqa: N818
    """The model has no entry in the price table."""


EXTRACT_MODEL: Final = "claude-haiku-5-5"
SUMMARY_MODEL: Final = "claude-sonnet-5-5"
PRICES: Final[Mapping[str, ModelPrice]] = {
    EXTRACT_MODEL: ModelPrice(
        standard=RateCard(Decimal("0.10"), Decimal("0.50")),
        long_prompt=RateCard(Decimal("0.50"), Decimal("2.50")),
        long_prompt_threshold=100_000,
        cache_read_multiplier=Decimal("0.1"),
        cache_write_5m_multiplier=Decimal("1.25"),
    ),
    SUMMARY_MODEL: ModelPrice(
        standard=RateCard(Decimal("2.00"), Decimal("10.00")),
        long_prompt=None,
        long_prompt_threshold=100_000,
        cache_read_multiplier=Decimal("0.05"),
        cache_write_5m_multiplier=Decimal("1.25"),
    ),
}
ZERO_PRICES: Final[Mapping[str, ModelPrice]] = {
    model: ModelPrice(
        standard=RateCard(Decimal(0), Decimal(0)),
        long_prompt=None,
        long_prompt_threshold=price.long_prompt_threshold,
        cache_read_multiplier=Decimal(0),
        cache_write_5m_multiplier=Decimal(0),
    )
    for model, price in PRICES.items()
}
PRICES_CHECKED_ON: Final = date(2026, 11, 15)
HARD_CAP_USD: Final = Decimal("1.50")
GOLDEN_HARD_CAP_USD: Final = Decimal("2.00")
REQUEST_OVERHEAD_TOKENS: Final = 1000
EXTRACT_MAX_TOKENS: Final = 4096
EXTRACT_EFFORT: Final = "low"
EXTRACT_TIMEOUT_S: Final = 60.0
THINKING_OFF: Final[Mapping[str, Mapping[str, str]]] = {
    EXTRACT_MODEL: {"type": "disabled"},
    SUMMARY_MODEL: {"type": "between_tools"},
}


def thinking_off(model: str) -> Mapping[str, str]:
    try:
        return THINKING_OFF[model]
    except KeyError:
        raise UnknownModel(model) from None


def price_for(model: str, prices: Mapping[str, ModelPrice] = PRICES) -> ModelPrice:
    try:
        return prices[model]
    except KeyError:
        raise UnknownModel(model) from None


def card_for(price: ModelPrice, prompt_tokens: int) -> RateCard:
    if price.long_prompt is None or prompt_tokens <= price.long_prompt_threshold:
        return price.standard
    return price.long_prompt


def _usd(micro_sum: Decimal) -> Decimal:
    return (micro_sum / MILLION).quantize(COST_SCALE, rounding=ROUND_CEILING)


def cost_usd(usage: Usage, price: ModelPrice) -> Decimal:
    counts = (
        usage.input_tokens,
        usage.output_tokens,
        usage.cache_read_tokens,
        usage.cache_write_tokens,
    )
    if any(n < 0 for n in counts):
        raise ValueError("token counts cannot be negative")
    card = card_for(price, usage.prompt_tokens)
    rate_in = card.input_usd_per_mtok
    total = (
        usage.input_tokens * rate_in
        + usage.cache_read_tokens * rate_in * price.cache_read_multiplier
        + usage.cache_write_tokens * rate_in * price.cache_write_5m_multiplier
        + usage.output_tokens * card.output_usd_per_mtok
    )
    return _usd(total)


def estimate_usd(request_bytes: int, max_tokens: int, price: ModelPrice) -> Decimal:
    """An upper bound: a token is never shorter than one byte, and output stops at max_tokens."""
    if request_bytes < 0 or max_tokens < 0:
        raise ValueError("sizes cannot be negative")
    bound = request_bytes + REQUEST_OVERHEAD_TOKENS
    card = card_for(price, bound)
    return _usd(bound * card.input_usd_per_mtok + max_tokens * card.output_usd_per_mtok)
