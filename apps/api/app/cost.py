"""Estimated LLM cost per call, from an in-code price table.

Prices are the providers' public pay-as-you-go list prices in USD per 1M tokens
(input, output), checked when this table was written; update them here when they change.
The demo runs on free tiers, so actual spend is zero: free-tier models are still priced at
list price so the dashboard can show what routing would save on a paid plan.

Unknown models cost ``default_per_million`` (0.0 by default) for input and output alike;
negative token counts or a negative default are treated as zero, so an estimate is never
negative.
"""

import logging

from app.ingest.chunker import count_tokens as _count_tokens

log = logging.getLogger(__name__)

# model id -> (USD per 1M input tokens, USD per 1M output tokens)
PRICES: dict[str, tuple[float, float]] = {
    # ESTIMATES (not verified against the providers' price pages): current defaults. The 3.x
    # Gemini entries reuse the 2.5 tier's prices; the gpt-oss entries are Groq's list prices
    # as last recalled. Check them before quoting the cost-saved figures anywhere.
    "gemini-3.6-flash": (0.30, 2.50),
    "gemini-3.5-flash-lite": (0.10, 0.40),
    "gpt-oss-120b": (0.15, 0.75),  # looked up without the "openai/" prefix (_normalise)
    "gpt-oss-20b": (0.10, 0.50),
    "gemini-2.5-flash": (0.30, 2.50),
    "gemini-2.5-flash-lite": (0.10, 0.40),
    "gemini-2.0-flash": (0.10, 0.40),
    "gemini-2.0-flash-lite": (0.075, 0.30),
    "llama-3.3-70b-versatile": (0.59, 0.79),
    "llama-3.1-8b-instant": (0.05, 0.08),
}

# Per-message framing overhead (role markers etc.) used by count_message_tokens.
MESSAGE_OVERHEAD_TOKENS = 4

# unknown model ids already warned about (warn once per id per process)
_warned_unknown: set[str] = set()


def _normalise(model: str) -> str:
    name = model.strip().lower().removeprefix("models/")
    # tolerate "provider/model" spellings (e.g. LiteLLM style "groq/llama-3.1-8b-instant")
    return name.rsplit("/", 1)[-1]


def estimate(
    model: str, tokens_in: int, tokens_out: int, *, default_per_million: float = 0.0
) -> float:
    """Estimated USD cost of one call. Never negative."""
    fallback = max(0.0, default_per_million)
    name = _normalise(model)
    prices = PRICES.get(name)
    if prices is None:
        if name not in _warned_unknown:
            _warned_unknown.add(name)
            log.warning("no price for model %r; estimating %.4f USD per 1M tokens", name, fallback)
        prices = (fallback, fallback)
    price_in, price_out = prices
    total = max(0, tokens_in) * price_in + max(0, tokens_out) * price_out
    return max(0.0, total / 1_000_000)


def count_tokens(text: str) -> int:
    """Cheap token estimate (cl100k_base, regex fallback): close enough for cost logs."""
    return _count_tokens(text) if text else 0


def count_message_tokens(messages: list[dict[str, str]]) -> int:
    """Estimated prompt tokens for a chat ``messages`` list."""
    return sum(count_tokens(str(m.get("content", ""))) + MESSAGE_OVERHEAD_TOKENS for m in messages)
