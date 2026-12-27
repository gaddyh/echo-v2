"""Cognitive Analyzer taxonomy — stage/label constants for reporting.

This module is deliberately free of the ``guardmyteen_ai`` dependency (the
package installs only on Python >= 3.12 via an environment marker, while
reporting services must import on every supported version). Every constant
duplicates the exact value from the pinned runtime schemas
(``guardmyteen_ai@979a50c``) — the contract tests in
``tests/services/test_guard_cognitive_analyzer.py`` assert equality with the
package's own schema-building constants, so drift from the pin fails loudly
and categories are never invented here.

Consumers:

- ``GuardCognitiveAnalyzer`` (package-side) uses the schema-name mapping to
  normalize the per-stage ``schema_name`` keys it observes at the provider
  interface.
- The Operations Center and Guard Overview services use the label sets to
  render every supported taxonomy row (including zero-count rows) and the
  ledger constants to scope their queries.
"""

from __future__ import annotations

__all__ = [
    "COGNITIVE_BATCH_MARKER_LEDGER_ROLE",
    "COGNITIVE_BATCH_OPERATION",
    "COGNITIVE_COMMUNICATION_MODE_LABELS",
    "COGNITIVE_CONVERSATION_ROLE_LABELS",
    "COGNITIVE_EVENT_ROLE_LABELS",
    "COGNITIVE_FEEDBACK_STAGES",
    "COGNITIVE_JUDGE_FINAL_JUDGMENTS",
    "COGNITIVE_JUDGE_OPERATION",
    "COGNITIVE_JUDGE_STAGE_KEYS",
    "COGNITIVE_LIKELIHOOD_LABELS",
    "COGNITIVE_POLICY_OUTCOMES",
    "COGNITIVE_PROVIDER_CALL_LEDGER_ROLE",
    "COGNITIVE_REALITY_LABELS",
    "COGNITIVE_RUN_STATUSES",
    "COGNITIVE_SEVERITY_LABELS",
    "COGNITIVE_SITUATION_FIRST_HARM_ID",
    "COGNITIVE_STAGE_KEYS",
    "COGNITIVE_STAGE_LABELS",
    "COGNITIVE_STAGE_SCHEMA_NAMES",
    "GUARD_AI_OPERATIONS",
]

#: One ledger row per analyzed cognitive batch — the non-billable batch
#: marker (window processing, decision, end-to-end latency; cost lives on
#: the per-call ``guard_cognitive_stage`` rows).
COGNITIVE_BATCH_OPERATION = "guard_cognitive"

#: One ledger row per actual cognitive model call (billable).
COGNITIVE_STAGE_OPERATION = "guard_cognitive_stage"

#: ``usage_details['ledger_role']`` values distinguishing the non-billable
#: batch marker from provider calls whose cost is unknown or estimated.
COGNITIVE_BATCH_MARKER_LEDGER_ROLE = "batch_marker"
COGNITIVE_PROVIDER_CALL_LEDGER_ROLE = "provider_call"

#: The ten pipeline stages in execution order, keyed by the canonical names
#: used by the pinned package's ``prompt_hashes()`` manifest.
COGNITIVE_STAGE_KEYS: tuple[str, ...] = (
    "discovery",
    "latest_mapping",
    "previous_mapping",
    "identity",
    "reality",
    "mode",
    "harm_identification",
    "severity",
    "likelihood",
    "parent_draft",
)

#: Human-readable stage names for dashboards (same order as the keys).
COGNITIVE_STAGE_LABELS: dict[str, str] = {
    "discovery": "Situation Discovery",
    "latest_mapping": "Latest Mapping",
    "previous_mapping": "Previous Mapping",
    "identity": "Identity",
    "reality": "Reality",
    "mode": "Communication Mode",
    "harm_identification": "Harm Identification",
    "severity": "Severity",
    "likelihood": "Likelihood",
    "parent_draft": "Parent Message",
}

#: ``schema_name`` observed at the provider interface -> canonical stage key.
#: The runtime can invoke a stage multiple times per batch (per situation or
#: per harm); every invocation is recorded, not just each distinct stage.
COGNITIVE_STAGE_SCHEMA_NAMES: dict[str, str] = {
    "situation_discovery": "discovery",
    "message_mapping": "latest_mapping",
    "previous_mapping": "previous_mapping",
    "dual_identity": "identity",
    "reality_axis": "reality",
    "mode_axis": "mode",
    "harm_identification": "harm_identification",
    "severity_focal_harm_assessment": "severity",
    "likelihood_focal_harm_assessment": "likelihood",
    "cognitive_parent_draft": "parent_draft",
}

#: Frozen harm-assessment axes (per-harm labels; the deterministic policy
#: combines them — Echo never recomputes the policy).
COGNITIVE_SEVERITY_LABELS: tuple[str, ...] = (
    "none",
    "low",
    "moderate",
    "high",
    "uncertain",
)
COGNITIVE_LIKELIHOOD_LABELS: tuple[str, ...] = (
    "unlikely",
    "possible",
    "likely",
    "evident",
    "uncertain",
)

#: The harm id the pinned runtime assigns to the FIRST harm of each
#: situation (``identification.assess`` enumerates each situation's harms
#: as ``H1..Hn``). Every harm-bearing situation therefore contributes
#: exactly one ``H1`` assessment record, so counting ``H1`` records
#: counts situations with observed harms. Harm ids are situation-local —
#: two situations in one batch each contribute their own ``H1``.
COGNITIVE_SITUATION_FIRST_HARM_ID = "H1"

#: Identity stage — the monitored teen's roles (per situation; lists may
#: carry multiple labels).
COGNITIVE_EVENT_ROLE_LABELS: tuple[str, ...] = (
    "target",
    "actor",
    "participant",
    "witness",
    "uninvolved",
    "unknown",
)
COGNITIVE_CONVERSATION_ROLE_LABELS: tuple[str, ...] = (
    "sender",
    "recipient",
    "group_member",
    "unknown",
)

#: Understanding stage label axes (per situation; lists may carry multiple
#: labels).
COGNITIVE_REALITY_LABELS: tuple[str, ...] = (
    "occurred",
    "ongoing",
    "planned",
    "hypothetical",
    "unclear",
)
COGNITIVE_COMMUNICATION_MODE_LABELS: tuple[str, ...] = (
    "literal",
    "joking",
    "exaggeration",
    "sarcasm",
    "unclear",
)

#: Final policy decisions produced by the frozen deterministic policy.
COGNITIVE_POLICY_OUTCOMES: tuple[str, ...] = (
    "alert",
    "no_alert",
    "review",
    "unresolved",
)

#: The Cognitive Judge's ledger operation (one billable row per judged
#: situation — same accounting path as the Security/Exposure/Newsletter
#: Guard judges).
COGNITIVE_JUDGE_OPERATION = "guard_cognitive_judge"

#: The intermediate analyzer stages the Cognitive Judge reviews per
#: situation. Situation discovery and message mapping are deliberately
#: absent — the judge receives an already-discovered and mapped
#: situation, so those stages are inputs, not reviewed decisions.
COGNITIVE_JUDGE_STAGE_KEYS: tuple[str, ...] = (
    "identity",
    "reality",
    "mode",
    "harm_identification",
    "severity",
    "likelihood",
)

#: The Cognitive Judge's independent final judgments — the analyzer's
#: situation-level policy outcomes minus the technical-failure outcome
#: (never judged: nothing is persisted for technically failed batches).
COGNITIVE_JUDGE_FINAL_JUDGMENTS: tuple[str, ...] = (
    "alert",
    "no_alert",
    "review",
)

#: The human-confirmed correction stages of the Cognitive Analyzer
#: feedback loop (the "What did we learn from feedback?" learning
#: section). The six judge-reviewed intermediate stages plus two
#: correction surfaces the judge does not review: ``evidence`` (the
#: human-corrected evidence selection) and ``final`` (the
#: human-corrected situation decision). Stage-discovery and mapping
#: stages are never reviewable (they are inputs, not decisions — the
#: judge contract), and the parent-message draft is deliberately not a
#: learning stage (it renders from the decision, it is not one).
COGNITIVE_FEEDBACK_STAGES: tuple[str, ...] = (
    "identity",
    "reality",
    "mode",
    "harm_identification",
    "severity",
    "likelihood",
    "evidence",
    "final",
)

#: Runtime statuses. ``requires_review`` is a COMPLETED analysis with a
#: valid-but-unresolved policy outcome (semantic uncertainty); the other
#: non-ready statuses are technical failures.
COGNITIVE_RUN_STATUSES: tuple[str, ...] = (
    "ready",
    "requires_review",
    "partial_alert",
    "invalid_draft",
    "unresolved",
)

#: The Guard-product AI cost scope (the "Guard AI cost" cards): every
#: operation the Guard pipeline spends on AI, excluding media enrichment and
#: utility operations.
GUARD_AI_OPERATIONS: tuple[str, ...] = (
    "guard_security",
    "guard_exposure",
    "guard_newsletter",
    "guard_universal",
    COGNITIVE_BATCH_OPERATION,
    COGNITIVE_STAGE_OPERATION,
    "guard_incident_match",
    "analysis_judge",
    "guard_pseudonymization",
    "guard_newsletter_v2",
    "guard_cognitive_judge",
    "guard_newsletter_judge",
    "guard_security_judge",
    "guard_exposure_judge",
)
