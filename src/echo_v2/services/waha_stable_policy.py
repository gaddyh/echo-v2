"""Stable-mode ingestion policy contracts (pseudonymization Phase 2E).

A leaf module (no echo_v2 imports) shared by the WAHA/Baileys stable
ingestion services and the media-enrichment pipeline, which applies the
same partial-pseudonymization policy to media-derived text.
"""

from __future__ import annotations

__all__ = [
    "WAHA_STABLE_FALLBACK_ELIGIBLE_CODES",
    "GuardDerivedTextPseudonymizationError",
]

#: Model-unusable failure codes (Phase 2E partial-pseudonymization
#: policy, point 5): after the bounded redelivery attempts exhaust, a
#: message whose pseudonymization failed for one of these codes ingests
#: through the deterministic-identifier-only FALLBACK — the technical
#: identifiers stay mandatorily redacted, unresolved personal names
#: stay verbatim, and no model output is persisted. Every other code
#: (technical privacy, registry integrity, invalid envelopes) remains
#: fail-closed.
WAHA_STABLE_FALLBACK_ELIGIBLE_CODES = frozenset(
    {
        "provider_error",
        "deadline_exceeded",
        "model_mismatch",
        "invalid_plan",
        "Unknown mention message",
        "Exact mention occurrence not found",
        "Overlapping or duplicate mentions",
    }
)


class GuardDerivedTextPseudonymizationError(RuntimeError):
    """Media-derived text could not be pseudonymized.

    Raised by :class:`DerivedTextPseudonymizer` so the enrichment
    pipeline's existing retry/backoff machinery drives bounded retries;
    after its attempt budget the enrichment turns terminal (the raw
    derived text is never persisted without the boundary — model-unusable
    codes fall back to the deterministic-identifier-only value). The
    message carries ONLY the sanitized failure code — never derived-text
    content or names.
    """
