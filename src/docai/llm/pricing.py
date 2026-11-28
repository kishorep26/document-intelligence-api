"""Token prices (USD per million tokens) and cost estimation.

Budgets must fail safe, so a model we have no price for is charged at ``WORST_CASE`` and the
usage is flagged ``cost_is_upper_bound``. Cache-read / cache-write rates that our price
source did not list explicitly use Anthropic's standard multipliers (0.1x and 1.25x input).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Price:
    input: float
    output: float
    cache_read: float = 0.0
    cache_write: float = 0.0

    @classmethod
    def standard(cls, input: float, output: float) -> Price:
        return cls(input, output, round(input * 0.1, 4), round(input * 1.25, 4))


ANTHROPIC: dict[str, Price] = {
    "claude-opus-5-5": Price(4.00, 20.00, 0.20, 5.00),
    "claude-opus-5": Price.standard(5.00, 25.00),
    "claude-opus-4-8": Price.standard(5.00, 25.00),
    "claude-sonnet-5-5": Price(2.00, 10.00, 0.10, 2.50),
    "claude-sonnet-5": Price.standard(2.00, 10.00),
    "claude-haiku-5-5": Price.standard(0.10, 0.50),
    "claude-fable-5-2": Price(8.00, 40.00, 0.20, 10.00),
}
# Claude Haiku 5.5 is priced higher for prompts above 100K tokens.
LONG_CONTEXT: dict[str, tuple[int, Price]] = {
    "claude-haiku-5-5": (100_000, Price.standard(0.50, 2.50)),
}
# Highest list price we know of; used for anything unpriced so a budget is never undercounted.
WORST_CASE = Price.standard(10.00, 50.00)


def anthropic_price(model: str, prompt_tokens: int) -> tuple[Price, bool]:
    """Return (price, known). Unknown models get WORST_CASE and known=False."""
    if model in LONG_CONTEXT:
        threshold, long_price = LONG_CONTEXT[model]
        if prompt_tokens > threshold:
            return long_price, True
    if model in ANTHROPIC:
        return ANTHROPIC[model], True
    return WORST_CASE, False


def cost(
    price: Price,
    input_tokens: int,
    output_tokens: int,
    cache_read: int = 0,
    cache_write: int = 0,
) -> float:
    total = (
        input_tokens * price.input
        + output_tokens * price.output
        + cache_read * price.cache_read
        + cache_write * price.cache_write
    ) / 1_000_000
    return round(total, 6)
