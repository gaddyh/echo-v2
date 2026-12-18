"""PostgreSQL repositories for Guard links, queue state, and observations."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, cast

from sqlalchemy import CursorResult, case, func, or_, select, update
from sqlalchemy import cast as sa_cast
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from echo_v2.domain.guard import (
    GuardAnalysisRecord,
    GuardChatState,
    GuardianChildLink,
    GuardianChildLinkStatus,
)
from echo_v2.domain.guard_consent import (
    ConsentAuthorization,
    ConsentChallengeRejected,
    GuardianConsentChallenge,
    GuardianConsentRecord,
)
from echo_v2.persistence.orm import (
    GuardAlertEvaluationRow,
    GuardAnalysisResultRow,
    GuardChatStateRow,
    GuardianChildLinkRow,
    GuardianConsentChallengeRow,
    GuardianConsentRow,
    WhatsAppConnectionRow,
)
from echo_v2.services.guard_taxonomy import GuardDecision

__all__ = [
    "PostgresGuardAnalysisCommitRepository",
    "PostgresGuardAnalysisRepository",
    "PostgresGuardChatStateRepository",
    "PostgresGuardianChildLinkRepository",
    "PostgresGuardianConsentRepository",
]


class PostgresGuardianChildLinkRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    @staticmethod
    def _guard_available() -> Any:
        return (
            ~select(WhatsAppConnectionRow.id)
            .where(
                WhatsAppConnectionRow.user_id == GuardianChildLinkRow.child_user_id,
                WhatsAppConnectionRow.provider == "baileys",
                WhatsAppConnectionRow.auth_loss_episode_key.is_not(None),
            )
            .exists()
        )

    async def get_active_for_child(
        self, child_user_id: str
    ) -> GuardianChildLink | None:
        async with self._session_factory() as session:
            stmt = (
                select(GuardianChildLinkRow)
                .where(
                    GuardianChildLinkRow.child_user_id == child_user_id,
                    GuardianChildLinkRow.status == GuardianChildLinkStatus.ACTIVE.value,
                    GuardianChildLinkRow.safety_enabled_at.is_not(None),
                    self._guard_available(),
                )
                .order_by(GuardianChildLinkRow.updated_at.desc())
                .limit(1)
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            return self._to_domain(row) if row else None

    async def list_active_for_child(
        self, child_user_id: str
    ) -> list[GuardianChildLink]:
        async with self._session_factory() as session:
            stmt = select(GuardianChildLinkRow).where(
                GuardianChildLinkRow.child_user_id == child_user_id,
                GuardianChildLinkRow.status == GuardianChildLinkStatus.ACTIVE.value,
                GuardianChildLinkRow.safety_enabled_at.is_not(None),
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [self._to_domain(row) for row in rows]

    async def get_active_for_pair(
        self, *, guardian_user_id: str, child_user_id: str
    ) -> GuardianChildLink | None:
        async with self._session_factory() as session:
            stmt = select(GuardianChildLinkRow).where(
                GuardianChildLinkRow.guardian_user_id == guardian_user_id,
                GuardianChildLinkRow.child_user_id == child_user_id,
                GuardianChildLinkRow.status == GuardianChildLinkStatus.ACTIVE.value,
                GuardianChildLinkRow.guardian_authorized_at.is_not(None),
                GuardianChildLinkRow.safety_enabled_at.is_not(None),
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            return self._to_domain(row) if row else None

    async def list_active_for_guardian(
        self, guardian_user_id: str
    ) -> list[GuardianChildLink]:
        async with self._session_factory() as session:
            stmt = select(GuardianChildLinkRow).where(
                GuardianChildLinkRow.guardian_user_id == guardian_user_id,
                GuardianChildLinkRow.status == GuardianChildLinkStatus.ACTIVE.value,
                GuardianChildLinkRow.safety_enabled_at.is_not(None),
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [self._to_domain(row) for row in rows]

    async def list_all_active(self) -> list[GuardianChildLink]:
        async with self._session_factory() as session:
            stmt = select(GuardianChildLinkRow).where(
                GuardianChildLinkRow.status == GuardianChildLinkStatus.ACTIVE.value,
                GuardianChildLinkRow.safety_enabled_at.is_not(None),
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [self._to_domain(row) for row in rows]

    async def get_pending_for_guardian(
        self, guardian_user_id: str
    ) -> list[GuardianChildLink]:
        async with self._session_factory() as session:
            stmt = select(GuardianChildLinkRow).where(
                GuardianChildLinkRow.guardian_user_id == guardian_user_id,
                GuardianChildLinkRow.status == GuardianChildLinkStatus.PENDING.value,
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [self._to_domain(row) for row in rows]

    async def get_pending_for_pair(
        self, *, guardian_user_id: str, child_user_id: str
    ) -> GuardianChildLink | None:
        async with self._session_factory() as session:
            stmt = select(GuardianChildLinkRow).where(
                GuardianChildLinkRow.guardian_user_id == guardian_user_id,
                GuardianChildLinkRow.child_user_id == child_user_id,
                GuardianChildLinkRow.status == GuardianChildLinkStatus.PENDING.value,
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            return self._to_domain(row) if row else None

    async def get_pending_for_child(
        self, child_user_id: str
    ) -> GuardianChildLink | None:
        links = await self.list_pending_for_child(child_user_id)
        return links[0] if links else None

    async def list_pending_for_child(
        self, child_user_id: str
    ) -> list[GuardianChildLink]:
        async with self._session_factory() as session:
            stmt = select(GuardianChildLinkRow).where(
                GuardianChildLinkRow.child_user_id == child_user_id,
                GuardianChildLinkRow.status == GuardianChildLinkStatus.PENDING.value,
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [self._to_domain(row) for row in rows]

    async def _upsert(
        self,
        *,
        guardian_user_id: str,
        child_user_id: str,
        now: datetime,
        status: GuardianChildLinkStatus,
        guardian_authorized_at: datetime | None = None,
        safety_enabled_at: datetime | None = None,
    ) -> GuardianChildLink:
        async with self._session_factory() as session:
            values: dict[str, Any] = {
                "guardian_user_id": guardian_user_id,
                "child_user_id": child_user_id,
                "status": status.value,
                "updated_at": now,
            }
            if guardian_authorized_at is not None:
                values["guardian_authorized_at"] = guardian_authorized_at
            if safety_enabled_at is not None:
                values["safety_enabled_at"] = safety_enabled_at
            stmt = (
                pg_insert(GuardianChildLinkRow)
                .values(**values)
                .on_conflict_do_update(
                    index_elements=["guardian_user_id", "child_user_id"],
                    set_={
                        key: value
                        for key, value in values.items()
                        if key not in {"guardian_user_id", "child_user_id"}
                    },
                )
                .returning(GuardianChildLinkRow)
            )
            row = (await session.execute(stmt)).scalar_one()
            await session.commit()
            return self._to_domain(row)

    async def upsert_pending(
        self, *, guardian_user_id: str, child_user_id: str, now: datetime
    ) -> GuardianChildLink:
        existing = await self.get_pending_for_pair(
            guardian_user_id=guardian_user_id, child_user_id=child_user_id
        )
        if existing is not None:
            return existing
        active = await self.get_active_for_pair(
            guardian_user_id=guardian_user_id, child_user_id=child_user_id
        )
        if active is not None:
            return active
        # Re-enrollment after revocation is a FRESH enrollment: reset the
        # old authorization so the previous enrollment's consent state can
        # never authorize the new one (old challenges/events fail closed).
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    update(GuardianChildLinkRow)
                    .where(
                        GuardianChildLinkRow.guardian_user_id == guardian_user_id,
                        GuardianChildLinkRow.child_user_id == child_user_id,
                        GuardianChildLinkRow.status == "revoked",
                    )
                    .values(
                        status=GuardianChildLinkStatus.PENDING.value,
                        guardian_authorized_at=None,
                        safety_enabled_at=None,
                        updated_at=now,
                    )
                    .returning(GuardianChildLinkRow)
                )
            ).scalar_one_or_none()
            if row is not None:
                await session.commit()
                return self._to_domain(row)
        return await self._upsert(
            guardian_user_id=guardian_user_id,
            child_user_id=child_user_id,
            now=now,
            status=GuardianChildLinkStatus.PENDING,
        )

    async def authorize_guardian(
        self, *, guardian_user_id: str, child_user_id: str, now: datetime
    ) -> GuardianChildLink:
        return await self._upsert(
            guardian_user_id=guardian_user_id,
            child_user_id=child_user_id,
            now=now,
            status=GuardianChildLinkStatus.PENDING,
            guardian_authorized_at=now,
        )

    async def activate(
        self, *, guardian_user_id: str, child_user_id: str, now: datetime
    ) -> GuardianChildLink:
        existing = await self.get_pending_for_pair(
            guardian_user_id=guardian_user_id, child_user_id=child_user_id
        )
        if existing is None or existing.guardian_authorized_at is None:
            active = await self.get_active_for_pair(
                guardian_user_id=guardian_user_id, child_user_id=child_user_id
            )
            if active is not None:
                return active
            raise ValueError("guardian authorization is required before activation")
        return await self._upsert(
            guardian_user_id=guardian_user_id,
            child_user_id=child_user_id,
            now=now,
            status=GuardianChildLinkStatus.ACTIVE,
            guardian_authorized_at=existing.guardian_authorized_at,
            safety_enabled_at=now,
        )

    async def upsert_active(
        self, *, guardian_user_id: str, child_user_id: str, now: datetime
    ) -> GuardianChildLink:
        existing = await self.get_pending_for_pair(
            guardian_user_id=guardian_user_id, child_user_id=child_user_id
        )
        return await self._upsert(
            guardian_user_id=guardian_user_id,
            child_user_id=child_user_id,
            now=now,
            status=GuardianChildLinkStatus.ACTIVE,
            guardian_authorized_at=existing.guardian_authorized_at if existing else now,
            safety_enabled_at=now,
        )

    @staticmethod
    def _to_domain(row: GuardianChildLinkRow) -> GuardianChildLink:
        return GuardianChildLink(
            id=str(row.id),
            guardian_user_id=str(row.guardian_user_id),
            child_user_id=str(row.child_user_id),
            status=GuardianChildLinkStatus(row.status),
            guardian_authorized_at=getattr(
                row, "guardian_authorized_at", getattr(row, "child_consented_at", None)
            ),
            safety_enabled_at=row.safety_enabled_at,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )


class PostgresGuardianConsentRepository:
    """Durable consent challenges + append-only acceptance audit trail.

    ``authorize_with_consent`` runs challenge validation, challenge
    consumption, consent insertion and link authorization in ONE
    transaction, row-locked on the challenge (``SELECT ... FOR UPDATE``),
    so concurrent clicks serialize and any rejection or failure rolls
    everything back. A duplicate ``provider_event_id`` is only accepted
    when it belongs to the exact same challenge and enrollment; a replay
    against a different enrollment is rejected, never re-recorded.
    """

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def create_challenge(
        self, challenge: GuardianConsentChallenge
    ) -> GuardianConsentChallenge:
        # Invariant: at most one OPEN challenge per enrollment, enforced by
        # the partial unique index uq_guardian_consent_challenges_open_
        # enrollment. Two concurrent presentations each supersede the
        # currently-visible open rows and insert; the loser's INSERT blocks
        # on the winner's uncommitted index entry and fails once it commits.
        # Retry once — by then the winner is visible, the supersede catches
        # it, and this insert becomes the single open challenge.
        last_error: Exception | None = None
        for _ in range(2):
            try:
                return await self._create_challenge_once(challenge)
            except IntegrityError as exc:
                last_error = exc
        assert last_error is not None
        raise last_error

    async def _create_challenge_once(
        self, challenge: GuardianConsentChallenge
    ) -> GuardianConsentChallenge:
        async with self._session_factory() as session:
            await session.execute(
                update(GuardianConsentChallengeRow)
                .where(
                    GuardianConsentChallengeRow.enrollment_id
                    == challenge.enrollment_id,
                    GuardianConsentChallengeRow.status == "open",
                )
                .values(status="superseded")
            )
            stmt = (
                pg_insert(GuardianConsentChallengeRow)
                .values(
                    challenge_token=challenge.challenge_token,
                    guardian_user_id=challenge.guardian_user_id,
                    child_user_id=challenge.child_user_id,
                    enrollment_id=challenge.enrollment_id,
                    privacy_policy_version=challenge.privacy_policy_version,
                    privacy_policy_sha256=challenge.privacy_policy_sha256,
                    consent_message_version=challenge.consent_message_version,
                    consent_message_snapshot=challenge.consent_message_snapshot,
                    status=challenge.status,
                    created_at=challenge.created_at,
                )
                .returning(GuardianConsentChallengeRow)
            )
            row = (await session.execute(stmt)).scalar_one()
            await session.commit()
            return self._challenge_to_domain(row)

    async def get_challenge(
        self, challenge_token: str
    ) -> GuardianConsentChallenge | None:
        async with self._session_factory() as session:
            stmt = select(GuardianConsentChallengeRow).where(
                GuardianConsentChallengeRow.challenge_token == challenge_token
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            return self._challenge_to_domain(row) if row else None

    async def authorize_with_consent(
        self,
        *,
        challenge_token: str,
        guardian_user_id: str,
        provider_event_id: str | None,
        now: datetime,
    ) -> ConsentAuthorization:
        # Everything below runs in a single transaction: any
        # ConsentChallengeRejected (or unexpected error) leaves the
        # challenge open, no consent record, and no authorization.
        async with self._session_factory() as session:
            challenge_row = (
                await session.execute(
                    select(GuardianConsentChallengeRow)
                    .where(
                        GuardianConsentChallengeRow.challenge_token == challenge_token
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if challenge_row is None:
                raise ConsentChallengeRejected("missing")
            if str(challenge_row.guardian_user_id) != guardian_user_id:
                raise ConsentChallengeRejected("mismatched_guardian")
            existing_row = await self._provider_event_row(session, provider_event_id)
            if existing_row is not None:
                if self._matches_acceptance(
                    existing_row, challenge_row, guardian_user_id
                ):
                    link = await self._authorized_enrollment_link(
                        session, challenge_row.enrollment_id
                    )
                    return ConsentAuthorization(
                        "already_authorized",
                        link,
                        self._to_domain(existing_row),
                    )
                raise ConsentChallengeRejected("provider_event_conflict")
            if challenge_row.status == "superseded":
                raise ConsentChallengeRejected("superseded")
            if challenge_row.status == "consumed":
                consent_row = (
                    await session.execute(
                        select(GuardianConsentRow).where(
                            GuardianConsentRow.challenge_token == challenge_token
                        )
                    )
                ).scalar_one_or_none()
                if (
                    consent_row is not None
                    and str(consent_row.guardian_user_id) == guardian_user_id
                ):
                    link = await self._authorized_enrollment_link(
                        session, challenge_row.enrollment_id
                    )
                    return ConsentAuthorization(
                        "already_authorized",
                        link,
                        self._to_domain(consent_row),
                    )
                raise ConsentChallengeRejected("not_open")
            # status == "open" — validate the enrollment the challenge was
            # presented for (never "the latest pending enrollment").
            link_row = (
                await session.execute(
                    select(GuardianChildLinkRow)
                    .where(GuardianChildLinkRow.id == challenge_row.enrollment_id)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if (
                link_row is None
                or link_row.status == "revoked"
                or str(link_row.guardian_user_id) != guardian_user_id
                or str(link_row.child_user_id) != str(challenge_row.child_user_id)
            ):
                raise ConsentChallengeRejected("enrollment_gone")
            already_authorized = link_row.guardian_authorized_at is not None
            insert_stmt = (
                pg_insert(GuardianConsentRow)
                .values(
                    guardian_user_id=guardian_user_id,
                    child_user_id=str(challenge_row.child_user_id),
                    consented_at=now,
                    privacy_policy_version=challenge_row.privacy_policy_version,
                    privacy_policy_sha256=challenge_row.privacy_policy_sha256,
                    consent_message_version=challenge_row.consent_message_version,
                    consent_message_snapshot=challenge_row.consent_message_snapshot,
                    provider_event_id=provider_event_id,
                    challenge_token=challenge_token,
                )
                .on_conflict_do_nothing()
                .returning(GuardianConsentRow)
            )
            inserted_row = (await session.execute(insert_stmt)).scalar_one_or_none()
            if inserted_row is None:
                # Lost a race against a concurrent insert for the same
                # provider event — only valid if it is the same acceptance.
                raced_row = await self._provider_event_row(session, provider_event_id)
                if raced_row is not None and self._matches_acceptance(
                    raced_row, challenge_row, guardian_user_id
                ):
                    link = await self._authorized_enrollment_link(
                        session, challenge_row.enrollment_id
                    )
                    return ConsentAuthorization(
                        "already_authorized",
                        link,
                        self._to_domain(raced_row),
                    )
                raise ConsentChallengeRejected("provider_event_conflict")
            await session.execute(
                update(GuardianConsentChallengeRow)
                .where(GuardianConsentChallengeRow.id == challenge_row.id)
                .values(
                    status="consumed",
                    consumed_at=now,
                    consumed_provider_event_id=provider_event_id,
                )
            )
            if not already_authorized:
                await session.execute(
                    update(GuardianChildLinkRow)
                    .where(
                        GuardianChildLinkRow.id == challenge_row.enrollment_id,
                        GuardianChildLinkRow.status == "pending",
                        GuardianChildLinkRow.guardian_authorized_at.is_(None),
                    )
                    .values(
                        guardian_authorized_at=now,
                        updated_at=now,
                    )
                )
                link_row.guardian_authorized_at = now
            await session.commit()
            return ConsentAuthorization(
                "already_authorized" if already_authorized else "authorized",
                PostgresGuardianChildLinkRepository._to_domain(link_row),
                self._to_domain(inserted_row),
            )

    async def get_for_pair(
        self, *, guardian_user_id: str, child_user_id: str
    ) -> list[GuardianConsentRecord]:
        async with self._session_factory() as session:
            stmt = (
                select(GuardianConsentRow)
                .where(
                    GuardianConsentRow.guardian_user_id == guardian_user_id,
                    GuardianConsentRow.child_user_id == child_user_id,
                )
                .order_by(GuardianConsentRow.consented_at)
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [self._to_domain(row) for row in rows]

    async def get_by_provider_event_id(
        self, provider_event_id: str
    ) -> GuardianConsentRecord | None:
        async with self._session_factory() as session:
            row = await self._provider_event_row(session, provider_event_id)
            return self._to_domain(row) if row else None

    @staticmethod
    async def _provider_event_row(
        session: AsyncSession, provider_event_id: str | None
    ) -> GuardianConsentRow | None:
        if provider_event_id is None:
            return None
        stmt = select(GuardianConsentRow).where(
            GuardianConsentRow.provider_event_id == provider_event_id
        )
        return (await session.execute(stmt)).scalar_one_or_none()

    @staticmethod
    def _matches_acceptance(
        row: GuardianConsentRow,
        challenge_row: GuardianConsentChallengeRow,
        guardian_user_id: str,
    ) -> bool:
        """A duplicate provider event is only valid against the exact same
        challenge (and therefore enrollment and guardian)."""
        return (
            row.challenge_token == challenge_row.challenge_token
            and str(row.guardian_user_id) == guardian_user_id
            and str(row.child_user_id) == str(challenge_row.child_user_id)
        )

    @staticmethod
    async def _enrollment_link(
        session: AsyncSession, enrollment_id: Any
    ) -> GuardianChildLink:
        row = (
            await session.execute(
                select(GuardianChildLinkRow).where(
                    GuardianChildLinkRow.id == enrollment_id
                )
            )
        ).scalar_one()
        return PostgresGuardianChildLinkRepository._to_domain(row)

    @staticmethod
    async def _authorized_enrollment_link(
        session: AsyncSession, enrollment_id: Any
    ) -> GuardianChildLink:
        """Idempotent-replay link lookup that refuses stale authorization.

        A replay (same provider event or a consumed challenge) may only
        resume an enrollment whose authorization is STILL in force. A
        revoked — or revoked-then-re-enrolled (authorization reset) — link
        must fail closed and require a fresh consent, never resume on the
        old acceptance.
        """
        link = await PostgresGuardianConsentRepository._enrollment_link(
            session, enrollment_id
        )
        if link.guardian_authorized_at is None or link.status == "revoked":
            raise ConsentChallengeRejected("enrollment_gone")
        return link

    @staticmethod
    def _challenge_to_domain(
        row: GuardianConsentChallengeRow,
    ) -> GuardianConsentChallenge:
        return GuardianConsentChallenge(
            id=str(row.id),
            challenge_token=row.challenge_token,
            guardian_user_id=str(row.guardian_user_id),
            child_user_id=str(row.child_user_id),
            enrollment_id=str(row.enrollment_id),
            privacy_policy_version=row.privacy_policy_version,
            privacy_policy_sha256=row.privacy_policy_sha256,
            consent_message_version=row.consent_message_version,
            consent_message_snapshot=row.consent_message_snapshot,
            status=row.status,
            created_at=row.created_at,
            consumed_at=row.consumed_at,
            consumed_provider_event_id=row.consumed_provider_event_id,
        )

    @staticmethod
    def _to_domain(row: GuardianConsentRow) -> GuardianConsentRecord:
        return GuardianConsentRecord(
            id=str(row.id),
            guardian_user_id=str(row.guardian_user_id),
            child_user_id=str(row.child_user_id),
            consented_at=row.consented_at,
            privacy_policy_version=row.privacy_policy_version,
            privacy_policy_sha256=row.privacy_policy_sha256,
            consent_message_version=row.consent_message_version,
            consent_message_snapshot=row.consent_message_snapshot,
            provider_event_id=row.provider_event_id,
            challenge_token=row.challenge_token,
        )


class PostgresGuardChatStateRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def get(self, child_user_id: str, chat_id: str) -> GuardChatState | None:
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(GuardChatStateRow).where(
                        GuardChatStateRow.child_user_id == child_user_id,
                        GuardChatStateRow.chat_id == chat_id,
                    )
                )
            ).scalar_one_or_none()
            return self._to_domain(row) if row else None

    async def upsert_on_message(
        self,
        *,
        child_user_id: str,
        chat_id: str,
        observed_at: datetime,
        next_analysis_at: datetime,
        pending_since: datetime,
        next_analysis_reason: str | None = None,
        chat_name: str | None = None,
        connection_id: str | None = None,
        is_group: bool = False,
    ) -> GuardChatState:
        async with self._session_factory() as session:
            # Late (out-of-order) messages never move the chat head, but they
            # are still pending: every newly ingested message bumps the
            # version and (re)establishes a schedule when none exists, so a
            # drained chat can never strand them unscheduled.
            stmt = (
                pg_insert(GuardChatStateRow)
                .values(
                    child_user_id=child_user_id,
                    chat_id=chat_id,
                    activity_version=1,
                    last_message_at=observed_at,
                    last_analyzed_version=0,
                    last_decision=GuardDecision.NONE.value,
                    pending_since=pending_since,
                    next_analysis_at=next_analysis_at,
                    next_analysis_reason=next_analysis_reason,
                    connection_id=connection_id,
                    chat_name=chat_name,
                    is_group=is_group,
                )
                .on_conflict_do_update(
                    index_elements=["child_user_id", "chat_id"],
                    set_={
                        "activity_version": GuardChatStateRow.activity_version + 1,
                        "last_message_at": case(
                            (
                                GuardChatStateRow.last_message_at <= observed_at,
                                observed_at,
                            ),
                            else_=GuardChatStateRow.last_message_at,
                        ),
                        "pending_since": func.coalesce(
                            GuardChatStateRow.pending_since, pending_since
                        ),
                        "next_analysis_at": func.coalesce(
                            GuardChatStateRow.next_analysis_at, next_analysis_at
                        ),
                        "next_analysis_reason": func.coalesce(
                            GuardChatStateRow.next_analysis_reason, next_analysis_reason
                        ),
                        "chat_name": func.coalesce(
                            chat_name, GuardChatStateRow.chat_name
                        ),
                        "connection_id": func.coalesce(
                            sa_cast(
                                connection_id, GuardChatStateRow.connection_id.type
                            ),
                            GuardChatStateRow.connection_id,
                        ),
                        "is_group": is_group,
                        "updated_at": datetime.now(timezone.utc),
                    },
                )
            )
            await session.execute(stmt)
            row = (
                await session.execute(
                    select(GuardChatStateRow).where(
                        GuardChatStateRow.child_user_id == child_user_id,
                        GuardChatStateRow.chat_id == chat_id,
                    )
                )
            ).scalar_one()
            await session.commit()
            return self._to_domain(row)

    async def list_due(self, now: datetime, *, limit: int = 20) -> list[GuardChatState]:
        async with self._session_factory() as session:
            stmt = (
                select(GuardChatStateRow)
                .where(
                    GuardChatStateRow.next_analysis_at.is_not(None),
                    GuardChatStateRow.next_analysis_at <= now,
                    GuardChatStateRow.activity_version
                    > GuardChatStateRow.last_analyzed_version,
                )
                .order_by(GuardChatStateRow.next_analysis_at)
                .limit(limit)
            )
            return [
                self._to_domain(row)
                for row in (await session.execute(stmt)).scalars().all()
            ]

    async def list_for_children(
        self, child_user_ids: list[str]
    ) -> list[GuardChatState]:
        if not child_user_ids:
            return []
        async with self._session_factory() as session:
            stmt = (
                select(GuardChatStateRow)
                .where(GuardChatStateRow.child_user_id.in_(child_user_ids))
                .order_by(GuardChatStateRow.last_message_at.desc())
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [self._to_domain(row) for row in rows]

    async def mark_processed(
        self,
        child_user_id: str,
        chat_id: str,
        target_version: int,
        *,
        decision: GuardDecision,
        analyzed_at: datetime,
        parent_should_know: bool | None = None,
    ) -> bool:
        async with self._session_factory() as session:
            stmt = (
                update(GuardChatStateRow)
                .where(
                    GuardChatStateRow.child_user_id == child_user_id,
                    GuardChatStateRow.chat_id == chat_id,
                    GuardChatStateRow.activity_version == target_version,
                )
                .values(
                    last_analyzed_version=target_version,
                    last_decision=decision.value,
                    last_parent_should_know=parent_should_know,
                    last_analysis_at=analyzed_at,
                    pending_since=None,
                    next_analysis_at=None,
                    next_analysis_reason=None,
                    updated_at=analyzed_at,
                )
            )
            result = cast(CursorResult[Any], await session.execute(stmt))
            await session.commit()
            return result.rowcount > 0

    async def defer_analysis(
        self,
        child_user_id: str,
        chat_id: str,
        target_version: int,
        *,
        retry_at: datetime,
        reason: str,
        analyzed_at: datetime,
    ) -> bool:
        async with self._session_factory() as session:
            stmt = (
                update(GuardChatStateRow)
                .where(
                    GuardChatStateRow.child_user_id == child_user_id,
                    GuardChatStateRow.chat_id == chat_id,
                    GuardChatStateRow.activity_version == target_version,
                )
                .values(
                    next_analysis_at=retry_at,
                    next_analysis_reason=reason,
                    last_analysis_at=analyzed_at,
                    updated_at=analyzed_at,
                )
            )
            result = cast(CursorResult[Any], await session.execute(stmt))
            await session.commit()
            return result.rowcount > 0

    async def set_chat_names(self, child_user_id: str, names: dict[str, str]) -> int:
        """Bulk-set display names on existing rows (chat metadata sync).

        Only rows that already exist are updated — the metadata sync never
        creates guard chat state (message ingestion owns row creation). A
        non-empty name replaces whatever is stored (rename refresh);
        scheduling columns are untouched. Returns the number of updated
        rows.
        """
        if not names:
            return 0
        now = datetime.now(timezone.utc)
        total = 0
        async with self._session_factory() as session:
            for chat_id, name in names.items():
                stmt = (
                    update(GuardChatStateRow)
                    .where(
                        GuardChatStateRow.child_user_id == child_user_id,
                        GuardChatStateRow.chat_id == chat_id,
                    )
                    .values(chat_name=name, updated_at=now)
                )
                result = cast(CursorResult[Any], await session.execute(stmt))
                total += result.rowcount or 0
            await session.commit()
        return total

    async def list_users_with_unnamed_group_chats(self) -> list[str]:
        """Children with at least one group/newsletter chat lacking a name."""
        async with self._session_factory() as session:
            rows = await session.execute(
                select(GuardChatStateRow.child_user_id)
                .where(
                    or_(
                        GuardChatStateRow.chat_id.endswith("@g.us"),
                        GuardChatStateRow.chat_id.endswith("@newsletter"),
                    ),
                    or_(
                        GuardChatStateRow.chat_name.is_(None),
                        GuardChatStateRow.chat_name == "",
                    ),
                )
                .distinct()
            )
            return [str(row[0]) for row in rows]

    @staticmethod
    def _to_domain(row: GuardChatStateRow) -> GuardChatState:
        return GuardChatState(
            child_user_id=str(row.child_user_id),
            chat_id=row.chat_id,
            activity_version=row.activity_version,
            last_message_at=row.last_message_at,
            last_analyzed_version=row.last_analyzed_version,
            last_decision=GuardDecision(row.last_decision),
            last_parent_should_know=row.last_parent_should_know,
            connection_id=str(row.connection_id) if row.connection_id else None,
            last_analysis_at=row.last_analysis_at,
            pending_since=row.pending_since,
            next_analysis_at=row.next_analysis_at,
            next_analysis_reason=row.next_analysis_reason,
            chat_name=row.chat_name,
            is_group=row.is_group,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )


class PostgresGuardAnalysisRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def save(self, record: GuardAnalysisRecord) -> str:
        async with self._session_factory() as session:
            values: dict[str, Any] = {
                "child_user_id": record.child_user_id,
                "connection_id": record.connection_id,
                "chat_id": record.chat_id,
                "target_version": record.target_version,
                "signals": list(record.signals),
                "categories": list(record.categories),
                "confidence": record.confidence,
                "reason": record.reason,
                "evidence_message_ids": list(record.evidence_message_ids),
                "decision": record.decision.value,
                "model": record.model,
                "prompt_version": record.prompt_version,
                "analyzer_version": record.analyzer_version,
                "taxonomy_version": record.taxonomy_version,
                "diagnostics": record.diagnostics,
                "schedule_reason": record.schedule_reason,
                "pending_since": record.pending_since,
                "scheduled_for": record.scheduled_for,
                "chat_name": record.chat_name,
            }
            if record.id is not None:
                values["id"] = record.id
            stmt = (
                pg_insert(GuardAnalysisResultRow)
                .values(values)
                .returning(GuardAnalysisResultRow.id)
            )
            result_id = str((await session.execute(stmt)).scalar_one())
            await session.commit()
            return result_id

    async def list_needing_alert_evaluation(
        self, *, since: datetime, limit: int = 20
    ) -> list[GuardAnalysisRecord]:
        async with self._session_factory() as session:
            stmt = (
                select(GuardAnalysisResultRow)
                .outerjoin(
                    GuardAlertEvaluationRow,
                    GuardAlertEvaluationRow.analysis_result_id
                    == GuardAnalysisResultRow.id,
                )
                .where(
                    GuardAnalysisResultRow.created_at >= since,
                    GuardAlertEvaluationRow.analysis_result_id.is_(None),
                )
                .order_by(GuardAnalysisResultRow.created_at)
                .limit(limit)
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [self._to_domain(row) for row in rows]

    async def list_for_children(
        self, *, child_user_ids: list[str], limit: int = 500
    ) -> list[GuardAnalysisRecord]:
        if not child_user_ids:
            return []
        async with self._session_factory() as session:
            stmt = (
                select(GuardAnalysisResultRow)
                .where(GuardAnalysisResultRow.child_user_id.in_(child_user_ids))
                .order_by(GuardAnalysisResultRow.created_at.desc())
                .limit(limit)
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [self._to_domain(row) for row in rows]

    async def list_for_chat(
        self, *, child_user_id: str, chat_id: str, limit: int = 500
    ) -> list[GuardAnalysisRecord]:
        async with self._session_factory() as session:
            stmt = (
                select(GuardAnalysisResultRow)
                .where(
                    GuardAnalysisResultRow.child_user_id == child_user_id,
                    GuardAnalysisResultRow.chat_id == chat_id,
                )
                .order_by(
                    GuardAnalysisResultRow.target_version,
                    GuardAnalysisResultRow.created_at,
                )
                .limit(limit)
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [self._to_domain(row) for row in rows]

    async def list_for_replay(
        self,
        *,
        child_user_id: str,
        chat_id: str,
        since: datetime,
        before_version: int,
    ) -> list[GuardAnalysisRecord]:
        async with self._session_factory() as session:
            stmt = (
                select(GuardAnalysisResultRow)
                .where(
                    GuardAnalysisResultRow.child_user_id == child_user_id,
                    GuardAnalysisResultRow.chat_id == chat_id,
                    GuardAnalysisResultRow.created_at >= since,
                    GuardAnalysisResultRow.target_version < before_version,
                )
                .order_by(
                    GuardAnalysisResultRow.target_version,
                    GuardAnalysisResultRow.created_at,
                )
            )
            return [
                self._to_domain(row)
                for row in (await session.execute(stmt)).scalars().all()
            ]

    @staticmethod
    def _to_domain(row: GuardAnalysisResultRow) -> GuardAnalysisRecord:
        return GuardAnalysisRecord(
            id=str(row.id),
            child_user_id=str(row.child_user_id),
            connection_id=str(row.connection_id),
            chat_id=row.chat_id,
            target_version=row.target_version,
            signals=tuple(row.signals),
            categories=tuple(row.categories),
            confidence=row.confidence,
            reason=row.reason,
            evidence_message_ids=tuple(row.evidence_message_ids),
            decision=GuardDecision(row.decision),
            model=row.model,
            prompt_version=row.prompt_version,
            analyzer_version=row.analyzer_version,
            taxonomy_version=row.taxonomy_version,
            created_at=row.created_at,
            diagnostics=row.diagnostics or {},
            schedule_reason=row.schedule_reason,
            pending_since=row.pending_since,
            scheduled_for=row.scheduled_for,
            chat_name=row.chat_name,
        )


class PostgresGuardAnalysisCommitRepository:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def commit_if_current(
        self,
        *,
        child_user_id: str,
        chat_id: str,
        target_version: int,
        record: GuardAnalysisRecord,
    ) -> tuple[str, str | None]:
        async with self._session_factory() as session:
            try:
                row = (
                    await session.execute(
                        select(GuardChatStateRow)
                        .where(
                            GuardChatStateRow.child_user_id == child_user_id,
                            GuardChatStateRow.chat_id == chat_id,
                        )
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if row is None:
                    await session.rollback()
                    return "missing", None
                if row.activity_version != target_version:
                    await session.rollback()
                    return "stale", None
                values: dict[str, Any] = {
                    "child_user_id": record.child_user_id,
                    "connection_id": record.connection_id,
                    "chat_id": record.chat_id,
                    "target_version": record.target_version,
                    "signals": list(record.signals),
                    "categories": list(record.categories),
                    "confidence": record.confidence,
                    "reason": record.reason,
                    "evidence_message_ids": list(record.evidence_message_ids),
                    "decision": record.decision.value,
                    "model": record.model,
                    "prompt_version": record.prompt_version,
                    "analyzer_version": record.analyzer_version,
                    "taxonomy_version": record.taxonomy_version,
                    "diagnostics": record.diagnostics,
                    "schedule_reason": record.schedule_reason,
                    "pending_since": record.pending_since,
                    "scheduled_for": record.scheduled_for,
                    "chat_name": record.chat_name,
                }
                if record.id is not None:
                    values["id"] = record.id
                result_stmt = (
                    pg_insert(GuardAnalysisResultRow)
                    .values(values)
                    .on_conflict_do_nothing(
                        constraint="guard_analysis_results_version_key"
                    )
                    .returning(GuardAnalysisResultRow.id)
                )
                result_id = (await session.execute(result_stmt)).scalar_one_or_none()
                if result_id is None:
                    await session.rollback()
                    return "committed", None
                now = datetime.now(timezone.utc)
                await session.execute(
                    update(GuardChatStateRow)
                    .where(
                        GuardChatStateRow.child_user_id == child_user_id,
                        GuardChatStateRow.chat_id == chat_id,
                        GuardChatStateRow.activity_version == target_version,
                    )
                    .values(
                        last_analyzed_version=target_version,
                        last_decision=record.decision.value,
                        last_analysis_at=now,
                        pending_since=None,
                        next_analysis_at=None,
                        next_analysis_reason=None,
                        updated_at=now,
                    )
                )
                await session.commit()
                return "committed", str(result_id)
            except Exception:
                await session.rollback()
                raise
