"""Postgres-backed guardian consent challenge + audit trail tests."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest
from sqlalchemy import text

from echo_v2.domain.guard_consent import ConsentChallengeRejected
from echo_v2.persistence.postgres_guard import (
    PostgresGuardianChildLinkRepository,
    PostgresGuardianConsentRepository,
)
from tests.persistence.conftest import insert_user

pytestmark = pytest.mark.asyncio

# Arbitrary versions used to prove the consent record snapshots the
# PRESENTED challenge values (not the currently-deployed constants).
PRESENTED_POLICY_VERSION = "1999-01-01.1"
PRESENTED_POLICY_SHA = "0" * 64
PRESENTED_MESSAGE_VERSION = "1999-01-01.auth.9"
PRESENTED_SNAPSHOT = "🛡️ רגע לפני שמחברים את Echo Guard… (presented copy)"


async def _create_link(
    session_factory,
    links: PostgresGuardianChildLinkRepository,
    guardian: str,
    child: str,
) -> str:
    link = await links.upsert_pending(
        guardian_user_id=guardian, child_user_id=child, now=datetime.now(timezone.utc)
    )
    assert link.id is not None
    return link.id


async def _create_challenge(
    repo: PostgresGuardianConsentRepository,
    *,
    token: str,
    guardian: str,
    child: str,
    enrollment_id: str,
) -> None:
    from echo_v2.domain.guard_consent import GuardianConsentChallenge

    await repo.create_challenge(
        GuardianConsentChallenge(
            challenge_token=token,
            guardian_user_id=guardian,
            child_user_id=child,
            enrollment_id=enrollment_id,
            privacy_policy_version=PRESENTED_POLICY_VERSION,
            privacy_policy_sha256=PRESENTED_POLICY_SHA,
            consent_message_version=PRESENTED_MESSAGE_VERSION,
            consent_message_snapshot=PRESENTED_SNAPSHOT,
            status="open",
            created_at=datetime.now(timezone.utc),
        )
    )


async def test_authorize_with_consent_snapshots_presented_versions(
    session_factory, clean_db
) -> None:
    guardian = await insert_user(session_factory, "+972546610653")
    child = await insert_user(session_factory, "+972546610654")
    links = PostgresGuardianChildLinkRepository(session_factory)
    repo = PostgresGuardianConsentRepository(session_factory)
    enrollment_id = await _create_link(session_factory, links, guardian, child)
    await _create_challenge(
        repo,
        token="tok-1",
        guardian=guardian,
        child=child,
        enrollment_id=enrollment_id,
    )

    stamp = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
    result = await repo.authorize_with_consent(
        challenge_token="tok-1",
        guardian_user_id=guardian,
        provider_event_id="wa-evt-1",
        now=stamp,
    )

    assert result.outcome == "authorized"
    assert result.link.guardian_authorized_at == stamp
    assert result.consent.guardian_user_id == guardian
    assert result.consent.child_user_id == child
    assert result.consent.consented_at == stamp
    # The PRESENTED versions, not the currently-deployed constants.
    assert result.consent.privacy_policy_version == PRESENTED_POLICY_VERSION
    assert result.consent.privacy_policy_sha256 == PRESENTED_POLICY_SHA
    assert result.consent.consent_message_version == PRESENTED_MESSAGE_VERSION
    assert result.consent.consent_message_snapshot == PRESENTED_SNAPSHOT
    assert result.consent.provider_event_id == "wa-evt-1"
    assert result.consent.challenge_token == "tok-1"

    stored = await repo.get_for_pair(guardian_user_id=guardian, child_user_id=child)
    assert len(stored) == 1
    assert stored[0].id == result.consent.id

    challenge = await repo.get_challenge("tok-1")
    assert challenge is not None
    assert challenge.status == "consumed"
    assert challenge.consumed_provider_event_id == "wa-evt-1"

    link = await links.get_pending_for_pair(
        guardian_user_id=guardian, child_user_id=child
    )
    assert link is not None and link.guardian_authorized_at is not None


async def test_duplicate_provider_event_same_acceptance_is_idempotent(
    session_factory, clean_db
) -> None:
    guardian = await insert_user(session_factory, "+972546610653")
    child = await insert_user(session_factory, "+972546610654")
    links = PostgresGuardianChildLinkRepository(session_factory)
    repo = PostgresGuardianConsentRepository(session_factory)
    enrollment_id = await _create_link(session_factory, links, guardian, child)
    await _create_challenge(
        repo,
        token="tok-dup",
        guardian=guardian,
        child=child,
        enrollment_id=enrollment_id,
    )

    now = datetime.now(timezone.utc)
    first = await repo.authorize_with_consent(
        challenge_token="tok-dup",
        guardian_user_id=guardian,
        provider_event_id="wa-evt-dup",
        now=now,
    )
    # Provider webhook redelivery of the exact same click.
    replay = await repo.authorize_with_consent(
        challenge_token="tok-dup",
        guardian_user_id=guardian,
        provider_event_id="wa-evt-dup",
        now=now,
    )
    assert first.outcome == "authorized"
    assert replay.outcome == "already_authorized"
    assert replay.consent.id == first.consent.id
    assert (
        await repo.get_for_pair(guardian_user_id=guardian, child_user_id=child)
    ).__len__() == 1


async def test_duplicate_provider_event_against_different_enrollment_rejected(
    session_factory, clean_db
) -> None:
    guardian = await insert_user(session_factory, "+972546610653")
    child_a = await insert_user(session_factory, "+972546610654")
    child_b = await insert_user(session_factory, "+972546610655")
    links = PostgresGuardianChildLinkRepository(session_factory)
    repo = PostgresGuardianConsentRepository(session_factory)
    enrollment_a = await _create_link(session_factory, links, guardian, child_a)
    enrollment_b = await _create_link(session_factory, links, guardian, child_b)
    await _create_challenge(
        repo,
        token="tok-a",
        guardian=guardian,
        child=child_a,
        enrollment_id=enrollment_a,
    )
    await _create_challenge(
        repo,
        token="tok-b",
        guardian=guardian,
        child=child_b,
        enrollment_id=enrollment_b,
    )
    await repo.authorize_with_consent(
        challenge_token="tok-a",
        guardian_user_id=guardian,
        provider_event_id="wa-evt-x",
        now=datetime.now(timezone.utc),
    )

    # The same provider event replayed against challenge B.
    with pytest.raises(ConsentChallengeRejected) as excinfo:
        await repo.authorize_with_consent(
            challenge_token="tok-b",
            guardian_user_id=guardian,
            provider_event_id="wa-evt-x",
            now=datetime.now(timezone.utc),
        )
    assert excinfo.value.reason == "provider_event_conflict"
    # Nothing was authorized or recorded for B; A's state is untouched.
    link_b = await links.get_pending_for_pair(
        guardian_user_id=guardian, child_user_id=child_b
    )
    assert link_b is not None and link_b.guardian_authorized_at is None
    assert (
        await repo.get_for_pair(guardian_user_id=guardian, child_user_id=child_b) == []
    )
    challenge_b = await repo.get_challenge("tok-b")
    assert challenge_b is not None and challenge_b.status == "open"


async def test_concurrent_clicks_serialize_on_the_challenge(
    session_factory, clean_db
) -> None:
    guardian = await insert_user(session_factory, "+972546610653")
    child = await insert_user(session_factory, "+972546610654")
    links = PostgresGuardianChildLinkRepository(session_factory)
    repo = PostgresGuardianConsentRepository(session_factory)
    enrollment_id = await _create_link(session_factory, links, guardian, child)
    await _create_challenge(
        repo,
        token="tok-race",
        guardian=guardian,
        child=child,
        enrollment_id=enrollment_id,
    )
    now = datetime.now(timezone.utc)

    async def click(event_id: str):
        return await repo.authorize_with_consent(
            challenge_token="tok-race",
            guardian_user_id=guardian,
            provider_event_id=event_id,
            now=now,
        )

    first, second = await asyncio.gather(click("wa-race-1"), click("wa-race-2"))
    assert sorted([first.outcome, second.outcome]) == [
        "already_authorized",
        "authorized",
    ]
    assert (
        await repo.get_for_pair(guardian_user_id=guardian, child_user_id=child)
    ).__len__() == 1
    challenge = await repo.get_challenge("tok-race")
    assert challenge is not None and challenge.status == "consumed"


async def test_superseded_and_missing_and_mismatched_challenges(
    session_factory, clean_db
) -> None:
    guardian = await insert_user(session_factory, "+972546610653")
    other_guardian = await insert_user(session_factory, "+972546610656")
    child = await insert_user(session_factory, "+972546610654")
    links = PostgresGuardianChildLinkRepository(session_factory)
    repo = PostgresGuardianConsentRepository(session_factory)
    enrollment_id = await _create_link(session_factory, links, guardian, child)
    await _create_challenge(
        repo,
        token="tok-old",
        guardian=guardian,
        child=child,
        enrollment_id=enrollment_id,
    )
    # A newer presentation for the same enrollment supersedes the old one.
    await _create_challenge(
        repo,
        token="tok-new",
        guardian=guardian,
        child=child,
        enrollment_id=enrollment_id,
    )
    assert (await repo.get_challenge("tok-old")).status == "superseded"

    now = datetime.now(timezone.utc)
    with pytest.raises(ConsentChallengeRejected) as excinfo:
        await repo.authorize_with_consent(
            challenge_token="tok-old",
            guardian_user_id=guardian,
            provider_event_id="wa-sup",
            now=now,
        )
    assert excinfo.value.reason == "superseded"

    with pytest.raises(ConsentChallengeRejected) as excinfo:
        await repo.authorize_with_consent(
            challenge_token="no-such-token",
            guardian_user_id=guardian,
            provider_event_id="wa-missing",
            now=now,
        )
    assert excinfo.value.reason == "missing"

    with pytest.raises(ConsentChallengeRejected) as excinfo:
        await repo.authorize_with_consent(
            challenge_token="tok-new",
            guardian_user_id=other_guardian,
            provider_event_id="wa-mm",
            now=now,
        )
    assert excinfo.value.reason == "mismatched_guardian"

    # Nothing authorized, nothing recorded.
    link = await links.get_pending_for_pair(
        guardian_user_id=guardian, child_user_id=child
    )
    assert link is not None and link.guardian_authorized_at is None
    assert await repo.get_for_pair(guardian_user_id=guardian, child_user_id=child) == []


async def test_revoked_enrollment_rejected(session_factory, clean_db) -> None:
    guardian = await insert_user(session_factory, "+972546610653")
    child = await insert_user(session_factory, "+972546610654")
    links = PostgresGuardianChildLinkRepository(session_factory)
    repo = PostgresGuardianConsentRepository(session_factory)
    enrollment_id = await _create_link(session_factory, links, guardian, child)
    await _create_challenge(
        repo,
        token="tok-rev",
        guardian=guardian,
        child=child,
        enrollment_id=enrollment_id,
    )
    async with session_factory() as session:
        await session.execute(
            text("UPDATE guardian_child_links SET status = 'revoked' WHERE id = :id"),
            {"id": enrollment_id},
        )
        await session.commit()

    with pytest.raises(ConsentChallengeRejected) as excinfo:
        await repo.authorize_with_consent(
            challenge_token="tok-rev",
            guardian_user_id=guardian,
            provider_event_id="wa-rev",
            now=datetime.now(timezone.utc),
        )
    assert excinfo.value.reason == "enrollment_gone"
    assert await repo.get_for_pair(guardian_user_id=guardian, child_user_id=child) == []


async def test_transaction_failure_rolls_back_everything(
    session_factory, clean_db
) -> None:
    """A mid-transaction failure leaves the challenge open, no consent, no
    authorization — proving the single-transaction semantics."""
    guardian = await insert_user(session_factory, "+972546610653")
    child = await insert_user(session_factory, "+972546610654")
    links = PostgresGuardianChildLinkRepository(session_factory)
    repo = PostgresGuardianConsentRepository(session_factory)
    enrollment_id = await _create_link(session_factory, links, guardian, child)
    await _create_challenge(
        repo,
        token="tok-boom",
        guardian=guardian,
        child=child,
        enrollment_id=enrollment_id,
    )

    # Force the consent insert inside the transaction to fail.
    async with session_factory() as session:
        await session.execute(
            text(
                "CREATE OR REPLACE FUNCTION raise_boom() RETURNS trigger AS "
                "$$ BEGIN RAISE EXCEPTION 'boom'; END $$ LANGUAGE plpgsql"
            )
        )
        await session.execute(
            text(
                "CREATE TRIGGER consent_boom BEFORE INSERT ON guardian_consents "
                "FOR EACH ROW EXECUTE FUNCTION raise_boom()"
            )
        )
        await session.commit()
    try:
        with pytest.raises(Exception, match="boom"):
            await repo.authorize_with_consent(
                challenge_token="tok-boom",
                guardian_user_id=guardian,
                provider_event_id="wa-boom",
                now=datetime.now(timezone.utc),
            )
    finally:
        async with session_factory() as session:
            await session.execute(
                text("DROP TRIGGER IF EXISTS consent_boom ON guardian_consents")
            )
            await session.execute(text("DROP FUNCTION IF EXISTS raise_boom()"))
            await session.commit()

    challenge = await repo.get_challenge("tok-boom")
    assert challenge is not None and challenge.status == "open"
    assert await repo.get_for_pair(guardian_user_id=guardian, child_user_id=child) == []
    link = await links.get_pending_for_pair(
        guardian_user_id=guardian, child_user_id=child
    )
    assert link is not None and link.guardian_authorized_at is None

    # After removing the failure, the SAME challenge authorizes cleanly.
    result = await repo.authorize_with_consent(
        challenge_token="tok-boom",
        guardian_user_id=guardian,
        provider_event_id="wa-boom-2",
        now=datetime.now(timezone.utc),
    )
    assert result.outcome == "authorized"


async def test_consent_rows_cascade_with_user_deletion(
    session_factory, clean_db
) -> None:
    """Account deletion (users row) cascades to challenges + consent."""
    guardian = await insert_user(session_factory, "+972546610653")
    child = await insert_user(session_factory, "+972546610654")
    links = PostgresGuardianChildLinkRepository(session_factory)
    repo = PostgresGuardianConsentRepository(session_factory)
    enrollment_id = await _create_link(session_factory, links, guardian, child)
    await _create_challenge(
        repo,
        token="tok-cascade",
        guardian=guardian,
        child=child,
        enrollment_id=enrollment_id,
    )
    await repo.authorize_with_consent(
        challenge_token="tok-cascade",
        guardian_user_id=guardian,
        provider_event_id="wa-cascade",
        now=datetime.now(timezone.utc),
    )

    async with session_factory() as session:
        await session.execute(
            text("DELETE FROM users WHERE id = :id"), {"id": guardian}
        )
        await session.commit()

    assert await repo.get_by_provider_event_id("wa-cascade") is None
    assert await repo.get_challenge("tok-cascade") is None


async def _count_open_challenges(session_factory, enrollment_id: str) -> int:
    async with session_factory() as session:
        result = await session.execute(
            text(
                "SELECT count(*) FROM guardian_consent_challenges "
                "WHERE enrollment_id = :id AND status = 'open'"
            ),
            {"id": enrollment_id},
        )
        return int(result.scalar_one())


async def test_concurrent_challenge_creation_single_open(
    session_factory, clean_db
) -> None:
    """REGRESSION: simultaneous create_challenge calls must converge on at
    most one OPEN challenge per enrollment (partial unique index + retry).

    Production invariant: a guardian can never hold two live consent
    buttons for the same enrollment — the older would silently supersede.
    """
    guardian = await insert_user(session_factory, "+972546610653")
    child = await insert_user(session_factory, "+972546610654")
    links = PostgresGuardianChildLinkRepository(session_factory)
    repo = PostgresGuardianConsentRepository(session_factory)
    enrollment_id = await _create_link(session_factory, links, guardian, child)

    async def create(token: str):
        await _create_challenge(
            repo,
            token=token,
            guardian=guardian,
            child=child,
            enrollment_id=enrollment_id,
        )

    await asyncio.gather(create("tok-race-a"), create("tok-race-b"))

    # Exactly one open challenge; the loser retried and superseded.
    assert await _count_open_challenges(session_factory, enrollment_id) == 1
    statuses = {}
    for token in ("tok-race-a", "tok-race-b"):
        challenge = await repo.get_challenge(token)
        assert challenge is not None
        statuses[token] = challenge.status
    assert sorted(statuses.values()) == ["open", "superseded"]


async def test_challenge_creation_racing_acceptance(session_factory, clean_db) -> None:
    """REGRESSION: a new presentation racing an acceptance converges.

    Production invariant: whichever wins, the final state is consistent —
    either the acceptance stands (consumed challenge + authorized link +
    consent record) or the newer presentation superseded the clicked
    challenge (fail-closed, fresh consent required). Never both, never
    neither.
    """
    guardian = await insert_user(session_factory, "+972546610653")
    child = await insert_user(session_factory, "+972546610654")
    links = PostgresGuardianChildLinkRepository(session_factory)
    repo = PostgresGuardianConsentRepository(session_factory)
    enrollment_id = await _create_link(session_factory, links, guardian, child)
    await _create_challenge(
        repo,
        token="tok-accept",
        guardian=guardian,
        child=child,
        enrollment_id=enrollment_id,
    )

    async def accept():
        try:
            return await repo.authorize_with_consent(
                challenge_token="tok-accept",
                guardian_user_id=guardian,
                provider_event_id="wa-race-accept",
                now=datetime.now(timezone.utc),
            )
        except ConsentChallengeRejected:
            return None

    async def create():
        await _create_challenge(
            repo,
            token="tok-newer",
            guardian=guardian,
            child=child,
            enrollment_id=enrollment_id,
        )

    accept_result, _ = await asyncio.gather(accept(), create())

    # Exactly one open challenge at the end (the newer one, if any).
    assert await _count_open_challenges(session_factory, enrollment_id) == 1
    link = await links.get_pending_for_pair(
        guardian_user_id=guardian, child_user_id=child
    )
    assert link is not None
    if accept_result is not None:
        # Acceptance committed before the new presentation superseded it.
        assert accept_result.outcome == "authorized"
        assert link.guardian_authorized_at is not None
        assert await repo.get_by_provider_event_id("wa-race-accept") is not None
        # The accepted challenge stayed consumed (supersede only touches
        # open rows).
        assert (await repo.get_challenge("tok-accept")).status == "consumed"
    else:
        # The newer presentation superseded the clicked challenge first —
        # fail closed, fresh consent required.
        assert link.guardian_authorized_at is None
        assert await repo.get_by_provider_event_id("wa-race-accept") is None


async def test_revocation_concurrent_with_acceptance(session_factory, clean_db) -> None:
    """REGRESSION: revocation racing an acceptance converges safely.

    Production invariant: a revoked enrollment can never end up authorized
    (or resumable via replay) — row locks serialize the writers and the
    loser fails closed.
    """
    guardian = await insert_user(session_factory, "+972546610653")
    child = await insert_user(session_factory, "+972546610654")
    links = PostgresGuardianChildLinkRepository(session_factory)
    repo = PostgresGuardianConsentRepository(session_factory)
    enrollment_id = await _create_link(session_factory, links, guardian, child)
    await _create_challenge(
        repo,
        token="tok-rev-race",
        guardian=guardian,
        child=child,
        enrollment_id=enrollment_id,
    )

    async def accept():
        try:
            return await repo.authorize_with_consent(
                challenge_token="tok-rev-race",
                guardian_user_id=guardian,
                provider_event_id="wa-rev-race",
                now=datetime.now(timezone.utc),
            )
        except ConsentChallengeRejected:
            return None

    async def revoke():
        async with session_factory() as session:
            await session.execute(
                text(
                    "UPDATE guardian_child_links SET status = 'revoked', "
                    "updated_at = now() WHERE id = :id"
                ),
                {"id": enrollment_id},
            )
            await session.commit()

    accept_result, _ = await asyncio.gather(accept(), revoke())

    async with session_factory() as session:
        status = (
            await session.execute(
                text("SELECT status FROM guardian_child_links WHERE id = :id"),
                {"id": enrollment_id},
            )
        ).scalar_one()
    assert status == "revoked"  # revocation always wins the final state

    # Whatever the acceptance did, replay cannot resume a revoked enrollment.
    with pytest.raises(ConsentChallengeRejected):
        await repo.authorize_with_consent(
            challenge_token="tok-rev-race",
            guardian_user_id=guardian,
            provider_event_id="wa-rev-race-replay",
            now=datetime.now(timezone.utc),
        )
    if accept_result is not None:
        # The acceptance committed first; the consent record remains as an
        # audit trail but the revoked link is not resumable via its event.
        assert await repo.get_by_provider_event_id("wa-rev-race") is not None
        with pytest.raises(ConsentChallengeRejected):
            await repo.authorize_with_consent(
                challenge_token="tok-rev-race",
                guardian_user_id=guardian,
                provider_event_id="wa-rev-race",
                now=datetime.now(timezone.utc),
            )


async def test_re_enrollment_after_revocation_requires_fresh_consent(
    session_factory, clean_db
) -> None:
    """REGRESSION: re-enrolling a revoked pair resets the old authorization;
    consumed challenges and old provider events fail closed.

    Production invariant: old authorization state can never authorize a
    new enrollment of the same pair.
    """
    guardian = await insert_user(session_factory, "+972546610653")
    child = await insert_user(session_factory, "+972546610654")
    links = PostgresGuardianChildLinkRepository(session_factory)
    repo = PostgresGuardianConsentRepository(session_factory)
    enrollment_id = await _create_link(session_factory, links, guardian, child)
    await _create_challenge(
        repo,
        token="tok-old-life",
        guardian=guardian,
        child=child,
        enrollment_id=enrollment_id,
    )
    await repo.authorize_with_consent(
        challenge_token="tok-old-life",
        guardian_user_id=guardian,
        provider_event_id="wa-old-life",
        now=datetime.now(timezone.utc),
    )

    # Revoke, then re-enroll the same pair via the repository.
    async with session_factory() as session:
        await session.execute(
            text("UPDATE guardian_child_links SET status = 'revoked' WHERE id = :id"),
            {"id": enrollment_id},
        )
        await session.commit()
    re_enrolled = await links.upsert_pending(
        guardian_user_id=guardian, child_user_id=child, now=datetime.now(timezone.utc)
    )
    assert re_enrolled.status.value == "pending"
    assert re_enrolled.guardian_authorized_at is None

    # Replaying the consumed challenge and the old provider event fails closed.
    now = datetime.now(timezone.utc)
    with pytest.raises(ConsentChallengeRejected):
        await repo.authorize_with_consent(
            challenge_token="tok-old-life",
            guardian_user_id=guardian,
            provider_event_id="wa-replay-1",
            now=now,
        )
    with pytest.raises(ConsentChallengeRejected):
        await repo.authorize_with_consent(
            challenge_token="tok-old-life",
            guardian_user_id=guardian,
            provider_event_id="wa-old-life",
            now=now,
        )

    # A fresh presentation authorizes the new enrollment (append-only:
    # two consent records for the pair across its two lives).
    await _create_challenge(
        repo,
        token="tok-new-life",
        guardian=guardian,
        child=child,
        enrollment_id=enrollment_id,
    )
    result = await repo.authorize_with_consent(
        challenge_token="tok-new-life",
        guardian_user_id=guardian,
        provider_event_id="wa-new-life",
        now=now,
    )
    assert result.outcome == "authorized"
    records = await repo.get_for_pair(guardian_user_id=guardian, child_user_id=child)
    assert [r.provider_event_id for r in records] == ["wa-old-life", "wa-new-life"]
