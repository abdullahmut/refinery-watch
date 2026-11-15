import re
from decimal import Decimal
from pathlib import Path

import pytest

from refinery_watch.llm import pricing
from refinery_watch.llm.pricing import (
    EXTRACT_MODEL,
    GOLDEN_HARD_CAP_USD,
    HARD_CAP_USD,
    PRICES,
    SUMMARY_MODEL,
    THINKING_OFF,
    ModelPrice,
    RateCard,
    UnknownModel,
    Usage,
    card_for,
    cost_usd,
    estimate_usd,
    price_for,
    thinking_off,
)

SRC = Path(__file__).resolve().parents[2] / "src" / "refinery_watch"
PRICING_FILE = SRC / "llm" / "pricing.py"

HAIKU_SHAPE = ModelPrice(
    standard=RateCard(Decimal("0.10"), Decimal("0.50")),
    long_prompt=RateCard(Decimal("0.50"), Decimal("2.50")),
    long_prompt_threshold=100_000,
    cache_read_multiplier=Decimal("0.1"),
    cache_write_5m_multiplier=Decimal("1.25"),
)


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        (Usage(1500, 300), "0.000300"),
        (Usage(1, 0), "0.000001"),
        (Usage(100_000, 1000), "0.010500"),
        (Usage(100_001, 1000), "0.052501"),
        (Usage(120_000, 1000), "0.062500"),
        (Usage(1000, 0, cache_read_tokens=10_000, cache_write_tokens=1000), "0.000325"),
    ],
)
def test_cost_usd(usage: Usage, expected: str) -> None:
    assert cost_usd(usage, HAIKU_SHAPE) == Decimal(expected)


def test_cost_is_a_decimal_at_six_places() -> None:
    got = cost_usd(Usage(1500, 300), HAIKU_SHAPE)
    assert isinstance(got, Decimal)
    assert got.as_tuple().exponent == -6


@pytest.mark.parametrize(
    "usage",
    [Usage(-1, 0), Usage(0, -1), Usage(0, 0, cache_read_tokens=-1), Usage(0, 0, 0, -1)],
)
def test_negative_tokens_raise(usage: Usage) -> None:
    with pytest.raises(ValueError, match="negative"):
        cost_usd(usage, HAIKU_SHAPE)


def test_prompt_tokens_adds_cache_tokens() -> None:
    assert Usage(1000, 5, cache_read_tokens=10_000, cache_write_tokens=1000).prompt_tokens == 12_000


def test_card_for_threshold_is_standard() -> None:
    assert card_for(HAIKU_SHAPE, 100_000) is HAIKU_SHAPE.standard
    assert card_for(HAIKU_SHAPE, 100_001) is HAIKU_SHAPE.long_prompt


def test_one_card_model_never_uses_a_long_card() -> None:
    one = ModelPrice(RateCard(Decimal(2), Decimal(10)), None, 100_000, Decimal(0), Decimal(0))
    assert card_for(one, 10_000_000) is one.standard


def test_estimate_on_the_standard_card() -> None:
    assert estimate_usd(6000, 4096, HAIKU_SHAPE) == Decimal("0.002748")


def test_estimate_over_the_threshold_uses_the_long_card() -> None:
    assert estimate_usd(99_500, 4096, HAIKU_SHAPE) == Decimal("0.060490")


def test_estimate_refuses_negative_sizes() -> None:
    with pytest.raises(ValueError, match="negative"):
        estimate_usd(-1, 10, HAIKU_SHAPE)


def test_price_for_unknown_model_raises() -> None:
    with pytest.raises(UnknownModel):
        price_for("no-such-model")


def test_price_for_uses_the_given_table() -> None:
    assert price_for("m", {"m": HAIKU_SHAPE}) is HAIKU_SHAPE


def test_price_table_holds_both_models() -> None:
    assert EXTRACT_MODEL == "claude-haiku-5-5"
    assert set(PRICES) >= {EXTRACT_MODEL, SUMMARY_MODEL}
    assert PRICES[EXTRACT_MODEL] == HAIKU_SHAPE


def test_thinking_off_forms() -> None:
    assert THINKING_OFF[EXTRACT_MODEL] == {"type": "disabled"}
    assert THINKING_OFF[SUMMARY_MODEL] == {"type": "between_tools"}
    assert thinking_off(SUMMARY_MODEL) == {"type": "between_tools"}
    with pytest.raises(UnknownModel):
        thinking_off("no-such-model")


def test_caps() -> None:
    assert Decimal("1.50") == HARD_CAP_USD
    assert Decimal("2.00") == GOLDEN_HARD_CAP_USD
    assert pricing.EXTRACT_EFFORT == "low"
    assert pricing.EXTRACT_MAX_TOKENS == 4096


def _decimal_literals(value: Decimal) -> list[str]:
    text = format(value, "f")
    return [rf'Decimal\("{re.escape(text)}"\)', rf"Decimal\('{re.escape(text)}'\)"]


def test_models_prices_and_caps_live_only_in_pricing() -> None:
    patterns = [r"claude-[a-z]", r"\b1\.50\b", r"\b2\.00\b"]
    for price in PRICES.values():
        cards = [price.standard] + ([price.long_prompt] if price.long_prompt else [])
        for card in cards:
            for rate in (card.input_usd_per_mtok, card.output_usd_per_mtok):
                patterns.extend(_decimal_literals(rate))
    found: list[str] = []
    for path in SRC.rglob("*.py"):
        if path == PRICING_FILE:
            continue
        text = path.read_text(encoding="utf-8")
        found.extend(f"{path.name}: {p}" for p in patterns if re.search(p, text))
    assert found == []
