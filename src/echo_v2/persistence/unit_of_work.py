"""Unit of Work: one AsyncSession/transaction shared across repositories.

Used when an application operation must atomically touch more than one
repository. The canonical example is the Green state-webhook flow:

    webhook arrives
        ↓
    claim provider_webhook_event        ← webhook repo
        ↓
    update whatsapp_connection status   ← connection repo

If ``claim()`` commits and the process crashes before ``update_status()``,
Green retries the webhook but we reject it as a duplicate — the state
transition is permanently lost. ``PostgresUnitOfWork`` makes the two
operations one transaction.

Repositories in UoW mode (constructed with a shared session) do NOT commit
individually; the UoW owns the transaction boundary (commit on clean exit,
rollback on exception). Repositories still offer standalone methods (which
open their own short session) for callers that don't need cross-repo
atomicity.

A proper inbox/outbox pattern is a deliberate later evolution; the shared
transaction UoW is the right size for MVP and doesn't preclude it.
"""

from __future__ import annotations

from dataclasses import dataclass
from types import TracebackType
from typing import Any

from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
)

from echo_v2.persistence.alerted_incident_repository import (
    PostgresAlertedIncidentRepository,
)
from echo_v2.persistence.credential_cipher import (
    CredentialCipher,
    IdentityCredentialCipher,
)
from echo_v2.persistence.postgres_chat import (
    PostgresChatStateRepository,
    PostgresMessageRepository,
    PostgresWaitingForMeActiveRepository,
    PostgresWaitingForMeResultRepository,
)
from echo_v2.persistence.postgres_feedback import (
    PostgresChatMuteRepository,
    PostgresChatNotInterestedClickRepository,
    PostgresWaitingForMeActionRepository,
    PostgresWaitingForMeFeedbackRepository,
)
from echo_v2.persistence.postgres_guard_alert import PostgresGuardAlertRepository
from echo_v2.persistence.postgres_guard_parent_feedback import (
    PostgresGuardParentFeedbackRepository,
)
from echo_v2.persistence.postgres_guard_parent_feedback_review import (
    PostgresGuardParentFeedbackReviewJobRepository,
)
from echo_v2.persistence.postgres_idempotency import PostgresIdempotencyStore
from echo_v2.persistence.postgres_scheduled_actions import (
    PostgresScheduledActionRepository,
)
from echo_v2.persistence.postgres_webhook_dedup import PostgresWebhookDedupStore
from echo_v2.persistence.postgres_whatsapp_connections import (
    PostgresWhatsAppConnectionRepository,
)

__all__ = ["PostgresUnitOfWork", "UnitOfWorkRepos"]


@dataclass
class UnitOfWorkRepos:
    """Repositories bound to a single shared session.

    Constructed by :class:`PostgresUnitOfWork`; callers access repos via
    ``uow.connections``, ``uow.webhooks``, ``uow.idempotency``,
    ``uow.messages``, ``uow.chat_state``.
    """

    connections: PostgresWhatsAppConnectionRepository
    webhooks: PostgresWebhookDedupStore
    idempotency: PostgresIdempotencyStore[Any]
    messages: PostgresMessageRepository
    chat_state: PostgresChatStateRepository
    wfm_results: PostgresWaitingForMeResultRepository
    wfm_active: PostgresWaitingForMeActiveRepository
    wfm_feedback: PostgresWaitingForMeFeedbackRepository
    wfm_actions: PostgresWaitingForMeActionRepository
    chat_mutes: PostgresChatMuteRepository
    chat_not_interested_clicks: PostgresChatNotInterestedClickRepository
    scheduled_actions: PostgresScheduledActionRepository
    guard_alerts: PostgresGuardAlertRepository
    alerted_incidents: PostgresAlertedIncidentRepository
    guard_parent_feedback: PostgresGuardParentFeedbackRepository
    guard_parent_feedback_reviews: PostgresGuardParentFeedbackReviewJobRepository


class PostgresUnitOfWork:
    """One AsyncSession + one transaction, shared across repositories.

    Usage::

        async with PostgresUnitOfWork(session_factory) as uow:
            claimed = await uow.webhooks.claim(event_id, ...)
            if not claimed:
                return  # duplicate
            await uow.connections.update_status(ref, status, raw)
        # commit happens on clean __aexit__; rollback on exception.
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        cipher: CredentialCipher | None = None,
        lease_seconds: int = 30,
    ) -> None:
        self._session_factory = session_factory
        self._cipher = cipher or IdentityCredentialCipher()
        self._lease_seconds = lease_seconds
        self._session: AsyncSession | None = None
        self.repos: UnitOfWorkRepos | None = None

    async def __aenter__(self) -> PostgresUnitOfWork:  # noqa: PYI034
        self._session = self._session_factory()
        assert self._session is not None
        self.repos = UnitOfWorkRepos(
            connections=PostgresWhatsAppConnectionRepository(
                self._session_factory,
                self._cipher,
                session=self._session,
            ),
            webhooks=PostgresWebhookDedupStore(
                self._session_factory,
                session=self._session,
            ),
            idempotency=PostgresIdempotencyStore(
                self._session_factory,
                session=self._session,
                lease_seconds=self._lease_seconds,
            ),
            messages=PostgresMessageRepository(
                self._session_factory,
                session=self._session,
            ),
            chat_state=PostgresChatStateRepository(
                self._session_factory,
                session=self._session,
            ),
            wfm_results=PostgresWaitingForMeResultRepository(
                self._session_factory,
                session=self._session,
            ),
            wfm_active=PostgresWaitingForMeActiveRepository(
                self._session_factory,
                session=self._session,
            ),
            wfm_feedback=PostgresWaitingForMeFeedbackRepository(
                self._session_factory,
                session=self._session,
            ),
            wfm_actions=PostgresWaitingForMeActionRepository(
                self._session_factory,
                session=self._session,
            ),
            chat_mutes=PostgresChatMuteRepository(
                self._session_factory,
                session=self._session,
            ),
            chat_not_interested_clicks=PostgresChatNotInterestedClickRepository(
                self._session_factory,
                session=self._session,
            ),
            scheduled_actions=PostgresScheduledActionRepository(
                self._session_factory,
                session=self._session,
            ),
            guard_alerts=PostgresGuardAlertRepository(
                self._session_factory,
                session=self._session,
            ),
            alerted_incidents=PostgresAlertedIncidentRepository(
                self._session_factory,
                session=self._session,
            ),
            guard_parent_feedback=PostgresGuardParentFeedbackRepository(
                self._session_factory,
                session=self._session,
            ),
            guard_parent_feedback_reviews=(
                PostgresGuardParentFeedbackReviewJobRepository(
                    self._session_factory,
                    session=self._session,
                )
            ),
        )
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        assert self._session is not None
        try:
            if exc_type is None:
                await self._session.commit()
            else:
                await self._session.rollback()
        finally:
            await self._session.close()
            self._session = None
            self.repos = None

    # Convenience properties so callers can write `uow.connections` directly.
    @property
    def connections(self) -> PostgresWhatsAppConnectionRepository:
        assert self.repos is not None, "UnitOfWork not entered"
        return self.repos.connections

    @property
    def webhooks(self) -> PostgresWebhookDedupStore:
        assert self.repos is not None, "UnitOfWork not entered"
        return self.repos.webhooks

    @property
    def idempotency(self) -> PostgresIdempotencyStore[Any]:
        assert self.repos is not None, "UnitOfWork not entered"
        return self.repos.idempotency

    @property
    def messages(self) -> PostgresMessageRepository:
        assert self.repos is not None, "UnitOfWork not entered"
        return self.repos.messages

    @property
    def chat_state(self) -> PostgresChatStateRepository:
        assert self.repos is not None, "UnitOfWork not entered"
        return self.repos.chat_state

    @property
    def wfm_results(self) -> PostgresWaitingForMeResultRepository:
        assert self.repos is not None, "UnitOfWork not entered"
        return self.repos.wfm_results

    @property
    def wfm_active(self) -> PostgresWaitingForMeActiveRepository:
        assert self.repos is not None, "UnitOfWork not entered"
        return self.repos.wfm_active

    @property
    def wfm_feedback(self) -> PostgresWaitingForMeFeedbackRepository:
        assert self.repos is not None, "UnitOfWork not entered"
        return self.repos.wfm_feedback

    @property
    def wfm_actions(self) -> PostgresWaitingForMeActionRepository:
        assert self.repos is not None, "UnitOfWork not entered"
        return self.repos.wfm_actions

    @property
    def chat_mutes(self) -> PostgresChatMuteRepository:
        assert self.repos is not None, "UnitOfWork not entered"
        return self.repos.chat_mutes

    @property
    def chat_not_interested_clicks(self) -> PostgresChatNotInterestedClickRepository:
        assert self.repos is not None, "UnitOfWork not entered"
        return self.repos.chat_not_interested_clicks

    @property
    def scheduled_actions(self) -> PostgresScheduledActionRepository:
        assert self.repos is not None, "UnitOfWork not entered"
        return self.repos.scheduled_actions

    @property
    def guard_alerts(self) -> PostgresGuardAlertRepository:
        assert self.repos is not None, "UnitOfWork not entered"
        return self.repos.guard_alerts

    @property
    def alerted_incidents(self) -> PostgresAlertedIncidentRepository:
        assert self.repos is not None, "UnitOfWork not entered"
        return self.repos.alerted_incidents

    @property
    def guard_parent_feedback(self) -> PostgresGuardParentFeedbackRepository:
        assert self.repos is not None, "UnitOfWork not entered"
        return self.repos.guard_parent_feedback

    @property
    def guard_parent_feedback_reviews(
        self,
    ) -> PostgresGuardParentFeedbackReviewJobRepository:
        assert self.repos is not None, "UnitOfWork not entered"
        return self.repos.guard_parent_feedback_reviews
