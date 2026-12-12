"""Shared completion-token budgets for Guard analyzer LLM calls.

Reasoning models (``gpt-5``/``gpt-6``/``o`` prefixes) spend completion
tokens on reasoning before any visible output, so their cap must cover
both; ``4096`` matches the Guard judges' cap. Non-reasoning models pair
a tight cap with ``temperature=0``.
"""

REASONING_MAX_COMPLETION_TOKENS = 4096
NON_REASONING_MAX_COMPLETION_TOKENS = 300

__all__ = [
    "NON_REASONING_MAX_COMPLETION_TOKENS",
    "REASONING_MAX_COMPLETION_TOKENS",
]
