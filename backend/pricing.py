"""Estimated API cost from the per-call usage log (models.track_usage)."""

# USD per 1M tokens (input, output), list prices checked 2026-11-13.
# Reasoning/thinking tokens are billed as output. Provider code-execution
# container fees are NOT included. Gemini 4 Argon is at its introductory price
# until 2026-11-30, then (4, 20).
PRICES = {
    "claude-fable-5-2": (8, 40),
    "claude-opus-5-5": (4, 20),
    "claude-sonnet-5-5": (2, 10),
    "gpt-6-astra": (10, 50),
    "gpt-6.2-astra": (10, 50),   # not on a price list found yet: assumed equal to gpt-6-astra
    "gpt-6.1-sol": (2, 10),
    "gemini-4-argon": (2, 10),
    "gemini-4-hydrogen": (1.5, 7.5),
    "openai/gpt-oss-120b": (0, 0),  # Groq free tier
}


def cost_of(usage: list[dict]) -> float | None:
    total = 0.0
    for u in usage:
        price = PRICES.get(u["model"])
        if price is None:
            return None  # unknown price: report tokens only
        total += (u["input_tokens"] * price[0] + u["output_tokens"] * price[1]) / 1e6
    return round(total, 4)


def budget_cost(usage: list[dict]) -> float:
    """Cost to charge against a --max-cost budget. An unpriced model counts as
    infinite, so a budget stops the run instead of silently treating it as $0."""
    cost = cost_of(usage)
    return float("inf") if cost is None else cost
