"""Unit tests for the WAHA session lifecycle service (Phase 3, agent-based).

Covers the agent event matrix (command_result / session_status / qr_ready),
worker ownership, duplicate / out-of-order / early events, retry-safe
pending effects, QR concurrency (delayed QR vs newer events / WORKING), the
command queue surface the service uses, and the reconciliation paths. Uses
an in-memory repository that faithfully mirrors the Postgres fence and
queue semantics.
"""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any

import pytest

from echo_v2.domain.waha import (
    WahaCommand,
    WahaCommandAction,
    WahaFailureCategory,
    WahaLifecycleEffect,
    WahaSessionAssignment,
    WahaSessionFailure,
    WahaTransitionOutcome,
    classify_waha_failure,
    status_for_waha_failure,
)
from echo_v2.integrations.waha.settings import WahaSettings
from echo_v2.services.waha_session_service import (
    WahaCallbackBadRequestError,
    WahaCallbackForbiddenError,
    WahaCallbackRetryError,
    WahaSessionService,
    event_datetime,
    extract_account_phone,
)

USER = "11111111-1111-1111-1111-111111111111"
WORKER = "waha-1"
OTHER_WORKER = "waha-2"

_EPOCH = 1764177600.0


# --- fakes --------------------------------------------------------------------


class FakeRepo:
    """In-memory repository mirroring the Postgres fences + command queue."""

    def __init__(self) -> None:
        self.rows: dict[str, WahaSessionAssignment] = {}
        self._by_user: dict[str, str] = {}
        self.commands: dict[str, WahaCommand] = {}
        self.chat_metadata_synced: dict[str, datetime] = {}
        self.failures: dict[str, list[dict[str, Any]]] = {}
        self._lock = asyncio.Lock()

    def _open_failure_locked(self, session_name: str) -> WahaSessionFailure | None:
        for record in reversed(self.failures.get(session_name, [])):
            if record["recovered_at"] is None:
                return WahaSessionFailure(
                    event_type=record["event_type"],
                    category=record["category"],
                    worker_id=record["worker_id"],
                    error_code=record["error_code"],
                    expire_seconds=record["expire_seconds"],
                    reason=record["reason"],
                    notify_disconnected=record["notify_disconnected"],
                )
        return None

    def _record_failure_locked(
        self,
        session_name: str,
        failure: WahaSessionFailure,
        occurred_at: datetime,
    ) -> None:
        records = self.failures.setdefault(session_name, [])
        open_records = [r for r in records if r["recovered_at"] is None]
        if failure.event_type == "" and open_records:
            return
        key = (occurred_at, failure.event_type)
        if any((r["occurred_at"], r["event_type"]) == key for r in records):
            return
        for record in open_records:
            record["recovered_at"] = occurred_at
            record["resolution"] = "superseded"
        records.append(
            {
                "event_type": failure.event_type,
                "category": failure.category,
                "worker_id": failure.worker_id,
                "error_code": failure.error_code,
                "expire_seconds": failure.expire_seconds,
                "reason": failure.reason,
                "notify_disconnected": failure.notify_disconnected,
                "occurred_at": occurred_at,
                "recovered_at": None,
                "resolution": None,
            }
        )

    async def allocate_and_enqueue_create(
        self, user_id: str, *, heartbeat_timeout_seconds: float = 90.0
    ) -> WahaSessionAssignment:
        async with self._lock:
            existing = self._by_user.get(user_id)
            if existing:
                assignment = self.rows[existing]
            else:
                assignment = WahaSessionAssignment(
                    session_name=f"echo-{len(self.rows) + 1:04d}",
                    user_id=user_id,
                    worker_id=WORKER,
                    status="provisioning",
                )
                self.rows[assignment.session_name] = assignment
                self._by_user[user_id] = assignment.session_name
            await self._enqueue_locked(
                assignment.session_name, WORKER, WahaCommandAction.CREATE_AND_START
            )
            return assignment

    async def get(self, session_name: str) -> WahaSessionAssignment | None:
        return self.rows.get(session_name)

    async def get_by_user(self, user_id: str) -> WahaSessionAssignment | None:
        name = self._by_user.get(user_id)
        return self.rows.get(name) if name else None

    async def _enqueue_locked(
        self, session_name: str, worker_id: str, action: str
    ) -> bool:
        for command in self.commands.values():
            if (
                command.session_name == session_name
                and command.action == action
                and command.status in ("pending", "claimed")
            ):
                return False
        command = WahaCommand(
            command_id=str(uuid.uuid4()),
            worker_id=worker_id,
            session_name=session_name,
            action=action,
            status="pending",
            attempts=0,
        )
        self.commands[command.command_id] = command
        return True

    async def enqueue(self, session_name: str, *, worker_id: str, action: str) -> bool:
        async with self._lock:
            return await self._enqueue_locked(session_name, worker_id, action)

    async def claim_for_worker(
        self,
        worker_id: str,
        *,
        limit: int = 10,
        lease_seconds: float = 120.0,
        max_attempts: int = 5,
    ) -> list[WahaCommand]:
        async with self._lock:
            claimed: list[WahaCommand] = []
            now = datetime.now(timezone.utc)
            for command in self.commands.values():
                if command.status == "failed":
                    continue
                if command.attempts >= max_attempts:
                    self.commands[command.command_id] = replace(
                        command, status="failed"
                    )
                    continue
                if command.worker_id != worker_id:
                    continue
                if command.status == "pending" or (
                    command.status == "claimed"
                    and command.lease_expires_at is not None
                    and command.lease_expires_at < now
                ):
                    updated = replace(
                        command,
                        status="claimed",
                        claimed_at=now,
                        lease_expires_at=now.replace(microsecond=now.microsecond),
                        attempts=command.attempts + 1,
                    )
                    self.commands[command.command_id] = updated
                    claimed.append(updated)
                    if len(claimed) >= limit:
                        break
            return claimed

    async def complete_command(
        self,
        command_id: str,
        *,
        worker_id: str,
        success: bool,
        error: str | None = None,
    ) -> WahaCommand | None:
        async with self._lock:
            command = self.commands.get(command_id)
            if command is None:
                return None
            if command.worker_id != worker_id:
                return None
            if command.status not in ("completed", "failed"):
                self.commands[command_id] = replace(
                    command,
                    status="completed" if success else "failed",
                    last_error=error,
                )
            return self.commands[command_id]

    async def active_commands(self, session_name: str) -> list[WahaCommand]:
        return [
            c
            for c in self.commands.values()
            if c.session_name == session_name and c.status in ("pending", "claimed")
        ]

    async def apply_lifecycle(
        self,
        session_name: str,
        *,
        raw_status: str,
        mapped_status: str,
        event_at: datetime,
        account_phone: str | None = None,
        failure: WahaSessionFailure | None = None,
        classification_enabled: bool = False,
    ) -> WahaTransitionOutcome | None:
        async with self._lock:
            row = self.rows.get(session_name)
            if row is None:
                return None
            ever_connected = row.last_working_at is not None
            # classification resolution happens BEFORE the fence, exactly
            # like the Postgres repository
            effective_failure = None
            record_failure = False
            adopted_from_record = False
            if classification_enabled and raw_status == "FAILED":
                open_failure = self._open_failure_locked(session_name)
                if failure is not None:
                    effective_failure = failure
                    record_failure = True
                elif open_failure is not None:
                    effective_failure = open_failure
                    adopted_from_record = True
                else:
                    effective_failure = WahaSessionFailure(
                        event_type="",
                        category=WahaFailureCategory.OTHER_FAILURE,
                        worker_id=row.worker_id,
                        notify_disconnected=not ever_connected,
                    )
                    record_failure = True
                mapped_status = status_for_waha_failure(
                    effective_failure, ever_connected=ever_connected
                )
            elif classification_enabled and raw_status == "STOPPED":
                mapped_status = "degraded"
            stored_at = row.last_status_at
            stale = stored_at is not None and event_at < stored_at
            identical = (
                not stale
                and row.status == mapped_status
                and row.raw_status == raw_status
                and stored_at == event_at
            )
            if stale or identical:
                return WahaTransitionOutcome(
                    applied=False,
                    session_name=row.session_name,
                    status=row.status,
                    raw_status=row.raw_status,
                    previous_status=row.status,
                    event_seq=row.event_seq,
                    event_at=stored_at,
                    pending_effect=row.pending_effect,
                    pending_effect_at=row.pending_effect_at,
                    connection_updated=True,
                )
            effect = _effect_for(raw_status)
            effect_at = event_at if effect else None
            if raw_status == "WORKING":
                for record in self.failures.get(session_name, []):
                    if record["recovered_at"] is None:
                        record["recovered_at"] = event_at
                        record["resolution"] = "recovered"
                identity_update = {
                    **(
                        {
                            "account_phone": account_phone,
                            "account_identity_at": event_at,
                        }
                        if account_phone
                        else {}
                    ),
                    "last_working_at": event_at,
                }
            else:
                identity_update = {"account_phone": None, "account_identity_at": None}
            if adopted_from_record:
                # carry the stored pending effect forward (no duplicate
                # notification, no lost unfinished one)
                effect = row.pending_effect
                effect_at = row.pending_effect_at
            elif effective_failure is not None:
                effect = (
                    WahaLifecycleEffect.NOTIFY_DISCONNECTED
                    if effective_failure.notify_disconnected
                    else None
                )
                effect_at = event_at if effect else None
            elif raw_status == "STOPPED" and classification_enabled:
                effect = None
                effect_at = None
            if record_failure:
                self._record_failure_locked(session_name, effective_failure, event_at)
            updated = replace(
                row,
                status=mapped_status,
                raw_status=raw_status,
                last_status_at=event_at,
                event_seq=row.event_seq + 1,
                pending_effect=effect,
                pending_effect_at=effect_at,
                **identity_update,
            )
            self.rows[session_name] = updated
            return WahaTransitionOutcome(
                applied=True,
                session_name=session_name,
                status=mapped_status,
                raw_status=raw_status,
                previous_status=row.status,
                event_seq=updated.event_seq,
                event_at=event_at,
                pending_effect=effect,
                pending_effect_at=effect_at,
                connection_updated=True,
            )

    async def clear_pending_effect(
        self, session_name: str, *, effect: str, effect_at: datetime
    ) -> bool:
        async with self._lock:
            row = self.rows.get(session_name)
            if (
                row is None
                or row.pending_effect != effect
                or row.pending_effect_at != effect_at
            ):
                return False
            self.rows[session_name] = replace(
                row, pending_effect=None, pending_effect_at=None
            )
            return True

    async def record_qr(
        self,
        session_name: str,
        *,
        qr_hash: str,
        qr_image: str | None = None,
        effect_at: datetime,
    ) -> bool:
        async with self._lock:
            row = self.rows.get(session_name)
            if row is None:
                return False
            if (
                row.pending_effect != WahaLifecycleEffect.DELIVER_QR
                or row.pending_effect_at != effect_at
            ):
                return False
            self.rows[session_name] = replace(
                row,
                last_qr_hash=qr_hash,
                last_qr_image=qr_image,
                qr_updated_at=datetime.now(timezone.utc),
                pending_effect=None,
                pending_effect_at=None,
            )
            return True

    async def allocated_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for row in self.rows.values():
            counts[row.worker_id] = counts.get(row.worker_id, 0) + 1
        return counts

    async def list_metadata_sync_candidates(
        self, stale_before: datetime
    ) -> list[WahaSessionAssignment]:
        return [
            row
            for row in self.rows.values()
            if row.status == "connected"
            and self.chat_metadata_synced.get(row.session_name) is None
        ]

    async def record_chat_metadata_sync(
        self, session_name: str, *, synced_at: datetime
    ) -> bool:
        async with self._lock:
            row = self.rows.get(session_name)
            if row is None:
                return False
            current = self.chat_metadata_synced.get(session_name)
            if current is not None and synced_at < current:
                return False
            self.chat_metadata_synced[session_name] = synced_at
            # mirror the Postgres column: the assignment row carries the
            # stamp, so the stale fence can read it on the next result
            self.rows[session_name] = replace(row, chat_metadata_synced_at=synced_at)
            return True


def _effect_for(raw_status: str) -> str | None:
    if raw_status == "WORKING":
        return WahaLifecycleEffect.CONFIRM_WORKING
    if raw_status == "SCAN_QR_CODE":
        return WahaLifecycleEffect.DELIVER_QR
    if raw_status in ("STOPPED", "FAILED"):
        return WahaLifecycleEffect.NOTIFY_DISCONNECTED
    return None


@dataclass
class HooksRecorder:
    established: list[str] = field(default_factory=list)
    disconnected: list[str] = field(default_factory=list)
    qrs: list[tuple[str, str]] = field(default_factory=list)
    fail_established: bool = False
    fail_qr: bool = False
    fail_disconnect: bool = False

    async def handle_connection_established_by_id(self, user_id: str) -> None:
        if self.fail_established:
            raise RuntimeError("welcome send failed")
        self.established.append(user_id)

    async def handle_disconnect_notification(self, user_id: str) -> None:
        if self.fail_disconnect:
            raise RuntimeError("disconnect send failed")
        self.disconnected.append(user_id)

    async def deliver_pairing_qr(self, user_id: str, image_base64: str) -> None:
        if self.fail_qr:
            raise RuntimeError("qr send failed")
        self.qrs.append((user_id, image_base64))


@dataclass
class NameSinkRecorder:
    """Records set_chat_names calls (both sink shapes)."""

    applied: list[tuple[str, dict[str, str]]] = field(default_factory=list)
    fail: bool = False

    async def set_chat_names(self, user_id: str, names: dict[str, str]) -> int:
        if self.fail:
            raise RuntimeError("name write failed")
        self.applied.append((user_id, dict(names)))
        return len(names)


_SETTINGS = WahaSettings(
    onboarding_enabled=True,
    heartbeat_timeout_seconds=90.0,
    command_lease_seconds=120.0,
    command_max_attempts=5,
    command_poll_limit=10,
    qr_ttl_seconds=120.0,
)


def _service(
    repo: FakeRepo,
    hooks: HooksRecorder | None = None,
    *,
    chat_sink: Any | None = None,
    guard_sink: Any | None = None,
) -> WahaSessionService:
    return WahaSessionService(
        sessions=repo,  # type: ignore[arg-type]
        settings=_SETTINGS,
        hooks=hooks,
        chat_state_repo=chat_sink,
        guard_chat_state_repo=guard_sink,
    )


async def _assigned(repo: FakeRepo) -> WahaSessionAssignment:
    return await repo.allocate_and_enqueue_create(USER)


def _event(
    event_type: str,
    session: str,
    *,
    status: str | None = None,
    timestamp: float | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "event_id": str(uuid.uuid4()),
        "worker_id": WORKER,
        "session": session,
        "type": event_type,
    }
    if status is not None:
        payload["status"] = status
    if timestamp is not None:
        payload["timestamp"] = timestamp
    if extra:
        payload.update(extra)
    return payload


async def _send(
    service: WahaSessionService,
    payload: dict[str, Any],
    *,
    worker_id: str = WORKER,
) -> str:
    return await service.handle_agent_event(payload, worker_id=worker_id)


# --- session_status events -------------------------------------------------------


async def test_status_matrix_starting_working() -> None:
    repo = FakeRepo()
    assignment = await _assigned(repo)
    hooks = HooksRecorder()
    service = _service(repo, hooks)

    assert (
        await _send(
            service,
            _event(
                "session_status",
                assignment.session_name,
                status="STARTING",
                timestamp=_EPOCH,
            ),
        )
        == "ok"
    )
    row = await repo.get(assignment.session_name)
    assert row is not None and row.status == "connecting"

    assert (
        await _send(
            service,
            _event(
                "session_status",
                assignment.session_name,
                status="WORKING",
                timestamp=_EPOCH + 5,
            ),
        )
        == "ok"
    )
    row = await repo.get(assignment.session_name)
    assert row is not None and row.status == "connected"
    assert hooks.established == [USER]
    assert row.pending_effect is None


async def test_stopped_and_failed_map_to_pairing_required_with_notify() -> None:
    repo = FakeRepo()
    assignment = await _assigned(repo)
    hooks = HooksRecorder()
    service = _service(repo, hooks)
    await _send(
        service,
        _event(
            "session_status",
            assignment.session_name,
            status="WORKING",
            timestamp=_EPOCH,
        ),
    )
    await _send(
        service,
        _event(
            "session_status",
            assignment.session_name,
            status="STOPPED",
            timestamp=_EPOCH + 5,
        ),
    )
    row = await repo.get(assignment.session_name)
    assert row is not None and row.status == "pairing_required"
    assert hooks.disconnected == [USER]

    await _send(
        service,
        _event(
            "session_status",
            assignment.session_name,
            status="FAILED",
            timestamp=_EPOCH + 9,
        ),
    )
    row = await repo.get(assignment.session_name)
    assert row is not None and row.status == "pairing_required"
    assert len(hooks.disconnected) == 2


# --- failure classification (agent 0.7 failure objects) --------------------------

_FAILURE_SETTINGS = replace(_SETTINGS, failure_classification_enabled=True)


def _failure_service(
    repo: FakeRepo,
    hooks: HooksRecorder | None = None,
) -> WahaSessionService:
    return WahaSessionService(
        sessions=repo,  # type: ignore[arg-type]
        settings=_FAILURE_SETTINGS,
        hooks=hooks,
    )


def _failure_event(
    session: str,
    failure: dict[str, Any] | None,
    *,
    status: str = "FAILED",
    timestamp: float = _EPOCH + 10,
) -> dict[str, Any]:
    payload = _event("session_status", session, status=status, timestamp=timestamp)
    if failure is not None:
        payload["failure"] = failure
    return payload


async def _connect(
    service: WahaSessionService, session: str, timestamp: float = _EPOCH
) -> None:
    await _send(
        service,
        _event("session_status", session, status="WORKING", timestamp=timestamp),
    )


async def test_failure_categories_status_mapping_and_notifications() -> None:
    """Only REPAIR_REQUIRED maps to pairing_required and notifies; every
    other category reuses an existing lifecycle status that downstream
    consumers already handle (blocked / suspended / degraded)."""
    cases = [
        (
            {"event": "LoggedOut", "code": 401},
            WahaFailureCategory.REPAIR_REQUIRED,
            "pairing_required",
            True,
        ),
        (
            {"event": "ClientOutdated"},
            WahaFailureCategory.UPGRADE_REQUIRED,
            "blocked",
            False,
        ),
        (
            {"event": "StreamReplaced"},
            WahaFailureCategory.OTHER_FAILURE,
            "degraded",
            False,
        ),
        (
            {"event": "TemporaryBan", "code": 101, "expire_seconds": 3600},
            WahaFailureCategory.OTHER_FAILURE,
            "suspended",
            False,
        ),
        (
            {"event": "ConnectFailure", "code": 400, "message": "no"},
            WahaFailureCategory.OTHER_FAILURE,
            "degraded",
            False,
        ),
        (
            {"event": "CATRefreshError"},
            WahaFailureCategory.OTHER_FAILURE,
            "degraded",
            False,
        ),
        (
            {"event": "SomethingNewFromTheFuture"},
            WahaFailureCategory.OTHER_FAILURE,
            "degraded",
            False,
        ),
    ]
    for failure, category, mapped, notify in cases:
        repo = FakeRepo()
        assignment = await _assigned(repo)
        hooks = HooksRecorder()
        service = _failure_service(repo, hooks)
        await _connect(service, assignment.session_name)
        await _send(service, _failure_event(assignment.session_name, failure))
        row = await repo.get(assignment.session_name)
        assert row is not None
        assert row.status == mapped, failure["event"]
        assert row.raw_status == "FAILED"
        records = repo.failures[assignment.session_name]
        assert len(records) == 1
        assert records[0]["category"] == category
        assert records[0]["event_type"] == failure["event"]
        assert records[0]["worker_id"] == WORKER
        assert records[0]["notify_disconnected"] is notify
        assert records[0]["resolution"] is None
        if notify:
            assert hooks.disconnected == [USER]
        else:
            assert hooks.disconnected == []


async def test_loggedout_preserves_reason_code() -> None:
    repo = FakeRepo()
    assignment = await _assigned(repo)
    service = _failure_service(repo)
    await _connect(service, assignment.session_name)
    await _send(
        service,
        _failure_event(assignment.session_name, {"event": "LoggedOut", "code": 403}),
    )
    record = repo.failures[assignment.session_name][0]
    assert record["event_type"] == "LoggedOut"
    assert record["error_code"] == 403
    assert record["category"] == WahaFailureCategory.REPAIR_REQUIRED


async def test_temporaryban_preserves_expiry() -> None:
    repo = FakeRepo()
    assignment = await _assigned(repo)
    service = _failure_service(repo)
    await _connect(service, assignment.session_name)
    await _send(
        service,
        _failure_event(
            assignment.session_name,
            {"event": "TemporaryBan", "code": 101, "expire_seconds": 7200},
        ),
    )
    record = repo.failures[assignment.session_name][0]
    assert record["expire_seconds"] == 7200
    row = await repo.get(assignment.session_name)
    assert row is not None and row.status == "suspended"


async def test_unknown_cause_failed_uses_durable_connection_history() -> None:
    """Unknown-cause FAILED never notifies on an established session —
    decided from durable history (last_working_at), not from the current
    status: WORKING → STARTING → FAILED must not notify. Onboarding-phase
    failures keep the existing parent prompt (the parent's QR scan is
    what resolves them)."""
    # established session: WORKING -> STARTING -> FAILED (no diagnostics)
    repo = FakeRepo()
    assignment = await _assigned(repo)
    hooks = HooksRecorder()
    service = _failure_service(repo, hooks)
    await _connect(service, assignment.session_name)
    await _send(
        service,
        _event(
            "session_status",
            assignment.session_name,
            status="STARTING",
            timestamp=_EPOCH + 5,
        ),
    )
    await _send(service, _failure_event(assignment.session_name, None))
    row = await repo.get(assignment.session_name)
    assert row is not None and row.status == "degraded"
    assert hooks.disconnected == []
    records = repo.failures[assignment.session_name]
    assert len(records) == 1
    assert records[0]["event_type"] == ""
    assert records[0]["category"] == WahaFailureCategory.OTHER_FAILURE
    assert records[0]["notify_disconnected"] is False

    # onboarding phase (never connected): existing prompt kept
    repo = FakeRepo()
    assignment = await _assigned(repo)
    hooks = HooksRecorder()
    service = _failure_service(repo, hooks)
    await _send(service, _failure_event(assignment.session_name, None))
    row = await repo.get(assignment.session_name)
    assert row is not None and row.status == "pairing_required"
    assert hooks.disconnected == [USER]
    records = repo.failures[assignment.session_name]
    assert records[0]["notify_disconnected"] is True


async def test_stopped_never_requires_repair_or_notifies() -> None:
    """Administrative stops keep the credentials: not pairing_required,
    no parent notification (classification on). Flag off keeps today's
    behavior exactly."""
    repo = FakeRepo()
    assignment = await _assigned(repo)
    hooks = HooksRecorder()
    service = _failure_service(repo, hooks)
    await _connect(service, assignment.session_name)
    await _send(
        service,
        _event(
            "session_status",
            assignment.session_name,
            status="STOPPED",
            timestamp=_EPOCH + 5,
        ),
    )
    row = await repo.get(assignment.session_name)
    assert row is not None and row.status == "degraded"
    assert hooks.disconnected == []

    repo = FakeRepo()
    assignment = await _assigned(repo)
    hooks = HooksRecorder()
    service = _service(repo, hooks)
    await _connect(service, assignment.session_name)
    await _send(
        service,
        _event(
            "session_status",
            assignment.session_name,
            status="STOPPED",
            timestamp=_EPOCH + 5,
        ),
    )
    row = await repo.get(assignment.session_name)
    assert row is not None and row.status == "pairing_required"
    assert hooks.disconnected == [USER]


async def test_reconciliation_without_diagnostics_cannot_override_policy() -> None:
    """A FAILED redelivered without diagnostics (agent restart
    reconciliation, Echo-side reconcile) adopts the open failure record's
    frozen classification and notification decision — for every
    category, including the mapped connection status."""
    for failure, mapped in (
        ({"event": "ClientOutdated"}, "blocked"),
        ({"event": "LoggedOut", "code": 401}, "pairing_required"),
        ({"event": "TemporaryBan", "code": 101}, "suspended"),
    ):
        repo = FakeRepo()
        assignment = await _assigned(repo)
        hooks = HooksRecorder()
        service = _failure_service(repo, hooks)
        await _connect(service, assignment.session_name)
        # classified failure
        await _send(service, _failure_event(assignment.session_name, failure))
        assert hooks.disconnected == ([USER] if failure["event"] == "LoggedOut" else [])
        # agent restart: reconciliation re-reports FAILED, newer
        # timestamp, no diagnostics
        await _send(
            service,
            _failure_event(assignment.session_name, None, timestamp=_EPOCH + 60),
        )
        row = await repo.get(assignment.session_name)
        assert row is not None and row.status == mapped, failure
        records = repo.failures[assignment.session_name]
        assert len(records) == 1, "no second record from reconciliation"
        assert records[0]["event_type"] == failure["event"]
        assert records[0]["recovered_at"] is None
        assert records[0]["resolution"] is None
        # notification policy unchanged by the reconciliation
        if failure["event"] == "LoggedOut":
            assert hooks.disconnected == [USER]  # no duplicate notify
        else:
            assert hooks.disconnected == []


async def test_delayed_diagnostics_supersede_unknown_record() -> None:
    """A FAILED without diagnostics first (unknown record), then the
    diagnostics arrive as a newer event: the categorized record
    supersedes the unknown one and the policy follows the category."""
    repo = FakeRepo()
    assignment = await _assigned(repo)
    hooks = HooksRecorder()
    service = _failure_service(repo, hooks)
    await _connect(service, assignment.session_name)
    # established session: unknown cause first, no notify
    await _send(service, _failure_event(assignment.session_name, None))
    assert hooks.disconnected == []
    assert (await repo.get(assignment.session_name)).status == "degraded"
    # the same failure's diagnostics arrive late (newer event)
    await _send(
        service,
        _failure_event(
            assignment.session_name,
            {"event": "LoggedOut", "code": 401},
            timestamp=_EPOCH + 20,
        ),
    )
    row = await repo.get(assignment.session_name)
    assert row is not None and row.status == "pairing_required"
    records = repo.failures[assignment.session_name]
    assert len(records) == 2
    assert records[0]["event_type"] == ""
    assert records[0]["recovered_at"] is not None
    assert records[0]["resolution"] == "superseded"
    assert records[1]["event_type"] == "LoggedOut"
    assert records[1]["recovered_at"] is None
    assert hooks.disconnected == [USER]


async def test_out_of_order_failure_event_is_fenced_out() -> None:
    """A stale FAILED carrying diagnostics cannot override a newer
    transition or reopen a closed failure record."""
    repo = FakeRepo()
    assignment = await _assigned(repo)
    service = _failure_service(repo)
    await _connect(service, assignment.session_name)
    await _send(
        service,
        _failure_event(
            assignment.session_name,
            {"event": "LoggedOut", "code": 401},
            timestamp=_EPOCH + 30,
        ),
    )
    # a late, older FAILED (out of order) is fenced out entirely
    await _send(
        service,
        _failure_event(
            assignment.session_name,
            {"event": "ClientOutdated"},
            timestamp=_EPOCH + 20,
        ),
    )
    row = await repo.get(assignment.session_name)
    assert row is not None and row.status == "pairing_required"
    assert row.last_status_at == datetime.fromtimestamp(_EPOCH + 30, tz=timezone.utc)
    records = repo.failures[assignment.session_name]
    assert len(records) == 1
    assert records[0]["event_type"] == "LoggedOut"


async def test_failure_recovered_by_working_superseded_by_new_failure() -> None:
    """Only WORKING establishes actual recovery (resolution='recovered');
    a newer failure supersedes an open record (resolution='superseded')
    without ever counting as a recovery."""
    repo = FakeRepo()
    assignment = await _assigned(repo)
    service = _failure_service(repo)
    await _connect(service, assignment.session_name)
    await _send(
        service,
        _failure_event(
            assignment.session_name,
            {"event": "LoggedOut", "code": 401},
            timestamp=_EPOCH + 10,
        ),
    )
    # the re-pairing flow (SCAN_QR_CODE) keeps the failure open
    await _send(
        service,
        _event(
            "session_status",
            assignment.session_name,
            status="SCAN_QR_CODE",
            timestamp=_EPOCH + 20,
        ),
    )
    assert repo.failures[assignment.session_name][0]["recovered_at"] is None
    # successful pairing recovers it
    await _connect(service, assignment.session_name, timestamp=_EPOCH + 30)
    record = repo.failures[assignment.session_name][0]
    assert record["recovered_at"] == datetime.fromtimestamp(
        _EPOCH + 30, tz=timezone.utc
    )
    assert record["resolution"] == "recovered"
    # a later failure opens a fresh record
    await _send(
        service,
        _failure_event(
            assignment.session_name,
            {"event": "ClientOutdated"},
            timestamp=_EPOCH + 40,
        ),
    )
    records = repo.failures[assignment.session_name]
    assert len(records) == 2
    assert records[1]["recovered_at"] is None
    assert records[1]["resolution"] is None
    assert records[1]["category"] == WahaFailureCategory.UPGRADE_REQUIRED
    # a new failure without WORKING between supersedes the open record —
    # never marked recovered
    await _send(
        service,
        _failure_event(
            assignment.session_name,
            {"event": "TemporaryBan", "code": 101},
            timestamp=_EPOCH + 50,
        ),
    )
    records = repo.failures[assignment.session_name]
    assert len(records) == 3
    assert records[1]["recovered_at"] == datetime.fromtimestamp(
        _EPOCH + 50, tz=timezone.utc
    )
    assert records[1]["resolution"] == "superseded"
    assert records[2]["recovered_at"] is None


async def test_unknown_failed_does_not_overwrite_categorized_failure() -> None:
    """A reconciliation-style FAILED without diagnostics must not hide
    the original categorized open failure."""
    repo = FakeRepo()
    assignment = await _assigned(repo)
    service = _failure_service(repo)
    await _connect(service, assignment.session_name)
    await _send(
        service,
        _failure_event(
            assignment.session_name,
            {"event": "LoggedOut", "code": 401},
            timestamp=_EPOCH + 10,
        ),
    )
    await _send(
        service,
        _failure_event(assignment.session_name, None, timestamp=_EPOCH + 20),
    )
    records = repo.failures[assignment.session_name]
    assert len(records) == 1
    assert records[0]["event_type"] == "LoggedOut"
    assert records[0]["recovered_at"] is None


async def test_duplicate_failure_event_is_idempotent() -> None:
    """Repeated FAILED events: the same event redelivered (same
    event_id) writes one record and never duplicates notifications."""
    repo = FakeRepo()
    assignment = await _assigned(repo)
    hooks = HooksRecorder()
    service = _failure_service(repo, hooks)
    await _connect(service, assignment.session_name)
    event = _failure_event(assignment.session_name, {"event": "LoggedOut", "code": 401})
    await _send(service, event)
    await _send(service, event)  # same event_id redelivered
    records = repo.failures[assignment.session_name]
    assert len(records) == 1
    assert hooks.disconnected == [USER]


async def test_classification_disabled_keeps_current_behavior() -> None:
    """Flag off: no failure records, every STOPPED/FAILED maps to
    pairing_required and notifies (zero change)."""
    repo = FakeRepo()
    assignment = await _assigned(repo)
    hooks = HooksRecorder()
    service = _service(repo, hooks)
    await _connect(service, assignment.session_name)
    await _send(
        service,
        _failure_event(assignment.session_name, {"event": "ClientOutdated"}),
    )
    row = await repo.get(assignment.session_name)
    assert row is not None and row.status == "pairing_required"
    assert hooks.disconnected == [USER]
    assert assignment.session_name not in repo.failures
    await _send(
        service,
        _event(
            "session_status",
            assignment.session_name,
            status="STOPPED",
            timestamp=_EPOCH + 20,
        ),
    )
    row = await repo.get(assignment.session_name)
    assert row is not None and row.status == "pairing_required"
    assert len(hooks.disconnected) == 2


async def test_malformed_failure_object_is_rejected() -> None:
    repo = FakeRepo()
    assignment = await _assigned(repo)
    service = _failure_service(repo)
    for bad in (
        "not-an-object",
        {},
        {"event": ""},
        {"event": 123},
        {"event": "x" * 65},
        {"event": "LoggedOut", "code": "401"},
        {"event": "LoggedOut", "expire_seconds": -1},
        {"event": "LoggedOut", "message": 5},
        {"event": "LoggedOut", "message": "x" * 201},
    ):
        with pytest.raises(WahaCallbackBadRequestError):
            await _send(service, _failure_event(assignment.session_name, bad))
    assert assignment.session_name not in repo.failures


async def test_disconnect_effect_failure_keeps_notification_pending() -> None:
    """Both the template and the text fallback failing must keep the
    notification queued (WahaCallbackRetryError -> 503 -> the agent
    retries the same event) instead of silently dropping it; the retried
    event delivers the notification exactly once."""
    repo = FakeRepo()
    assignment = await _assigned(repo)
    hooks = HooksRecorder()
    hooks.fail_disconnect = True
    service = _failure_service(repo, hooks)
    await _connect(service, assignment.session_name)
    event = _failure_event(assignment.session_name, {"event": "LoggedOut", "code": 401})
    with pytest.raises(WahaCallbackRetryError):
        await _send(service, event)
    # the transition is committed; the notification effect stays queued
    row = await repo.get(assignment.session_name)
    assert row is not None and row.status == "pairing_required"
    assert row.pending_effect == WahaLifecycleEffect.NOTIFY_DISCONNECTED
    assert hooks.disconnected == []
    # the agent redelivers the same event (identical fence): the pending
    # effect re-runs now that the transport recovered
    hooks.fail_disconnect = False
    assert await _send(service, event) == "ok"
    assert hooks.disconnected == [USER]
    assert (await repo.get(assignment.session_name)).pending_effect is None


async def test_delayed_qr_discarded_after_classified_failure() -> None:
    """A QR event that predates a classified failure (out of order) must
    not resurrect pairing state — the fence keeps the failure's status
    and the delivery guard discards the image. A QR that postdates the
    failure is a genuine re-pairing flow and delivers normally."""
    repo = FakeRepo()
    assignment = await _assigned(repo)
    service = _failure_service(repo)
    await _connect(service, assignment.session_name)
    await _send(
        service,
        _failure_event(
            assignment.session_name,
            {"event": "ClientOutdated"},
            timestamp=_EPOCH + 30,
        ),
    )
    assert (await repo.get(assignment.session_name)).status == "blocked"
    # delayed QR: its observation timestamp predates the failure
    outcome = await _send(
        service,
        _event(
            "qr_ready",
            assignment.session_name,
            status="SCAN_QR_CODE",
            timestamp=_EPOCH + 20,
            extra={
                "qr": {"mimetype": "image/png", "data": "QRDATA-1"},
            },
        ),
    )
    assert outcome == "qr_superseded"
    assert (await repo.get(assignment.session_name)).status == "blocked"
    # a QR after the failure = a genuine re-pairing flow (the session
    # really re-entered SCAN_QR_CODE): delivers normally
    outcome = await _send(
        service,
        _event(
            "qr_ready",
            assignment.session_name,
            status="SCAN_QR_CODE",
            timestamp=_EPOCH + 40,
            extra={
                "qr": {"mimetype": "image/png", "data": "QRDATA-2"},
            },
        ),
    )
    assert outcome == "ok"
    assert (await repo.get(assignment.session_name)).status == "pairing_required"


def test_classify_waha_failure_matrix() -> None:
    assert classify_waha_failure("LoggedOut") == WahaFailureCategory.REPAIR_REQUIRED
    assert (
        classify_waha_failure("ClientOutdated") == WahaFailureCategory.UPGRADE_REQUIRED
    )
    for event in (
        "TemporaryBan",
        "ConnectFailure",
        "CATRefreshError",
        "StreamReplaced",
        "",
        None,
        "FutureEvent",
    ):
        assert classify_waha_failure(event) == WahaFailureCategory.OTHER_FAILURE


def test_status_for_waha_failure_matrix() -> None:
    assert status_for_waha_failure(None, ever_connected=False) == "pairing_required"
    assert status_for_waha_failure(None, ever_connected=True) == "degraded"
    assert (
        status_for_waha_failure(
            WahaSessionFailure(
                event_type="LoggedOut",
                category=WahaFailureCategory.REPAIR_REQUIRED,
                worker_id=WORKER,
            ),
            ever_connected=True,
        )
        == "pairing_required"
    )
    assert (
        status_for_waha_failure(
            WahaSessionFailure(
                event_type="ClientOutdated",
                category=WahaFailureCategory.UPGRADE_REQUIRED,
                worker_id=WORKER,
            ),
            ever_connected=False,
        )
        == "blocked"
    )
    assert (
        status_for_waha_failure(
            WahaSessionFailure(
                event_type="TemporaryBan",
                category=WahaFailureCategory.OTHER_FAILURE,
                worker_id=WORKER,
            ),
            ever_connected=True,
        )
        == "suspended"
    )
    assert (
        status_for_waha_failure(
            WahaSessionFailure(
                event_type="StreamReplaced",
                category=WahaFailureCategory.OTHER_FAILURE,
                worker_id=WORKER,
            ),
            ever_connected=True,
        )
        == "degraded"
    )


# --- qr_ready events ----------------------------------------------------------------


async def test_qr_ready_delivers_qr_and_records_hash_and_image() -> None:
    repo = FakeRepo()
    assignment = await _assigned(repo)
    hooks = HooksRecorder()
    service = _service(repo, hooks)
    outcome = await _send(
        service,
        _event(
            "qr_ready",
            assignment.session_name,
            status="SCAN_QR_CODE",
            timestamp=_EPOCH,
            extra={"qr": {"mimetype": "image/png", "data": "cXItMQ=="}},
        ),
    )
    assert outcome == "ok"
    assert hooks.qrs == [(USER, "cXItMQ==")]
    row = await repo.get(assignment.session_name)
    assert row is not None
    assert row.status == "pairing_required"
    assert row.last_qr_hash == hashlib.sha256(b"cXItMQ==").hexdigest()
    assert row.last_qr_image == "cXItMQ=="
    assert row.pending_effect is None


async def test_qr_refresh_delivers_each_new_image() -> None:
    repo = FakeRepo()
    assignment = await _assigned(repo)
    hooks = HooksRecorder()
    service = _service(repo, hooks)
    await _send(
        service,
        _event(
            "qr_ready",
            assignment.session_name,
            status="SCAN_QR_CODE",
            timestamp=_EPOCH,
            extra={"qr": {"mimetype": "image/png", "data": "cXItMQ=="}},
        ),
    )
    outcome = await _send(
        service,
        _event(
            "qr_ready",
            assignment.session_name,
            status="SCAN_QR_CODE",
            timestamp=_EPOCH + 10,
            extra={"qr": {"mimetype": "image/png", "data": "cXItMg=="}},
        ),
    )
    assert outcome == "ok"
    assert [image for _user, image in hooks.qrs] == ["cXItMQ==", "cXItMg=="]
    row = await repo.get(assignment.session_name)
    assert row is not None and row.last_qr_image == "cXItMg=="


async def test_duplicate_qr_image_not_resent() -> None:
    repo = FakeRepo()
    assignment = await _assigned(repo)
    hooks = HooksRecorder()
    service = _service(repo, hooks)
    await _send(
        service,
        _event(
            "qr_ready",
            assignment.session_name,
            status="SCAN_QR_CODE",
            timestamp=_EPOCH,
            extra={"qr": {"mimetype": "image/png", "data": "cXItMQ=="}},
        ),
    )
    outcome = await _send(
        service,
        _event(
            "qr_ready",
            assignment.session_name,
            status="SCAN_QR_CODE",
            timestamp=_EPOCH,  # same event retried
            extra={"qr": {"mimetype": "image/png", "data": "cXItMQ=="}},
        ),
    )
    assert outcome == "qr_duplicate"
    assert len(hooks.qrs) == 1

    # Newer timestamp, identical image (idempotent refresh) — no re-send.
    outcome = await _send(
        service,
        _event(
            "qr_ready",
            assignment.session_name,
            status="SCAN_QR_CODE",
            timestamp=_EPOCH + 10,
            extra={"qr": {"mimetype": "image/png", "data": "cXItMQ=="}},
        ),
    )
    assert outcome == "qr_duplicate"
    assert len(hooks.qrs) == 1


async def test_session_status_scan_queues_qr_effect_without_delivery() -> None:
    """A session_status SCAN_QR_CODE has no image — it queues the effect but
    does not deliver; the qr_ready event delivers."""
    repo = FakeRepo()
    assignment = await _assigned(repo)
    hooks = HooksRecorder()
    service = _service(repo, hooks)
    outcome = await _send(
        service,
        _event(
            "session_status",
            assignment.session_name,
            status="SCAN_QR_CODE",
            timestamp=_EPOCH,
        ),
    )
    assert outcome == "ok"
    assert hooks.qrs == []
    row = await repo.get(assignment.session_name)
    assert row is not None and row.status == "pairing_required"

    outcome = await _send(
        service,
        _event(
            "qr_ready",
            assignment.session_name,
            status="SCAN_QR_CODE",
            timestamp=_EPOCH,
            extra={"qr": {"mimetype": "image/png", "data": "cXItMQ=="}},
        ),
    )
    assert outcome == "ok"
    assert hooks.qrs == [(USER, "cXItMQ==")]


async def test_stale_qr_discarded_after_working() -> None:
    """A delayed QR must never resurrect pairing state after WORKING."""
    repo = FakeRepo()
    assignment = await _assigned(repo)
    hooks = HooksRecorder()
    service = _service(repo, hooks)
    await _send(
        service,
        _event(
            "qr_ready",
            assignment.session_name,
            status="SCAN_QR_CODE",
            timestamp=_EPOCH,
            extra={"qr": {"mimetype": "image/png", "data": "cXItMQ=="}},
        ),
    )
    await _send(
        service,
        _event(
            "session_status",
            assignment.session_name,
            status="WORKING",
            timestamp=_EPOCH + 5,
        ),
    )
    # Old QR event arrives late — its timestamp predates WORKING.
    outcome = await _send(
        service,
        _event(
            "qr_ready",
            assignment.session_name,
            status="SCAN_QR_CODE",
            timestamp=_EPOCH + 1,
            extra={"qr": {"mimetype": "image/png", "data": "cXItMw=="}},
        ),
    )
    assert outcome == "qr_superseded"
    assert len(hooks.qrs) == 1
    row = await repo.get(assignment.session_name)
    assert row is not None and row.status == "connected"
    assert row.last_qr_image == "cXItMQ=="  # not overwritten


async def test_concurrent_qr_refreshes_only_newest_delivered() -> None:
    """Two qr_ready refreshes race: the older image is discarded by the
    event-generation re-check; only the newest QR is delivered."""
    repo = FakeRepo()
    assignment = await _assigned(repo)
    hooks = HooksRecorder()
    service = _service(repo, hooks)
    # First (older) event applies but its delivery is made to block…
    first_event = _event(
        "qr_ready",
        assignment.session_name,
        status="SCAN_QR_CODE",
        timestamp=_EPOCH,
        extra={"qr": {"mimetype": "image/png", "data": "cXItMQ=="}},
    )
    # …simulate the race: a newer event lands between apply and delivery.
    # Apply the first event's state transition directly (as the handler
    # would), then let a newer event supersede it before delivery.
    await repo.apply_lifecycle(
        assignment.session_name,
        raw_status="SCAN_QR_CODE",
        mapped_status="pairing_required",
        event_at=event_datetime(_EPOCH),
    )
    second = await _send(
        service,
        _event(
            "qr_ready",
            assignment.session_name,
            status="SCAN_QR_CODE",
            timestamp=_EPOCH + 10,
            extra={"qr": {"mimetype": "image/png", "data": "cXItMg=="}},
        ),
    )
    assert second == "ok"
    # Now the older event's handler runs its delivery phase — superseded.
    outcome = await service.handle_agent_event(first_event, worker_id=WORKER)
    assert outcome in ("qr_duplicate", "qr_superseded")
    assert [image for _user, image in hooks.qrs] == ["cXItMg=="]


async def test_qr_delivery_failure_raises_retry_and_stays_queued() -> None:
    repo = FakeRepo()
    assignment = await _assigned(repo)
    hooks = HooksRecorder()
    hooks.fail_qr = True
    service = _service(repo, hooks)
    with pytest.raises(WahaCallbackRetryError):
        await _send(
            service,
            _event(
                "qr_ready",
                assignment.session_name,
                status="SCAN_QR_CODE",
                timestamp=_EPOCH,
                extra={"qr": {"mimetype": "image/png", "data": "cXItMQ=="}},
            ),
        )
    row = await repo.get(assignment.session_name)
    assert row is not None
    assert row.pending_effect == WahaLifecycleEffect.DELIVER_QR

    hooks.fail_qr = False
    outcome = await _send(
        service,
        _event(
            "qr_ready",
            assignment.session_name,
            status="SCAN_QR_CODE",
            timestamp=_EPOCH,
            extra={"qr": {"mimetype": "image/png", "data": "cXItMQ=="}},
        ),
    )
    assert outcome == "ok"
    assert hooks.qrs == [(USER, "cXItMQ==")]


async def test_qr_event_for_foreign_worker_rejected() -> None:
    repo = FakeRepo()
    assignment = await _assigned(repo)
    service = _service(repo)
    with pytest.raises(WahaCallbackForbiddenError):
        await _send(
            service,
            _event(
                "qr_ready",
                assignment.session_name,
                status="SCAN_QR_CODE",
                timestamp=_EPOCH,
                extra={"qr": {"mimetype": "image/png", "data": "cXItMQ=="}},
            ),
            worker_id=OTHER_WORKER,
        )


# --- command_result events -------------------------------------------------------------


async def test_command_result_completes_and_processes_status_payload() -> None:
    repo = FakeRepo()
    assignment = await _assigned(repo)
    hooks = HooksRecorder()
    service = _service(repo, hooks)
    command = (await repo.active_commands(assignment.session_name))[0]
    await repo.claim_for_worker(WORKER)

    outcome = await _send(
        service,
        {
            "event_id": str(uuid.uuid4()),
            "worker_id": WORKER,
            "session": assignment.session_name,
            "type": "command_result",
            "command_id": command.command_id,
            "success": True,
            "status": "WORKING",
            "timestamp": _EPOCH,
        },
    )
    assert outcome == "ok"
    assert repo.commands[command.command_id].status == "completed"
    row = await repo.get(assignment.session_name)
    assert row is not None and row.status == "connected"
    assert hooks.established == [USER]


async def test_command_result_with_qr_payload_delivers_qr() -> None:
    repo = FakeRepo()
    assignment = await _assigned(repo)
    hooks = HooksRecorder()
    service = _service(repo, hooks)
    command = (await repo.active_commands(assignment.session_name))[0]
    await repo.claim_for_worker(WORKER)
    outcome = await _send(
        service,
        {
            "event_id": str(uuid.uuid4()),
            "worker_id": WORKER,
            "session": assignment.session_name,
            "type": "command_result",
            "command_id": command.command_id,
            "success": True,
            "qr": {"mimetype": "image/png", "data": "cXItMQ=="},
            "status": "SCAN_QR_CODE",
            "timestamp": _EPOCH,
        },
    )
    assert outcome == "ok"
    assert hooks.qrs == [(USER, "cXItMQ==")]


async def test_command_result_failure_marks_command_failed() -> None:
    repo = FakeRepo()
    assignment = await _assigned(repo)
    service = _service(repo)
    command = (await repo.active_commands(assignment.session_name))[0]
    outcome = await _send(
        service,
        {
            "event_id": str(uuid.uuid4()),
            "worker_id": WORKER,
            "session": assignment.session_name,
            "type": "command_result",
            "command_id": command.command_id,
            "success": False,
            "error": "waha create rejected the session",
        },
    )
    assert outcome == "ok"
    assert repo.commands[command.command_id].status == "failed"


async def test_command_result_duplicate_is_idempotent() -> None:
    repo = FakeRepo()
    assignment = await _assigned(repo)
    hooks = HooksRecorder()
    service = _service(repo, hooks)
    command = (await repo.active_commands(assignment.session_name))[0]
    event = {
        "event_id": str(uuid.uuid4()),
        "worker_id": WORKER,
        "session": assignment.session_name,
        "type": "command_result",
        "command_id": command.command_id,
        "success": True,
        "status": "WORKING",
        "timestamp": _EPOCH,
    }
    assert await _send(service, event) == "ok"
    assert await _send(service, event) == "ok"
    assert hooks.established == [USER]


async def test_command_result_for_foreign_worker_rejected() -> None:
    repo = FakeRepo()
    assignment = await _assigned(repo)
    service = _service(repo)
    command = (await repo.active_commands(assignment.session_name))[0]
    with pytest.raises(WahaCallbackForbiddenError):
        await _send(
            service,
            {
                "event_id": str(uuid.uuid4()),
                "worker_id": OTHER_WORKER,
                "session": assignment.session_name,
                "type": "command_result",
                "command_id": command.command_id,
                "success": True,
            },
            worker_id=OTHER_WORKER,
        )


async def test_command_result_unknown_command_rejected() -> None:
    repo = FakeRepo()
    assignment = await _assigned(repo)
    service = _service(repo)
    with pytest.raises(WahaCallbackForbiddenError, match="not claimable"):
        await _send(
            service,
            {
                "event_id": str(uuid.uuid4()),
                "worker_id": WORKER,
                "session": assignment.session_name,
                "type": "command_result",
                "command_id": str(uuid.uuid4()),
                "success": True,
            },
        )


async def test_command_result_malformed_rejected() -> None:
    repo = FakeRepo()
    assignment = await _assigned(repo)
    service = _service(repo)
    command = (await repo.active_commands(assignment.session_name))[0]
    with pytest.raises(WahaCallbackBadRequestError, match="success"):
        await _send(
            service,
            {
                "event_id": str(uuid.uuid4()),
                "worker_id": WORKER,
                "session": assignment.session_name,
                "type": "command_result",
                "command_id": command.command_id,
            },
        )
    with pytest.raises(WahaCallbackBadRequestError, match="command_id"):
        await _send(
            service,
            {
                "event_id": str(uuid.uuid4()),
                "worker_id": WORKER,
                "session": assignment.session_name,
                "type": "command_result",
                "success": True,
            },
        )


# --- command_result: chat metadata (get_chat_metadata) ------------------------


def _metadata_event(
    session: str,
    chats: Any,
    *,
    command_id: str | None = None,
    success: bool = True,
) -> dict[str, Any]:
    return {
        "event_id": str(uuid.uuid4()),
        "worker_id": WORKER,
        "session": session,
        "type": "command_result",
        "command_id": command_id or str(uuid.uuid4()),
        "success": success,
        "chats": chats,
    }


async def _enqueue_metadata_command(repo: FakeRepo, session: str) -> str:
    assert await repo.enqueue(
        session, worker_id=WORKER, action=WahaCommandAction.GET_CHAT_METADATA
    )
    command = next(
        c
        for c in await repo.active_commands(session)
        if c.action == WahaCommandAction.GET_CHAT_METADATA
    )
    return command.command_id


async def test_chat_metadata_applies_names_and_stamps() -> None:
    repo = FakeRepo()
    assignment = await _assigned(repo)
    chat_sink = NameSinkRecorder()
    guard_sink = NameSinkRecorder()
    service = _service(repo, chat_sink=chat_sink, guard_sink=guard_sink)
    cid = await _enqueue_metadata_command(repo, assignment.session_name)
    chats = [
        {"id": "123456789012345@newsletter", "name": "Channel One"},
        {"id": "111222333444555@g.us", "name": "Group One"},
    ]
    assert (
        await _send(
            service, _metadata_event(assignment.session_name, chats, command_id=cid)
        )
        == "ok"
    )
    # both sinks receive the same {chat_id: name} map for the session's user
    assert chat_sink.applied == [(USER, {c["id"]: c["name"] for c in chats})]
    assert guard_sink.applied == [(USER, {c["id"]: c["name"] for c in chats})]
    assert assignment.session_name in repo.chat_metadata_synced


async def test_chat_metadata_replaces_stored_names() -> None:
    """Rename regression: a new non-empty name replaces the stored one."""
    from echo_v2.domain.guard import GuardDecision
    from echo_v2.persistence.guard_repositories import (
        InMemoryGuardChatStateRepository,
    )

    repo = FakeRepo()
    assignment = await _assigned(repo)
    guard_repo = InMemoryGuardChatStateRepository()
    now = datetime.now(timezone.utc)
    await guard_repo.upsert_on_message(
        child_user_id=USER,
        chat_id="111222333444555@g.us",
        observed_at=now,
        next_analysis_at=now,
        pending_since=now,
        chat_name="Old Group Name",
    )
    await guard_repo.upsert_on_message(
        child_user_id=USER,
        chat_id="999888777666555@g.us",
        observed_at=now,
        next_analysis_at=now,
        pending_since=now,
        chat_name="Untouched Group",
    )
    service = _service(repo, guard_sink=guard_repo)
    cid = await _enqueue_metadata_command(repo, assignment.session_name)
    assert (
        await _send(
            service,
            _metadata_event(
                assignment.session_name,
                [{"id": "111222333444555@g.us", "name": "New Group Name"}],
                command_id=cid,
            ),
        )
        == "ok"
    )
    renamed = await guard_repo.get(USER, "111222333444555@g.us")
    assert renamed is not None and renamed.chat_name == "New Group Name"
    # chats absent from the payload keep their stored name
    untouched = await guard_repo.get(USER, "999888777666555@g.us")
    assert untouched is not None and untouched.chat_name == "Untouched Group"
    # scheduling columns are untouched by the metadata write
    assert renamed.activity_version == 1
    assert renamed.next_analysis_at == now
    assert renamed.last_decision is GuardDecision.NONE


async def test_chat_metadata_rejects_malformed_entries() -> None:
    repo = FakeRepo()
    assignment = await _assigned(repo)
    chat_sink = NameSinkRecorder()
    service = _service(repo, chat_sink=chat_sink)
    cid = await _enqueue_metadata_command(repo, assignment.session_name)
    bad_payloads: list[Any] = [
        [{"id": "111222333444555@g.us"}],  # missing name
        [{"id": "111222333444555@g.us", "name": ""}],  # empty name
        [{"id": "972501234567@c.us", "name": "Private"}],  # private chat id
        [{"id": "111222333444555@g.us", "name": 42}],  # non-string name
        ["not-an-object"],
        "not-a-list",
    ]
    for payload in bad_payloads:
        with pytest.raises(WahaCallbackBadRequestError):
            await _send(
                service,
                _metadata_event(assignment.session_name, payload, command_id=cid),
            )
    assert chat_sink.applied == []
    assert assignment.session_name not in repo.chat_metadata_synced


async def test_chat_metadata_failed_command_never_stamps() -> None:
    """Partial-failure regression: a failed sync leaves the stamp empty."""
    repo = FakeRepo()
    assignment = await _assigned(repo)
    chat_sink = NameSinkRecorder()
    service = _service(repo, chat_sink=chat_sink)
    cid = await _enqueue_metadata_command(repo, assignment.session_name)
    event = _metadata_event(
        assignment.session_name,
        [{"id": "111222333444555@g.us", "name": "Group"}],
        command_id=cid,
        success=False,
    )
    event["error"] = "channels endpoint failed"
    assert await _send(service, event) == "ok"
    assert chat_sink.applied == []
    assert assignment.session_name not in repo.chat_metadata_synced


async def test_chat_metadata_unknown_session_ignored() -> None:
    repo = FakeRepo()
    assignment = await _assigned(repo)
    chat_sink = NameSinkRecorder()
    service = _service(repo, chat_sink=chat_sink)
    cid = await _enqueue_metadata_command(repo, assignment.session_name)
    # The command's session is deleted before the result arrives
    # (session removed from Echo) — matched, but unresolvable.
    del repo.rows[assignment.session_name]
    assert (
        await _send(
            service,
            _metadata_event(assignment.session_name, [], command_id=cid),
        )
        == "unknown_session"
    )
    assert chat_sink.applied == []
    assert assignment.session_name not in repo.chat_metadata_synced


async def test_chat_metadata_foreign_session_rejected() -> None:
    """A session owned by another worker is rejected even when the
    command itself belongs to the reporting worker."""
    repo = FakeRepo()
    assignment = await _assigned(repo)
    other = replace(assignment, session_name="echo-other", worker_id=OTHER_WORKER)
    repo.rows["echo-other"] = other
    chat_sink = NameSinkRecorder()
    service = _service(repo, chat_sink=chat_sink)
    # Pathological queue state: a metadata command for the foreign
    # session, owned by the reporting worker.
    cid = await _enqueue_metadata_command(repo, "echo-other")
    with pytest.raises(WahaCallbackForbiddenError):
        await _send(
            service,
            _metadata_event("echo-other", [], command_id=cid),
            worker_id=WORKER,
        )


async def test_chat_metadata_retry_reapplies_idempotently() -> None:
    repo = FakeRepo()
    assignment = await _assigned(repo)
    chat_sink = NameSinkRecorder()
    service = _service(repo, chat_sink=chat_sink)
    cid = await _enqueue_metadata_command(repo, assignment.session_name)
    chats = [{"id": "123456789012345@newsletter", "name": "Channel One"}]
    event = _metadata_event(assignment.session_name, chats, command_id=cid)
    assert await _send(service, event) == "ok"
    # agent retries the same event after a 503 (e.g. a DB hiccup between
    # the two sinks): completion is idempotent and the payload re-applies
    assert await _send(service, event) == "ok"
    assert len(chat_sink.applied) == 2
    assert assignment.session_name in repo.chat_metadata_synced


async def test_chat_metadata_without_sinks_stamps_only() -> None:
    repo = FakeRepo()
    assignment = await _assigned(repo)
    service = _service(repo)
    cid = await _enqueue_metadata_command(repo, assignment.session_name)
    assert (
        await _send(
            service,
            _metadata_event(
                assignment.session_name,
                [{"id": "111222333444555@g.us", "name": "Group One"}],
                command_id=cid,
            ),
        )
        == "ok"
    )
    assert assignment.session_name in repo.chat_metadata_synced


async def test_chat_metadata_sink_failure_raises_for_retry() -> None:
    """A name-write failure must surface as 503 so the agent re-drives it."""
    repo = FakeRepo()
    assignment = await _assigned(repo)
    chat_sink = NameSinkRecorder(fail=True)
    service = _service(repo, chat_sink=chat_sink)
    cid = await _enqueue_metadata_command(repo, assignment.session_name)
    with pytest.raises(RuntimeError, match="name write failed"):
        await _send(
            service,
            _metadata_event(
                assignment.session_name,
                [{"id": "111222333444555@g.us", "name": "Group One"}],
                command_id=cid,
            ),
        )
    # nothing was stamped — the sync is retried
    assert assignment.session_name not in repo.chat_metadata_synced


# --- command claiming + reconciliation ----------------------------------------------------


async def test_claim_commands_returns_wire_shape_and_leases() -> None:
    repo = FakeRepo()
    assignment = await _assigned(repo)
    service = _service(repo)
    commands = await service.claim_commands(WORKER)
    assert len(commands) == 1
    assert commands[0]["action"] == WahaCommandAction.CREATE_AND_START
    assert commands[0]["session"] == assignment.session_name
    assert commands[0]["command_id"]
    # Claiming does not remove: a second poll reclaims after lease expiry
    # (fake: lease already expired) but respects the attempt cap via the
    # repo semantics.
    again = await service.claim_commands(WORKER)
    assert len(again) == 1  # lease expired (fake) → re-delivered


async def test_reconcile_session_enqueues_get_status() -> None:
    repo = FakeRepo()
    assignment = await _assigned(repo)
    service = _service(repo)
    assert await service.reconcile_session(assignment.session_name) == "ok"
    actions = [c.action for c in repo.commands.values()]
    assert WahaCommandAction.GET_STATUS in actions
    assert await service.reconcile_session(assignment.session_name) == "already_pending"
    assert await service.reconcile_session("echo-nope") == "unknown_session"


async def test_reconcile_connection_backfills_and_completes_pending_effect() -> None:
    repo = FakeRepo()
    assignment = await _assigned(repo)
    hooks = HooksRecorder()
    hooks.fail_established = True
    service = _service(repo, hooks)
    with pytest.raises(WahaCallbackRetryError):
        await _send(
            service,
            _event(
                "session_status",
                assignment.session_name,
                status="WORKING",
                timestamp=_EPOCH,
            ),
        )
    hooks.fail_established = False
    assert await service.reconcile_connection(USER) == "ok"
    assert hooks.established == [USER]


async def test_reconcile_connection_respects_classification() -> None:
    """Regression (flag not threaded): the Echo-side reconcile path must
    respect the configured classification flag — a stored FAILED with an
    open classified record re-derives its status (blocked / suspended /
    degraded) and never regresses to pairing_required or re-notifies, and
    a stored STOPPED maps to degraded without notifying. Flag off keeps
    today's behavior exactly."""
    for failure, stored in (
        ({"event": "ClientOutdated"}, "blocked"),
        ({"event": "TemporaryBan", "code": 101}, "suspended"),
        ({"event": "StreamReplaced"}, "degraded"),
    ):
        repo = FakeRepo()
        assignment = await _assigned(repo)
        hooks = HooksRecorder()
        service = _failure_service(repo, hooks)
        await _connect(service, assignment.session_name)
        await _send(service, _failure_event(assignment.session_name, failure))
        assert (await repo.get(assignment.session_name)).status == stored
        # the connection row appears only later (early events) — the
        # onboarding save path then reconciles from persisted state
        assert await service.reconcile_connection(USER) == "ok"
        row = await repo.get(assignment.session_name)
        assert row is not None and row.status == stored, failure
        assert hooks.disconnected == []

    # STOPPED reconciles to degraded, no notification
    repo = FakeRepo()
    assignment = await _assigned(repo)
    hooks = HooksRecorder()
    service = _failure_service(repo, hooks)
    await _connect(service, assignment.session_name)
    await _send(
        service,
        _event(
            "session_status",
            assignment.session_name,
            status="STOPPED",
            timestamp=_EPOCH + 5,
        ),
    )
    assert (await repo.get(assignment.session_name)).status == "degraded"
    assert await service.reconcile_connection(USER) == "ok"
    assert (await repo.get(assignment.session_name)).status == "degraded"
    assert hooks.disconnected == []

    # flag off: the same reconcile keeps today's pairing_required + notify
    repo = FakeRepo()
    assignment = await _assigned(repo)
    hooks = HooksRecorder()
    service = _service(repo, hooks)
    await _connect(service, assignment.session_name)
    await _send(
        service,
        _event(
            "session_status",
            assignment.session_name,
            status="STOPPED",
            timestamp=_EPOCH + 5,
        ),
    )
    assert hooks.disconnected == [USER]
    hooks.disconnected.clear()
    assert await service.reconcile_connection(USER) == "ok"
    row = await repo.get(assignment.session_name)
    assert row is not None and row.status == "pairing_required"
    assert hooks.disconnected == []


async def test_reconcile_connection_without_state() -> None:
    repo = FakeRepo()
    service = _service(repo)
    assert await service.reconcile_connection(USER) == "no_assignment"
    await _assigned(repo)
    assert await service.reconcile_connection(USER) == "no_lifecycle_state"
    assert (
        await service.reconcile_connection("22222222-2222-2222-2222-222222222222")
        == "no_assignment"
    )


async def test_effect_without_hooks_is_cleared() -> None:
    repo = FakeRepo()
    assignment = await _assigned(repo)
    service = _service(repo, hooks=None)
    assert (
        await _send(
            service,
            _event(
                "session_status",
                assignment.session_name,
                status="WORKING",
                timestamp=_EPOCH,
            ),
        )
        == "ok"
    )
    row = await repo.get(assignment.session_name)
    assert row is not None and row.pending_effect is None


def test_event_datetime_parses_and_falls_back() -> None:
    assert event_datetime(1795718136.42).timestamp() == pytest.approx(
        1795718136.42, abs=1
    )
    assert event_datetime(None) is not None
    assert event_datetime("not-a-number") is not None


async def test_unknown_pending_effect_is_cleared_safely() -> None:
    """A bogus pending effect value (future migration) never wedges the
    state machine: it is logged and cleared."""
    repo = FakeRepo()
    assignment = await _assigned(repo)
    service = _service(repo, HooksRecorder())
    event_at = event_datetime(_EPOCH)
    await repo.apply_lifecycle(
        assignment.session_name,
        raw_status="SCAN_QR_CODE",
        mapped_status="pairing_required",
        event_at=event_at,
    )
    repo.rows[assignment.session_name] = replace(
        repo.rows[assignment.session_name],
        pending_effect="some_future_effect",
        pending_effect_at=event_at,
    )
    outcome = await _send(
        service,
        _event(
            "session_status",
            assignment.session_name,
            status="SCAN_QR_CODE",
            timestamp=_EPOCH,
        ),
    )
    assert outcome == "ok"
    row = await repo.get(assignment.session_name)
    assert row is not None and row.pending_effect is None


# --- race / defensive-path fakes -------------------------------------------------


class RowVanishedRepo(FakeRepo):
    """apply_lifecycle() reports the row vanished between session resolution
    and the fenced write (concurrent deletion race)."""

    async def apply_lifecycle(
        self, *args: Any, **kwargs: Any
    ) -> WahaTransitionOutcome | None:
        return None


class DeletedAfterApplyRepo(FakeRepo):
    """The session row is deleted after the fenced apply — the QR delivery
    re-check then finds no current session."""

    async def apply_lifecycle(
        self,
        session_name: str,
        *,
        raw_status: str,
        mapped_status: str,
        event_at: datetime,
        account_phone: str | None = None,
        failure: WahaSessionFailure | None = None,
    ) -> WahaTransitionOutcome | None:
        outcome = await super().apply_lifecycle(
            session_name,
            raw_status=raw_status,
            mapped_status=mapped_status,
            event_at=event_at,
            account_phone=account_phone,
            failure=failure,
        )
        self.rows.pop(session_name, None)
        return outcome


class RecordSupersededRepo(FakeRepo):
    """record_qr() loses the fence race — a newer event won between the
    delivery re-check and the record."""

    async def record_qr(self, *args: Any, **kwargs: Any) -> bool:
        return False


class EffectWithoutTimestampRepo(FakeRepo):
    """apply_lifecycle() reports a pending effect without a timestamp — the
    defensive no-op branch in the effect executor."""

    async def apply_lifecycle(
        self, session_name: str, **kwargs: Any
    ) -> WahaTransitionOutcome | None:
        outcome = await super().apply_lifecycle(session_name, **kwargs)
        if outcome is not None and outcome.pending_effect is not None:
            return replace(outcome, pending_effect_at=None)
        return outcome


# --- command claiming: empty queue -----------------------------------------------


async def test_claim_commands_with_no_commands_returns_empty() -> None:
    repo = FakeRepo()
    service = _service(repo)
    assert await service.claim_commands(WORKER) == []


# --- event payload validation -----------------------------------------------------


async def test_event_payload_must_be_an_object() -> None:
    repo = FakeRepo()
    service = _service(repo)
    with pytest.raises(WahaCallbackBadRequestError, match="must be an object"):
        await service.handle_agent_event(["not", "an", "object"], worker_id=WORKER)


async def test_command_result_rejects_invalid_error_field() -> None:
    repo = FakeRepo()
    assignment = await _assigned(repo)
    service = _service(repo)
    command = (await repo.active_commands(assignment.session_name))[0]
    base = {
        "event_id": str(uuid.uuid4()),
        "worker_id": WORKER,
        "session": assignment.session_name,
        "type": "command_result",
        "command_id": command.command_id,
        "success": True,
    }
    with pytest.raises(WahaCallbackBadRequestError, match="invalid error"):
        await _send(service, {**base, "error": 42})
    with pytest.raises(WahaCallbackBadRequestError, match="invalid error"):
        await _send(service, {**base, "error": "x" * 501})


async def test_command_result_rejects_invalid_session() -> None:
    repo = FakeRepo()
    service = _service(repo)
    with pytest.raises(WahaCallbackBadRequestError, match="invalid session"):
        await _send(
            service,
            {
                "event_id": str(uuid.uuid4()),
                "worker_id": WORKER,
                "session": "",
                "type": "command_result",
                "command_id": str(uuid.uuid4()),
                "success": True,
            },
        )


async def test_command_result_success_without_payload_returns_ok() -> None:
    """A successful result carrying neither a QR image nor an observed status
    completes the command with no follow-up processing."""
    repo = FakeRepo()
    assignment = await _assigned(repo)
    service = _service(repo)
    command = (await repo.active_commands(assignment.session_name))[0]

    outcome = await _send(
        service,
        {
            "event_id": str(uuid.uuid4()),
            "worker_id": WORKER,
            "session": assignment.session_name,
            "type": "command_result",
            "command_id": command.command_id,
            "success": True,
        },
    )

    assert outcome == "ok"
    assert repo.commands[command.command_id].status == "completed"


# --- qr_ready validation and edge paths ------------------------------------------------


async def test_qr_ready_rejects_invalid_session() -> None:
    repo = FakeRepo()
    service = _service(repo)
    with pytest.raises(WahaCallbackBadRequestError, match="invalid session"):
        await _send(
            service,
            {
                "event_id": str(uuid.uuid4()),
                "worker_id": WORKER,
                "session": "",
                "type": "qr_ready",
                "qr": {"mimetype": "image/png", "data": "cXItMQ=="},
                "timestamp": _EPOCH,
            },
        )


async def test_qr_ready_rejects_empty_qr_payload() -> None:
    repo = FakeRepo()
    assignment = await _assigned(repo)
    service = _service(repo)
    with pytest.raises(WahaCallbackBadRequestError, match="empty qr payload"):
        await _send(
            service,
            _event(
                "qr_ready",
                assignment.session_name,
                timestamp=_EPOCH,
                extra={"qr": {"mimetype": "image/png", "data": ""}},
            ),
        )


async def test_qr_ready_unknown_session_is_ignored() -> None:
    repo = FakeRepo()
    service = _service(repo)
    assert (
        await _send(
            service,
            _event(
                "qr_ready",
                "echo-unknown",
                timestamp=_EPOCH,
                extra={"qr": {"mimetype": "image/png", "data": "cXItMQ=="}},
            ),
        )
        == "unknown_session"
    )


async def test_qr_ready_invalid_status_defaults_to_scan_qr() -> None:
    """A missing, empty, or non-string status in a qr_ready event falls back
    to SCAN_QR_CODE — the QR image is the authoritative signal."""
    for status_value in ("", 123):
        repo = FakeRepo()
        assignment = await _assigned(repo)
        hooks = HooksRecorder()
        service = _service(repo, hooks)
        payload = _event(
            "qr_ready",
            assignment.session_name,
            timestamp=_EPOCH,
            extra={"qr": {"mimetype": "image/png", "data": "cXItMQ=="}},
        )
        payload["status"] = status_value
        assert await _send(service, payload) == "ok"
        assert hooks.qrs == [(USER, "cXItMQ==")]
        row = await repo.get(assignment.session_name)
        assert row is not None and row.status == "pairing_required"

    # A payload with no status key at all also defaults to SCAN_QR_CODE.
    repo = FakeRepo()
    assignment = await _assigned(repo)
    hooks = HooksRecorder()
    service = _service(repo, hooks)
    payload = _event(
        "qr_ready",
        assignment.session_name,
        timestamp=_EPOCH,
        extra={"qr": {"mimetype": "image/png", "data": "cXItMQ=="}},
    )
    assert "status" not in payload
    assert await _send(service, payload) == "ok"
    assert hooks.qrs == [(USER, "cXItMQ==")]


async def test_qr_ready_unknown_status_is_ignored() -> None:
    repo = FakeRepo()
    assignment = await _assigned(repo)
    hooks = HooksRecorder()
    service = _service(repo, hooks)
    outcome = await _send(
        service,
        _event(
            "qr_ready",
            assignment.session_name,
            status="SOME_FUTURE_STATUS",
            timestamp=_EPOCH,
            extra={"qr": {"mimetype": "image/png", "data": "cXItMQ=="}},
        ),
    )
    assert outcome == "unknown_status"
    assert hooks.qrs == []
    row = await repo.get(assignment.session_name)
    assert row is not None and row.status == "provisioning"


async def test_qr_ready_row_vanished_during_apply_is_ignored() -> None:
    repo = RowVanishedRepo()
    assignment = await _assigned(repo)
    service = _service(repo, HooksRecorder())
    assert (
        await _send(
            service,
            _event(
                "qr_ready",
                assignment.session_name,
                timestamp=_EPOCH,
                extra={"qr": {"mimetype": "image/png", "data": "cXItMQ=="}},
            ),
        )
        == "unknown_session"
    )


async def test_qr_delivered_without_hooks_is_still_recorded() -> None:
    """No onboarding hooks wired (worker-only deployment): the QR image is
    recorded for later re-send, but nothing user-facing is delivered."""
    repo = FakeRepo()
    assignment = await _assigned(repo)
    service = _service(repo, hooks=None)
    outcome = await _send(
        service,
        _event(
            "qr_ready",
            assignment.session_name,
            timestamp=_EPOCH,
            extra={"qr": {"mimetype": "image/png", "data": "cXItMQ=="}},
        ),
    )
    assert outcome == "ok"
    row = await repo.get(assignment.session_name)
    assert row is not None
    assert row.last_qr_hash == hashlib.sha256(b"cXItMQ==").hexdigest()
    assert row.last_qr_image == "cXItMQ=="
    assert row.pending_effect is None


async def test_qr_record_superseded_after_delivery_is_harmless() -> None:
    repo = RecordSupersededRepo()
    assignment = await _assigned(repo)
    hooks = HooksRecorder()
    service = _service(repo, hooks)
    outcome = await _send(
        service,
        _event(
            "qr_ready",
            assignment.session_name,
            timestamp=_EPOCH,
            extra={"qr": {"mimetype": "image/png", "data": "cXItMQ=="}},
        ),
    )
    assert outcome == "ok"
    # The image was delivered; only the recording lost the race.
    assert hooks.qrs == [(USER, "cXItMQ==")]


async def test_session_deleted_before_qr_delivery_is_ignored() -> None:
    repo = DeletedAfterApplyRepo()
    assignment = await _assigned(repo)
    service = _service(repo, HooksRecorder())
    assert (
        await _send(
            service,
            _event(
                "qr_ready",
                assignment.session_name,
                timestamp=_EPOCH,
                extra={"qr": {"mimetype": "image/png", "data": "cXItMQ=="}},
            ),
        )
        == "unknown_session"
    )


# --- session_status: row-vanished race ---------------------------------------------------


async def test_session_status_row_vanished_during_apply_is_ignored() -> None:
    repo = RowVanishedRepo()
    assignment = await _assigned(repo)
    service = _service(repo, HooksRecorder())
    assert (
        await _send(
            service,
            _event(
                "session_status",
                assignment.session_name,
                status="WORKING",
                timestamp=_EPOCH,
            ),
        )
        == "unknown_session"
    )


# --- pending effect defensive paths ------------------------------------------------------


async def test_pending_effect_without_timestamp_is_ignored() -> None:
    repo = EffectWithoutTimestampRepo()
    assignment = await _assigned(repo)
    hooks = HooksRecorder()
    service = _service(repo, hooks)
    outcome = await _send(
        service,
        _event(
            "session_status",
            assignment.session_name,
            status="WORKING",
            timestamp=_EPOCH,
        ),
    )
    assert outcome == "ok"
    assert hooks.established == []


# --- late hook binding --------------------------------------------------------------------


async def test_bind_onboarding_hooks_enables_effects_after_construction() -> None:
    repo = FakeRepo()
    assignment = await _assigned(repo)
    hooks = HooksRecorder()
    service = _service(repo, hooks=None)
    service.bind_onboarding_hooks(hooks)

    outcome = await _send(
        service,
        _event(
            "session_status",
            assignment.session_name,
            status="WORKING",
            timestamp=_EPOCH,
        ),
    )
    assert outcome == "ok"
    assert hooks.established == [USER]


# --- helper edge cases ---------------------------------------------------------------------


def test_event_datetime_out_of_range_falls_back_to_now() -> None:
    assert event_datetime(1e300) is not None
    assert event_datetime(-1e300) is not None
    # Booleans are not treated as numeric timestamps.
    assert event_datetime(True) is not None


def test_extract_account_phone_accepts_only_phone_jids() -> None:
    assert extract_account_phone({}) is None
    assert extract_account_phone({"me": "not-a-dict"}) is None
    assert extract_account_phone({"me": {}}) is None
    assert extract_account_phone({"me": {"id": "972501234567@c.us"}}) == "972501234567"
    assert (
        extract_account_phone({"me": {"jid": "972501234567:7@s.whatsapp.net"}})
        == "972501234567"
    )
    # An opaque LID is never treated as a phone number.
    assert extract_account_phone({"me": {"lid": "1234567:2@lid"}}) is None
    # Non-phone user parts, wrong domains, and malformed values are rejected.
    assert extract_account_phone({"me": {"id": "abc@c.us"}}) is None
    assert extract_account_phone({"me": {"id": "972501234567@g.us"}}) is None
    assert extract_account_phone({"me": {"id": "bare-user"}}) is None
    assert extract_account_phone({"me": {"id": ""}}) is None
    assert extract_account_phone({"me": {"id": 123}}) is None


async def test_chat_metadata_stale_result_does_not_overwrite_newer_names() -> None:
    """Out-of-order fence: a re-delivered or older observation (e.g. a
    lease-expired command executed twice, results arriving out of order)
    can never overwrite names from a newer synchronization."""
    repo = FakeRepo()
    assignment = await _assigned(repo)
    chat_sink = NameSinkRecorder()
    service = _service(repo, chat_sink=chat_sink)
    cid = await _enqueue_metadata_command(repo, assignment.session_name)
    newer = _metadata_event(
        assignment.session_name,
        [{"id": "111222333444555@g.us", "name": "Newer Name"}],
        command_id=cid,
    )
    newer["timestamp"] = _EPOCH + 100
    assert await _send(service, newer) == "ok"
    assert chat_sink.applied[-1] == (USER, {"111222333444555@g.us": "Newer Name"})

    # an older observation arrives afterwards (stale re-delivery)
    cid2 = await _enqueue_metadata_command(repo, assignment.session_name)
    older = _metadata_event(
        assignment.session_name,
        [{"id": "111222333444555@g.us", "name": "Stale Name"}],
        command_id=cid2,
    )
    older["timestamp"] = _EPOCH + 50
    assert await _send(service, older) == "chat_metadata_stale"
    # the newer name is untouched and the stamp was not regressed
    assert chat_sink.applied[-1] == (USER, {"111222333444555@g.us": "Newer Name"})
    assert repo.chat_metadata_synced[assignment.session_name] == (
        datetime.fromtimestamp(_EPOCH + 100, tz=timezone.utc)
    )


async def test_chat_metadata_equal_timestamp_retry_reapplies() -> None:
    """A 503 re-drive of the same event (identical timestamp) re-applies
    idempotently — the fence rejects only strictly older observations."""
    repo = FakeRepo()
    assignment = await _assigned(repo)
    chat_sink = NameSinkRecorder()
    service = _service(repo, chat_sink=chat_sink)
    cid = await _enqueue_metadata_command(repo, assignment.session_name)
    event = _metadata_event(
        assignment.session_name,
        [{"id": "111222333444555@g.us", "name": "Group One"}],
        command_id=cid,
    )
    event["timestamp"] = _EPOCH + 10
    assert await _send(service, event) == "ok"
    assert await _send(service, event) == "ok"
    assert len(chat_sink.applied) == 2
    assert repo.chat_metadata_synced[assignment.session_name] == (
        datetime.fromtimestamp(_EPOCH + 10, tz=timezone.utc)
    )


async def test_chat_metadata_payload_on_non_metadata_command_rejected() -> None:
    """A chats payload must ride a get_chat_metadata command — not any
    command the worker owns."""
    repo = FakeRepo()
    assignment = await _assigned(repo)
    chat_sink = NameSinkRecorder()
    service = _service(repo, chat_sink=chat_sink)
    assert await repo.enqueue(
        assignment.session_name,
        worker_id=WORKER,
        action=WahaCommandAction.GET_STATUS,
    )
    status_command = next(
        c
        for c in await repo.active_commands(assignment.session_name)
        if c.action == WahaCommandAction.GET_STATUS
    )
    with pytest.raises(WahaCallbackBadRequestError, match="non-metadata"):
        await _send(
            service,
            _metadata_event(
                assignment.session_name,
                [{"id": "111222333444555@g.us", "name": "Group"}],
                command_id=status_command.command_id,
            ),
        )
    assert chat_sink.applied == []


async def test_chat_metadata_payload_session_mismatch_rejected() -> None:
    """A chats payload cannot be aimed at a session other than the one
    the completed command was enqueued for."""
    repo = FakeRepo()
    assignment = await _assigned(repo)
    other = replace(assignment, session_name="echo-other-session", user_id=USER + "2")
    repo.rows["echo-other-session"] = other
    chat_sink = NameSinkRecorder()
    service = _service(repo, chat_sink=chat_sink)
    cid = await _enqueue_metadata_command(repo, assignment.session_name)
    with pytest.raises(WahaCallbackBadRequestError, match="does not match"):
        await _send(
            service,
            _metadata_event(
                "echo-other-session",
                [{"id": "111222333444555@g.us", "name": "Smuggled"}],
                command_id=cid,
            ),
        )
    assert chat_sink.applied == []
    assert "echo-other-session" not in repo.chat_metadata_synced
