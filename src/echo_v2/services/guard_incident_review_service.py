"""Operator incident reviews from the Guard Overview incident drill-down.

Targeted investigations, NOT representative samples: incident reviews never
enter the review sampling queue, the quality estimator (PPI) or
analyzer–judge agreement metrics, and they never require a judge evaluation
— Cognitive batches run without judges, so the review carries its own
persisted conversation snapshot.

Snapshot semantics (faithful reproduction of the reviewed analyzer input):

* Each review snapshot is built from the exact ``input_message_ids`` of
  the SELECTED assessment (an incident may carry several assessments with
  different inputs) in the assessment's own input order, with the
  assessment's own ``evidence_message_ids`` — never the combined incident
  time range. Missing input messages are detected explicitly and fail the
  submission: a review never pins an unfaithful snapshot.
* Upstream pseudonymization is a separate project — this service performs
  NO pseudonymization of its own. Upstream identities are preserved
  verbatim: message IDs, per-message ``sender_id`` (distinct participants
  stay distinct — identity is NEVER inferred from display names), the
  display name as provided, the message direction (outbound = the
  monitored child, the authoritative device-side identity) and the
  authoritative ``monitored_child`` block from the incident. Identity
  contracts follow the reviewed assessment's OWN recorded identity mode
  (analysis-time diagnostics; historical rows reconstruct as legacy —
  never the currently-deployed global configuration): third-party
  senders in a ``stable_pseudonymized`` assessment must satisfy the P
  identifier contract, while the monitored child's own (outbound)
  messages are preserved verbatim in both modes and never validated
  against the third-party P contract.

Every submission appends an immutable ``guard_incident_reviews`` event
(latest per (incident, assessment) = the current review; the full history
is preserved), and the shared regression-candidate lifecycle derives a
candidate synchronously from the resolved ground truth — in ONE caller-
owned transaction together with the review insert (the representative-
review pattern), so a crash can never leave a recorded review without its
candidate-supersession reconciliation. Retention: reviews cascade with
their incident (child-account deletion) and carry the sanitized-class
snapshot only for as long as the incident lives; approved candidate case
snapshots persist under the existing decisions-table retention matrix.

Parent usefulness feedback (``guard_parent_feedback``) stays a completely
separate stream.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, cast
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from echo_v2.evals.feedback_candidates import (
    ResolvedGroundTruth,
    validate_explicit_ground_truth,
)
from echo_v2.services.guard_conversation import (
    GUARD_IDENTITY_MODES,
    IDENTITY_MODE_LEGACY,
    IDENTITY_MODE_STABLE_PSEUDONYMIZED,
    PARTICIPANT_ID_PATTERN,
)

__all__ = ["GuardIncidentReviewService"]

_logger = logging.getLogger("echo_v2.services.guard_incident_review_service")


def _assessment_identity_mode(assessment: dict[str, Any]) -> str:
    """The reviewed assessment's recorded identity mode; legacy fallback.

    The mode is read from the assessment's own diagnostics (recorded at
    analysis time by every arm); historical rows without it and
    unknown values fail safe to ``legacy`` — the same convention as
    the feedback-review resolver and the regression-candidate
    derivation. A historical review therefore reconstructs under the
    mode the analyzer actually ran in, never the currently-deployed
    global configuration.
    """
    mode = str(assessment.get("identity_mode") or "").strip()
    return mode if mode in GUARD_IDENTITY_MODES else IDENTITY_MODE_LEGACY


_VERDICTS = ("correct_alert", "false_positive", "correct_alert_needs_improvement")
_VERDICT_DECISION = {
    "correct_alert": True,
    "correct_alert_needs_improvement": True,
    "false_positive": False,
}
# The expected policy decision correction: alert / no_alert imply a
# binary expectation and must agree with the overall verdict; review is
# a valid-but-unresolved expectation compatible with either verdict.
_EXPECTED_POLICY_DECISION = {"alert": True, "no_alert": False, "review": None}
_CORRECTION_KEYS = (
    "category",
    "severity",
    "likelihood",
    "child_role",
    "reality",
    "communication_mode",
    "expected_policy_decision",
    "evidence_message_ids",
    "situation_understanding",
)
# The Cognitive Analyzer's situation-understanding correction vocabularies
# (the pinned runtime's label sets — contract-tested in the taxonomy module).
_REALITY_LABELS = frozenset(
    {"occurred", "ongoing", "planned", "hypothetical", "unclear"}
)
_COMMUNICATION_MODE_LABELS = frozenset(
    {"literal", "joking", "exaggeration", "sarcasm", "unclear"}
)


def _chat_type(chat_id: str) -> str:
    """The JID-suffix chat classification (the ingestion convention)."""
    if chat_id.endswith("@g.us"):
        return "group"
    if chat_id.endswith("@newsletter"):
        return "channel"
    return "private"


class GuardIncidentReviewService:
    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        overview: Any,
        candidates: Any,
    ) -> None:
        self._session_factory = session_factory
        self._overview = overview
        self._candidates = candidates

    @property
    def session_factory(self) -> async_sessionmaker[AsyncSession]:
        """The shared factory — routes wrap submissions in one transaction."""
        return self._session_factory

    def _stable_sender(self, row: dict[str, Any]) -> str:
        """The validated stable-mode participant identity for one message row.

        The persisted ``sender_name`` is the authoritative pseudonym and
        must satisfy the P identifier contract; a missing or invalid
        identity refuses the review (the existing unfaithful-snapshot
        refusal mechanism) with no raw value in the error. Third-party
        (inbound) messages only — the monitored child's own messages
        are identified by direction and never validated against the
        third-party P contract.
        """
        identity = str(row.get("sender_name") or "").strip()
        if not PARTICIPANT_ID_PATTERN.fullmatch(identity):
            raise ValueError(
                "stable_pseudonymized identity mode requires a valid "
                f"P-format participant identifier on message {row.get('id')} "
                "— the conversation snapshot cannot be pinned faithfully "
                "and the review is refused"
            )
        return identity

    def _snapshot_sender(self, row: dict[str, Any], identity_mode: str) -> str:
        """The snapshot sender for one message row under ``identity_mode``.

        Outbound rows are the monitored child's own messages — the
        authoritative device-side identity — and are preserved verbatim
        in BOTH modes (never validated against the third-party P
        contract, never pseudonymized here: the monitored child keeps
        its identity). Inbound (third-party) rows pass through
        verbatim in legacy mode; in ``stable_pseudonymized`` mode the
        persisted ``sender_name`` is the authoritative upstream
        pseudonym and must satisfy the P identifier contract.
        """
        if str(row.get("direction")) == "outbound":
            return str(row.get("sender_name") or row.get("sender_id") or "unknown")
        if identity_mode == IDENTITY_MODE_STABLE_PSEUDONYMIZED:
            return self._stable_sender(row)
        return str(row.get("sender_name") or row.get("sender_id") or "unknown")

    async def record_review(
        self,
        *,
        incident_id: str,
        assessment_id: str,
        reviewer_user_id: str,
        verdict: str,
        ground_truth: dict[str, Any] | None = None,
        corrections: dict[str, Any] | None = None,
        feedback_text: str | None = None,
        session: AsyncSession | None = None,
    ) -> dict[str, Any] | None:
        """Append one review event for one (incident, assessment) pair.

        The effective ground truth is resolved from the verdict combined
        with the explicit structured corrections; the overall verdict,
        the expected policy decision and the structured ground truth
        must be mutually consistent. The conversation snapshot is the
        reviewed assessment's exact analyzer input (its
        ``input_message_ids``, in order, with its own evidence) read
        from the stored messages — missing messages fail the submission
        explicitly, and upstream identities are preserved verbatim (no
        pseudonymization here).

        Pass ``session`` to run the review insert AND the regression-
        candidate reconciliation (including the durable supersession of
        any approval the new review supersedes) inside one caller-owned
        transaction — the representative-review pattern; the caller
        commits. Returns ``None`` when the incident does not exist;
        raises ``ValueError`` with a human-readable reason for invalid,
        inconsistent or duplicate submissions.
        """
        if verdict not in _VERDICTS:
            raise ValueError(f"invalid incident review verdict: {verdict}")
        corrections = {
            key: corrections[key]
            for key in _CORRECTION_KEYS
            if corrections and corrections.get(key) is not None
        }
        detail = await self._overview.incident_detail(incident_id=incident_id)
        if detail is None:
            return None
        assessments = detail["assessments"]
        matched = next(
            (row for row in assessments if str(row["id"]) == str(assessment_id)), None
        )
        if matched is None:
            raise ValueError(
                "assessment does not belong to this incident — review one of "
                "the incident's linked assessments"
            )
        incident = detail["incident"]
        guard_type = incident["alert_type"]
        if guard_type not in ("security", "exposure", "newsletter"):
            raise ValueError(f"unsupported incident alert type: {guard_type}")

        # Consistency: the overall verdict, the expected policy decision
        # correction and the structured ground truth must agree on the
        # binary decision.
        explicit = dict(ground_truth or {})
        if explicit.get("stage_corrections") is not None:
            raise ValueError(
                "stage corrections apply to cognitive judge reviews only — "
                "an incident review corrects through its structured fields"
            )
        if "decision" not in explicit:
            explicit["decision"] = _VERDICT_DECISION[verdict]
        elif bool(explicit["decision"]) != _VERDICT_DECISION[verdict]:
            raise ValueError(
                "the structured ground-truth decision contradicts the overall "
                "verdict — a false positive expects no alert"
            )
        expected_policy = corrections.get("expected_policy_decision")
        if expected_policy is not None:
            if expected_policy not in _EXPECTED_POLICY_DECISION:
                raise ValueError(f"invalid expected policy decision: {expected_policy}")
            implied = _EXPECTED_POLICY_DECISION[expected_policy]
            if implied is not None and implied != bool(explicit["decision"]):
                raise ValueError(
                    "the expected policy decision contradicts the overall "
                    "verdict — a false positive expects no alert, a correct "
                    "alert expects an alert"
                )
        # Cognitive situation-understanding corrections validate against
        # the pinned runtime's own label sets (they become the cognitive
        # candidate's stage expectations at derivation time).
        if corrections.get("reality") is not None and (
            corrections["reality"] not in _REALITY_LABELS
        ):
            raise ValueError(f"invalid reality correction: {corrections['reality']}")
        if corrections.get("communication_mode") is not None and (
            corrections["communication_mode"] not in _COMMUNICATION_MODE_LABELS
        ):
            raise ValueError(
                f"invalid communication_mode correction: "
                f"{corrections['communication_mode']}"
            )
        if explicit.get("category") is None and corrections.get("category"):
            explicit["category"] = corrections["category"]
        if explicit.get("child_role") is None and corrections.get("child_role"):
            explicit["child_role"] = corrections["child_role"]
        error = validate_explicit_ground_truth(guard_type, explicit)
        if error is not None:
            raise ValueError(error)
        resolved = ResolvedGroundTruth(
            decision=bool(explicit["decision"]),
            category=explicit.get("category"),
            child_role=explicit.get("child_role") if guard_type == "security" else None,
            source="incident_review",
        )

        # The conversation snapshot: the reviewed assessment's EXACT
        # analyzer input (its input_message_ids, in the assessment's own
        # order) read from the stored messages. Upstream identities are
        # preserved verbatim — no pseudonymization is performed here.
        input_ids = [str(value) for value in (matched["input_message_ids"] or [])]
        if not input_ids:
            raise ValueError(
                "the reviewed assessment records no analyzer input messages — "
                "its conversation snapshot cannot be pinned"
            )
        expected_evidence = corrections.get("evidence_message_ids")
        if expected_evidence is not None:
            unknown = [str(v) for v in expected_evidence if str(v) not in input_ids]
            if unknown:
                raise ValueError(
                    "evidence correction references messages outside the "
                    "reviewed assessment's analyzer input"
                )

        # The reviewed assessment's OWN recorded identity mode (from
        # its analysis-time diagnostics) drives snapshot
        # reconstruction — never the currently-deployed global
        # configuration, so a historical review reconstructs exactly
        # the identity contract its analyzer ran under.
        identity_mode = _assessment_identity_mode(matched)

        async def _build(active: AsyncSession) -> dict[str, Any]:
            messages = await self._fetch_input_messages(
                active,
                child_user_id=str(incident["child_user_id"]),
                chat_id=str(incident["chat_id"]),
                input_ids=input_ids,
            )
            by_id = {str(row["id"]): row for row in messages}
            missing = [value for value in input_ids if value not in by_id]
            if missing:
                raise ValueError(
                    f"{len(missing)} of the reviewed assessment's "
                    f"{len(input_ids)} analyzer input messages are no longer "
                    "stored — the conversation snapshot cannot be pinned "
                    "faithfully and the review is refused"
                )
            ordered = [by_id[value] for value in input_ids]
            assessment_evidence = {
                str(value) for value in (matched["evidence_message_ids"] or [])
            }
            return {
                "monitored_child": {
                    "user_id": str(incident["child_user_id"]),
                    "name": incident["child_name"],
                },
                "chat": {
                    "id": str(incident["chat_id"]),
                    "type": _chat_type(str(incident["chat_id"])),
                },
                "window": {
                    "start": matched["window_start"].isoformat()
                    if matched.get("window_start")
                    else None,
                    "end": matched["window_end"].isoformat()
                    if matched.get("window_end")
                    else None,
                },
                "messages": [
                    {
                        "id": str(row["id"]),
                        # Outbound = the monitored child's own message
                        # (the authoritative device-side identity):
                        # preserved verbatim in both modes, never
                        # validated against the third-party P contract
                        # — the monitored child keeps its identity and
                        # is never rejected by third-party identity
                        # validation. Inbound rows in
                        # stable_pseudonymized mode carry the
                        # upstream pseudonym as ``sender_name`` and
                        # must satisfy the P identifier contract — a
                        # missing or invalid identity refuses the
                        # review (no raw phone number, JID or LID can
                        # flow into the snapshot or its derived
                        # candidates, and no raw value appears in the
                        # error). Legacy mode preserves the display
                        # name / sender id verbatim as before.
                        "sender": self._snapshot_sender(row, identity_mode),
                        "sender_id": (
                            str(row["sender_id"]) if row.get("sender_id") else None
                        ),
                        # Outbound = sent by the monitored child's device
                        # — the authoritative child identity.
                        "direction": str(row["direction"]),
                        "text": str(row.get("text") or ""),
                    }
                    for row in ordered
                ],
                "review": {
                    "incident_id": incident_id,
                    "assessment_id": str(assessment_id),
                    "evidence_message_ids": sorted(
                        value for value in input_ids if value in assessment_evidence
                    ),
                },
            }

        reviewed_at = datetime.now(timezone.utc)
        event_id = str(uuid4())
        payload = {
            "verdict": verdict,
            "ground_truth": {
                "decision": resolved.decision,
                "category": resolved.category,
                "child_role": resolved.child_role,
                "source": "incident_review",
            },
            "corrections": corrections,
            "feedback_text": feedback_text,
        }

        async def _record(active: AsyncSession) -> dict[str, Any] | None:
            snapshot = await _build(active)
            latest = await self._latest_event(active, incident_id, str(assessment_id))
            if (
                latest is not None
                and str(latest["reviewer_user_id"]) == reviewer_user_id
                and latest["verdict"] == verdict
                and _same_payload(latest, payload)
            ):
                raise ValueError(
                    "identical review already recorded for this assessment "
                    "— nothing new to submit"
                )
            await active.execute(
                text(
                    """
                    INSERT INTO guard_incident_reviews (
                        id, incident_id, assessment_id, reviewer_user_id,
                        guard_type, verdict, ground_truth, corrections,
                        feedback_text, conversation_snapshot, analyzer_model,
                        analyzer_version, prompt_version, created_at)
                    VALUES (:id, :incident_id, :assessment_id, :reviewer,
                            :guard_type, :verdict, CAST(:ground_truth AS jsonb),
                            CAST(:corrections AS jsonb), :feedback_text,
                            CAST(:snapshot AS jsonb), :analyzer_model,
                            :analyzer_version, :prompt_version, :reviewed_at)
                    """
                ),
                {
                    "id": event_id,
                    "incident_id": incident_id,
                    "assessment_id": str(assessment_id),
                    "reviewer": reviewer_user_id,
                    "guard_type": guard_type,
                    "verdict": verdict,
                    "ground_truth": json.dumps(payload["ground_truth"]),
                    "corrections": json.dumps(corrections),
                    "feedback_text": feedback_text,
                    "snapshot": json.dumps(snapshot, ensure_ascii=False),
                    "analyzer_model": matched.get("model"),
                    "analyzer_version": matched.get("analyzer_version"),
                    "prompt_version": matched.get("prompt_version"),
                    "reviewed_at": reviewed_at,
                },
            )
            # Synchronous regression-candidate outcome INSIDE the same
            # transaction (the representative-review pattern): the
            # derivation sees the uncommitted event and any approval the
            # new review supersedes is durably invalidated atomically.
            candidate = await self._candidates.process_submission(
                event_id, session=active
            )
            return cast("dict[str, Any] | None", candidate)

        if session is not None:
            candidate = await _record(session)
        else:
            async with self._session_factory() as own:
                candidate = await _record(own)
                await own.commit()
        _logger.info(
            "incident review recorded incident_id=%s assessment_id=%s verdict=%s "
            "reviewer_user_id=%s candidate_status=%s",
            incident_id,
            assessment_id,
            verdict,
            reviewer_user_id,
            (candidate or {}).get("status"),
        )
        return {
            "available": True,
            "review": {
                "id": event_id,
                "incident_id": incident_id,
                "assessment_id": str(assessment_id),
                "guard_type": guard_type,
                "verdict": verdict,
                **payload,
                "reviewer_user_id": reviewer_user_id,
                "reviewed_at": reviewed_at.isoformat(),
            },
            "candidate": candidate,
        }

    async def review_history(
        self, *, incident_id: str, assessment_id: str
    ) -> dict[str, Any] | None:
        """The full preserved review history for one (incident, assessment).

        The latest event is the current review; every prior edit remains.
        Returns ``None`` when no review exists for the pair.
        """
        async with self._session_factory() as session:
            rows = await self._rows(
                session,
                """
                SELECT id::text, verdict, ground_truth, corrections,
                       feedback_text, reviewer_user_id::text AS reviewer_user_id,
                       created_at
                  FROM guard_incident_reviews
                 WHERE incident_id = :incident_id
                   AND assessment_id = :assessment_id
                 ORDER BY created_at
                """,
                {"incident_id": incident_id, "assessment_id": assessment_id},
            )
        if not rows:
            return None
        return {
            "available": True,
            "incident_id": incident_id,
            "assessment_id": assessment_id,
            "latest": rows[-1],
            "history": rows,
        }

    @staticmethod
    async def _fetch_input_messages(
        session: AsyncSession,
        *,
        child_user_id: str,
        chat_id: str,
        input_ids: list[str],
    ) -> list[dict[str, Any]]:
        """Fetch the stored rows for the assessment's exact input ids.

        Order is NOT taken from the query — the caller reorders by the
        assessment's ``input_message_ids`` (the analyzer input order).
        """
        rows = (
            (
                await session.execute(
                    text(
                        """
                        SELECT m.id::text, m.sender_name, m.sender_id,
                               m.direction, m.timestamp, m.text
                          FROM messages m
                         WHERE m.user_id = CAST(:child_user_id AS uuid)
                           AND m.chat_id = :chat_id
                           AND m.id::text = ANY(:ids)
                        """
                    ),
                    {
                        "child_user_id": child_user_id,
                        "chat_id": chat_id,
                        "ids": input_ids,
                    },
                )
            )
            .mappings()
            .all()
        )
        return [dict(row) for row in rows]

    @staticmethod
    async def _latest_event(
        session: AsyncSession, incident_id: str, assessment_id: str
    ) -> dict[str, Any] | None:
        rows = (
            (
                await session.execute(
                    text(
                        """
                        SELECT id::text, verdict, ground_truth, corrections,
                               feedback_text, reviewer_user_id::text
                                   AS reviewer_user_id
                          FROM guard_incident_reviews
                         WHERE incident_id = :incident_id
                           AND assessment_id = :assessment_id
                         ORDER BY created_at DESC
                         LIMIT 1
                        """
                    ),
                    {"incident_id": incident_id, "assessment_id": assessment_id},
                )
            )
            .mappings()
            .all()
        )
        return dict(rows[0]) if rows else None

    @staticmethod
    async def _rows(
        session: AsyncSession, sql: str, params: dict[str, Any]
    ) -> list[dict[str, Any]]:
        result = await session.execute(text(sql), params)
        return [dict(row) for row in result.mappings().all()]


def _same_payload(latest: dict[str, Any], payload: dict[str, Any]) -> bool:
    def _load(value: Any) -> Any:
        if isinstance(value, str):
            try:
                return json.loads(value)
            except (TypeError, ValueError):
                return value
        return value

    return bool(
        _load(latest.get("ground_truth")) == payload["ground_truth"]
        and _load(latest.get("corrections")) == payload["corrections"]
        and latest.get("feedback_text") == payload["feedback_text"]
    )
