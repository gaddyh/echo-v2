"""Operator incident reviews from the Guard Overview incident drill-down.

Targeted investigations, NOT representative samples: incident reviews never
enter the review sampling queue, the quality estimator (PPI) or
analyzer–judge agreement metrics, and they never require a judge evaluation
— Cognitive batches run without judges, so the review carries its own
persisted, sanitized conversation snapshot (read from the stored messages
of the reviewed assessment's analysis window — never reconstructed from
the current conversation state).

Every submission appends an immutable ``guard_incident_reviews`` event
(latest per (incident, assessment) = the current review; the full history
is preserved), and the shared regression-candidate lifecycle derives a
candidate synchronously from the resolved ground truth — the same
approval, rejection, deduplication and manual Gold export workflow as the
investigation and representative sources. Parent usefulness feedback
(``guard_parent_feedback``) stays a completely separate stream.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from echo_v2.evals.feedback_candidates import (
    ResolvedGroundTruth,
    validate_explicit_ground_truth,
)
from echo_v2.services.guard_parent_feedback_review_payload import (
    sanitize_conversation_snapshot,
)

__all__ = ["GuardIncidentReviewService"]

_logger = logging.getLogger("echo_v2.services.guard_incident_review_service")

_VERDICTS = ("correct_alert", "false_positive", "correct_alert_needs_improvement")
_VERDICT_DECISION = {
    "correct_alert": True,
    "correct_alert_needs_improvement": True,
    "false_positive": False,
}
_CORRECTION_KEYS = (
    "category",
    "severity",
    "likelihood",
    "child_role",
    "expected_policy_decision",
    "evidence_message_ids",
    "situation_understanding",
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
    ) -> dict[str, Any] | None:
        """Append one review event for one (incident, assessment) pair.

        The effective ground truth is resolved from the verdict (the
        operator's overall decision) combined with the explicit
        structured corrections — category and child identity/role ride
        into the shared candidate ground-truth shape; severity,
        likelihood, expected policy decision, evidence selection and
        situation understanding are persisted as review corrections.
        The conversation snapshot is read from the incident drill-down's
        stored messages (the reviewed assessment's analysis window) and
        sanitized before persistence. Returns ``None`` when the incident
        does not exist; raises ``ValueError`` with a human-readable
        reason for invalid or duplicate submissions.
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

        # Resolve the effective ground truth: the verdict decides the
        # binary; explicit corrections supply the auxiliary labels. An
        # explicit decision contradicting the verdict is rejected.
        explicit = dict(ground_truth or {})
        if "decision" not in explicit:
            explicit["decision"] = _VERDICT_DECISION[verdict]
        elif bool(explicit["decision"]) != _VERDICT_DECISION[verdict]:
            raise ValueError(
                "the expected policy decision contradicts the overall "
                "verdict — a false positive expects no alert"
            )
        if explicit.get("category") is None and corrections.get("category"):
            explicit["category"] = corrections["category"]
        if explicit.get("child_role") is None and corrections.get("child_role"):
            explicit["child_role"] = corrections["child_role"]
        error = validate_explicit_ground_truth(guard_type, explicit)
        if error is not None:
            raise ValueError(error)
        resolved = self._resolve(guard_type, explicit)

        # The conversation snapshot: the stored messages of the reviewed
        # assessment's analysis window (never the current chat state),
        # sanitized to the pseudonymous review vocabulary.
        messages = detail["messages"]
        snapshot = {
            "messages": [
                {
                    "id": str(message["id"]),
                    "sender": str(
                        message.get("sender_name")
                        or message.get("sender_id")
                        or "other"
                    ),
                    "text": str(message.get("text") or ""),
                }
                for message in messages
            ],
            "context": {"chat_type": _chat_type(str(incident["chat_id"]))},
            "window": {
                "start": matched["window_start"].isoformat()
                if matched.get("window_start")
                else None,
                "end": matched["window_end"].isoformat()
                if matched.get("window_end")
                else None,
            },
            "review": {
                "incident_id": incident_id,
                "assessment_id": str(assessment_id),
                "evidence_message_ids": sorted(
                    str(message["id"])
                    for message in messages
                    if message.get("evidence")
                ),
            },
        }
        if not snapshot["messages"]:
            raise ValueError(
                "no stored messages in the reviewed assessment's analysis "
                "window — the review cannot pin a conversation snapshot"
            )
        sanitized = sanitize_conversation_snapshot(snapshot)
        expected_evidence = corrections.get("evidence_message_ids")
        if expected_evidence is not None:
            snapshot_ids = {str(message["id"]) for message in messages}
            unknown = [
                str(value)
                for value in expected_evidence
                if str(value) not in snapshot_ids
            ]
            if unknown:
                raise ValueError(
                    "evidence correction references messages outside the "
                    "reviewed conversation snapshot"
                )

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
        async with self._session_factory() as session:
            latest = await self._latest_event(session, incident_id, str(assessment_id))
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
            await session.execute(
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
                    "snapshot": json.dumps(sanitized, ensure_ascii=False),
                    "analyzer_model": matched.get("model"),
                    "analyzer_version": matched.get("analyzer_version"),
                    "prompt_version": matched.get("prompt_version"),
                    "reviewed_at": reviewed_at,
                },
            )
            await session.commit()
        # Synchronous regression-candidate outcome (the shared lifecycle:
        # derivation, identity conflicts and durable supersession of any
        # approval the new review superseded).
        candidate = await self._candidates.process_submission(event_id)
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
    def _resolve(guard_type: str, explicit: dict[str, Any]) -> ResolvedGroundTruth:
        resolved = validate_explicit_ground_truth(guard_type, explicit)
        if resolved is not None:  # pragma: no cover - guarded above
            raise ValueError(resolved)
        return ResolvedGroundTruth(
            decision=bool(explicit["decision"]),
            category=explicit.get("category"),
            child_role=explicit.get("child_role") if guard_type == "security" else None,
            source="incident_review",
        )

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
