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
#:
#: ``immutable_context_violation`` and ``output_contract_violation``
#: are the service's own POST-RUN verification refusals: the runtime's
#: structured output altered the immutable previously-pseudonymized
#: context or violated the output message contract, so the model output
#: is untrusted and discarded (the run is model-unusable in exactly
#: the policy's sense — the validation itself is unchanged and still
#: holds with bounded retries first; only the TERMINAL record routes
#: to the deterministic fallback instead of parking forever). The
#: fallback row is built from the ORIGINAL incoming text with
#: ``redact_text_identifiers`` only — no model output, no staged
#: name-registry state, existing context untouched.
WAHA_STABLE_FALLBACK_ELIGIBLE_CODES = frozenset(
    {
        "provider_error",
        "deadline_exceeded",
        "model_mismatch",
        "invalid_plan",
        "immutable_context_violation",
        "output_contract_violation",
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
