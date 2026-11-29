"""Domain contracts for the guardian consent audit trail."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from echo_v2.domain.guard import GuardianChildLink

__all__ = [
    "ConsentAuthorization",
    "ConsentChallengeRejected",
    "GuardianConsentChallenge",
    "GuardianConsentRecord",
]


@dataclass(frozen=True)
class GuardianConsentChallenge:
    """A durable, enrollment-specific consent presentation.

    Created (and persisted) when the authorization message is presented to
    a guardian; the unique ``challenge_token`` travels in the WhatsApp
    button callback so the later acceptance click is bound to exactly this
    presentation:

    * ``enrollment_id`` — the ``guardian_child_links`` row (guardian-child
      pair) the challenge was presented for. Authorization never resolves
      "the latest pending enrollment" — only this enrollment.
    * ``privacy_policy_version`` / ``privacy_policy_sha256`` /
      ``consent_message_version`` / ``consent_message_snapshot`` — the
      exact policy and disclosure versions PRESENTED, snapshotted before
      the interactive message is sent. The consent record written on
      acceptance copies these values, not the versions deployed at click
      time.
    * ``status`` — ``open`` (consumable), ``consumed`` (used by exactly one
      acceptance), or ``superseded`` (a newer presentation replaced it for
      the same enrollment).
    """

    challenge_token: str
    guardian_user_id: str
    child_user_id: str
    enrollment_id: str
    privacy_policy_version: str
    privacy_policy_sha256: str
    consent_message_version: str
    consent_message_snapshot: str
    status: str = "open"
    created_at: datetime | None = None
    consumed_at: datetime | None = None
    consumed_provider_event_id: str | None = None
    id: str | None = None


@dataclass(frozen=True)
class GuardianConsentRecord:
    """An auditable record of one guardian consent acceptance.

    One row per accepted authorization, specific to a single
    guardian-child enrollment:

    * ``guardian_user_id`` / ``child_user_id`` — the enrollment the
      consent applies to.
    * ``consented_at`` — when consent was provided (UTC).
    * ``privacy_policy_version`` / ``privacy_policy_sha256`` — the exact
      policy document accepted (copied from the presented challenge);
      archived versions stay retrievable so the accepted document can be
      reconstructed.
    * ``consent_message_version`` / ``consent_message_snapshot`` — the
      exact authorization message that was presented to the guardian.
    * ``provider_event_id`` — the inbound WhatsApp message (button click)
      that constituted acceptance; unique, so provider redeliveries are
      deduplicated.
    * ``challenge_token`` — the challenge whose presentation was accepted;
      a duplicate provider event is only valid against the same challenge
      and enrollment.

    Records are append-only: they are never updated or deleted as part of
    the authorization flow, and no consent is fabricated retroactively for
    enrollments authorized before this audit trail existed.
    """

    guardian_user_id: str
    child_user_id: str
    consented_at: datetime
    privacy_policy_version: str
    privacy_policy_sha256: str
    consent_message_version: str
    consent_message_snapshot: str
    provider_event_id: str | None = None
    challenge_token: str | None = None
    id: str | None = None


@dataclass(frozen=True)
class ConsentAuthorization:
    """Outcome of a transactional consent acceptance.

    ``outcome`` is ``"authorized"`` when this call performed the
    enrollment authorization, or ``"already_authorized"`` when the exact
    same acceptance was already recorded (provider redelivery, concurrent
    duplicate click, or an enrollment authorized through this challenge
    earlier). ``link`` is the (post-authorization) guardian-child link and
    ``consent`` the durable consent audit record backing it.
    """

    outcome: str
    link: GuardianChildLink
    consent: GuardianConsentRecord


class ConsentChallengeRejected(Exception):
    """An authorization click failed closed — nothing was authorized.

    ``reason`` is one of:

    * ``missing`` — no challenge exists for the token (unknown, deleted
      with the enrollment, or from before the challenge mechanism).
    * ``mismatched_guardian`` — the token belongs to a different guardian.
    * ``superseded`` — a newer consent presentation replaced the
      challenge for the same enrollment.
    * ``not_open`` — the challenge was already consumed by a different
      acceptance that cannot be reconciled with this click.
    * ``enrollment_gone`` — the enrollment was revoked or no longer
      matches the challenge (deleted/recreated link row).
    * ``provider_event_conflict`` — the inbound provider event was
      already recorded against a different challenge or enrollment
      (replay across enrollments is rejected, never re-recorded).

    Callers must treat every reason as fail-closed and re-present a fresh
    consent request where appropriate.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason
