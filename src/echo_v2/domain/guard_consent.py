"""Domain contract for the guardian consent audit trail."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

__all__ = ["GuardianConsentRecord"]


@dataclass(frozen=True)
class GuardianConsentRecord:
    """An auditable record of one guardian consent acceptance.

    One row per accepted authorization, specific to a single
    guardian-child enrollment:

    * ``guardian_user_id`` / ``child_user_id`` — the enrollment the
      consent applies to.
    * ``consented_at`` — when consent was provided (UTC).
    * ``privacy_policy_version`` / ``privacy_policy_sha256`` — the exact
      policy document accepted; archived versions stay retrievable so the
      accepted document can be reconstructed.
    * ``consent_message_version`` / ``consent_message_snapshot`` — the
      exact authorization message that was presented to the guardian.
    * ``provider_event_id`` — the inbound WhatsApp message (button click)
      that constituted acceptance; unique, so provider redeliveries are
      deduplicated.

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
    id: str | None = None
